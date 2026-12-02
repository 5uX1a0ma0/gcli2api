"""429 冷却解析、持久化和原模型换账号的离线回归测试。"""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.utils import format_datetime

import httpx
import pytest
from fastapi import Response

import config
from src.api import utils as api_utils
from src.upstream_errors import ANTIGRAVITY_DOMAIN, ERROR_INFO, RETRY_INFO, parse_upstream_failure
from test_model_routing import (
    FLASH, NEW_CLAUDE, OLD_CLAUDE, api, call_api, env, manager, request_body,
    session_cache, storage,
)


def quota_error(*details):
    return {"error": {
        "code": 429, "message": "Quota exhausted", "status": "RESOURCE_EXHAUSTED",
        "details": list(details),
    }}


def error_info(reason="QUOTA_EXHAUSTED", domain=ANTIGRAVITY_DOMAIN, **metadata):
    return {"@type": ERROR_INFO, "reason": reason, "domain": domain, "metadata": metadata}


def retry_info(delay):
    return {"@type": RETRY_INFO, "retryDelay": delay}


@pytest.fixture
def cooldown_env(env, monkeypatch):
    # 使用真实错误记录和数据库写入；原路由夹具为其他测试替换了这部分。
    monkeypatch.setattr(api, "record_api_call_error", api_utils.record_api_call_error)
    monkeypatch.setattr(storage.random, "choice", lambda candidates: candidates[0])
    return env


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", ["random", "cache", "sticky"])
@pytest.mark.parametrize("retry_codes", [[429], []])
async def test_next_request_keeps_model_and_skips_429_account(
    cooldown_env, stream, mode, retry_codes
):
    env = cooldown_env
    first, _ = await env.add("first", [NEW_CLAUDE, FLASH])
    second, _ = await env.add("second", [NEW_CLAUDE])
    config._config_cache.update({
        "credential_select_mode": mode, "retry_error_codes": retry_codes,
        "retry_429_enabled": False, "auto_ban_enabled": False,
    })
    body = request_body()
    key = api._derive_session_key(NEW_CLAUDE, body)
    manager._sticky_email = first
    await session_cache.set_session_binding(key, first)
    env.upstream.outcomes["first"] = [(429, quota_error(error_info(quotaResetDelay="1m4.5s")))]
    started = time.time()

    result = await call_api(stream, body)
    assert result.status_code == 429
    state = await env.db.get_credential_state(first)
    until = state["model_cooldowns"].get("claude_gpt", 0)
    assert started + 64.5 <= until <= time.time() + 64.5
    assert state["disabled"] is False and state["error_codes"] == [429]
    assert await env.db.get_available_credential_by_email(first, NEW_CLAUDE) is None
    assert (await env.db.get_available_credential_by_email(first, FLASH))[0] == first

    result = await call_api(stream, body)
    assert isinstance(result, list) if stream else result.status_code == 200
    assert [token for token, _ in env.upstream.generated] == ["first", "second"]
    assert {payload["model"] for _, payload in env.upstream.generated} == {NEW_CLAUDE}
    if mode == "cache":
        assert await session_cache.get_session_binding(key) == second
    elif mode == "sticky":
        assert manager._sticky_email == second


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("replacement", [False, True])
async def test_retry_does_not_reuse_cooling_account_or_change_model(cooldown_env, stream, replacement):
    env = cooldown_env
    first, _ = await env.add("first", [NEW_CLAUDE])
    if replacement:
        await env.add("second", [NEW_CLAUDE])
    config._config_cache.pop("retry_error_codes", None)
    config._config_cache.update({
        "retry_429_enabled": True, "retry_429_max_retries": 2,
        "auto_ban_enabled": False,
    })
    error = quota_error(error_info(quotaResetDelay="2m3s"))
    env.upstream.outcomes["first"] = [(429, error)]
    result = await call_api(stream)
    if replacement:
        assert isinstance(result, list) if stream else result.status_code == 200
    else:
        assert result.status_code == 429 and json.loads(result.body) == error
    assert [token for token, _ in env.upstream.generated] == (
        ["first", "second"] if replacement else ["first"]
    )
    assert {payload["model"] for _, payload in env.upstream.generated} == {NEW_CLAUDE}
    assert (await env.db.get_credential_state(first))["model_cooldowns"]["claude_gpt"] > time.time()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [429, 503])
async def test_quota_timing_records_only_for_429_even_when_retries_disabled(cooldown_env, stream, status):
    env = cooldown_env
    email, _ = await env.add("token", [NEW_CLAUDE])
    config._config_cache.update({"retry_429_enabled": False, "retry_error_codes": [], "auto_ban_enabled": False})
    env.upstream.outcomes["token"] = [(status, quota_error(error_info(quotaResetDelay="2h3m4.5s")))]
    started = time.time()
    result = await call_api(stream)
    assert result.status_code == status
    cooldowns = (await env.db.get_credential_state(email))["model_cooldowns"]
    if status == 429:
        assert started + 7384.5 <= cooldowns["claude_gpt"] <= time.time() + 7384.5
    else:
        assert cooldowns == {}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("body", [b"", b"not JSON", b"[]"])
async def test_retry_after_header_survives_non_json_429_without_creating_cooldown(
    cooldown_env, monkeypatch, stream, body,
):
    env = cooldown_env
    email, _ = await env.add("token", [NEW_CLAUDE])
    config._config_cache.pop("retry_error_codes", None)
    config._config_cache.update({"retry_429_enabled": True, "retry_429_max_retries": 1})
    calls = []

    async def post(url, json=None, headers=None, **kwargs):
        if url.endswith(":fetchAvailableModels"):
            return await env.upstream.post(url, json=json, headers=headers, **kwargs)
        calls.append(headers["Authorization"])
        return httpx.Response(429, content=body, headers={"Retry-After": "120"})

    async def stream_post(url, body, native=False, headers=None):
        response = await post(url, headers=headers)
        yield Response(response.content, response.status_code, dict(response.headers))

    monkeypatch.setattr(api, "post_async", post)
    monkeypatch.setattr(api, "stream_post_async", stream_post)
    result = await call_api(stream)
    assert result.status_code == 429 and result.body == body
    assert result.headers["retry-after"] == "120"
    assert calls == ["Bearer token"]
    assert (await env.db.get_credential_state(email))["model_cooldowns"] == {}


@pytest.mark.parametrize("stream", [False, True])
async def test_rate_limit_retries_same_credential_without_cooldown(cooldown_env, stream):
    env = cooldown_env
    first, _ = await env.add("first", [NEW_CLAUDE])
    await env.add("second", [NEW_CLAUDE])
    config._config_cache.pop("retry_error_codes", None)
    config._config_cache.update({"retry_429_enabled": True, "retry_429_max_retries": 1})
    env.upstream.outcomes["first"] = [(429, quota_error(
        error_info("RATE_LIMIT_EXCEEDED", quotaResetDelay="5m"), retry_info("0.01s"),
    ))]
    result = await call_api(stream)
    assert isinstance(result, list) if stream else result.status_code == 200
    assert [token for token, _ in env.upstream.generated] == ["first", "first"]
    assert (await env.db.get_credential_state(first))["model_cooldowns"] == {}


@pytest.mark.parametrize("headers", [
    {"Retry-After": "120"},
    {"retry-after": format_datetime(datetime(2100, 1, 1, tzinfo=timezone.utc), usegmt=True)},
])
def test_retry_after_is_a_retry_hint_only(headers):
    failure = parse_upstream_failure("generation", 429, "invalid JSON", headers)
    assert failure.quota_reset_at is None
    if "Retry-After" in headers:
        assert failure.retry_after == 120
    else:
        assert time.time() + failure.retry_after == pytest.approx(
            datetime(2100, 1, 1, tzinfo=timezone.utc).timestamp(), abs=0.1,
        )


@pytest.mark.parametrize("key", ["quotaResetTimeStamp", "quotaResetTimestamp"])
def test_quota_timestamp_takes_priority_over_relative_delays(key):
    expected = datetime(2100, 1, 1, tzinfo=timezone.utc).timestamp()
    error = quota_error(error_info(**{key: "2100-01-01T00:00:00Z", "quotaResetDelay": "2h"}), retry_info("30s"))
    failure = parse_upstream_failure("generation", 429, error)
    assert failure.quota_reset_at == expected and failure.retry_after == 30


@pytest.mark.parametrize("timestamp", ["invalid", "2000-01-01T00:00:00Z", 123])
def test_bad_absolute_timestamp_falls_back_to_valid_relative_delay(timestamp):
    started = time.time()
    error = quota_error(error_info(quotaResetTimeStamp=timestamp, quotaResetDelay="2h3m4.5s"))
    until = parse_upstream_failure("generation", 429, error).quota_reset_at
    assert started + 7384.5 <= until <= time.time() + 7384.5


@pytest.mark.parametrize("details", [
    (None, error_info(quotaResetDelay="5m")),
    (error_info(quotaResetDelay="5m"), error_info(reason="OTHER", domain="unrelated.example")),
])
def test_unrelated_details_do_not_hide_valid_cooldown(details):
    started = time.time()
    until = parse_upstream_failure("generation", 429, quota_error(*details)).quota_reset_at
    assert started + 300 <= until <= time.time() + 300


@pytest.mark.parametrize("details", [
    (error_info(quotaResetDelay="bad"), retry_info("300s")),
    (error_info(quotaResetDelay="99999999999999999999s"), retry_info("300s")),
    ({"@type": ERROR_INFO, "metadata": None}, retry_info("300s")),
    (error_info(quotaResetDelay="5m"), error_info(reason="OTHER"), retry_info("300s")),
    (error_info(domain="unrelated.example", quotaResetDelay="5m"), retry_info("300s")),
])
def test_retry_info_does_not_replace_missing_or_ambiguous_quota_timing(details):
    failure = parse_upstream_failure("generation", 429, quota_error(*details))
    assert failure.quota_reset_at is None and failure.retry_after == 300


@pytest.mark.parametrize("delay", ["-10s", "junk5m", "0s", [], None])
def test_invalid_durations_are_not_used_as_cooldowns(delay):
    failure = parse_upstream_failure("generation", 429, quota_error(error_info(quotaResetDelay=delay), retry_info(delay)))
    assert failure.quota_reset_at is None and failure.retry_after is None


@pytest.mark.parametrize("header", [
    "invalid", "-1", "0", "NaN", "Infinity", "1e100", "Sat, 01 Jan 2000 00:00:00 GMT",
])
def test_invalid_retry_after_is_ignored(header):
    failure = parse_upstream_failure("generation", 429, "{}", headers={"Retry-After": header})
    assert failure.quota_reset_at is None and failure.retry_after is None


async def test_503_without_timing_does_not_get_fallback_cooldown(cooldown_env):
    env = cooldown_env
    email, _ = await env.add("token", [NEW_CLAUDE])
    env.upstream.outcomes["token"] = [(503, "Unavailable")]
    assert (await call_api(False)).status_code == 503
    assert (await env.db.get_credential_state(email))["model_cooldowns"] == {}


@pytest.mark.parametrize("model", [NEW_CLAUDE, OLD_CLAUDE, FLASH])
async def test_late_success_does_not_clear_active_429_cooldown(cooldown_env, model):
    env = cooldown_env
    email, _ = await env.add("token", [NEW_CLAUDE, OLD_CLAUDE, FLASH])
    until = time.time() + 3600
    await manager.record_api_call_result(email, False, 429, until, NEW_CLAUDE)
    await env.db.record_success(email, model)
    assert (await env.db.get_credential_state(email))["model_cooldowns"] == {"claude_gpt": until}
    assert await env.db.get_available_credential_by_email(email, NEW_CLAUDE) is None


async def test_shorter_cooldown_does_not_replace_existing_quota_reset(cooldown_env):
    env = cooldown_env
    email, _ = await env.add("token", [NEW_CLAUDE])
    until = time.time() + 86400
    await manager.record_api_call_result(email, False, 429, until, NEW_CLAUDE)
    await manager.record_api_call_result(email, False, 429, time.time() + 60, NEW_CLAUDE)
    assert (await env.db.get_credential_state(email))["model_cooldowns"] == {"claude_gpt": until}


async def test_reimported_credential_ignores_late_generation_results(cooldown_env):
    env = cooldown_env
    email, _ = await env.add("token", [NEW_CLAUDE])
    previous = await env.db.get_credential(email, with_identity=True)
    await env.db.store_credential(email, previous)
    await env.db.update_credential_state(email, {"error_codes": [403]})

    await manager.record_api_call_result(email, False, 429, time.time() + 300, NEW_CLAUDE,
                                         previous_credential=previous)
    await env.db.record_success(email, NEW_CLAUDE, previous_credential=previous)

    state = await env.db.get_credential_state(email)
    assert state["error_codes"] == [403]
    assert state["model_cooldowns"] == {}


@pytest.mark.parametrize("second_model", [FLASH, OLD_CLAUDE])
async def test_concurrent_cooldown_writes_preserve_both_families_and_longest_delay(
    cooldown_env, monkeypatch, second_model
):
    env = cooldown_env
    email, _ = await env.add("token", [NEW_CLAUDE, OLD_CLAUDE, FLASH])
    original_session = env.db.session
    read_count = 0
    both_read = asyncio.Event()

    @asynccontextmanager
    async def synchronized_session():
        async with original_session() as session:
            original_scalar = session.scalar

            async def scalar(statement):
                nonlocal read_count
                result = await original_scalar(statement)
                read_count += 1
                if read_count <= 2:
                    if read_count == 2:
                        both_read.set()
                    await both_read.wait()
                return result

            session.scalar = scalar
            yield session

    monkeypatch.setattr(env.db, "session", synchronized_session)
    until = time.time() + 3600
    results = await asyncio.wait_for(asyncio.gather(
        env.db.set_model_cooldown(email, NEW_CLAUDE, until),
        env.db.set_model_cooldown(email, second_model, until + 3600),
    ), timeout=5)
    assert results == [True, True]
    cooldowns = (await env.db.get_credential_state(email))["model_cooldowns"]
    assert cooldowns == (
        {"claude_gpt": until, "gemini": until + 3600} if second_model == FLASH
        else {"claude_gpt": until + 3600}
    )


async def test_expired_cooldown_cleanup_cannot_overwrite_concurrent_429(cooldown_env, monkeypatch):
    env = cooldown_env
    email, _ = await env.add("token", [NEW_CLAUDE])
    await env.db.set_model_cooldown(email, NEW_CLAUDE, time.time() - 1)
    original_session = env.db.session
    success_read = asyncio.Event()
    resume_success = asyncio.Event()
    paused = False

    @asynccontextmanager
    async def paused_session():
        async with original_session() as session:
            original_scalar = session.scalar

            async def scalar(statement):
                nonlocal paused
                result = await original_scalar(statement)
                if not paused:
                    paused = True
                    success_read.set()
                    await resume_success.wait()
                return result

            session.scalar = scalar
            yield session

    monkeypatch.setattr(env.db, "session", paused_session)
    task = asyncio.create_task(env.db.record_success(email, NEW_CLAUDE))
    try:
        await asyncio.wait_for(success_read.wait(), timeout=5)
        until = time.time() + 3600
        await manager.record_api_call_result(email, False, 429, until, NEW_CLAUDE)
    finally:
        resume_success.set()
        await asyncio.wait_for(task, timeout=5)
    state = await env.db.get_credential_state(email)
    assert state["model_cooldowns"] == {"claude_gpt": until}
    assert state["error_codes"] == [429]


async def test_success_cleans_expired_cooldown_and_account_becomes_available(cooldown_env):
    env = cooldown_env
    email, _ = await env.add("token", [NEW_CLAUDE])
    await env.db.set_model_cooldown(email, NEW_CLAUDE, time.time() - 1)
    await env.db.record_success(email, NEW_CLAUDE)
    assert (await env.db.get_credential_state(email))["model_cooldowns"] == {}
    assert (await env.db.get_available_credential_by_email(email, NEW_CLAUDE))[0] == email


async def test_429_after_stream_content_sets_cooldown_without_replaying(cooldown_env, monkeypatch):
    env = cooldown_env
    email, _ = await env.add("token", [NEW_CLAUDE])
    config._config_cache.update({
        "retry_429_enabled": True, "retry_429_max_retries": 2,
        "retry_error_codes": [429], "auto_ban_enabled": False,
    })
    first_chunk = 'data: {"candidates":[{"content":{"parts":[{"text":"partial"}]}}]}'
    calls = []

    async def interrupted(url, body, native=False, headers=None):
        calls.append(body)
        yield first_chunk
        yield Response(json.dumps(quota_error(error_info(quotaResetDelay="1m"))), 429)

    monkeypatch.setattr(api, "stream_post_async", interrupted)
    chunks = [chunk async for chunk in api.stream_request(request_body())]
    assert len(calls) == 1 and chunks[0] == first_chunk and chunks[1].status_code == 429
    assert (await env.db.get_credential_state(email))["model_cooldowns"]["claude_gpt"] > time.time()
