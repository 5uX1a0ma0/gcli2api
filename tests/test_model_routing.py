"""凭证模型能力、混合池分流和模型不存在兜底的离线回归测试。"""

import asyncio
import copy
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Response

import config
from src.api import antigravity as api
from src import credential_manager as manager, session_cache
from src.converter.antigravity_fix import resolve_profile
from src.panel import config_routes as config_panel, creds as panel
from src.router.antigravity.model_list import get_antigravity_models_with_features
from src.storage import database as storage


FLASH = "gemini-3.8-flash"
OLD_CLAUDE = "claude-sonnet-4-6"
NEW_CLAUDE = "claude-opus-5-5-high"
GEMINI4 = "gemini-4-argon-high"
NOT_FOUND_ERROR = {"error": {
    "code": 404,
    "message": "Requested entity was not found.",
    "status": "NOT_FOUND",
}}


class Upstream:
    def __init__(self):
        self.models = {}
        self.probes = []
        self.generated = []
        self.outcomes = {}

    async def post(self, url, json=None, headers=None, **kwargs):
        token = headers["Authorization"].removeprefix("Bearer ")
        if url.endswith(":fetchAvailableModels"):
            self.probes.append((url, token, json, kwargs))
            await asyncio.sleep(0)
            models = self.models[token]
            if isinstance(models, Exception):
                raise models
            if models is None:
                return httpx.Response(503, json={"error": {"message": "unavailable"}})
            return httpx.Response(200, json={"models": models})
        return self.generate(token, json)

    def generate(self, token, payload):
        self.generated.append((token, copy.deepcopy(payload)))
        outcomes = self.outcomes.get(token, [])
        status, message = outcomes.pop(0) if outcomes else (200, "ok")
        if status != 200:
            return httpx.Response(status, json=message if isinstance(message, dict) else {
                "error": {"message": message}
            })
        return httpx.Response(200, json={
            "candidates": [{"content": {"role": "model", "parts": [{"text": message}]}}]
        })

    async def stream(self, url, body, native=False, headers=None):
        token = headers["Authorization"].removeprefix("Bearer ")
        response = self.generate(token, body)
        if response.status_code != 200:
            yield Response(response.content, response.status_code)
        else:
            line = f"data: {response.text}"
            yield line.encode() if native else line


@pytest.fixture
async def env(monkeypatch, tmp_path):
    for name in config.ENV_MAPPINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("POSTGRESQL_URI", raising=False)
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    monkeypatch.setattr(config, "_config_initialized", True)
    monkeypatch.setattr(config, "_config_cache", {
        "antigravity_api_url": "https://antigravity.test",
        "credential_select_mode": "random",
        "retry_429_enabled": False,
        "retry_429_max_retries": 0,
        "retry_429_interval": 0,
        "auto_ban_enabled": True,
        "auto_ban_error_codes": [400],
        "retry_error_codes": [400, 403, 429, 500, 503],
    })
    monkeypatch.setattr(manager.random, "shuffle", lambda candidates: None)
    database = storage.Database()
    await database.initialize()
    upstream = Upstream()
    monkeypatch.setattr(manager, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(panel, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(api, "get_database", lambda: manager.get_database())
    monkeypatch.setattr(api, "refresh_token", lambda data, email: manager.refresh_token(data, email))
    api._model_refresh_tasks.clear()
    api._model_refresh_forced.clear()
    monkeypatch.setattr(api, "_model_refresh_semaphore", asyncio.Semaphore(8))
    monkeypatch.setattr(api, "post_async", upstream.post)
    monkeypatch.setattr(api, "stream_post_async", upstream.stream)
    for name in ("record_usage_log", "record_api_call_success", "record_api_call_error"):
        monkeypatch.setattr(api, name, AsyncMock())
    monkeypatch.setattr(api, "_record_request_body_detail", AsyncMock(return_value=""))
    manager._reset_sticky()
    session_cache._memory_store.clear()

    async def add(label, models, tier="pro"):
        email = f"{label}@example.test"
        data = {
            "access_token": label,
            "refresh_token": f"refresh-{label}",
            "project_id": f"project-{label}",
            "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            "tier": tier,
        }
        upstream.models[label] = {model: {} for model in models} if models is not None else None
        await database.store_credential(email, data)
        return email, data

    yield SimpleNamespace(db=database, upstream=upstream, add=add)
    await database.close()
    manager._reset_sticky()
    session_cache._memory_store.clear()


def request_body(model=NEW_CLAUDE):
    return {"model": model, "request": {
        "contents": [{"role": "user", "parts": [{"text": "hello"}]}]
    }}


def panel_app(authenticated=True):
    app = FastAPI()
    app.include_router(panel.router)
    if authenticated:
        app.dependency_overrides[panel.verify_panel_token] = lambda: "test-token"
    return app


async def call_api(stream, body=None):
    body = body or request_body()
    if not stream:
        return await api.non_stream_request(body)
    chunks = [chunk async for chunk in api.stream_request(body)]
    return chunks[0] if isinstance(chunks[0], Response) else chunks


@pytest.mark.parametrize("mode", ["random", "cache", "sticky"])
@pytest.mark.parametrize("model", [OLD_CLAUDE, NEW_CLAUDE, GEMINI4, FLASH])
async def test_mixed_pool_routes_by_models_independent_of_account_tier(env, mode, model):
    free, _ = await env.add("free", [OLD_CLAUDE, FLASH], tier="ultra")
    modern, _ = await env.add("modern", [NEW_CLAUDE, GEMINI4, FLASH], tier="free")
    config._config_cache["credential_select_mode"] = mode
    wrong = modern if model == OLD_CLAUDE else free
    manager._sticky_email = wrong
    await session_cache.set_session_binding("session", wrong)
    result = await manager.get_valid_credential(model, "session")
    assert result is not None
    if model != FLASH:
        assert result[0] == (free if model == OLD_CLAUDE else modern)
    assert model in env.upstream.models[result[1]["access_token"]]


async def test_known_match_skips_ineligible_candidates(env, monkeypatch):
    for index in range(8):
        await env.add(f"free-{index}", [OLD_CLAUDE, FLASH])
    modern, data = await env.add("modern", [NEW_CLAUDE])
    await manager.get_credential_model_ids(modern, data)
    result = await manager.get_valid_credential(NEW_CLAUDE)
    assert result[0] == modern
    assert len(env.upstream.probes) == 1
    assert await env.db.get_next_available_credential(
        excluded_emails=set(await env.db.list_credentials())
    ) is None


async def test_disabled_and_cooling_credentials_remain_excluded(env):
    disabled, _ = await env.add("disabled", [NEW_CLAUDE])
    cooling, _ = await env.add("cooling", [NEW_CLAUDE])
    available, _ = await env.add("available", [NEW_CLAUDE])
    await env.db.update_credential_state(disabled, {"disabled": True})
    await env.db.set_model_cooldown(cooling, NEW_CLAUDE, time.time() + 3600)
    assert (await manager.get_valid_credential(NEW_CLAUDE))[0] == available
    assert [probe[1] for probe in env.upstream.probes] == ["available"]


@pytest.mark.parametrize("model", [None, NEW_CLAUDE])
async def test_pool_selection_excludes_candidates_before_random_choice(env, monkeypatch, model):
    excluded, _ = await env.add("excluded", [NEW_CLAUDE])
    disabled, _ = await env.add("disabled", [NEW_CLAUDE])
    cooling, _ = await env.add("cooling", [NEW_CLAUDE])
    available, _ = await env.add("available", [NEW_CLAUDE])
    await env.db.update_credential_state(disabled, {"disabled": True})
    await env.db.set_model_cooldown(cooling, NEW_CLAUDE, time.time() + 3600)
    monkeypatch.setattr(storage.random, "choice", lambda candidates: candidates[0])

    result = await env.db.get_next_available_credential(model, excluded_emails={excluded})
    assert result[0] == (cooling if model is None else available)
    assert result[1]["access_token"] == ("cooling" if model is None else "available")
    assert await env.db.get_next_available_credential(
        model, excluded_emails={excluded, cooling, available}
    ) is None
    assert not env.upstream.probes and not env.upstream.generated


async def test_model_lists_are_union_cached_and_preserve_aliases(env):
    free, _ = await env.add("free", [OLD_CLAUDE, FLASH])
    modern, _ = await env.add("modern", [NEW_CLAUDE, GEMINI4, "claude-opus-4-6-thinking"])
    disabled, _ = await env.add("disabled", ["gemini-disabled-only"])
    await env.db.update_credential_state(disabled, {"disabled": True})
    await env.db.set_model_cooldown(modern, NEW_CLAUDE, time.time() + 3600)
    config._config_cache["credential_select_mode"] = "sticky"
    manager._sticky_email = free
    first = await api.fetch_available_models()
    second = await api.fetch_available_models()
    ids = {model["id"] for model in first}
    assert ids == {
        OLD_CLAUDE, FLASH, NEW_CLAUDE, GEMINI4,
        "claude-sonnet-4-6-thinking", "claude-opus-4-6-thinking", "claude-opus-4-6",
    }
    assert [model["id"] for model in first] == [model["id"] for model in second]
    assert len(first) == len(ids)
    assert len(env.upstream.probes) == 2
    assert manager._sticky_email == free
    features = await get_antigravity_models_with_features()
    assert set(features) == ids | {f"抗截断-{model}" for model in ids}
    assert len(env.upstream.probes) == 2


async def test_capability_query_filters_disabled_but_keeps_zero_quota(env):
    env.upstream.models["token"] = {
        NEW_CLAUDE: {"quotaInfo": {"remainingFraction": 0}},
        "gemini-disabled": {},
        "gemini-4-blocked-info": {"disabled": True},
        "claude-blocked-info": {"isDisabled": True},
    }
    assert await api.fetch_credential_models("token", "project") == [NEW_CLAUDE]
    _, token, payload, options = env.upstream.probes[0]
    assert token == "token" and payload == {"project": "project"}
    assert options["timeout"] == 15
    await api.fetch_credential_models("token")
    assert env.upstream.probes[-1][2] == {}


@pytest.mark.parametrize("models", [None, [], httpx.ConnectError("offline")])
async def test_discovery_failures_are_unknown_not_empty_or_free(env, models):
    email, data = await env.add("unknown", None)
    env.upstream.models["unknown"] = models
    assert await manager.get_credential_model_ids(email, data) is None
    assert await manager.get_valid_credential(NEW_CLAUDE) is None
    assert len(env.upstream.probes) == 1


async def test_successful_empty_list_and_missing_model_are_not_selected(env):
    await env.add("empty", [])
    assert await manager.get_valid_credential(NEW_CLAUDE) is None
    assert env.upstream.generated == []


async def test_cache_expires_recovers_and_retains_stale_result_on_failure(env, monkeypatch):
    email, data = await env.add("token", [OLD_CLAUDE])
    assert await manager.get_credential_model_ids(email, data) == {OLD_CLAUDE}
    env.upstream.models["token"] = {NEW_CLAUDE: {}}
    assert await manager.get_credential_model_ids(email, data) == {OLD_CLAUDE}
    await env.db.update_credential_state(email, {"models_checked_at": time.time() - 301})
    assert await manager.get_credential_model_ids(email, data) == {NEW_CLAUDE}
    env.upstream.models["token"] = None
    await env.db.update_credential_state(email, {"models_checked_at": time.time() - 301})
    assert await manager.get_credential_model_ids(email, data) == {NEW_CLAUDE}
    assert await manager.get_credential_model_ids(email, data) == {NEW_CLAUDE}
    assert len(env.upstream.probes) == 3
    env.upstream.models["token"] = {GEMINI4: {}}
    await env.db.update_credential_state(email, {"models_retry_after": time.time() - 1})
    assert await manager.get_credential_model_ids(email, data) == {GEMINI4}


@pytest.mark.parametrize("field", ["access_token", "project_id", "api_url"])
async def test_changed_credential_or_endpoint_invalidates_cache(env, field):
    email, data = await env.add("old", [OLD_CLAUDE])
    assert await manager.get_credential_model_ids(email, data) == {OLD_CLAUDE}
    env.upstream.models["old"] = {NEW_CLAUDE: {}}
    if field == "api_url":
        config._config_cache["antigravity_api_url"] = "https://new-antigravity.test"
    else:
        data[field] = "new"
        env.upstream.models["new"] = {NEW_CLAUDE: {}}
        await env.db.store_credential(email, data)
    assert await manager.get_credential_model_ids(email, data) == {NEW_CLAUDE}
    assert len(env.upstream.probes) == 2


async def test_concurrent_queries_share_one_probe(env):
    email, data = await env.add("token", [NEW_CLAUDE])
    results = await asyncio.gather(*(
        manager.get_credential_model_ids(email, data) for _ in range(20)
    ))
    assert all(result == {NEW_CLAUDE} for result in results)
    assert len(env.upstream.probes) == 1


@pytest.mark.parametrize("models,tier", [
    ([OLD_CLAUDE, FLASH], "ultra"),
    ([NEW_CLAUDE, FLASH], "free"),
    ([GEMINI4], "free"),
    (["claude-sonnet-5-5-low", OLD_CLAUDE], "free"),
    ([FLASH], "pro"),
    ([], "pro"),
    (None, "pro"),
])
@pytest.mark.parametrize("disabled", [False, True])
async def test_panel_refreshes_models_independent_of_tier_and_credential_state(
    env, models, tier, disabled
):
    email, _ = await env.add("token", models, tier=tier)
    await env.db.update_credential_state(email, {"disabled": disabled})
    await env.db.set_model_cooldown(email, NEW_CLAUDE, time.time() + 3600)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel_app()), base_url="http://panel.test"
    ) as client:
        for _ in range(2):
            response = await client.post(f"/creds/refresh-models/{email}")
            assert response.status_code == (400 if models is None else 200)
            if models is not None:
                assert response.json()["supported_models"] == sorted(models)
                assert response.json()["count"] == len(models)
                assert "paid" not in response.json()
    assert len(env.upstream.probes) == 2
    assert not env.upstream.generated
    state = await env.db.get_credential_state(email)
    assert state["disabled"] is disabled and state["tier"] == tier
    assert state["model_cooldowns"]["claude_gpt"] > time.time()


async def test_panel_model_refresh_renews_tokens_and_preserves_credential_state(env, monkeypatch):
    email, data = await env.add("expired", [OLD_CLAUDE], tier="ultra")
    data["expiry"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    await env.db.store_credential(email, data)
    await env.db.update_credential_state(email, {"disabled": True})
    env.upstream.models["renewed"] = {NEW_CLAUDE: {}}

    async def refresh(credentials):
        credentials.access_token = "renewed"
        credentials.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

    monkeypatch.setattr(panel.Credentials, "refresh", refresh)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel_app()), base_url="http://panel.test"
    ) as client:
        response = await client.post(f"/creds/refresh-models/{email}")
    assert response.json()["supported_models"] == [NEW_CLAUDE]
    saved = await env.db.get_credential(email)
    assert saved["access_token"] == "renewed"
    assert panel.Credentials.from_dict(saved).access_token == "renewed"
    assert saved["project_id"] == data["project_id"]
    state = await env.db.get_credential_state(email)
    assert state["disabled"] is True and state["tier"] == "ultra"
    assert not env.upstream.generated


async def test_panel_failed_token_refresh_keeps_unknown_capabilities(env, monkeypatch):
    email, data = await env.add("expired", [OLD_CLAUDE])
    data["expiry"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    await env.db.store_credential(email, data)
    monkeypatch.setattr(panel.Credentials, "refresh", AsyncMock(side_effect=RuntimeError("offline")))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel_app()), base_url="http://panel.test"
    ) as client:
        response = await client.post(f"/creds/refresh-models/{email}")
    assert response.status_code == 400
    state = await env.db.get_credential_state(email)
    assert state["supported_models"] is None and state["models_checked_at"] is None
    assert state["disabled"] is False
    assert not env.upstream.probes and not env.upstream.generated


async def test_panel_model_refresh_requires_authentication_and_existing_credential(env):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel_app(authenticated=False)),
        base_url="http://panel.test",
    ) as client:
        response = await client.post("/creds/refresh-models/missing@example.test")
    assert response.status_code in (401, 403)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel_app()), base_url="http://panel.test"
    ) as client:
        response = await client.post("/creds/refresh-models/missing@example.test")
    assert response.status_code == 404
    assert not env.upstream.probes and not env.upstream.generated


@pytest.mark.parametrize("models", [[NEW_CLAUDE], [OLD_CLAUDE], [FLASH]])
async def test_panel_reentry_reads_model_snapshot_without_refreshing_tokens(env, monkeypatch, models):
    email, data = await env.add("token", models)
    await manager.get_credential_model_ids(email, data)
    await env.db.update_credential_state(email, {"models_checked_at": time.time() - 301})
    data["expiry"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    await env.db.store_credential(email, data)
    refresh = AsyncMock(side_effect=RuntimeError("summary reads must not refresh tokens"))
    monkeypatch.setattr(panel.Credentials, "refresh", refresh)
    await env.db.close()
    await env.db.initialize()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel_app()), base_url="http://panel.test"
    ) as client:
        for _ in range(2):
            summary = (await client.get("/creds/status")).json()
            item = summary["items"][0]
            assert item["supported_models"] == models
            assert item["models_checked_at"] is not None
            assert "paid" not in item and "paid_checked_at" not in item
        assert (await client.get(f"/creds/model-status/{email}")).status_code == 404
    refresh.assert_not_awaited()
    assert len(env.upstream.probes) == 1 and not env.upstream.generated


async def test_explicit_model_refresh_updates_snapshot_and_preserves_it_on_failure(env):
    email, _ = await env.add("token", [NEW_CLAUDE])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel_app()), base_url="http://panel.test"
    ) as client:
        assert (await client.post(f"/creds/refresh-models/{email}")).json()["supported_models"] == [NEW_CLAUDE]
        env.upstream.models["token"] = {OLD_CLAUDE: {}}
        assert (await client.get("/creds/status")).json()["items"][0]["supported_models"] == [NEW_CLAUDE]
        assert (await client.post(f"/creds/refresh-models/{email}")).json()["supported_models"] == [OLD_CLAUDE]
        saved = await env.db.get_credential_state(email)
        env.upstream.models["token"] = None
        assert (await client.post(f"/creds/refresh-models/{email}")).status_code == 400
        failed = await env.db.get_credential_state(email)
        assert failed["models_checked_at"] == saved["models_checked_at"]
        assert failed["supported_models"] == saved["supported_models"]
        assert failed["models_retry_after"] > time.time()
    assert len(env.upstream.probes) == 3 and not env.upstream.generated


async def test_summary_filters_apply_before_pagination_and_combine_with_other_filters(env):
    await env.add("legacy", [OLD_CLAUDE], tier="ultra")
    unknown, _ = await env.add("unidentified", [FLASH])
    checked_unknown, data = await env.add("shared-only", [FLASH])
    await manager.get_credential_model_ids(checked_unknown, data)
    emails = []
    for index in range(22):
        email, _ = await env.add(f"account-{index}", [NEW_CLAUDE], tier="free")
        emails.append(email)
        await env.db.update_credential_state(email, {
            "disabled": index == 21, "error_codes": [404] if index == 20 else [],
        })
    await env.db.set_model_cooldown(emails[20], NEW_CLAUDE, time.time() + 3600)
    probes_before = len(env.upstream.probes)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel_app()), base_url="http://panel.test"
    ) as client:
        response = await client.get("/creds/status?tier_filter=free&offset=20&limit=20")
        assert response.status_code == 200
        summary = response.json()
        assert summary["total"] == 22 and summary["has_more"] is False
        assert [item["email"] for item in summary["items"]] == emails[20:]
        assert summary["stats"] == {"total": 25, "normal": 24, "disabled": 1}
        summary = (await client.get("/creds/status?tier_filter=pro")).json()
        assert summary["total"] == 2
        assert {item["email"] for item in summary["items"]} == {unknown, checked_unknown}
        summary = (await client.get("/creds/status", params={
            "status_filter": "enabled", "tier_filter": "free",
            "error_code_filter": "404", "cooldown_filter": "in_cooldown",
        })).json()
        assert summary["total"] == 1 and summary["items"][0]["email"] == emails[20]
        assert (await client.get("/creds/status?tier_filter=invalid")).status_code == 400
    assert len(env.upstream.probes) == probes_before and not env.upstream.generated


async def test_model_discovery_404_does_not_disable_any_model(env, monkeypatch):
    email, _ = await env.add("token", [NEW_CLAUDE])
    monkeypatch.setattr(api, "post_async", AsyncMock(return_value=httpx.Response(404, json=NOT_FOUND_ERROR)))
    assert await api.refresh_credential_models(email) is None
    assert (await env.db.get_credential_state(email))["models_checked_at"] is None
    assert await env.db.get_disabled_model_ids(email) == set()
    assert not env.upstream.generated

@pytest.mark.parametrize("alias", ["claude-sonnet-4-6-thinking", "claude-opus-4-6"])
async def test_alias_uses_normalized_upstream_id_for_eligibility(env, alias):
    upstream = resolve_profile(alias).upstream
    email, _ = await env.add("token", [upstream])
    assert (await manager.get_valid_credential(upstream))[0] == email


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", ["random", "cache", "sticky"])
async def test_bare_404_returns_original_and_does_not_poison_capability(env, stream, mode):
    first, _ = await env.add("first", [NEW_CLAUDE, FLASH])
    await env.add("second", [NEW_CLAUDE])
    config._config_cache.update(credential_select_mode=mode, retry_429_enabled=True, retry_429_max_retries=2)
    manager._sticky_email = first
    await session_cache.set_session_binding(api._derive_session_key(NEW_CLAUDE, request_body()), first)
    env.upstream.outcomes["first"] = [(404, NOT_FOUND_ERROR)]
    result = await call_api(stream)
    assert result.status_code == 404 and json.loads(result.body) == NOT_FOUND_ERROR
    assert await env.db.get_disabled_model_ids(first) == set()
    state = await env.db.get_credential_state(first)
    assert state["disabled"] is False and NEW_CLAUDE in state["supported_models"]
    next_result = await call_api(stream)
    assert isinstance(next_result, list) if stream else next_result.status_code == 200
    assert [token for token, _ in env.upstream.generated] == ["first", "first"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [401, 403, 404, 418])
async def test_default_or_custom_disable_and_switch(env, stream, status):
    first, _ = await env.add("first", [NEW_CLAUDE])
    await env.add("second", [NEW_CLAUDE])
    config._config_cache.pop("auto_ban_error_codes", None)
    config._config_cache.pop("retry_error_codes", None)
    config._config_cache.update(retry_429_enabled=True, retry_429_max_retries=1)
    if status not in (401, 403):
        config._config_cache["upstream_error_rules"] = [
            {"stage": "generation", "status": status, "action": "disable_and_switch"},
        ]
    env.upstream.outcomes["first"] = [(status, NOT_FOUND_ERROR if status == 404 else "upstream error")]
    result = await call_api(stream)
    assert isinstance(result, list) if stream else result.status_code == 200
    assert (await env.db.get_credential_state(first))["disabled"] is True
    assert await env.db.get_disabled_model_ids(first) == set()
    assert [token for token, _ in env.upstream.generated] == ["first", "second"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("message", [
    "Invalid thought_signature for model.",
    "Requested model not found.",
    "Function call not found for requested model.",
])
async def test_400_returns_original_error_when_retry_is_disabled(env, stream, message):
    email, _ = await env.add("token", [NEW_CLAUDE])
    env.upstream.outcomes["token"] = [(400, message)]
    result = await call_api(stream)
    assert result.status_code == 400
    assert len(env.upstream.generated) == 1
    assert (await env.db.get_credential_state(email))["models_checked_at"] is not None
    assert await env.db.get_disabled_model_ids(email) == set()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("succeed", [False, True])
async def test_existing_service_error_retry_budget_remains_bounded(env, stream, succeed):
    await env.add("token", [NEW_CLAUDE])
    config._config_cache.update({"retry_429_enabled": True, "retry_429_max_retries": 2})
    env.upstream.outcomes["token"] = [
        (503, "unavailable"), (503, "unavailable"),
        (200, "ok") if succeed else (503, "unavailable"),
    ]
    result = await call_api(stream)
    if succeed:
        assert isinstance(result, list) if stream else result.status_code == 200
    else:
        assert result.status_code == 503
    assert len(env.upstream.generated) == 3


async def test_export_import_reuses_token_and_preserves_models_and_model_disables(env, monkeypatch):
    email, data = await env.add("token", [NEW_CLAUDE, GEMINI4, FLASH])
    await manager.get_credential_model_ids(email, data)
    await env.db.disable_credential_model(email, NEW_CLAUDE)
    before_state = await env.db.get_credential_state(email)
    refresh = AsyncMock(side_effect=AssertionError("未过期的导入 access_token 应直接复用"))
    monkeypatch.setattr(panel.Credentials, "refresh", refresh)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=panel_app()), base_url="http://panel.test"
    ) as client:
        response = await client.get(f"/creds/export/{email}")
    assert response.status_code == 200
    exported = response.json()
    assert exported == {
        "email": email,
        "refresh_token": data["refresh_token"],
        "access_token": data["access_token"],
        "expiry": data["expiry"],
        "tier": data["tier"],
        "project_id": data["project_id"],
        "supported_models": sorted([NEW_CLAUDE, GEMINI4, FLASH]),
        "models_checked_at": before_state["models_checked_at"],
    }

    result = await panel._import_single_credential(exported)
    assert result["status"] == "success"
    refresh.assert_not_awaited()
    assert (await env.db.get_credential_state(email))["models_checked_at"] == before_state["models_checked_at"]
    stored = await env.db.get_credential(email)
    assert stored["access_token"] == data["access_token"]
    assert stored["expiry"] == data["expiry"]
    after_state = await env.db.get_credential_state(email)
    assert after_state["supported_models"] == before_state["supported_models"]
    assert await env.db.get_disabled_model_ids(email) == {NEW_CLAUDE}
    assert len(env.upstream.probes) == 1 and not env.upstream.generated


@pytest.mark.parametrize("mode", ["random", "cache", "sticky"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model", [FLASH, OLD_CLAUDE])
async def test_shared_models_preserve_selection_and_affinity_across_model_capabilities(
    env, monkeypatch, mode, stream, model
):
    primary, _ = await env.add("primary", [NEW_CLAUDE, FLASH, OLD_CLAUDE], tier="free")
    await env.add("alternative", [OLD_CLAUDE, FLASH], tier="ultra")
    config._config_cache["credential_select_mode"] = mode
    monkeypatch.setattr(storage.random, "choice", lambda candidates: candidates[0])
    body = request_body(model)
    key = api._derive_session_key(model, body)
    manager._sticky_email = primary
    await session_cache.set_session_binding(key, primary)

    for _ in range(2):
        result = await call_api(stream, body)
        assert isinstance(result, list) if stream else result.status_code == 200
    assert [token for token, _ in env.upstream.generated] == ["primary", "primary"]
    assert [probe[1] for probe in env.upstream.probes] == ["primary"]
    if mode == "cache":
        assert await session_cache.get_session_binding(key) == primary
    elif mode == "sticky":
        assert manager._sticky_email == primary


@pytest.mark.parametrize("mode", ["random", "cache", "sticky"])
@pytest.mark.parametrize("reason", ["disabled", "cooldown", "unsupported", "expired"])
async def test_ineligible_bound_account_switches_to_matching_alternative(env, monkeypatch, mode, reason):
    first, data = await env.add("first", [OLD_CLAUDE] if reason == "unsupported" else [OLD_CLAUDE, FLASH])
    alternative, alternative_data = await env.add("alternative", [NEW_CLAUDE, FLASH])
    await manager.get_credential_model_ids(first, data)
    await manager.get_credential_model_ids(alternative, alternative_data)
    if reason == "disabled":
        await env.db.update_credential_state(first, {"disabled": True})
    elif reason == "cooldown":
        await env.db.set_model_cooldown(first, FLASH, time.time() + 3600)
    elif reason == "expired":
        data["expiry"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        await env.db.store_credential(first, data)
        monkeypatch.setattr(manager, "refresh_token", AsyncMock(return_value=None))
    config._config_cache["credential_select_mode"] = mode
    monkeypatch.setattr(storage.random, "choice", lambda candidates: candidates[0])
    manager._sticky_email = first
    await session_cache.set_session_binding("session", first)
    assert (await manager.get_valid_credential(FLASH, "session"))[0] == alternative


@pytest.mark.parametrize("mode", ["random", "cache", "sticky"])
async def test_shared_model_affinity_respects_exclusions(env, monkeypatch, mode):
    primary, primary_data = await env.add("primary", [NEW_CLAUDE, FLASH])
    first, first_data = await env.add("first", [OLD_CLAUDE, FLASH])
    second, second_data = await env.add("second", [OLD_CLAUDE, FLASH])
    for email, data in ((primary, primary_data), (first, first_data), (second, second_data)):
        await manager.get_credential_model_ids(email, data)
    config._config_cache["credential_select_mode"] = mode
    monkeypatch.setattr(manager.random, "shuffle", lambda candidates: candidates.reverse())
    manager._sticky_email = second
    await session_cache.set_session_binding("session", second)
    assert (await manager.get_valid_credential(FLASH, "session"))[0] == second
    excluded = {second}
    assert (await manager.get_valid_credential(FLASH, "session", excluded))[0] == first
    assert excluded == {second}


async def test_known_matching_models_are_selected_before_probing_unknown_accounts(env, monkeypatch):
    await env.add("unknown", [NEW_CLAUDE, FLASH])
    known, data = await env.add("known", [OLD_CLAUDE, FLASH])
    await manager.get_credential_model_ids(known, data)
    monkeypatch.setattr(storage.random, "choice", lambda candidates: candidates[0])
    assert (await manager.get_valid_credential(FLASH))[0] == known
    assert [probe[1] for probe in env.upstream.probes] == ["known"]




@pytest.mark.parametrize("value", ["true", "false"])
async def test_removed_priority_settings_do_not_override_model_selection(env, monkeypatch, value):
    primary, _ = await env.add("primary", [NEW_CLAUDE, FLASH])
    await env.add("alternative", [OLD_CLAUDE, FLASH])
    config._config_cache["free_account_priority_enabled"] = True
    monkeypatch.setenv("FREE_ACCOUNT_PRIORITY_ENABLED", value)
    monkeypatch.setattr(storage.random, "choice", lambda candidates: candidates[0])
    assert (await manager.get_valid_credential(FLASH))[0] == primary


async def test_removed_priority_setting_is_not_advertised_or_saved(env, monkeypatch):
    monkeypatch.setattr(config_panel, "get_database", AsyncMock(return_value=env.db))
    monkeypatch.setattr(config, "get_database", AsyncMock(return_value=env.db))
    monkeypatch.setenv("FREE_ACCOUNT_PRIORITY_ENABLED", "true")
    app = panel_app()
    app.include_router(config_panel.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://panel.test") as client:
        current = (await client.get("/config/get")).json()
        assert "free_account_priority_enabled" not in current["config"]
        assert "free_account_priority_enabled" not in current["env_locked"]
        response = await client.post("/config/save", json={"config": {
            "free_account_priority_enabled": False, "credential_select_mode": "sticky",
        }})
        assert response.status_code == 200
        assert "free_account_priority_enabled" not in response.json()["saved_config"]
        assert "free_account_priority_enabled" not in await env.db.get_all_config()
        assert await config.get_credential_select_mode() == "sticky"
        assert "free_account_priority_enabled" not in (await client.get("/config/get")).json()["config"]


async def test_original_project_verification_refreshes_models_and_preserves_permanent_bans(env, monkeypatch):
    email, data = await env.add("free", [OLD_CLAUDE, FLASH])
    await manager.get_credential_model_ids(email, data)
    before = await env.db.get_credential_state(email)
    await env.db.update_credential_state(email, {"disabled": True, "error_codes": [403]})
    await env.db.disable_credential_model(email, FLASH)
    monkeypatch.setattr(panel.Credentials, "refresh_if_needed", AsyncMock(return_value=False))
    monkeypatch.setattr(panel, "fetch_project_id_and_tier", AsyncMock(return_value=("verified-project", "ultra")))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=panel_app()), base_url="http://panel.test") as client:
        response = await client.post(f"/creds/verify-project/{email}")
    assert response.status_code == 200 and response.json()["success"] is True
    after = await env.db.get_credential_state(email)
    assert after["disabled"] is False and after["error_codes"] == []
    assert after["project_id"] == "verified-project" and after["tier"] == "ultra"
    assert after["supported_models"] == sorted([OLD_CLAUDE, FLASH])
    assert after["models_checked_at"] >= before["models_checked_at"]
    assert await env.db.get_disabled_model_ids(email) == {FLASH}
    assert not env.upstream.generated


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", ["random", "cache", "sticky"])
@pytest.mark.parametrize("status", [400, 403])
async def test_rejected_request_retries_with_another_credential_without_auto_ban(
    env, monkeypatch, stream, mode, status
):
    first, _ = await env.add("first", [NEW_CLAUDE])
    await env.add("second", [NEW_CLAUDE])
    config._config_cache.update({
        "credential_select_mode": mode, "retry_429_enabled": True,
        "retry_429_max_retries": 2, "auto_ban_enabled": False,
    })
    monkeypatch.setattr(storage.random, "choice", lambda candidates: candidates[0])
    body = request_body()
    manager._sticky_email = first
    await session_cache.set_session_binding(api._derive_session_key(NEW_CLAUDE, body), first)
    env.upstream.outcomes["first"] = [(status, "Request rejected by upstream")]
    result = await call_api(stream, body)
    assert isinstance(result, list) if stream else result.status_code == 200
    assert [token for token, _ in env.upstream.generated] == ["first", "second"]
    assert [payload["project"] for _, payload in env.upstream.generated] == ["project-first", "project-second"]
    assert (await env.db.get_credential_state(first))["disabled"] is False
    assert await env.db.get_disabled_model_ids(first) == set()
    assert api.record_usage_log.await_count == 2


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("succeed", [False, True])
async def test_400_retry_is_bounded_and_can_reuse_the_only_available_credential(env, stream, succeed):
    email, _ = await env.add("token", [NEW_CLAUDE])
    config._config_cache.update({
        "retry_429_enabled": True, "retry_429_max_retries": 2,
        "auto_ban_error_codes": [403],
    })
    env.upstream.outcomes["token"] = [(400, "bad request")] * 2 + [
        (200, "ok") if succeed else (400, "final error"),
    ]
    result = await call_api(stream)
    if succeed:
        assert isinstance(result, list) if stream else result.status_code == 200
    else:
        assert result.status_code == 400
        assert json.loads(result.body)["error"]["message"] == "final error"
    assert len(env.upstream.generated) == 3
    assert api.record_usage_log.await_count == 3
    assert (await env.db.get_credential_state(email))["disabled"] is False
    assert await env.db.get_disabled_model_ids(email) == set()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [400, 403])
async def test_rejected_request_keeps_configured_auto_ban_and_original_error(env, stream, status):
    email, _ = await env.add("token", [NEW_CLAUDE])
    config._config_cache.update({
        "retry_429_enabled": True, "retry_429_max_retries": 2,
        "auto_ban_enabled": True, "auto_ban_error_codes": [status],
    })
    env.upstream.outcomes["token"] = [(status, "credential rejected")]
    result = await call_api(stream)
    assert result.status_code == status
    assert (await env.db.get_credential_state(email))["disabled"] is True
    assert len(env.upstream.generated) == 1
    assert await env.db.get_disabled_model_ids(email) == set()


@pytest.mark.parametrize("stream", [False, True])
async def test_400_retry_switches_to_another_credential_supporting_same_model(env, monkeypatch, stream):
    free, _ = await env.add("free", [OLD_CLAUDE, FLASH])
    await env.add("modern", [NEW_CLAUDE, FLASH])
    config._config_cache.update({
        "retry_429_enabled": True,
        "retry_429_max_retries": 1, "auto_ban_error_codes": [403],
    })
    monkeypatch.setattr(storage.random, "choice", lambda candidates: candidates[0])
    env.upstream.outcomes["free"] = [(400, "invalid thought signature")]
    result = await call_api(stream, request_body(FLASH))
    assert isinstance(result, list) if stream else result.status_code == 200
    assert [token for token, _ in env.upstream.generated] == ["free", "modern"]
    assert await env.db.get_disabled_model_ids(free) == set()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [401, 408, 500, 502, 504])
async def test_custom_retry_codes_drive_both_request_paths(env, monkeypatch, stream, status):
    first, _ = await env.add("first", [NEW_CLAUDE])
    await env.add("second", [NEW_CLAUDE])
    config._config_cache.update({
        "credential_select_mode": "sticky", "retry_429_enabled": True,
        "retry_429_max_retries": 1, "retry_error_codes": [status], "auto_ban_enabled": False,
    })
    manager._sticky_email = first
    monkeypatch.setattr(storage.random, "choice", lambda candidates: candidates[0])
    env.upstream.outcomes["first"] = [(status, "temporary failure")]
    result = await call_api(stream)
    assert isinstance(result, list) if stream else result.status_code == 200
    assert [token for token, _ in env.upstream.generated] == ["first", "second"]
    assert (await env.db.get_credential_state(first))["disabled"] is False
    assert api.record_usage_log.await_count == 2


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [400, 403, 500, 502])
async def test_unlisted_http_errors_are_returned_without_retry(env, stream, status):
    await env.add("token", [NEW_CLAUDE])
    config._config_cache.update({
        "retry_429_enabled": True, "retry_429_max_retries": 2,
        "retry_error_codes": [429], "auto_ban_enabled": False,
    })
    env.upstream.outcomes["token"] = [(status, "original error")]
    result = await call_api(stream)
    assert result.status_code == status
    assert json.loads(result.body)["error"]["message"] == "original error"
    assert len(env.upstream.generated) == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("retry_codes", [[429], [401]])
async def test_custom_auto_ban_does_not_override_retry_codes(env, monkeypatch, stream, retry_codes):
    first, _ = await env.add("first", [NEW_CLAUDE])
    await env.add("second", [NEW_CLAUDE])
    config._config_cache.update({
        "retry_429_enabled": True, "retry_429_max_retries": 2,
        "retry_error_codes": retry_codes, "auto_ban_enabled": True,
        "auto_ban_error_codes": [401],
    })
    monkeypatch.setattr(storage.random, "choice", lambda candidates: candidates[0])
    env.upstream.outcomes["first"] = [(401, "unauthorized")]
    result = await call_api(stream)
    assert (await env.db.get_credential_state(first))["disabled"] is True
    if 401 in retry_codes:
        assert isinstance(result, list) if stream else result.status_code == 200
        assert [token for token, _ in env.upstream.generated] == ["first", "second"]
    else:
        assert result.status_code == 401
        assert [token for token, _ in env.upstream.generated] == ["first"]


@pytest.mark.parametrize("stream", [False, True])
async def test_retry_switch_blocks_custom_codes_even_with_nonzero_limit(env, stream):
    await env.add("token", [NEW_CLAUDE])
    config._config_cache.update({
        "retry_429_enabled": False, "retry_429_max_retries": 2,
        "retry_error_codes": [502], "auto_ban_enabled": False,
    })
    env.upstream.outcomes["token"] = [(502, "bad gateway")]
    result = await call_api(stream)
    assert result.status_code == 502 and len(env.upstream.generated) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_retry_error_interval_is_applied_once_per_attempt(env, monkeypatch, stream):
    await env.add("token", [NEW_CLAUDE])
    config._config_cache.update({
        "retry_429_enabled": True, "retry_429_max_retries": 1,
        "retry_429_interval": 0.25, "retry_error_codes": [503], "auto_ban_enabled": False,
    })
    original_sleep = asyncio.sleep
    delays = []

    async def sleep_without_delay(delay):
        delays.append(delay)
        await original_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep_without_delay)
    env.upstream.outcomes["token"] = [(503, "unavailable")]
    result = await call_api(stream)
    assert isinstance(result, list) if stream else result.status_code == 200
    assert delays.count(0.25) == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("kind", ["empty", "exception"])
@pytest.mark.parametrize("codes", [[], [500]])
async def test_empty_responses_and_connection_errors_obey_retry_codes(
    env, monkeypatch, stream, kind, codes
):
    await env.add("token", [NEW_CLAUDE])
    config._config_cache.update({
        "retry_429_enabled": True, "retry_429_max_retries": 1,
        "retry_error_codes": codes, "auto_ban_enabled": False,
    })
    calls = 0
    success = {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}

    async def post(url, json=None, headers=None, **kwargs):
        nonlocal calls
        if url.endswith(":fetchAvailableModels"):
            return await env.upstream.post(url, json=json, headers=headers, **kwargs)
        calls += 1
        if calls == 1:
            if kind == "exception":
                raise RuntimeError("connection interrupted")
            return httpx.Response(200, content=b"")
        return httpx.Response(200, json=success)

    async def stream_post(url, body, native=False, headers=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            if kind == "exception":
                raise RuntimeError("connection interrupted")
            return
        yield f"data: {json.dumps(success)}"

    monkeypatch.setattr(api, "post_async", post)
    monkeypatch.setattr(api, "stream_post_async", stream_post)
    result = await call_api(stream)
    if 500 in codes:
        assert isinstance(result, list) if stream else result.status_code == 200
        assert calls == 2
    else:
        assert result.status_code == 500 and calls == 1


async def test_interrupted_stream_does_not_replay_already_emitted_content(env, monkeypatch):
    await env.add("token", [NEW_CLAUDE])
    config._config_cache.update({
        "retry_429_enabled": True, "retry_429_max_retries": 2,
        "retry_error_codes": [500], "auto_ban_enabled": False,
    })
    calls = 0
    first_chunk = 'data: {"candidates":[{"content":{"parts":[{"text":"first"}]}}]}'

    async def interrupted(url, body, native=False, headers=None):
        nonlocal calls
        calls += 1
        yield first_chunk
        raise RuntimeError("stream interrupted")

    monkeypatch.setattr(api, "stream_post_async", interrupted)
    chunks = [chunk async for chunk in api.stream_request(request_body())]
    assert calls == 1 and chunks[0] == first_chunk
    assert len(chunks) == 2 and chunks[1].status_code == 500
