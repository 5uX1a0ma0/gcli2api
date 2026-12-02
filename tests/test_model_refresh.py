"""数据库能力刷新、过期、并发及上游路由问题的回归测试。"""

import asyncio
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

import config
from src import auth
from test_model_routing import (
    FLASH, GEMINI4, NEW_CLAUDE, OLD_CLAUDE, NOT_FOUND_ERROR,
    api, call_api, env, manager, panel, panel_app, storage,
)


async def test_successful_empty_list_is_known_and_not_reprobed(env):
    email, data = await env.add("empty", [])
    assert await manager.get_credential_model_ids(email, data) == frozenset()
    state = await env.db.get_credential_state(email)
    assert state["models_checked_at"] is not None
    for _ in range(3):
        assert await manager.get_valid_credential(FLASH) is None
        assert await api.fetch_available_models() == []
    assert len(env.upstream.probes) == 1
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=panel_app()), base_url="http://panel.test") as client:
        response = await client.post(f"/creds/refresh-models/{email}")
        assert response.json()["supported_models"] == []
        assert response.json()["count"] == 0
        assert response.json()["models_checked_at"] >= state["models_checked_at"]


async def test_failure_backoff_is_shared_by_database_workers(env, monkeypatch):
    email, data = await env.add("offline", None)
    assert await manager.get_credential_model_ids(email, data) is None
    state = await env.db.get_credential_state(email)
    assert state["models_checked_at"] is None
    assert time.time() < state["models_retry_after"] <= time.time() + 30
    worker = storage.Database()
    await worker.initialize()
    monkeypatch.setattr(manager, "get_database", AsyncMock(return_value=worker))
    try:
        assert await manager.get_credential_model_ids(email, data) is None
        assert await api.fetch_available_models() == []
        assert len(env.upstream.probes) == 1
        await worker.update_credential_state(email, {"models_retry_after": time.time() - 1})
        env.upstream.models["offline"] = {FLASH: {}}
        assert await manager.get_credential_model_ids(email, data) == {FLASH}
        assert len(env.upstream.probes) == 2
    finally:
        await worker.close()


async def test_model_list_and_generation_do_not_recheck_old_capability(env):
    email, data = await env.add("upgrade", [OLD_CLAUDE])
    await manager.get_credential_model_ids(email, data)
    env.upstream.models["upgrade"] = {OLD_CLAUDE: {}, NEW_CLAUDE: {}}
    await env.db.update_credential_state(email, {"models_checked_at": time.time() - 86400})
    assert NEW_CLAUDE not in {model["id"] for model in await api.fetch_available_models()}
    assert (await call_api(False)).status_code == 503
    assert len(env.upstream.probes) == 1
    assert await api.refresh_credential_models(email) == sorted([OLD_CLAUDE, NEW_CLAUDE])
    assert (await call_api(False)).status_code == 200
    state = await env.db.get_credential_state(email)
    assert state["supported_models"] == sorted([OLD_CLAUDE, NEW_CLAUDE])
    assert len(env.upstream.probes) == 2


@pytest.mark.parametrize("outcome", ["updated", "unavailable", "no_longer_supported"])
async def test_use_time_token_refresh_discovers_models_and_retains_old_list_on_failure(env, monkeypatch, outcome):
    email, data = await env.add("old", [NEW_CLAUDE])
    assert await manager.get_credential_model_ids(email, data) == {NEW_CLAUDE}
    checked_at = time.time() - 86400
    api_url = await config.get_antigravity_api_url()
    await env.db.update_credential_state(email, {
        "models_checked_at": checked_at,
        "models_context": storage._legacy_models_context(api_url, data),
        "models_retry_after": time.time() + 30,
    })
    data["expiry"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    await env.db.store_credential(email, data)

    async def refresh(credentials):
        credentials.access_token = "renewed"
        credentials.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

    monkeypatch.setattr(manager.Credentials, "refresh", refresh)
    env.upstream.models["renewed"] = {
        "updated": {NEW_CLAUDE: {}, FLASH: {}}, "unavailable": None,
        "no_longer_supported": {FLASH: {}},
    }[outcome]
    expected_status = 503 if outcome == "no_longer_supported" else 200
    assert (await call_api(False)).status_code == expected_status
    assert [probe[1] for probe in env.upstream.probes] == ["old", "renewed"]
    assert [token for token, _ in env.upstream.generated] == (["renewed"] if expected_status == 200 else [])
    state = await env.db.get_credential_state(email)
    assert state["supported_models"] == {
        "updated": sorted([NEW_CLAUDE, FLASH]), "unavailable": [NEW_CLAUDE], "no_longer_supported": [FLASH],
    }[outcome]
    assert (state["models_checked_at"] == checked_at) is (outcome == "unavailable")


async def test_complete_union_beyond_twenty_credentials_has_global_probe_limit(env, monkeypatch):
    for index in range(27):
        await env.add(f"account-{index}", [f"gemini-exclusive-{index}"])
    original = api.post_async
    active = peak = 0

    async def slow_probe(*args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.01)
            return await original(*args, **kwargs)
        finally:
            active -= 1

    monkeypatch.setattr(api, "post_async", slow_probe)
    results = await asyncio.gather(api.fetch_available_models(), api.fetch_available_models())
    expected = {f"gemini-exclusive-{index}" for index in range(27)}
    assert all({model["id"] for model in result} == expected for result in results)
    assert 1 < peak <= 8
    assert len(env.upstream.probes) == 27


@pytest.mark.parametrize("field", ["refresh_token", "project_id", "api_url"])
async def test_failed_new_context_does_not_route_old_capabilities(env, field):
    email, data = await env.add("old", [NEW_CLAUDE])
    await manager.get_credential_model_ids(email, data)
    env.upstream.models["old"] = None
    if field == "api_url":
        config._config_cache["antigravity_api_url"] = "https://changed.test"
    else:
        data[field] = "changed"
        env.upstream.models["changed"] = None
        await env.db.store_credential(email, data)
    assert await manager.get_credential_model_ids(email, data) is None
    after = await env.db.get_credential_state(email)
    assert after["supported_models"] is None
    assert after["models_checked_at"] is None
    assert (await env.db.get_credentials_summary())["items"][0]["supported_models"] is None
    assert await api.fetch_available_models() == []
    assert len(env.upstream.probes) == 2


@pytest.mark.parametrize("field", ["refresh_token", "project_id", "api_url"])
async def test_late_probe_cannot_overwrite_new_context(env, monkeypatch, field):
    email, data = await env.add("old", [OLD_CLAUDE])
    started, release = asyncio.Event(), asyncio.Event()
    original = api.post_async
    old_context = True

    async def delayed(*args, **kwargs):
        nonlocal old_context
        if old_context:
            old_context = False
            response = await original(*args, **kwargs)
            started.set()
            await release.wait()
            return response
        return await original(*args, **kwargs)

    monkeypatch.setattr(api, "post_async", delayed)
    pending = asyncio.create_task(api.refresh_credential_models(email))
    await asyncio.wait_for(started.wait(), 3)
    env.upstream.models["old"] = {NEW_CLAUDE: {}}
    if field == "api_url":
        config._config_cache["antigravity_api_url"] = "https://changed.test"
    else:
        data[field] = "changed"
        env.upstream.models["changed"] = {NEW_CLAUDE: {}}
        await env.db.store_credential(email, data)
    assert await api.refresh_credential_models(email) == [NEW_CLAUDE]
    release.set()
    assert await pending is None
    assert (await env.db.get_credential_state(email))["supported_models"] == [NEW_CLAUDE]


async def test_late_token_refresh_does_not_overwrite_reimported_credential(env, monkeypatch):
    email, data = await env.add("expired", [OLD_CLAUDE])
    data["expiry"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    await env.db.store_credential(email, data)
    started, release = asyncio.Event(), asyncio.Event()

    async def refresh(credentials):
        started.set()
        await release.wait()
        credentials.access_token = "stale-refreshed"
        credentials.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

    monkeypatch.setattr(manager.Credentials, "refresh", refresh)
    pending = asyncio.create_task(api.refresh_credential_models(email))
    await asyncio.wait_for(started.wait(), 3)
    data.update(access_token="new-import", expiry=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    env.upstream.models["new-import"] = {NEW_CLAUDE: {}}
    await env.db.store_credential(email, data)
    assert await api.refresh_credential_models(email) == [NEW_CLAUDE]
    release.set()
    assert await pending is None
    assert (await env.db.get_credential(email))["access_token"] == "new-import"
    assert (await env.db.get_credential_state(email))["supported_models"] == [NEW_CLAUDE]


async def test_cancelled_waiter_does_not_cancel_shared_refresh(env, monkeypatch):
    email, data = await env.add("token", [FLASH])
    started, release = asyncio.Event(), asyncio.Event()
    original = api.post_async

    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(api, "post_async", delayed)
    first = asyncio.create_task(manager.get_credential_model_ids(email, data))
    await asyncio.wait_for(started.wait(), 3)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(manager.get_credential_model_ids(email, data))
    release.set()
    assert await second == {FLASH}
    assert len(env.upstream.probes) == 1


async def test_manual_refresh_upgrades_queued_automatic_refresh(env, monkeypatch):
    email, data = await env.add("token", [OLD_CLAUDE])
    await manager.get_credential_model_ids(email, data)
    env.upstream.models["token"] = {NEW_CLAUDE: {}}
    gate = asyncio.Semaphore(0)
    monkeypatch.setattr(api, "_model_refresh_semaphore", gate)
    automatic = asyncio.create_task(api.refresh_credential_models(email, force=False))
    manual = asyncio.create_task(api.refresh_credential_models(email, force=True))
    try:
        async with asyncio.timeout(3):
            while not api._model_refresh_forced:
                await asyncio.sleep(0.01)
        assert len(api._model_refresh_tasks) == 1
        gate.release()
        assert await automatic == [NEW_CLAUDE]
        assert await manual == [NEW_CLAUDE]
        assert len(env.upstream.probes) == 2
    finally:
        gate.release()
        await asyncio.gather(automatic, manual, return_exceptions=True)


async def test_late_permanent_token_failure_does_not_disable_new_import(env, monkeypatch):
    email, data = await env.add("expired", [OLD_CLAUDE])
    data["expiry"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    await env.db.store_credential(email, data)
    started, release = asyncio.Event(), asyncio.Event()

    async def refresh(credentials):
        started.set()
        await release.wait()
        raise RuntimeError("invalid_grant")

    monkeypatch.setattr(manager.Credentials, "refresh", refresh)
    pending = asyncio.create_task(api.refresh_credential_models(email))
    await asyncio.wait_for(started.wait(), 3)
    data.update(access_token="new-token", expiry=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    await env.db.store_credential(email, data)
    release.set()
    assert await pending is None
    state = await env.db.get_credential_state(email)
    assert state["disabled"] is False and state["error_codes"] == []


async def test_failure_cannot_overwrite_another_workers_success(env):
    email, data = await env.add("token", [OLD_CLAUDE])
    await manager.get_credential_model_ids(email, data)
    earlier = await env.db.get_credential_models_info(email)
    newer = await env.db.get_credential_models_info(email)
    assert await env.db.save_credential_models(email, newer, [NEW_CLAUDE])
    assert not await env.db.save_credential_models(email, earlier, None)
    state = await env.db.get_credential_state(email)
    assert state["supported_models"] == [NEW_CLAUDE]
    assert state["models_retry_after"] is None


@pytest.mark.parametrize("stream", [False, True])
async def test_direct_api_alias_uses_real_upstream_id_without_banning_it(env, stream):
    real = "claude-opus-4-6-thinking"
    email, _ = await env.add("token", [real])
    env.upstream.outcomes["token"] = [(404, NOT_FOUND_ERROR)]
    body = {"model": "claude-opus-4-6", "request": {"contents": []}}
    assert (await call_api(stream, body)).status_code == 404
    assert env.upstream.generated[0][1]["model"] == real
    assert not await env.db.get_disabled_model_ids(email)
    assert {model["id"] for model in await api.fetch_available_models()} == {body["model"], real}


async def test_manual_refresh_bypasses_backoff_and_updates_capabilities(env):
    email, data = await env.add("token", None)
    await manager.get_credential_model_ids(email, data)
    env.upstream.models["token"] = {NEW_CLAUDE: {}}
    assert await manager.get_credential_model_ids(email, data) is None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=panel_app()), base_url="http://panel.test") as client:
        result = await client.post(f"/creds/refresh-models/{email}")
        assert result.json()["supported_models"] == [NEW_CLAUDE]
        assert result.json()["models_checked_at"] is not None
    assert len(env.upstream.probes) == 2


async def test_batch_refresh_handles_empty_and_failed_results_independently(env):
    good, _ = await env.add("good", [NEW_CLAUDE])
    empty, _ = await env.add("empty", [])
    failed, _ = await env.add("failed", None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=panel_app()), base_url="http://panel.test") as client:
        result = await client.post("/creds/batch-action", json={"action": "refresh_models", "emails": [good, empty, failed]})
    assert result.json()["success_count"] == 2
    assert result.json()["total_count"] == 3
    assert len(result.json()["errors"]) == 1
    assert (await env.db.get_credential_state(empty))["models_checked_at"] is not None


@pytest.mark.parametrize("stream", [False, True])
async def test_old_verified_third_credential_avoids_false_503(env, stream):
    await env.add("unknown-first", None)
    await env.add("unknown-second", None)
    third, data = await env.add("verified-third", [NEW_CLAUDE])
    assert await manager.get_credential_model_ids(third, data) == {NEW_CLAUDE}
    await env.db.update_credential_state(third, {"models_checked_at": time.time() - 86400})
    env.upstream.probes.clear()
    result = await call_api(stream)
    assert isinstance(result, list) if stream else result.status_code == 200
    assert env.upstream.probes == []
    assert [token for token, _ in env.upstream.generated] == ["verified-third"]


@pytest.mark.parametrize("stream", [False, True])
async def test_model_route_changes_only_after_successful_discovery(env, stream):
    email, _ = await env.add("last", [NEW_CLAUDE])
    env.upstream.outcomes["last"] = [(404, NOT_FOUND_ERROR)]
    assert (await call_api(stream)).status_code == 404
    state = await env.db.get_credential_state(email)
    assert state["supported_models"] == [NEW_CLAUDE]
    assert state["model_cooldowns"] == {}
    assert not await env.db.get_disabled_model_ids(email)
    env.upstream.models["last"] = {}
    assert await api.refresh_credential_models(email) == []
    assert await manager.get_valid_credential(NEW_CLAUDE) is None
    assert await api.fetch_available_models() == []
    env.upstream.models["last"] = {NEW_CLAUDE: {}}
    assert await api.refresh_credential_models(email) == [NEW_CLAUDE]
    assert (await manager.get_valid_credential(NEW_CLAUDE))[0] == email
    assert len(env.upstream.generated) == 1


async def test_separate_process_legacy_ban_is_archived_but_ignored_for_routing(env):
    email, data = await env.add("token", [NEW_CLAUDE, FLASH])
    await manager.get_credential_model_ids(email, data)
    script = """import asyncio
import sys
from src.storage.database import Database
async def main():
    database = Database()
    await database.initialize()
    await database.disable_credential_model(sys.argv[1], sys.argv[2])
    await database.close()
asyncio.run(main())
"""
    completed = subprocess.run([sys.executable, "-c", script, email, NEW_CLAUDE], capture_output=True, text=True, timeout=15)
    assert completed.returncode == 0, completed.stderr
    assert await env.db.get_disabled_model_ids(email) == {NEW_CLAUDE}
    assert await manager.get_credential_model_ids(email, data) == {NEW_CLAUDE, FLASH}
    assert (await manager.get_valid_credential(NEW_CLAUDE))[0] == email
    assert {model["id"] for model in await api.fetch_available_models()} == {NEW_CLAUDE, FLASH}
    assert len(env.upstream.probes) == 1


@pytest.mark.parametrize("available", [False, True])
async def test_import_probes_and_does_not_trust_models_from_file(env, available):
    email, data = await env.add("token", [FLASH] if available else None)
    assert await env.db.delete_credential(email)
    data.update(email=email, supported_models=[NEW_CLAUDE], models_checked_at=time.time() + 3600)
    result = await panel._import_single_credential(data)
    assert result["status"] == "success"
    assert result["supported_models"] == ([FLASH] if available else [])
    assert (result["models_checked_at"] is not None) is available
    assert [probe[1] for probe in env.upstream.probes] == ["token"]
    assert await manager.get_valid_credential(NEW_CLAUDE) is None
    assert await manager.get_credential_model_ids(email, data) == ({FLASH} if available else None)
    assert len(env.upstream.probes) == 1


async def test_oauth_probe_failure_keeps_saved_credential(env, monkeypatch):
    email, data = await env.add("oauth", None)
    monkeypatch.setattr(auth, "get_database", AsyncMock(return_value=env.db))
    monkeypatch.setattr(auth, "get_user_email", AsyncMock(return_value=email))
    monkeypatch.setattr(auth, "fetch_project_id_and_tier", AsyncMock(return_value=(data["project_id"], "pro")))
    monkeypatch.setattr(auth, "_cleanup_auth_flow_server", lambda state: None)
    result = await auth._save_antigravity_credential(manager.Credentials.from_dict(data), "test", {})
    assert result["success"] is True
    assert (await env.db.get_credential(email))["access_token"] == "oauth"
    assert (await env.db.get_credential_state(email))["models_retry_after"] > time.time()


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
async def test_capability_column_migration_preserves_legacy_state(env, monkeypatch, backend):
    database = env.db
    if backend == "postgresql":
        uri = os.environ.get("GCLI_TEST_POSTGRESQL_URI")
        if not uri:
            pytest.skip("Set GCLI_TEST_POSTGRESQL_URI to an isolated test database")
        monkeypatch.setenv("POSTGRESQL_URI", uri)
        database = storage.Database()
        await database.initialize()
    try:
        email = "legacy@example.test"
        data = {"access_token": "legacy", "refresh_token": "legacy-refresh", "project_id": "legacy-project"}
        await database.store_credential(email, data)
        await database.update_credential_state(email, {
            "tier": "ultra", "disabled": True,
            "error_codes": [403], "supported_models": [NEW_CLAUDE],
        })
        await database.disable_credential_model(email, NEW_CLAUDE)
        await database.set_config("legacy-option", "retained")
        await database.set_config("free_account_priority_enabled", True)
        await database.insert_usage_log({"credential_email": email, "status_code": 403})
        async with database._engine.begin() as connection:
            # 模拟包含已移除字段的旧数据库，迁移只删除这些推断标记。
            await connection.execute(storage.text("ALTER TABLE antigravity_credentials ADD COLUMN paid BOOLEAN"))
            await connection.execute(storage.text("ALTER TABLE antigravity_credentials ADD COLUMN paid_checked_at DOUBLE PRECISION"))
            await connection.execute(storage.text(
                "UPDATE antigravity_credentials SET paid = :paid, paid_checked_at = :checked WHERE email = :email"
            ), {"paid": True, "checked": 1234.0, "email": email})
            for column in ("models_context", "models_checked_at", "models_retry_after", "credential_revision"):
                await connection.execute(storage.text(f"ALTER TABLE antigravity_credentials DROP COLUMN {column}"))
        await database.close()
        await database.initialize()
        state = await database.get_credential_state(email)
        assert "paid" not in state and "paid_checked_at" not in state
        assert state["tier"] == "ultra" and state["disabled"] is True
        assert state["error_codes"] == [403]
        assert state["models_checked_at"] is None and state["supported_models"] is None
        assert await database.get_disabled_model_ids(email) == {NEW_CLAUDE}
        assert await database.get_config("legacy-option") == "retained"
        assert "free_account_priority_enabled" not in await database.get_all_config()
        assert (await database.get_credential(email))["access_token"] == "legacy"
        async with database._engine.connect() as connection:
            columns = await connection.run_sync(lambda conn: {
                item["name"] for item in storage.inspect(conn).get_columns("antigravity_credentials")
            })
        assert not {"paid", "paid_checked_at"} & columns
        assert {"models_context", "models_checked_at", "models_retry_after", "credential_revision"} <= columns
        async with database.session() as session:
            assert await session.scalar(storage.select(storage.UsageLog.credential_email).where(
                storage.UsageLog.credential_email == email,
            )) == email
        # 迁移后能力按新上下文更新，旧禁用记录仅保留归档。
        snapshot = await database.get_credential_models_info(email)
        assert await database.save_credential_models(email, snapshot, [NEW_CLAUDE, FLASH])
        assert (await database.get_credential_state(email))["supported_models"] == sorted([NEW_CLAUDE, FLASH])
        await database.update_credential_state(email, {"disabled": False})
        assert (await database.get_next_available_credential(FLASH))[0] == email
        assert (await database.get_next_available_credential(NEW_CLAUDE))[0] == email
        data["access_token"] = "replacement"
        await database.store_credential(email, data)
        assert not await database.save_credential_models(email, snapshot, [NEW_CLAUDE])
        assert (await database.get_credential_state(email))["supported_models"] == sorted([NEW_CLAUDE, FLASH])
        assert await database.get_disabled_model_ids(email) == {NEW_CLAUDE}
        await database.close()
        await database.initialize()
        assert await database.get_disabled_model_ids(email) == {NEW_CLAUDE}
        assert (await database.get_credential(email))["access_token"] == "replacement"
    finally:
        if database is not env.db:
            await database.close()
