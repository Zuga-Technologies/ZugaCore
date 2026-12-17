"""Account deletion: nothing is missed in silence, nobody else's data is touched (#1332)."""

import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from core.auth import account_deletion as ad
from core.auth import routes

UID = "0f8fad5b-d9cb-469f-a165-70867728950e"
EMAIL = "Gone@Example.com"
SIGN_IN = "7c9e6679-7425-40de-944b-e07fc1f90ae7"
GONE = ad.Person(UID, EMAIL, (SIGN_IN,))
OTHER = "u2"


@pytest.fixture
def sql(db):
    """Run statements on the test database; a SELECT returns its rows."""
    from core.database.session import get_session

    async def _go(statements):
        rows = None
        async with get_session() as s:
            for q in statements:
                res = await s.execute(text(q))
                if res.returns_rows:
                    rows = [tuple(r) for r in res.fetchall()]
        return rows

    def run(*statements):
        return db.run_until_complete(_go(statements))

    run(f"INSERT INTO users (id, email, name, role, email_verified, onboarding_completed, auth_provider)"
        f" SELECT '{UID}', 'gone@example.com', name, role, email_verified, onboarding_completed, auth_provider"
        f" FROM users WHERE id = 'u1'")
    run.loop = db
    return run


@pytest.fixture(autouse=True)
def _only_my_hooks(monkeypatch):
    monkeypatch.setattr(ad, "_hooks", {})


def delete(sql):
    return sql.loop.run_until_complete(ad.delete_person_data(GONE))


def test_rows_are_found_by_account_id_email_sign_in_id_and_short_id(sql):
    keys = (UID, "gone@example.com", EMAIL, SIGN_IN, UID[:16], OTHER)
    sql("CREATE TABLE erud_goals (user_id TEXT)",
        *(f"INSERT INTO erud_goals VALUES ('{k}')" for k in keys))
    result = delete(sql)
    assert result["related_rows_deleted"]["erud_goals"] == 5
    assert sql("SELECT user_id FROM erud_goals") == [(OTHER,)]
    assert result["complete"] and result["app_user_deleted"]
    assert sql("SELECT id FROM users ORDER BY id") == [("u1",), ("u2",)]


def test_rows_under_a_deleted_row_go_too_and_a_foreign_key_does_not_stop_it(sql):
    sql("PRAGMA foreign_keys=ON",
        "CREATE TABLE chat_sessions (id TEXT, user_id TEXT)",
        "CREATE TABLE chat_messages (id TEXT, session_id TEXT)",
        f"INSERT INTO chat_sessions VALUES ('s1','{UID}'), ('s2','{OTHER}')",
        "INSERT INTO chat_messages VALUES ('m1','s1'), ('m2','s2')",
        # wallpapers is listed before user_themes; make it the parent so the first try is refused
        "CREATE TABLE wallpapers (id TEXT PRIMARY KEY, user_id TEXT)",
        "CREATE TABLE user_themes (user_id TEXT, w TEXT REFERENCES wallpapers(id))",
        f"INSERT INTO wallpapers VALUES ('w1','{UID}')",
        f"INSERT INTO user_themes VALUES ('{UID}','w1')")
    result = delete(sql)
    assert result["failed"] == {}
    assert sql("SELECT id FROM chat_messages") == [("m2",)]
    assert sql("SELECT (SELECT COUNT(*) FROM wallpapers) + (SELECT COUNT(*) FROM user_themes)") == [(0,)]


def test_a_failed_delete_is_reported_and_keeps_the_users_row(sql, caplog):
    sql("CREATE TABLE erud_goals (user_id TEXT)",
        f"INSERT INTO erud_goals VALUES ('{UID}')",
        "CREATE TRIGGER no_delete BEFORE DELETE ON erud_goals BEGIN SELECT RAISE(ABORT, 'refused'); END")
    with caplog.at_level(logging.ERROR):
        result = delete(sql)
    assert "refused" in result["failed"]["erud_goals"]
    assert not result["app_user_deleted"] and not result["complete"]
    assert sql(f"SELECT COUNT(*) FROM users WHERE id = '{UID}'") == [(1,)]
    assert "NOT finished" in caplog.text
    # The cause is fixed and the same call is made again.
    sql("DROP TRIGGER no_delete")
    assert delete(sql)["complete"]


def test_a_listed_table_that_is_not_there_is_a_warning(sql, caplog):
    with caplog.at_level(logging.WARNING):
        result = delete(sql)
    assert "mood_entries" in result["missing_tables"]
    assert "mood_entries" in caplog.text
    assert "life_user_settings" not in result["missing_tables"]  # an old name, normal to be absent


def test_a_table_nobody_listed_is_reported(sql, caplog):
    sql("CREATE TABLE brand_new_diary (author TEXT)", f"INSERT INTO brand_new_diary VALUES ('{UID}')")
    with caplog.at_level(logging.ERROR):
        result = delete(sql)
    assert result["left_behind"] == {"brand_new_diary.author": 1}
    assert not result["complete"]
    assert "brand_new_diary" in caplog.text


def test_shared_rows_stay_without_the_person(sql):
    sql("CREATE TABLE party_member (room_id TEXT, user_id TEXT)",
        "CREATE TABLE party_room (room_id TEXT, created_by TEXT)",
        f"INSERT INTO party_room VALUES ('alone','{UID}'), ('shared','{UID}')",
        f"INSERT INTO party_member VALUES ('alone','{UID}'), ('shared','{UID}'), ('shared','{OTHER}')",
        "CREATE TABLE ludus_pet_battle (attacker_id TEXT, defender_id TEXT)",
        f"INSERT INTO ludus_pet_battle VALUES ('{UID}',NULL), ('{UID}','{OTHER}'), ('{OTHER}','{UID}')",
        "CREATE TABLE ludus_invite_code (code TEXT, used_by TEXT)",
        f"INSERT INTO ludus_invite_code VALUES ('A','{UID}')")
    result = delete(sql)
    assert result["complete"]
    assert sql("SELECT room_id FROM party_room WHERE created_by LIKE 'deleted-%'") == [("shared",)]
    assert sql("SELECT room_id FROM party_room") == [("shared",)]
    assert sql("SELECT room_id, user_id FROM party_member") == [("shared", OTHER)]
    fights = sql("SELECT attacker_id, defender_id FROM ludus_pet_battle")
    assert len(fights) == 2 and all(OTHER in f and UID not in f for f in fights)
    assert sql("SELECT used_by FROM ludus_invite_code")[0][0].startswith("deleted-")


def test_a_published_or_installed_app_stays_and_a_private_one_goes(sql):
    sql(
        "CREATE TABLE forge_creations (id TEXT, creator_id TEXT, visibility TEXT, auto_improve INT)",
        "CREATE TABLE forge_installs (creation_id TEXT, user_id TEXT)",
        "CREATE TABLE forge_secrets (creation_id TEXT)",
        "CREATE TABLE forge_files (creation_id TEXT)",
        f"INSERT INTO forge_creations VALUES ('pub','{UID}','public',1), ('used','{UID}','private',1),"
        f" ('mine','{UID}','private',1), ('theirs','{OTHER}','private',1)",
        f"INSERT INTO forge_installs VALUES ('used','{OTHER}'), ('mine','{UID}')",
        "INSERT INTO forge_secrets VALUES ('pub'), ('mine'), ('theirs')",
        "INSERT INTO forge_files VALUES ('pub'), ('mine'), ('theirs')",
    )
    assert delete(sql)["complete"]
    assert sql("SELECT id, auto_improve FROM forge_creations ORDER BY id") == [("pub", 0), ("theirs", 1), ("used", 0)]
    assert sql("SELECT creation_id FROM forge_secrets") == [("theirs",)]
    assert sql("SELECT creation_id FROM forge_files ORDER BY 1") == [("pub",), ("theirs",)]


def test_real_money_rows_are_kept_and_named(sql):
    sql("CREATE TABLE gamer_token_ledger (user_id TEXT, source TEXT, ref TEXT)",
        "CREATE TABLE gamer_payment_event (user_id TEXT)",
        f"INSERT INTO gamer_payment_event VALUES ('{UID}')",
        f"INSERT INTO gamer_token_ledger VALUES ('{UID}','purchase','tbx-1'), ('{UID}','refund','refund:tbx-1'),"
        f" ('{UID}','refund','oops'), ('{UID}','streak','d1'), ('{UID}','spend',NULL)")
    result = delete(sql)
    assert result["complete"]
    assert result["kept"] == {"gamer_token_ledger.user_id": 2, "gamer_payment_event.user_id": 1}
    assert sql("SELECT ref FROM gamer_token_ledger ORDER BY 1") == [("refund:tbx-1",), ("tbx-1",)]


def test_preview_counts_and_changes_nothing(sql):
    sql("CREATE TABLE mood_entries (user_id TEXT)", f"INSERT INTO mood_entries VALUES ('{UID}')")
    seen = []

    async def hook(person, preview):
        seen.append(preview)
        return {"files": 3}

    ad.register_deletion_hook("files", hook)
    result = sql.loop.run_until_complete(ad.preview_person_data(GONE))
    assert result["rows_to_delete"] == {"mood_entries": 1}
    assert result["outside_database"] == {"files": {"files": 3}}
    assert seen == [True]
    assert sql("SELECT COUNT(*) FROM mood_entries") == [(1,)]


def test_a_cleaner_that_fails_keeps_the_account_retryable(sql):
    async def hook(person, preview):
        raise OSError("disk")

    ad.register_deletion_hook("files", hook)
    result = delete(sql)
    assert result["failed"] == {"files": "OSError: disk"} and not result["app_user_deleted"]


def test_email_links_are_forgotten(db, tmp_path, monkeypatch):
    from core.auth import email_token_store as store

    async def go():
        monkeypatch.setattr(store, "_db_path", None)
        assert await store.forget_email(EMAIL) == 0
        await store.init_email_token_store(str(tmp_path / "auth.db"))
        for who in ("gone@example.com", "other@example.com"):
            await store.create_email_token(who, "reset")
        assert await store.forget_email(EMAIL, preview=True) == 1
        assert await store.forget_email(EMAIL) == 1
        assert await store.forget_email(EMAIL) == 0
        assert await store.forget_email("other@example.com", preview=True) == 1

    db.run_until_complete(go())


# ── The routes ───────────────────────────────────────────────────────────


def _client(user):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core.auth.middleware import get_current_user, require_admin

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(id="admin", email="a@example.com")
    return TestClient(app)


@pytest.fixture
def sign_in_server(monkeypatch):
    """A stand-in for SuperTokens: one email, two sign-ins, only one of them linked."""
    import supertokens_python
    import supertokens_python.asyncio as st

    deleted, revoked = [], []

    def account(i):
        return SimpleNamespace(id=i, login_methods=[SimpleNamespace(
            recipe_user_id=SimpleNamespace(get_as_string=lambda: i))])

    async def listing(tenant, info, *a, **k):
        return [account("google-id"), account("password-id")] if info.email == "gone@example.com" else []

    async def delete_user(i, *a, **k):
        deleted.append(i)

    async def revoke(i, *a, **k):
        revoked.append(i)

    monkeypatch.setattr(supertokens_python.Supertokens, "get_instance", staticmethod(lambda: object()))
    monkeypatch.setattr(st, "list_users_by_account_info", listing)
    monkeypatch.setattr(st, "delete_user", delete_user)
    monkeypatch.setattr(routes, "revoke_all_sessions_for_user", revoke)
    return SimpleNamespace(deleted=deleted, revoked=revoked)


def test_self_delete_removes_every_sign_in_and_rows_saved_under_either(sql, sign_in_server):
    sql(f"UPDATE users SET supertokens_user_id = 'password-id' WHERE id = '{UID}'",
        "CREATE TABLE gamer_cosmetic_unlock (user_id TEXT)",
        "INSERT INTO gamer_cosmetic_unlock VALUES ('google-id'), ('password-id'), ('u2')")
    res = _client(SimpleNamespace(id=UID, email=EMAIL)).request(
        "DELETE", "/api/auth/users/me", json={"confirm": EMAIL})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "ok"
    assert body["deleted"]["sign_ins_deleted"] == 2
    assert sorted(sign_in_server.deleted) == sorted(sign_in_server.revoked) == ["google-id", "password-id"]
    assert sql("SELECT user_id FROM gamer_cosmetic_unlock") == [("u2",)]


def test_self_delete_says_so_when_data_is_left(sql, sign_in_server):
    async def hook(person, preview):
        raise OSError("disk")

    ad.register_deletion_hook("files", hook)
    res = _client(SimpleNamespace(id=UID, email=EMAIL)).request(
        "DELETE", "/api/auth/users/me", json={"confirm": EMAIL})
    assert res.status_code == 500
    assert "could not be deleted" in res.json()["detail"]


def test_admin_delete_returns_incomplete_with_the_reason(sql, sign_in_server):
    sql("CREATE TABLE brand_new_diary (author TEXT)", f"INSERT INTO brand_new_diary VALUES ('{UID}')")
    res = _client(None).post("/api/auth/admin/delete-user", json={"email": EMAIL, "confirm": EMAIL})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "incomplete"
    assert res.json()["deleted"]["left_behind"] == {"brand_new_diary.author": 1}


def test_admin_reset_restarts_spiritus_onboarding(sql):
    sql("CREATE TABLE spiritus_user_settings (user_id TEXT, onboarding_completed INT)",
        f"INSERT INTO spiritus_user_settings VALUES ('{UID}', 1), ('u2', 1)")
    res = _client(None).post("/api/auth/admin/reset-user", json={"email": EMAIL})
    assert res.status_code == 200, res.text
    assert sql("SELECT user_id FROM spiritus_user_settings WHERE onboarding_completed = 0") == [(UID,)]


# ── The rules themselves ─────────────────────────────────────────────────


def test_every_kept_table_has_a_reason():
    assert all(len(why) > 10 for why in ad.KEEP.values())


def test_the_schema_checks_see_a_new_table():
    schema = {"new_table": ["id", "owner_id"], "chat_extras": ["id", "session_id"], "forge_purchases": ["buyer_id"]}
    assert ad.unlisted_person_columns(schema) == ["new_table.owner_id"]
    assert ad.unlisted_child_tables(schema, set()) == ["chat_extras.session_id"]
    assert ad.unlisted_child_tables(schema, {"chat_extras"}) == []
