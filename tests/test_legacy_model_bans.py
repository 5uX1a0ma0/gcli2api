"""Regression tests for storage-only model bans and candidate reads."""

import time
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select

import config
from src.storage.database import Database, DisabledCredentialModel, MODEL_CAPABILITY_TTL


API_URL = "https://legacy-model-bans.test"
MODEL = "claude-sonnet-4-6"


@pytest.fixture
async def database(tmp_path, monkeypatch):
    monkeypatch.delenv("POSTGRESQL_URI", raising=False)
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    monkeypatch.setattr(config, "get_antigravity_api_url", AsyncMock(return_value=API_URL))
    db = Database()
    await db.initialize()
    try:
        yield db
    finally:
        await db.close()


async def store(database, email, models=None):
    await database.store_credential(email, {"access_token": email, "project_id": "test-project"})
    if models is not None:
        snapshot = await database.get_credential_models_info(email, API_URL)
        assert await database.save_credential_models(email, snapshot, models)


async def test_legacy_ban_is_inert_across_storage_reads_and_restart(database):
    email = "legacy@example.test"
    await store(database, email, [MODEL])
    await database.disable_credential_model(email, MODEL)

    await database.close()
    await database.initialize()

    assert await database.get_disabled_model_ids(email) == {MODEL}
    assert (await database.get_credential_models_info(email, API_URL))["supported_models"] == [MODEL]
    assert (await database.get_credential_state(email))["supported_models"] == [MODEL]
    assert (await database.get_all_credential_states())[email]["supported_models"] == [MODEL]
    assert await database.get_enabled_credentials_models_info() == ([MODEL], [])
    assert (await database.get_credentials_summary())["items"][0]["supported_models"] == [MODEL]
    assert (await database.get_next_available_credential(MODEL))[0] == email
    assert (await database.get_available_credential_by_email(email, MODEL))[0] == email


async def test_dedup_keeps_legacy_rows_at_original_emails(database):
    owner, alias = "owner@example.test", "alias@example.test"
    for email, model in ((owner, "owner-model"), (alias, "alias-model")):
        await store(database, email)
        await database.disable_credential_model(email, model)

    async def legacy_rows():
        async with database.session() as session:
            return (await session.execute(select(
                DisabledCredentialModel.email, DisabledCredentialModel.model_name,
                DisabledCredentialModel.created_at,
            ).order_by(DisabledCredentialModel.email))).all()

    before = await legacy_rows()
    verified = {
        row["email"]: {"snapshot": row, "credential_data": row["credential_data"]}
        for row in await database.get_credential_deduplication_snapshots()
    }
    removed = await database.apply_credential_deduplication(
        [{"keep_email": owner, "duplicate_emails": [alias]}], verified,
    )

    assert removed == [alias]
    assert await database.list_credentials() == [owner]
    assert await legacy_rows() == before


async def test_candidate_reads_are_detached_single_selects_with_tristate(database):
    known = "known@example.test"
    empty = "empty@example.test"
    unchecked = "unchecked@example.test"
    stale = "stale@example.test"
    disabled = "disabled@example.test"
    cooling = "cooling@example.test"
    for email, models in ((known, [MODEL]), (empty, []), (unchecked, None),
                          (stale, [MODEL]), (disabled, [MODEL]), (cooling, [MODEL])):
        await store(database, email, models)
    await database.disable_credential_model(known, MODEL)
    await database.set_model_cooldown(known, "gemini-item", time.time() + 60)
    await database.set_model_cooldown(cooling, "claude-other", time.time() + 60)
    await database.update_credential_state(disabled, {"disabled": True})
    await database.update_credential_state(stale, {
        "models_checked_at": time.time() - MODEL_CAPABILITY_TTL - 1,
    })

    selects = []

    def capture(_, __, statement, *args):
        if statement.lstrip().startswith("SELECT"):
            selects.append(statement)

    engine = database._engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        matched, unknown = await database.get_model_candidate_snapshot(MODEL, API_URL)
        assert [email for email, _ in matched] == [known]
        assert [email for email, _ in unknown] == [unchecked, stale]
        assert len(selects) == 1 and "disabled_credential_models" not in selects[0]

        matched[0][1]["access_token"] = "local-only"
        selections = ((known, True), (empty, False), (unchecked, None), (stale, None))
        for email, support in selections:
            current = await database.get_model_candidate_by_email(email, MODEL, API_URL)
            assert current[0]["access_token"] == email and current[1] is support
        for email in (disabled, cooling, "missing@example.test"):
            assert await database.get_model_candidate_by_email(email, MODEL, API_URL) is None
        assert len(selects) == 1 + len(selections) + 3
        assert all("disabled_credential_models" not in sql for sql in selects)
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    await database.store_credential(known, {"access_token": "replacement", "project_id": "test-project"})
    current = await database.get_model_candidate_by_email(known, MODEL, API_URL)
    assert current[0]["access_token"] == "replacement" and current[1] is None
