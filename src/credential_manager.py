"""
凭证管理
以 email 为唯一键管理 Antigravity 凭证：负载均衡选取、自动 token 刷新、错误记录与模型级冷却。

全部函数直接使用全局数据库单例（get_database），无实例状态；
进程内仅保存 sticky 指针；模型能力与刷新状态统一读取数据库。
"""

import asyncio
import math
import random
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from log import log

from config import (
    get_antigravity_api_url,
    get_credential_select_mode,
    get_prefer_fewer_models,
    get_retry_429_enabled,
    get_retry_429_interval,
    get_upstream_max_retries,
)
from src import session_cache
from src.converter.antigravity_fix import resolve_profile
from src.google_oauth_api import Credentials, TokenError
from src.storage.database import CREDENTIAL_IDENTITY_KEY, get_database
from src.upstream_errors import ErrorAction, ErrorPolicy, UpstreamFailure

# sticky 模式的当前粘性凭证（进程内指针；重置函数供测试使用）
_sticky_email: Optional[str] = None

MODEL_PROBE_LIMIT = 2
MODEL_PROBE_TIMEOUT = 15.0
oauth_refresh_policy: ContextVar[ErrorPolicy | None] = ContextVar("oauth_refresh_policy", default=None)


@dataclass
class _OAuthProbe:
    deadline: float
    terminal_failure: UpstreamFailure | None = None
    should_switch: bool = False


_oauth_probe: ContextVar[_OAuthProbe | None] = ContextVar("oauth_probe", default=None)


class CredentialSelection:
    """One generation request's routing snapshot and shared discovery budget."""

    def __init__(self, model_name: str | None, api_url: str, *, policy: ErrorPolicy | None = None):
        self.model_name = model_name
        self.api_url = api_url
        self.policy = policy
        self.snapshot: tuple[list[str], list[str]] | None = None
        self.rejected: set[str] = set()
        self.probed: set[str] = set()
        self.probe_deadline: float | None = None
        self.terminal_oauth_failure: UpstreamFailure | None = None
        self.terminal_discovery_failure: UpstreamFailure | None = None

    async def candidates(self, database) -> tuple[list[str], list[str]]:
        if self.snapshot is None:
            known, unknown = await database.get_model_candidate_snapshot(self.model_name or "", self.api_url)
            known_emails = [email for email, _ in known]
            random.shuffle(known_emails)
            random.shuffle(unknown)
            if self.model_name and await get_prefer_fewer_models():
                counts = dict(known)
                # Stable sorting keeps the shuffled order for equal counts.
                known_emails.sort(key=counts.__getitem__)
            self.snapshot = (known_emails, unknown)
        return self.snapshot

    def refresh_deadline(self) -> float:
        now = asyncio.get_running_loop().time()
        if self.probe_deadline is None:
            self.probe_deadline = now + MODEL_PROBE_TIMEOUT
        return self.probe_deadline

    def reserve_probe(self, email: str) -> float | None:
        deadline = self.refresh_deadline()
        if email in self.probed or len(self.probed) >= MODEL_PROBE_LIMIT or asyncio.get_running_loop().time() >= deadline:
            return None
        self.probed.add(email)
        return self.probe_deadline

    @property
    def terminal_failure(self) -> UpstreamFailure | None:
        return self.terminal_oauth_failure or self.terminal_discovery_failure


async def get_credential_model_ids(
    email: str, credential_data: Dict[str, Any], api_url: Optional[str] = None
) -> Optional[frozenset[str]]:
    """通过统一刷新入口补查未知能力，再读取数据库的有效模型。"""
    # API 模块导入凭证管理，存在循环依赖，延迟导入。
    from src.api.antigravity import refresh_credential_models
    await refresh_credential_models(email, credential_data, force=False, api_url=api_url)
    database = await get_database()
    info = await database.get_credential_models_info(email, api_url)
    models = info["supported_models"] if info else None
    return frozenset(models) if models is not None else None


async def get_available_model_ids() -> frozenset[str]:
    """刷新所有需要更新的启用凭证，再从数据库读取完整并集。"""
    # API 模块导入凭证管理，存在循环依赖，延迟导入。
    from src.api.antigravity import refresh_credential_models
    database = await get_database()
    _, pending = await database.get_enabled_credentials_models_info()
    await asyncio.gather(*(refresh_credential_models(email, force=False) for email in pending))
    models, _ = await database.get_enabled_credentials_models_info()
    return frozenset(models)


def _reset_sticky() -> None:
    """清除粘性凭证指针（测试用）"""
    global _sticky_email
    _sticky_email = None


# ====================== 凭证选取 ======================

async def get_valid_credential(
    model_name: Optional[str] = None,
    session_key: Optional[str] = None,
    excluded_emails: Optional[set[str]] = None,
    exclude_emails: Optional[set[str]] = None,
    *,
    selection: CredentialSelection | None = None,
    preferred_email: str | None = None,
    only_preferred: bool = False,
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Prefer positively verified candidates; unknown capability must be verified before use."""
    database = await get_database()
    if selection is None:
        canonical = resolve_profile(model_name).upstream if model_name else None
        selection = CredentialSelection(canonical, await get_antigravity_api_url())
    if selection.terminal_failure is not None:
        return None
    excluded = set(excluded_emails or ()) | set(exclude_emails or ())
    if only_preferred:
        if not preferred_email or preferred_email in excluded:
            return None
        data, _ = await _check_candidate(database, selection, preferred_email, allow_probe=True)
        return (preferred_email, data) if data is not None else None

    mode = await get_credential_select_mode()
    affinity = None
    if mode == "cache" and session_key:
        affinity = await session_cache.get_session_binding(session_key)
    elif mode == "sticky":
        affinity = _sticky_email
    priorities = [email for email in (preferred_email, affinity) if email]
    known, unknown = await selection.candidates(database)
    deferred = []
    known_set = set(known)
    for allow_probe in (False, True):
        if allow_probe:
            pool = [*sorted(deferred, key=lambda email: email not in known_set), *unknown]
        else:
            pool = [*priorities, *known]
        for email in dict.fromkeys(pool):
            if email in excluded or email in selection.rejected:
                continue
            data, needs_probe = await _check_candidate(database, selection, email, allow_probe=allow_probe)
            if selection.terminal_failure is not None:
                return None
            if data is not None:
                # A request-local exclusion must not replace the saved affinity.
                if affinity not in excluded:
                    await _after_picked(mode, email, session_key)
                return email, data
            if needs_probe and not allow_probe:
                deferred.append(email)
            else:
                selection.rejected.add(email)
    log.debug(f"没有验证可用的凭证 (model_name={selection.model_name})")
    return None


async def _check_candidate(database, selection: CredentialSelection, email: str, *, allow_probe: bool):
    model_name, api_url = selection.model_name, selection.api_url
    current = await database.get_model_candidate_by_email(email, model_name, api_url)
    if current is None or current[1] is False:
        return None, False
    data, support = current
    if support is True and not await should_refresh_token(data):
        return data, False
    if not allow_probe:
        return None, True

    # 已知支持的凭证只需更新令牌，不占用未知凭证的模型探测名额。
    deadline = selection.refresh_deadline() if support is True else selection.reserve_probe(email)
    if deadline is None or asyncio.get_running_loop().time() >= deadline:
        return None, True
    probe = _OAuthProbe(deadline)
    probe_token = _oauth_probe.set(probe)
    discovery_failed = False

    def on_discovery_failure(failure: UpstreamFailure, action: ErrorAction) -> None:
        nonlocal discovery_failed
        discovery_failed = True
        if action.retry != "switch":
            selection.terminal_discovery_failure = failure

    try:
        async with asyncio.timeout_at(deadline):
            if model_name:
                # API 模块导入凭证管理，存在循环依赖，延迟导入。
                from src.api.antigravity import refresh_credential_models
                options = {"policy": selection.policy} if selection.policy is not None else {}
                await refresh_credential_models(email, data, force=False, api_url=api_url,
                                                probe_deadline=deadline,
                                                on_failure=on_discovery_failure if support is None else None,
                                                **options)
            else:
                policy_token = oauth_refresh_policy.set(selection.policy)
                try:
                    await refresh_token(data, email)
                finally:
                    oauth_refresh_policy.reset(policy_token)
    except TimeoutError:
        log.debug(f"凭证探测超出共享时限: {email}")
        if support is None:
            return None, False
    finally:
        selection.terminal_oauth_failure = probe.terminal_failure
        _oauth_probe.reset(probe_token)
    if discovery_failed or probe.should_switch or probe.terminal_failure is not None:
        return None, False
    # 补查超时也可沿用已验证能力，但令牌必须已成功刷新且凭证仍可用。
    current = await database.get_model_candidate_by_email(email, model_name, api_url)
    if current and current[1] is True and not await should_refresh_token(current[0]):
        return current[0], False
    return None, False


async def _after_picked(mode: str, email: str, session_key: Optional[str]) -> None:
    """凭证选取成功后的模式相关处理"""
    global _sticky_email
    try:
        if mode == "cache" and session_key:
            await session_cache.set_session_binding(session_key, email)
        elif mode == "sticky":
            _sticky_email = email
    except Exception as e:
        log.debug(f"记录凭证亲和失败（不影响请求）: {e}")


# ====================== 凭证增删改 ======================

async def add_credential(email: str, credential_data: Dict[str, Any]):
    """新增或更新凭证（同 email 覆盖，自动去重）"""
    database = await get_database()
    await database.store_credential(email, credential_data)
    log.info(f"Credential added/updated: {email}")


async def remove_credential(email: str) -> bool:
    """删除凭证"""
    database = await get_database()
    try:
        await database.delete_credential(email)
        log.info(f"Credential removed: {email}")
        return True
    except Exception as e:
        log.error(f"Error removing credential {email}: {e}")
        return False


async def update_credential_state(email: str, state_updates: Dict[str, Any]) -> bool:
    """更新凭证状态字段（disabled/error_codes/tier/project_id 等）"""
    database = await get_database()
    try:
        success = await database.update_credential_state(email, state_updates)
        if not success:
            log.warning(f"Failed to update credential state: {email}")
        return success
    except Exception as e:
        log.error(f"Error updating credential state {email}: {e}")
        return False


async def set_cred_disabled(email: str, disabled: bool):
    """设置凭证的启用/禁用状态"""
    success = await update_credential_state(email, {"disabled": disabled})
    if success:
        log.info(f"Credential {'disabled' if disabled else 'enabled'}: {email}")
    return success


# ====================== API 调用结果记录 ======================

async def record_api_call_result(
    email: str,
    success: bool,
    error_code: Optional[int] = None,
    cooldown_until: Optional[float] = None,
    model_name: Optional[str] = None,
    error_message: Optional[str] = None,
    *, previous_credential: Optional[Dict[str, Any]] = None,
):
    """
    记录 API 调用结果：
    - 成功：清除错误状态与该模型已过期的冷却（fire-and-forget）
    - 失败：记录错误码/错误信息，必要时设置模型级冷却
    """
    database = await get_database()
    try:
        if success:
            asyncio.create_task(database.record_success(email, model_name=model_name,
                                                        previous_credential=previous_credential))
        elif error_code:
            error_messages = {}
            if error_message:
                error_messages[str(error_code)] = error_message

            if not await database.update_credential_state(email, {
                "error_codes": [error_code],
                "error_messages": error_messages,
            }, previous_credential=previous_credential):
                return

            if (error_code == 429 and model_name and cooldown_until is not None
                    and math.isfinite(cooldown_until) and cooldown_until > time.time()):
                if not await database.set_model_cooldown(email, model_name, cooldown_until,
                                                         previous_credential=previous_credential):
                    return
                log.info(
                    f"设置模型级冷却: {email}, model={model_name}, "
                    f"冷却至: {datetime.fromtimestamp(cooldown_until, timezone.utc).isoformat()}"
                )
    except Exception as e:
        log.error(f"Error recording API call result for {email}: {e}")


# ====================== Token 刷新 ======================

async def should_refresh_token(credential_data: Dict[str, Any]) -> bool:
    """检查 token 是否需要刷新（剩余有效期不足 5 分钟视为需要刷新）"""
    access_token = credential_data.get("access_token") or credential_data.get("token")
    if not access_token:
        return True

    expiry_str = credential_data.get("expiry")
    if not expiry_str:
        return True

    try:
        if not isinstance(expiry_str, str):
            return True
        if "+" in expiry_str:
            expiry = datetime.fromisoformat(expiry_str)
        elif expiry_str.endswith("Z"):
            expiry = datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
        else:
            expiry = datetime.fromisoformat(expiry_str)

        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)

        time_left = (expiry - datetime.now(timezone.utc)).total_seconds()
        return time_left <= 300  # 5 分钟缓冲

    except Exception as e:
        log.warning(f"解析过期时间失败: {e}，需要刷新")
        return True


async def refresh_token(
    credential_data: Dict[str, Any], email: str
) -> Optional[Dict[str, Any]]:
    """刷新 token；只按结构化 OAuth 失败的策略禁用当前凭证。"""
    database = await get_database()
    previous = dict(credential_data)
    if CREDENTIAL_IDENTITY_KEY not in previous:
        current = await database.get_credential(email, with_identity=True)
        if current is None:
            return None
        comparable = {**previous, "access_token": previous.get("access_token") or previous.get("token")}
        if any((comparable.get(field) or "") != current[field] for field in (
            "access_token", "refresh_token", "client_id", "client_secret", "project_id", "expiry",
        )):
            return None
        previous = current
    probe = _oauth_probe.get()
    now = asyncio.get_running_loop().time
    deadline = probe.deadline if probe else now() + MODEL_PROBE_TIMEOUT
    try:
        creds = Credentials.from_dict(previous)
        if not creds.refresh_token:
            log.warning(f"没有refresh_token，无法刷新: {email}")
            return None

        log.debug(f"正在刷新token: {email}")
        async with asyncio.timeout_at(deadline):
            if not await _refresh_oauth_token(creds, database, email, previous, probe, deadline):
                return None

        refreshed = dict(previous)
        refreshed.pop(CREDENTIAL_IDENTITY_KEY, None)
        refreshed.update(creds.to_dict(), token=creds.access_token)
        if not await database.update_credential_token(email, previous, refreshed):
            log.debug(f"丢弃过时的 Token 刷新结果: {email}")
            return None
        log.info(f"Token刷新成功并已保存: {email}")
        return refreshed

    except Exception as error:
        log.warning(f"Token刷新失败 {email} ({type(error).__name__})")
    return None


async def _refresh_oauth_token(creds, database, email, previous, probe, deadline) -> bool:
    policy = oauth_refresh_policy.get()
    retries = None
    interval = 0.0
    now = asyncio.get_running_loop().time
    while True:
        try:
            await creds.refresh()
            if probe is not None:
                probe.terminal_failure = None
            return True
        except TokenError as error:
            log.warning(f"Token刷新失败 {email}: {error}")
            failure = error.failure

        if failure is None:
            return False
        policy = policy or await ErrorPolicy.load()
        action = policy.matched_action("oauth", failure)
        if probe is not None:
            probe.should_switch = action is not None and action.retry == "switch"
            probe.terminal_failure = failure if action is not None and action.retry != "switch" else None
        if action is None:
            return False
        if action.disable and await database.disable_credential_if_current(email, previous, failure.status):
            log.warning(f"OAuth 凭证已按策略禁用: {email}")
        if action.retry != "same":
            return False
        if retries is None:
            retries = await get_upstream_max_retries() if await get_retry_429_enabled() else 0
            interval = await get_retry_429_interval() if retries else 0.0
        delay = max(interval, failure.retry_after or 0.0)
        if not retries or now() + delay >= deadline:
            return False
        retries -= 1
        await asyncio.sleep(delay)
