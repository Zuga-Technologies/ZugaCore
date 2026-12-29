"""What happens to a person's data when their account is deleted (hivemind #1332).

THE RULE: every table that can point at a person is either in STEPS (its rows
are deleted, or the person is taken off a row other people share) or in KEEP
with a written reason. ZugaPlatform's tests/test_account_deletion_schema.py
builds the whole schema and fails when a table is in neither. The same check
runs against the live database after every deletion (`left_behind`), so a table
nobody listed shows up in the result instead of staying silent.

HOW A PERSON IS MATCHED. Not by account id alone. The embedded studios (Learn,
Video, Audio) are handed the caller's EMAIL by the platform loader and save it
in their `user_id` column, and some early Ludus rows hold a SuperTokens id or
the first 16 characters of the account id. `Person.keys` is all of them.

OUTSIDE THIS DATABASE (files, side databases, vendors): the host app registers
a hook with register_deletion_hook(). See ZugaPlatform app/account_cleanup.py.

SQL templates: `{col}` means "this column holds one of the person's keys".
`:tomb` is a random marker, new for every deletion and not derived from the
person; `:id` and `:email` are theirs. Steps run in order.
"""

import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from sqlalchemy import text

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Person:
    id: str
    email: str
    #: SuperTokens ids. Often two: a password sign-in and a Google one for the same email.
    sign_in_ids: tuple[str, ...] = ()
    #: Stands in for the person on rows and files other people still use.
    tomb: str = field(default_factory=lambda: f"deleted-{uuid.uuid4().hex[:12]}")

    @property
    def keys(self) -> tuple[str, ...]:
        """Every value a user column may hold for this person, lower-cased."""
        found = [self.id, self.email, *self.sign_in_ids]
        if len(self.id) == 36:  # a uuid: an old Ludus build saved it cut to 16 characters
            found.append(self.id[:16])
        return tuple(dict.fromkeys(k.strip().lower() for k in found if k and k.strip()))


@dataclass(frozen=True)
class Step:
    """One statement: DELETE the matching rows, or UPDATE them when `set` is given."""

    table: str
    where: str = "{user_id}"
    set: str | None = None


_MY_CREATIONS = "SELECT id FROM forge_creations WHERE {creator_id}"
#: A published app, or one somebody else has installed, also belongs to them:
#: the app stays and loses its author. Everything else the person built goes.
_CREATION_IS_MINE_ALONE = (
    "{creator_id} AND COALESCE(visibility, 'private') <> 'public' "
    "AND id NOT IN (SELECT creation_id FROM forge_installs WHERE NOT {user_id})"
)
_GONE_CREATIONS = f"SELECT id FROM forge_creations WHERE {_CREATION_IS_MINE_ALONE}"

#: An audio project somebody else is on is their work too, so it stays.
_SHARED_AUDIO = "SELECT project_id FROM audio_project_members WHERE NOT {user_id}"
#: File paths in it carry the person's email (data/uploads/<email>/...). The files
#: cleaner moves those files to the marker's folder; this makes the paths follow.
_WITHOUT_NAME = "REPLACE(REPLACE({0}, :email, :tomb), :id, :tomb)".format

#: Money a player really paid, and its refunds, stay. Everything else in the
#: ledger (streaks, achievements, spending) is play history.
_LEDGER_NOT_MONEY = "source <> 'purchase' AND NOT (source = 'refund' AND ref LIKE 'refund:%')"


def _children(*rows: tuple[str, str, str]) -> tuple[Step, ...]:
    """Rows that hang off a person's row with no foreign key to clean them up."""
    return tuple(
        Step(child, f"{col} IN (SELECT id FROM {parent} WHERE {{user_id}})")
        for child, col, parent in rows
    )


STEPS: tuple[Step, ...] = (
    # ── Rows that hang off a person's row: before their parents ──────────
    *_children(
        ("chat_messages", "session_id", "chat_sessions"),
        ("webhook_deliveries", "subscription_id", "webhook_subscriptions"),
        ("zugacode_run_events", "run_id", "zugacode_runs"),
        ("zugadata_cell_change", "workbook_id", "zugadata_workbook"),
        ("health_split_template_exercises", "split_id", "health_workout_splits"),
        ("health_split_template_exercises", "exercise_id", "health_exercises"),
        ("health_workout_exercises", "workout_id", "health_workouts"),
        ("health_workout_exercises", "exercise_id", "health_exercises"),
    ),
    # ── Forge. Secrets are the person's own keys, so they go even when the app stays ──
    Step("forge_secrets", f"creation_id IN ({_MY_CREATIONS})"),
    *(
        Step(t, f"creation_id IN ({_GONE_CREATIONS})")
        for t in ("forge_files", "forge_runtimes", "forge_states", "forge_reviews")
    ),
    Step("forge_creations", _CREATION_IS_MINE_ALONE),
    # auto_improve bills the owner on a schedule, and a price would pay nobody: both stop.
    Step("forge_creations", "{creator_id}", set="creator_id = :tomb, auto_improve = 0, price_tokens = 0"),
    Step("forge_installs"),
    Step("forge_reviews"),
    Step("forge_states"),
    Step("forge_taste_profiles"),
    # ── Shared rows: other people use them, so only the person comes off ──
    Step("audio_projects", f"{{user_id}} AND id NOT IN ({_SHARED_AUDIO})"),
    Step("audio_projects", set="user_id = :tomb"),
    Step("ai_generation_jobs", "{user_id} AND COALESCE(project_id, 0) NOT IN (SELECT id FROM audio_projects)"),
    Step("ai_generation_jobs", set=f"user_id = :tomb, output_path = {_WITHOUT_NAME('output_path')}"),
    *(
        Step(
            t,
            "INSTR(timeline_json, :email) > 0 OR INSTR(timeline_json, :id) > 0",
            set=f"timeline_json = {_WITHOUT_NAME('timeline_json')}",
        )
        for t in ("audio_project_data", "audio_project_versions")
    ),
    Step("audio_comments", "{author}", set="author = :tomb"),
    Step("audio_comment_replies", "{author}", set="author = :tomb"),
    Step("audio_project_versions", "{created_by}", set="created_by = :tomb"),
    Step("audio_project_members", "{added_by}", set="added_by = :tomb"),
    Step("audio_project_members", set="user_id = :tomb"),  # this is what lets the others open the files
    Step("audio_region_locks", "{owner}"),
    Step("zugadata_cell_change", "{written_by_user_id}", set="written_by_user_id = NULL"),
    # The course catalogue is shared. The pointer to the person's copy is cleared
    # because SQLite reuses row ids: left alone it would one day open a stranger's course.
    *(
        Step(
            f"{p}_canonical_courses",
            f"founder_curriculum_id IN (SELECT id FROM {p}_curriculums WHERE {{user_id}})",
            set="founder_curriculum_id = NULL",
        )
        for p in ("erud", "learn")
    ),
    *(
        Step(f"{p}_canonical_courses", "{discoverer_user_id}", set="discoverer_user_id = :tomb")
        for p in ("erud", "learn")
    ),
    # Party rooms: a room only this person was in goes, a room with others stays.
    Step("party_member"),
    Step(
        "party_room",
        "{created_by} AND room_id NOT IN (SELECT room_id FROM party_member WHERE NOT {user_id})",
    ),
    Step("party_room", "{created_by}", set="created_by = :tomb"),
    # Pet fights: same rule as Ludus's own opt-out (DELETE /snapshot). Fights against the
    # house and unfinished fights go; a finished fight is also the other player's history.
    Step("ludus_pet_battle", "{attacker_id} AND defender_id IS NULL"),
    Step("ludus_pet_fight", "{attacker_id} AND (defender_id IS NULL OR status = 'active')"),
    *(
        Step(t, f"{{{side}}}", set=f"{side} = :tomb")
        for t in ("ludus_pet_battle", "ludus_pet_fight")
        for side in ("attacker_id", "defender_id")
    ),
    Step("ludus_pet_offer", "{user_id} OR {opponent_id}"),
    # A used invite code must stay used (NULL would make it valid again), and launch
    # positions are numbered by counting rows, so a missing row would block the next claim.
    Step("ludus_invite_code", "{used_by}", set="used_by = :tomb"),
    Step("ludus_milestone_claim", "{user_id}", set="user_id = :tomb"),
    Step("ludus_learned_exe", "{last_user}", set="last_user = :tomb"),
    Step("unit_events", "{user_id}", set="user_id = NULL"),
    # ── Copies inside Zugabot: a 'purge' row is the order to delete them, so it stays (see KEEP) ──
    Step("ludus_usage_events", "{user_id} AND event_type <> 'purge'"),
    Step("spiritus_zugabot_outbox", "{user_id} AND event_type <> 'purge'"),
    # ── Keyed by something other than user_id ────────────────────────────
    Step("team_identity", "{user_id} OR {google_email}"),
    Step("ludus_waitlist", "{email}"),
    Step("waitlist", "{email}"),
    Step("ludus_voice_audit", "{account_id}"),
    # ── Play tokens: history goes, real-money rows stay (see KEEP) ────────
    Step("gamer_token_ledger", f"{{user_id}} AND {_LEDGER_NOT_MONEY}"),
    # ── Plain `user_id` tables ───────────────────────────────────────────
    *(
        Step(t)
        for t in (
            # Platform
            "agent_tokens", "chat_sessions", "credit_ledger", "devices", "subscription",
            "theme_overrides", "token_balance", "token_transaction",
            "user_apps", "user_memories", "user_notification_contacts",
            "user_push_subscriptions", "voice_sessions", "wallpapers", "user_themes",
            "webhook_subscriptions", "zugabot_consents", "zugaclaw_heartbeats", "zugaos_persona",
            # Spiritus
            "crisis_audit_log", "goal_definitions", "habit_definitions", "habit_insights",
            "habit_logs", "journal_entries", "meditation_sessions", "mood_entries",
            "spiritus_consents", "spiritus_cross_studio_signals", "spiritus_daily_challenges",
            "spiritus_discover_collections", "spiritus_discover_seen", "spiritus_discover_stash",
            "spiritus_notification_log", "spiritus_notification_preferences",
            "spiritus_personality", "spiritus_push_subscriptions", "spiritus_user_badges",
            "spiritus_user_insights", "spiritus_user_settings", "spiritus_user_xp",
            "spiritus_weekly_narratives", "spiritus_weekly_quests", "spiritus_xp_transactions",
            "therapist_session_notes",
            # Health
            "health_body_log", "health_body_read_key", "health_daily_quest", "health_floor_ask",
            "health_hunter_goal", "health_hunter_profile", "health_hunter_stats", "health_meal",
            "health_meal_favorite", "health_meal_reminder", "health_nudge_log",
            "health_train_sessions", "health_training_plans", "health_workout_schedule",
            "health_workout_splits", "health_workouts", "health_exercises", "health_xp_ledger",
            # Docs
            "compose_posts", "compose_voice_samples", "docs_beat_sheets", "docs_embeddings",
            "docs_documents", "docs_folders", "docs_oauth_tokens", "docs_social_posts",
            # Learn (erud_* is today's name, learn_* the tables before the rename)
            "erud_agent_memory", "erud_attempts", "erud_audit_runs", "erud_concept_events",
            "erud_course_discoveries", "erud_deepen_spend", "erud_goals", "erud_intake_items",
            "erud_known_gaps", "erud_learner_skills", "erud_notes", "erud_quiz_attempts",
            "erud_quiz_results", "erud_quizzes", "erud_read_keys", "erud_review_cards",
            "erud_sessions", "erud_curriculums",
            "learn_course_discoveries", "learn_goals", "learn_notes", "learn_quiz_attempts",
            "learn_quiz_results", "learn_quizzes", "learn_review_cards", "learn_curriculums",
            # Ludus
            "gamer_cosmetic_unlock", "gamer_loadout", "gamer_login_streak", "gamer_play_drop",
            "gamer_subscription", "gamer_token_wallet", "gamer_xp", "gamer_xp_event",
            "ludus_calendar_chest", "ludus_discord_link", "ludus_drift_audit", "ludus_founder",
            "ludus_game_counter", "ludus_game_import", "ludus_game_milestone",
            "ludus_game_play_day", "ludus_game_playtime", "ludus_goal_claim", "ludus_import_run",
            "ludus_level_crate", "ludus_level_reward", "ludus_new_game_quota", "ludus_party_time",
            "ludus_pet_element_week", "ludus_pet_move", "ludus_pet_move_chip",
            "ludus_pet_season_result", "ludus_pet_season_stat", "ludus_pet_snapshot",
            "ludus_play_day", "ludus_playtime_session", "ludus_prestige", "ludus_session_window",
            "ludus_steam_link", "ludus_user_settings",
            "ludus_witness_check", "ludus_xbox_title_list",
            # Creative studios
            "audio_export_jobs", "image_studio_configs", "motion_projects", "video_ai_job_meta", "video_ai_jobs", "video_characters", "video_distributions",
            "video_export_jobs", "video_postfx_jobs", "video_shots", "video_surgical_jobs",
            "video_projects", "video_renders",
            # Code, Data, Wingmate
            "cloned_repos", "github_connections", "zugacode_runs", "zugacode_runners",
            "zugadata_workbook", "wingmate_edit_events", "wingmate_requests",
            "wingmate_voice_profiles",
            # Enterprise sign-in (see OPTIONAL)
            "mfa_session", "org_group_member", "org_member", "saml_identity", "user_mfa",
            "user_mfa_recovery_code",
            # Old names (see OPTIONAL)
            "life_cross_studio_signals", "life_daily_challenges", "life_notification_log",
            "life_notification_preferences", "life_push_subscriptions", "life_user_badges",
            "life_user_insights", "life_user_settings", "life_user_xp", "life_weekly_narratives",
            "life_weekly_quests", "life_xp_transactions", "theme_installs", "theme_reviews",
            "theme_states",
        )
    ),
)

#: Tables whose absence is normal, so it is not worth a warning on every deletion:
#: enterprise sign-in (off on zugabot.ai) and names from before the Spiritus rename,
#: which the standalone Spiritus database on the Mac still uses.
OPTIONAL: frozenset[str] = frozenset(
    s.table
    for s in STEPS
    if s.table.startswith(("life_", "mfa_", "org_", "saml_", "user_mfa"))
    or s.table in ("theme_installs", "theme_reviews", "theme_states")
)

#: What stays after a deletion, and why. A key is a table, or `table.column` when
#: only that column is left alone.
KEEP: dict[str, str] = {
    # Money. Waiting on Mike for how long (hivemind #1332).
    "gamer_payment_event": "payment record: real-money purchase and refund events from Tebex",
    "gamer_token_ledger": "payment record: only 'purchase' rows and their refunds are left",
    "forge_purchases": "sale record between two people: the other side's proof of the sale",
    # Proof. Waiting on Mike, same question.
    "compliance_acknowledgment": "proof the person accepted the terms and the age check",
    "auth_audit_event": "an organisation's own sign-in audit trail (enterprise only)",
    "ludus_usage_events": "only 'purge' rows are left: the order for Zugabot to delete its copy",
    "spiritus_zugabot_outbox": "only 'purge' rows are left: the order for Zugabot to delete its copy",
    # Company records. The people in them are staff acting for Zuga, not app users.
    "blog_posts": "company blog: author and approver are staff or Zugabot",
    "dimension_proposals": "telemetry definitions: who on the team proposed or decided",
    "dimension_registry": "telemetry definitions: who on the team proposed or approved",
    "docs_social_posts.account_id": "a company social account, not a person",
    "docs_social_posts.approved_by": "company post shared by the team: staff name",
    "docs_social_posts.created_by": "company post shared by the team: staff name",
    "docs_social_posts.drafted_by": "company post shared by the team: staff name",
    "docs_social_posts.posted_by": "company post shared by the team: staff name",
    "node_action_proposals": "audit of who approved an action on a company machine",
    "operator_insights": "requester is a program name, not a person",
    "operator_queue": "requester is a program name, not a person",
    "operator_sessions": "requester is a program name, not a person",
    "printer_account_members": "which staff may post to a company account; managed in Printer",
    "printer_accounts": "company social accounts",
    "printer_invites": "which staff may use Printer; managed there",
    "printer_issues": "company posting to-do list",
    "printer_owners": "company posting desks and their staff contact",
    "printer_post_deletions": "audit of deleted company posts",
    "printer_research_notes": "company research notes",
    "printer_slots": "company posting schedule",
    "zugacode_mac_queue_holds": "company build queue, owner only",
    "zugacode_mac_queue_presses": "company build queue, owner only",
    "zugacode_review_comments": "company code review, owner only",
    # Not a person at all.
    "ludus_waitlist.referred_by": "a referral code, not a person",
    "spiritus_discover_sources": "author of a published book or talk",
    "video_surgical_jobs.claimed_by": "name of the worker machine",
}

#: Column names that usually point at a person.
PERSON_COLUMN = re.compile(
    r"(^|_)(user|user_id|email|owner|owner_id|author|author_id|creator|creator_id"
    r"|buyer_id|seller_id|attacker_id|defender_id|opponent_id|account_id|member_id"
    r"|player_id|requester|subject|last_user|actor|actor_id)$|_by$"
)

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def unlisted_person_columns(schema: dict[str, list[str]]) -> list[str]:
    """`table.column` for every person column that no rule covers. Empty is good.

    `schema` is {table: [column, ...]}. The users row itself is deleted last, by
    delete_person_data(), so it needs no rule.
    """
    covered = {(s.table, col) for s in STEPS for col in _PLACEHOLDER.findall(s.where)}
    return sorted(
        f"{table}.{col}"
        for table, cols in schema.items()
        for col in cols
        if table != "users"
        and PERSON_COLUMN.search(col)
        and (table, col) not in covered
        and table not in KEEP
        and f"{table}.{col}" not in KEEP
    )


def unlisted_child_tables(schema: dict[str, list[str]], cascades: set[str]) -> list[str]:
    """Tables that look like children of a person's table but have no rule.

    chat_messages has no user column, only a session_id naming a chat_sessions
    row, which is how it was missed. The sign: same first word, and a `<thing>_id`
    column matching a ruled table called `..._<thing>` or `..._<thing>s`.
    `cascades` are tables the database cleans up itself (ON DELETE CASCADE).
    """
    ruled = {s.table for s in STEPS}
    found = set()
    for table, cols in schema.items():
        if table in ruled or table in cascades or table in KEEP or table == "users":
            continue
        family = table.split("_")[0] + "_"
        for col in cols:
            if col.endswith("_id") and any(
                p.startswith(family) and p.endswith((f"_{col[:-3]}", f"_{col[:-3]}s")) for p in ruled
            ):
                found.add(f"{table}.{col}")
    return sorted(found)


# ── Hooks: data this database does not hold ──────────────────────────────

#: Takes the person and whether this is only a preview; returns {what: how many}.
DeletionHook = Callable[[Person, bool], Awaitable[dict[str, int]]]


async def _email_links(person: Person, preview: bool) -> dict[str, int]:
    """Verification and reset links, which live in auth.db under the email."""
    from core.auth.email_token_store import forget_email

    return {"email_tokens": await forget_email(person.email, preview)}


_hooks: dict[str, DeletionHook] = {"email_links": _email_links}


def register_deletion_hook(name: str, hook: DeletionHook) -> None:
    """Add a cleaner for files, side databases or a vendor. The same name replaces."""
    _hooks[name] = hook


async def _run_hooks(person: Person, preview: bool, result: dict) -> None:
    for name, hook in _hooks.items():
        try:
            result["outside_database"][name] = await hook(person, preview)
        except Exception as exc:
            logger.exception("Account deletion: cleaner %s failed for user %s", name, person.id)
            result["failed"][name] = f"{type(exc).__name__}: {exc}"


# ── Billing: stopped before anything is deleted (hm-#1334) ───────────────


class BillingNotStopped(Exception):
    """A payment company may still charge this person. The message is for them."""


# Stripe: cancelled here, at once, with no refund.
async def _stop_stripe(person: Person, tables: dict[str, list[str]]) -> bool:
    if "subscription" not in tables:
        return False  # a host without ZugaTokens has nothing to bill
    from core.credits.stripe_service import cancel_for_deletion

    cancelled: list[str] = []
    try:
        await cancel_for_deletion(person.id, person.email, cancelled)
    except Exception as exc:
        logger.exception("Account deletion: Stripe cancel failed for user %s", person.id)
        raise BillingNotStopped(
            "Nothing was deleted. One plan was already cancelled, but we could not cancel "
            "the rest just now. Please try again later, or contact us."
            if cancelled else
            "Nothing was deleted: we could not cancel your subscription just now. "
            "Please try again later, or contact us."
        ) from exc
    return bool(cancelled)


# Tebex (Ludus): we cannot cancel it from here, so a plan that will still renew
# blocks the deletion. expires_at is set once Tebex says a cancel was asked for.
# "revoked" is a refunded or disputed plan: access is gone, the billing may not be.
_TEBEX_STILL_BILLING = (
    "{user_id} AND status IN ('active', 'revoked') AND tier <> 'free' "
    "AND tebex_transaction_id IS NOT NULL AND expires_at IS NULL"
)


async def _stop_tebex(person: Person, tables: dict[str, list[str]], session) -> None:
    if "gamer_subscription" not in tables:
        return
    sql, binds = _sql(f"SELECT COUNT(*) FROM gamer_subscription WHERE {_TEBEX_STILL_BILLING}", person)
    if (await session.execute(text(sql), binds)).scalar_one():
        raise BillingNotStopped(
            "Nothing was deleted: you have a Ludus plan that Tebex would keep charging. "
            "Cancel it first with the link in your Tebex receipt email, then delete your account."
        )


async def stop_billing(person: Person) -> bool:
    """Make sure nobody keeps charging this person. Raises BillingNotStopped.

    True if a Stripe plan was cancelled here, which the caller must tell them if
    the deletion then fails.

    Call it before deleting anything. Tebex is checked first: it can only refuse,
    and a refusal must not come after Stripe has already cancelled.
    """
    from core.database.session import get_session

    async with get_session() as session:
        tables = await _read_schema(session)
        await _stop_tebex(person, tables, session)
    return await _stop_stripe(person, tables)


# ── Running it ───────────────────────────────────────────────────────────


def _sql(template: str, person: Person) -> tuple[str, dict[str, str]]:
    keys = {f"k{i}": k for i, k in enumerate(person.keys)}
    marks = ", ".join(f":{b}" for b in keys)
    sql = _PLACEHOLDER.sub(rf"LOWER(CAST(\1 AS TEXT)) IN ({marks})", template)
    named = {**keys, "id": person.id, "email": person.email, "tomb": person.tomb}
    return sql, {b: v for b, v in named.items() if re.search(rf":{b}\b", sql)}


async def _read_schema(session) -> dict[str, list[str]]:
    from sqlalchemy import inspect

    def _read(conn) -> dict[str, list[str]]:
        insp = inspect(conn)
        return {t: [c["name"] for c in insp.get_columns(t)] for t in insp.get_table_names()}

    return await (await session.connection()).run_sync(_read)


async def _apply_rules(session, person: Person, result: dict) -> None:
    """Run every step, then look again. Fills `result`; the caller commits or rolls back."""
    schema = await _read_schema(session)
    result["missing_tables"] = sorted({s.table for s in STEPS} - schema.keys() - OPTIONAL)

    todo = [s for s in STEPS if s.table in schema]
    while todo:
        # A foreign key can refuse a row until a later step has removed what
        # points at it, so refused steps get another turn while others succeed.
        refused: list[tuple[Step, Exception]] = []
        for step in todo:
            verb = f"DELETE FROM {step.table}" if step.set is None else f"UPDATE {step.table} SET {step.set}"
            sql, binds = _sql(f"{verb} WHERE {step.where}", person)
            try:
                rows = (await session.execute(text(sql), binds)).rowcount
            except Exception as exc:
                refused.append((step, exc))
                continue
            if rows > 0:
                bucket = result["related_rows_deleted" if step.set is None else "rows_unlinked"]
                bucket[step.table] = bucket.get(step.table, 0) + rows
        if len(refused) == len(todo):
            for step, exc in refused:
                result["failed"][step.table] = f"{type(exc).__name__}: {getattr(exc, 'orig', exc)}"
            break
        todo = [step for step, _ in refused]

    # Every person column again: on the keep list, or a gap in the rules.
    for table, cols in schema.items():
        for col in filter(PERSON_COLUMN.search, cols):
            if table == "users":
                continue
            sql, binds = _sql(f"SELECT COUNT(*) FROM {table} WHERE {{{col}}}", person)
            if n := (await session.execute(text(sql), binds)).scalar_one():
                on_purpose = table in KEEP or f"{table}.{col}" in KEEP
                result["kept" if on_purpose else "left_behind"][f"{table}.{col}"] = n


def _empty_result() -> dict:
    return {
        "related_rows_deleted": {},
        "rows_unlinked": {},
        "outside_database": {},
        "kept": {},
        "left_behind": {},
        "missing_tables": [],
        "failed": {},
        "app_user_deleted": False,
        "complete": False,
    }


async def preview_person_data(person: Person) -> dict:
    """What delete_person_data() would do: the same steps, then rolled back. Changes nothing."""
    from core.database.session import get_session

    result = _empty_result()
    await _run_hooks(person, True, result)
    async with get_session() as session:
        try:
            await _apply_rules(session, person, result)
        finally:
            await session.rollback()
    return result


async def delete_person_data(person: Person, delete_sign_ins: Callable[[], Awaitable[None]] | None = None) -> dict:
    """Delete or unlink everything that points at `person`, then their sign-ins and users row.

    Nothing fails silently, and every stage waits for the one before, because the
    later ones hold what a second try needs: the rows name the person's files, and
    the sign-ins name rows saved under them. So when something is in `failed` or
    `left_behind`, the users row and sign-ins STAY and the same call can be made
    again. `complete` is True only when everything is gone.
    """
    from core.database.session import get_session

    result = _empty_result()
    await _run_hooks(person, False, result)
    if not result["failed"]:
        async with get_session() as session:
            await _apply_rules(session, person, result)
        if result["missing_tables"]:
            logger.warning(
                "Account deletion: on the list but not in this database "
                "(renamed? then the new name needs a rule): %s",
                ", ".join(result["missing_tables"]),
            )
    if not result["failed"] and not result["left_behind"] and delete_sign_ins:
        try:
            await delete_sign_ins()
        except Exception as exc:
            result["failed"]["sign_ins"] = f"{type(exc).__name__}: {exc}"
    if not result["failed"] and not result["left_behind"]:
        try:
            async with get_session() as session:
                await session.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": person.id})
            result["app_user_deleted"] = result["complete"] = True
        except Exception as exc:  # a new table with a foreign key to users and no rule here
            result["failed"]["users"] = f"{type(exc).__name__}: {getattr(exc, 'orig', exc)}"

    if not result["complete"]:
        logger.error(
            "Account deletion NOT finished for user %s, run it again. Failed: %s. No rule for: %s",
            person.id, result["failed"], result["left_behind"],
        )
    return result
