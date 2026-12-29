"""Change password (hm-#1384) and forgot/reset password (hm-#1259), over HTTP.

Both answered "it worked" or crashed while nothing changed. These tests call the
real routes, with the real users table and the real one-time-link store. The
SuperTokens library's own update_email_or_password runs too; only the core
server behind it is faked, so a wrong argument type fails here as it does live.
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

INVITED = "invited@example.com"   # on ALLOWED_EMAILS, never registered
MEMBER = "member@example.com"     # registered, password sign-in
OLD = "old password 1"
NEW = "new password 2"


class FakeCore:
    """The SuperTokens server: the password sign-ins it holds."""

    def __init__(self):
        self.users: dict[str, dict] = {}  # id -> {"email", "password"}

    def add(self, st_id, email, password):
        self.users[st_id] = {"email": email, "password": password}

    def find(self, email):
        return next((i for i, u in self.users.items() if u["email"] == email), None)

    async def send_put_request(self, path, data, query_params=None, user_context=None):
        user = self.users.get(data["recipeUserId"])
        if user is None:
            return {"status": "UNKNOWN_USER_ID_ERROR"}
        user["password"] = data["password"]
        return {"status": "OK"}


@pytest.fixture
def w(db, monkeypatch, tmp_path):
    import supertokens_python.asyncio as st_asyncio
    from supertokens_python.recipe.accountlinking.recipe import AccountLinkingRecipe
    from supertokens_python.recipe.emailpassword import recipe_implementation as ep_impl
    from supertokens_python.recipe.emailpassword.interfaces import (
        EmailAlreadyExistsError,
        WrongCredentialsError,
    )
    from supertokens_python.recipe.emailpassword.recipe import EmailPasswordRecipe
    from supertokens_python.recipe.emailpassword.utils import default_password_validator
    from supertokens_python.types import RecipeUserId

    import core.auth.email_service as email_service
    import core.auth.email_token_store as token_store
    import core.auth.routes as routes
    from core.auth.middleware import get_current_user
    from core.auth.models import CurrentUser

    monkeypatch.setenv("ALLOWED_EMAILS", f"{INVITED},{MEMBER}")
    core = FakeCore()
    state = SimpleNamespace(core=core, links=[], revoked=[], db=db, current="h-current",
                            sessions={"st-member": ["h-current", "h-phone"]})

    # the library's session calls, over the sessions the server holds
    from supertokens_python.recipe.session.recipe import SessionRecipe

    async def handles_for(user_id, *args, **kwargs):
        return list(state.sessions.get(user_id, []))

    async def revoke_handles(handles, *args, **kwargs):
        for user_id, held in state.sessions.items():
            state.sessions[user_id] = [h for h in held if h not in handles]
        return handles

    session_recipe = SimpleNamespace(recipe_implementation=SimpleNamespace(
        get_all_session_handles_for_user=handles_for, revoke_multiple_sessions=revoke_handles))
    monkeypatch.setattr(SessionRecipe, "get_instance", staticmethod(lambda: session_recipe))

    # the library's real update code, pointed at the fake server
    config = SimpleNamespace(sign_up_feature=SimpleNamespace(
        form_fields=[SimpleNamespace(id="password", validate=default_password_validator)]))
    recipe = SimpleNamespace(recipe_implementation=ep_impl.RecipeImplementation(core, config))

    async def no_op(**kwargs):
        return None

    async def library_get_user(st_id, user_context=None):
        return core.users.get(st_id)

    monkeypatch.setattr(EmailPasswordRecipe, "get_instance", staticmethod(lambda: recipe))
    monkeypatch.setattr(AccountLinkingRecipe, "get_instance", staticmethod(
        lambda: SimpleNamespace(verify_email_for_recipe_user_if_linked_accounts_are_verified=no_op)))
    monkeypatch.setattr(ep_impl, "get_user", library_get_user)

    async def sign_up(tenant, email, password):
        if core.find(email):
            return EmailAlreadyExistsError()
        st_id = f"st-{len(core.users) + 1}"
        core.add(st_id, email, password)
        return SimpleNamespace(user=SimpleNamespace(id=st_id))

    async def sign_in(tenant, email, password):
        st_id = core.find(email)
        if st_id is None or core.users[st_id]["password"] != password:
            return WrongCredentialsError()
        return SimpleNamespace(user=SimpleNamespace(id=st_id))

    async def list_users_by_account_info(tenant, info, *args, **kwargs):
        return [
            SimpleNamespace(login_methods=[SimpleNamespace(
                recipe_id="emailpassword", email=u["email"], recipe_user_id=RecipeUserId(i))])
            for i, u in core.users.items() if u["email"] == info.email
        ]

    async def revoke(st_id):
        state.revoked.append(st_id)

    async def create_session(st_id):
        return f"access-{st_id}", f"refresh-{st_id}"

    async def user_dict(user):
        return routes._user_dict(user)

    async def not_on_waitlist(email):
        return False

    async def nothing(*args):
        return None

    async def send_reset_email(email, token):
        state.links.append((email, token))

    monkeypatch.setattr(routes, "sign_up", sign_up)
    monkeypatch.setattr(routes, "sign_in", sign_in)
    monkeypatch.setattr(st_asyncio, "list_users_by_account_info", list_users_by_account_info)
    monkeypatch.setattr(routes, "revoke_all_sessions_for_user", revoke)
    monkeypatch.setattr(routes, "_create_session", create_session)
    monkeypatch.setattr(routes, "_user_dict_with_apps", user_dict)
    monkeypatch.setattr(routes, "_maybe_welcome_grant", nothing)
    monkeypatch.setattr(routes, "_is_waitlist_approved", not_on_waitlist)
    monkeypatch.setattr(routes, "_enqueue_access_request", nothing)
    monkeypatch.setattr(email_service, "send_reset_email", send_reset_email)
    monkeypatch.setattr(token_store, "_db_path", None)
    db.run_until_complete(token_store.init_email_token_store(str(tmp_path / "links.db")))

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        id="m", email=MEMBER, session_id=state.current)

    core.add("st-member", MEMBER, OLD)
    _add_row(db, id="m", email=MEMBER, auth_provider="password",
             email_verified=True, supertokens_user_id="st-member")
    # the row the allow-list step pre-makes at startup: no sign-in yet
    _add_row(db, id="i", email=INVITED, auth_provider="pending", email_verified=False)

    with TestClient(app, raise_server_exceptions=False) as client:
        state.client = client
        yield state


def _add_row(db, **fields):
    from core.auth.models import UserRecord
    from core.database.session import get_session

    async def _go():
        async with get_session() as s:
            s.add(UserRecord(**fields))

    db.run_until_complete(_go())


def _row(w, email):
    from core.auth.repository import get_user_by_email

    return w.db.run_until_complete(get_user_by_email(email))


def _change(w, current, new):
    return w.client.post("/api/auth/change-password",
                         json={"current_password": current, "new_password": new})


def _login(w, email, password):
    return w.client.post("/api/auth/password-login", json={"email": email, "password": password})


def _link_for(w, email):
    assert w.client.post("/api/auth/forgot-password", json={"email": email}).status_code == 200
    return [token for to, token in w.links if to == email][-1]


def _reset(w, token, password):
    return w.client.post("/api/auth/reset-password", json={"token": token, "password": password})


# ── change password (hm-#1384) ──────────────────────────────────────────


def test_change_password_works_and_the_old_one_stops_working(w):
    res = _change(w, OLD, NEW)

    assert res.status_code == 200, res.text
    assert _login(w, MEMBER, NEW).status_code == 200
    assert _login(w, MEMBER, OLD).status_code == 401


def test_change_password_with_a_wrong_current_password_is_401(w):
    assert _change(w, "not my password 9", NEW).status_code == 401
    assert w.core.users["st-member"]["password"] == OLD


def test_change_password_without_a_number_is_400_and_changes_nothing(w):
    res = _change(w, OLD, "onlyletterslong")

    assert res.status_code == 400, res.text
    assert "number" in res.json()["detail"]
    assert w.core.users["st-member"]["password"] == OLD


# ── forgot / reset password (hm-#1259) ──────────────────────────────────


def test_invited_person_who_never_registered_gets_a_working_password(w):
    res = _reset(w, _link_for(w, INVITED), NEW)

    assert res.status_code == 200, res.text
    assert _login(w, INVITED, NEW).status_code == 200
    assert _row(w, INVITED).email_verified is True


def test_reset_with_a_refused_password_is_400_and_the_link_still_works(w):
    token = _link_for(w, MEMBER)

    res = _reset(w, token, "onlyletterslong")

    assert res.status_code == 400, res.text
    assert "number" in res.json()["detail"]
    assert w.core.users["st-member"]["password"] == OLD and w.revoked == []
    assert _reset(w, token, NEW).status_code == 200
    assert w.core.users["st-member"]["password"] == NEW and w.revoked == ["st-member"]


def test_reset_for_a_google_sign_in_does_not_claim_a_password_was_set(w):
    _add_row(w.db, id="g", email="g@example.com", auth_provider="google",
             email_verified=True, supertokens_user_id="st-google-g")

    res = _reset(w, _link_for(w, "g@example.com"), NEW)

    assert res.status_code == 409, res.text
    assert res.json()["detail"].startswith("No password was set")
    assert w.revoked == []


def test_reset_takes_over_a_password_sign_in_that_no_row_points_at(w):
    w.core.add("st-orphan", INVITED, "set by someone else 1")

    res = _reset(w, _link_for(w, INVITED), NEW)

    assert res.status_code == 200, res.text
    assert _row(w, INVITED).supertokens_user_id == "st-orphan"
    assert w.core.users["st-orphan"]["password"] == NEW and w.revoked == ["st-orphan"]


def test_reset_makes_no_sign_in_for_an_address_no_longer_invited(w, monkeypatch):
    token = _link_for(w, INVITED)
    monkeypatch.setenv("ALLOWED_EMAILS", MEMBER)

    res = _reset(w, token, NEW)

    assert res.status_code == 403, res.text
    assert w.core.find(INVITED) is None


def test_reset_leaves_an_organisation_account_alone(w):
    _add_row(w.db, id="o", email="o@example.com", auth_provider="pending",
             identity_source="org:acme", email_verified=False)

    res = _reset(w, _link_for(w, "o@example.com"), NEW)

    assert res.status_code == 403, res.text
    assert w.core.find("o@example.com") is None


def test_reset_for_an_account_that_is_gone_does_not_claim_success(w):
    import core.auth.email_token_store as token_store

    token = w.db.run_until_complete(token_store.create_email_token("gone@example.com", "reset"))

    res = _reset(w, token, NEW)

    assert res.status_code == 400, res.text
    assert res.json()["detail"].startswith("No password was set")


def test_no_password_is_set_without_a_valid_link(w):
    res = _reset(w, "made-up-token", NEW)

    assert res.status_code == 400
    assert w.core.find(INVITED) is None and w.core.users["st-member"]["password"] == OLD


def test_forgot_password_answers_the_same_with_and_without_an_account(w):
    answers = [w.client.post("/api/auth/forgot-password", json={"email": e})
               for e in (MEMBER, INVITED, "nobody@example.com")]

    assert len({(r.status_code, r.text) for r in answers}) == 1
    assert [to for to, _ in w.links] == [MEMBER, INVITED]


# ── a changed password ends the other sessions ──────────────────────────


def _two_sign_ins(w, monkeypatch):
    """A password sign-in and a Google one for the same person, three devices."""
    import core.auth.routes as routes

    async def both(record):
        return ["st-member", "st-google"]

    monkeypatch.setattr(routes, "find_sign_ins", both)
    w.sessions["st-google"] = ["h-laptop"]


def test_change_password_ends_other_sessions_and_keeps_this_one(w, monkeypatch):
    _two_sign_ins(w, monkeypatch)

    res = _change(w, OLD, NEW)

    assert res.status_code == 200, res.text
    assert w.sessions == {"st-member": ["h-current"], "st-google": []}
    assert "other devices" in res.json()["message"]


def test_change_password_that_cannot_tell_this_session_ends_all_and_says_so(w, monkeypatch):
    _two_sign_ins(w, monkeypatch)
    w.current = None

    res = _change(w, OLD, NEW)

    assert res.status_code == 200, res.text
    assert w.sessions == {"st-member": [], "st-google": []}
    assert "sign in again" in res.json()["message"]


def test_change_password_says_when_other_sessions_could_not_be_ended(w, monkeypatch):
    from supertokens_python.recipe.session.recipe import SessionRecipe

    async def down(*args, **kwargs):
        raise ConnectionError("sign-in server is away")

    monkeypatch.setattr(SessionRecipe.get_instance().recipe_implementation,
                        "revoke_multiple_sessions", down)

    res = _change(w, OLD, NEW)

    assert res.status_code == 200, res.text  # the password did change
    assert w.core.users["st-member"]["password"] == NEW
    assert "could not sign out" in res.json()["message"]


def test_a_refused_password_change_ends_no_session(w):
    assert _change(w, "not my password 9", NEW).status_code == 401
    assert w.sessions["st-member"] == ["h-current", "h-phone"]
