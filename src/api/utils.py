"""
API 客户端共用基础功能：自动封禁、错误重试、调用结果记录、冷却解析
"""

import json
import math
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Mapping, Optional

from config import (
    get_auto_ban_enabled,
    get_auto_ban_error_codes,
    get_retry_429_enabled,
    get_retry_429_interval,
    get_retry_429_max_retries,
    get_retry_error_codes,
)
from log import log
from src.credential_manager import record_api_call_result, set_cred_disabled


# ==================== 错误检查与处理 ====================

async def check_should_auto_ban(status_code: int) -> bool:
    """检查是否应该触发自动封禁"""
    return (
        await get_auto_ban_enabled()
        and status_code in await get_auto_ban_error_codes()
    )


async def handle_auto_ban(status_code: int, email: str) -> None:
    """处理自动封禁：直接禁用凭证"""
    if email:
        log.warning(f"[AUTO_BAN] Status {status_code} triggers auto-ban for credential: {email}")
        await set_cred_disabled(email, True)


async def handle_error_with_retry(
    status_code: int,
    email: str,
    retry_enabled: bool,
    attempt: int,
    max_retries: int,
    retry_interval: float,
    retry_error_codes: Optional[list[int]] = None,
) -> bool:
    """
    统一处理错误和重试逻辑

    自动禁用与重试分别判断；仅配置的错误码在开关和次数允许时重试。
    等待间隔由调用方切换凭证时执行一次。

    Returns:
        bool: True表示需要继续重试，False表示不需要重试
    """
    # 优先检查自动封禁
    if await check_should_auto_ban(status_code):
        await handle_auto_ban(status_code, email)

    if retry_error_codes is None:
        retry_error_codes = await get_retry_error_codes()
    if status_code in retry_error_codes and retry_enabled and attempt < max_retries:
        log.info(
            f"[RETRY] {status_code} error encountered, retrying "
            f"(attempt {attempt + 1}/{max_retries})"
        )
        return True

    return False


# ==================== 重试配置获取 ====================

async def get_retry_config() -> Dict[str, Any]:
    """获取重试配置"""
    return {
        "retry_enabled": await get_retry_429_enabled(),
        "max_retries": await get_retry_429_max_retries(),
        "retry_interval": await get_retry_429_interval(),
        "retry_error_codes": await get_retry_error_codes(),
    }


# ==================== API调用结果记录 ====================

async def record_api_call_success(
    email: str,
    model_name: Optional[str] = None,
    *, previous_credential=None,
) -> None:
    """记录API调用成功"""
    if email:
        await record_api_call_result(
            email, True, model_name=model_name, previous_credential=previous_credential,
        )


async def record_api_call_error(
    email: str,
    status_code: int,
    cooldown_until: Optional[float] = None,
    model_name: Optional[str] = None,
    error_message: Optional[str] = None,
    *, previous_credential=None,
) -> None:
    """记录API调用错误"""
    if email:
        await record_api_call_result(
            email,
            False,
            status_code,
            cooldown_until=cooldown_until,
            model_name=model_name,
            error_message=error_message,
            previous_credential=previous_credential,
        )


# ==================== 429错误处理 ====================

async def parse_and_log_cooldown(
    error_text: str, headers: Optional[Mapping[str, str]] = None,
) -> Optional[float]:
    """
    解析并记录有效的冷却时间；响应体无有效时间时尝试 Retry-After。

    Returns:
        冷却截止时间（Unix时间戳），解析失败返回None
    """
    cooldown_until = None
    try:
        cooldown_until = parse_quota_reset_timestamp(json.loads(error_text))
    except (TypeError, ValueError) as parse_err:
        log.debug(f"Failed to parse cooldown time: {parse_err}")

    if cooldown_until is None and headers:
        retry_after = next((
            value for key, value in headers.items() if key.lower() == "retry-after"
        ), None)
        if retry_after:
            now = time.time()
            try:
                timestamp = now + float(retry_after)
                if _is_valid_cooldown_timestamp(timestamp, now):
                    cooldown_until = timestamp
            except (TypeError, ValueError):
                try:
                    reset_dt = parsedate_to_datetime(retry_after)
                    if reset_dt.tzinfo is None:
                        reset_dt = reset_dt.replace(tzinfo=timezone.utc)
                    timestamp = reset_dt.timestamp()
                    if _is_valid_cooldown_timestamp(timestamp, now):
                        cooldown_until = timestamp
                except (TypeError, ValueError, OverflowError):
                    pass

    if cooldown_until is not None:
        log.info(
            f"检测到quota冷却时间: "
            f"{datetime.fromtimestamp(cooldown_until, timezone.utc).isoformat()}"
        )
    return cooldown_until


def _is_valid_cooldown_timestamp(timestamp: float, now: float) -> bool:
    if not math.isfinite(timestamp) or timestamp <= now:
        return False
    try:
        datetime.fromtimestamp(timestamp, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return False
    return True


def _parse_cooldown_duration(value: Any) -> Optional[float]:
    """完整校验相对时长，避免将负数或损坏的字符串解析为有效冷却。"""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not re.fullmatch(r"(?:\d+(?:\.\d+)?[smhd])+", value):
        return None
    unit_to_seconds = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    seconds = sum(
        float(number) * unit_to_seconds[unit]
        for number, unit in re.findall(r"(\d+(?:\.\d+)?)([smhd])", value)
    )
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def parse_quota_reset_timestamp(error_response: dict) -> Optional[float]:
    """
    从 Antigravity API 429 错误响应中提取quota重置时间戳

    解析优先级：
    1. ErrorInfo.metadata.quotaResetTimeStamp（绝对时间戳，最精确）
    2. ErrorInfo.metadata.quotaResetDelay（相对时长，如 "154h21m14.468080073s"）
    3. RetryInfo.retryDelay（纯秒数，如 "555674.468080073s"）
    """
    if not isinstance(error_response, dict):
        return None
    error_obj = error_response.get("error", {})
    if not isinstance(error_obj, dict):
        return None
    details = error_obj.get("details", [])
    if not isinstance(details, list):
        return None

    metadata_items = []
    retry_delays = []
    for detail in details:
        if not isinstance(detail, dict):
            continue
        detail_type = detail.get("@type", "")
        if detail_type == "type.googleapis.com/google.rpc.ErrorInfo":
            metadata = detail.get("metadata")
            if isinstance(metadata, dict):
                metadata_items.append(metadata)
        elif detail_type == "type.googleapis.com/google.rpc.RetryInfo":
            retry_delays.append(detail.get("retryDelay"))

    now = time.time()
    # 一条无关/损坏的 detail 不应阻止其他 detail 和低优先级时间信息生效。
    for metadata in metadata_items:
        for key in ("quotaResetTimeStamp", "quotaResetTimestamp"):
            value = metadata.get(key)
            if not isinstance(value, str):
                continue
            try:
                reset_dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
                if reset_dt.tzinfo is None:
                    reset_dt = reset_dt.replace(tzinfo=timezone.utc)
                timestamp = reset_dt.timestamp()
                if _is_valid_cooldown_timestamp(timestamp, now):
                    return timestamp
            except (ValueError, OverflowError, OSError):
                continue

    for delay in [metadata.get("quotaResetDelay") for metadata in metadata_items] + retry_delays:
        seconds = _parse_cooldown_duration(delay)
        if seconds is not None and _is_valid_cooldown_timestamp(now + seconds, now):
            return now + seconds
    return None
