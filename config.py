"""
Configuration constants for the Geminicli2api proxy server.
Centralizes all configuration to avoid duplication across modules.

- 启动时加载一次配置到内存
- 修改配置时调用 reload_config() 重新从数据库加载
"""

import ipaddress
import json
import os
import re
from typing import Any, Optional

from log import log
from src.converter.prompt_rewrite import (
    DEFAULT_REPLACEMENT,
    PromptRewriteConfig,
    validate_prompt_rewrite_rules,
)
from src.error_codes import parse_error_codes
from src.storage.database import get_database

# 全局配置缓存
_config_cache: dict[str, Any] = {}
_config_initialized = False

# Client Configuration

UPSTREAM_MAX_RETRIES_KEYS = {"upstream_max_retries"}
LEGACY_UPSTREAM_MAX_RETRIES_KEYS = {"retry_429_max_retries"}
LEGACY_REMOVED_UPSTREAM_CODE_ENV_VARS = ("AUTO_BAN_ERROR_CODES", "RETRY_ERROR_CODES")

DEFAULT_UPSTREAM_ERROR_RULES = [
    {"stage": "generation", "status": 401, "action": "disable_and_switch"},
    {"stage": "generation", "status": 403, "action": "disable_and_switch"},
    {"stage": "generation", "status": 429, "reason": "QUOTA_EXHAUSTED", "action": "switch"},
    {"stage": "generation", "status": 429, "reason": "RATE_LIMIT_EXCEEDED", "action": "retry"},
    {"stage": "generation", "status": 500, "action": "retry"},
    {"stage": "generation", "status": 502, "action": "retry"},
    {"stage": "generation", "status": 503, "action": "retry"},
    {"stage": "discovery", "status": 401, "action": "disable_and_switch"},
    {"stage": "discovery", "status": 403, "action": "disable_and_switch"},
    {"stage": "oauth", "status": 400, "reason": "invalid_grant", "action": "disable_and_switch"},
]
_UPSTREAM_ERROR_STAGES = ("generation", "discovery", "oauth")
_UPSTREAM_ERROR_ACTIONS = ("return", "retry", "switch", "disable", "disable_and_switch")

# ====================== 环境变量映射表 ======================
# 统一维护环境变量名和配置键名的映射关系
# 格式: "环境变量名": "配置键名"
ENV_MAPPINGS = {
    "CREDENTIALS_DIR": "credentials_dir",
    "PROXY": "proxy",
    "OAUTH_PROXY_URL": "oauth_proxy_url",
    "GOOGLEAPIS_PROXY_URL": "googleapis_proxy_url",
    "ANTIGRAVITY_API_URL": "antigravity_api_url",
    "AUTO_BAN": "auto_ban_enabled",
    "UPSTREAM_ERROR_RULES": "upstream_error_rules",
    "UPSTREAM_MAX_RETRIES": "upstream_max_retries",
    "RETRY_429_MAX_RETRIES": "retry_429_max_retries",
    "RETRY_429_ENABLED": "retry_429_enabled",
    "RETRY_429_INTERVAL": "retry_429_interval",
    "ANTI_TRUNCATION_MAX_ATTEMPTS": "anti_truncation_max_attempts",
    "RETURN_THOUGHTS_TO_FRONTEND": "return_thoughts_to_frontend",
    "SENSITIVE_WORDS": "sensitive_words",
    "SENSITIVE_WORDS_ENABLED": "sensitive_words_enabled",
    "PROMPT_REWRITE_ENABLED": "prompt_rewrite_enabled",
    "PROMPT_REWRITE_USE_DEFAULT_KEYWORDS": "prompt_rewrite_use_default_keywords",
    "PROMPT_REWRITE_RULES": "prompt_rewrite_rules",
    "PROMPT_REWRITE_CLOAK_ENABLED": "prompt_rewrite_cloak_enabled",
    "IP_WHITELIST": "ip_whitelist",
    "IP_WHITELIST_ENABLED": "ip_whitelist_enabled",
    "MODEL_REWRITE_ENABLED": "model_rewrite_enabled",
    "MODEL_REWRITE_RULES": "model_rewrite_rules",
    "USAGE_LOG_ENABLED": "usage_log_enabled",
    "REQUEST_LOG_ENABLED": "request_log_enabled",
    "REQUEST_LOG_ERROR_CODES": "request_log_error_codes",
    "CREDENTIAL_SELECT_MODE": "credential_select_mode",
    "PREFER_FEWER_MODELS": "prefer_fewer_models",
    "HOST": "host",
    "PORT": "port",
    "API_PASSWORD": "api_password",
    "PANEL_PASSWORD": "panel_password",
}


# ====================== 配置系统 ======================

async def init_config():
    """初始化配置缓存（启动时调用一次）"""
    global _config_cache, _config_initialized

    if _config_initialized:
        return

    try:
        database = await get_database()
        _config_cache = await database.get_all_config()
        _config_initialized = True
        for env_var in LEGACY_REMOVED_UPSTREAM_CODE_ENV_VARS:
            if os.getenv(env_var) is not None:
                log.warning(
                    f"{env_var} 已下线且不再生效，请改用 UPSTREAM_ERROR_RULES 或面板「上游错误处理」自定义规则"
                )
    except Exception:
        # 初始化失败时使用空缓存
        _config_cache = {}
        _config_initialized = True


async def reload_config():
    """重新加载配置（修改配置后调用）"""
    global _config_cache, _config_initialized

    try:
        database = await get_database()

        # 重新加载数据库配置缓存
        await database.reload_config_cache()

        # 重新加载配置缓存
        _config_cache = await database.get_all_config()
        _config_initialized = True
    except Exception:
        pass


def _get_cached_config(key: str, default: Any = None) -> Any:
    """从内存缓存获取配置（同步）"""
    return _config_cache.get(key, default)


async def get_config_value(key: str, default: Any = None, env_var: Optional[str] = None) -> Any:
    """Get configuration value with priority: ENV > Storage > default."""
    # 确保配置已初始化
    if not _config_initialized:
        await init_config()

    # Priority 1: Environment variable
    if env_var and os.getenv(env_var):
        return os.getenv(env_var)

    # Priority 2: Memory cache
    value = _get_cached_config(key)
    if value is not None:
        return value

    return default


# Configuration getters - all async
async def get_proxy_config():
    """Get proxy configuration, validating the URL format.

    Supports http://, https://, socks5://, socks5h:// schemes, all with
    optional embedded credentials (user:pass@host:port).
    """
    proxy_url = await get_config_value("proxy", env_var="PROXY")
    if not proxy_url:
        return None

    proxy_url = proxy_url.strip()
    scheme = proxy_url.split("://", 1)[0].lower()
    if scheme not in ("http", "https", "socks5", "socks5h"):
        log.warning(
            f"不支持的代理协议: {scheme}://（支持 http/https/socks5/socks5h），已忽略代理"
        )
        return None
    return proxy_url


async def get_auto_ban_enabled() -> bool:
    """Get auto ban enabled setting."""
    value = await get_config_value("auto_ban_enabled", True, "AUTO_BAN")
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return bool(value)


async def _get_explicit_error_codes(key: str, env_var: str) -> list[int] | None:
    """Resolve a valid explicit code list, preserving an explicitly empty list."""
    env_value = os.getenv(env_var)
    if env_value:
        try:
            return parse_error_codes(env_value)
        except ValueError as exc:
            log.warning(f"{env_var} 配置无效，使用数据库配置或默认值: {exc}")
    value = await get_config_value(key)
    if value is not None:
        try:
            return parse_error_codes(value)
        except ValueError as exc:
            log.warning(f"{key} 配置无效，使用默认值: {exc}")
    return None


async def _get_error_codes(key: str, env_var: str, default: list[int]) -> list[int]:
    codes = await _get_explicit_error_codes(key, env_var)
    return list(default) if codes is None else codes


def validate_upstream_error_rules(value: Any) -> list[dict]:
    """Validate the complete rule array; do not silently drop malformed entries."""
    if not isinstance(value, list):
        raise ValueError("上游错误规则必须是数组")
    rules = []
    seen = set()
    for index, rule in enumerate(value, start=1):
        label = f"上游错误规则第 {index} 条"
        if not isinstance(rule, dict) or rule.keys() - {"stage", "status", "reason", "action"}:
            raise ValueError(f"{label}必须是仅含 stage、status、可选 reason 和 action 的对象")
        stage, status, action = rule.get("stage"), rule.get("status"), rule.get("action")
        if stage not in _UPSTREAM_ERROR_STAGES:
            raise ValueError(f"{label}的 stage 必须是 generation、discovery 或 oauth")
        if type(status) is not int or not 400 <= status <= 599:
            raise ValueError(f"{label}的 status 必须是 400–599 的整数")
        if action not in _UPSTREAM_ERROR_ACTIONS:
            raise ValueError(f"{label}的 action 必须是 return、retry、switch、disable 或 disable_and_switch")
        normalized = {"stage": stage, "status": status, "action": action}
        reason = ""
        if "reason" in rule:
            if not isinstance(rule["reason"], str) or not (reason := rule["reason"].strip()):
                raise ValueError(f"{label}的 reason 必须是非空字符串；匹配任意原因时请省略它")
            normalized["reason"] = reason
        selector = (stage, status, reason.casefold())
        if selector in seen:
            raise ValueError(f"{label}与已有规则的阶段、状态码及原因重复")
        seen.add(selector)
        rules.append(normalized)
    return rules


def get_upstream_error_rules_env(*, warn: bool = True) -> list[dict] | None:
    raw = os.getenv("UPSTREAM_ERROR_RULES")
    if raw is None:
        return None
    try:
        return validate_upstream_error_rules(json.loads(raw))
    except ValueError as exc:
        if warn:
            log.warning(f"UPSTREAM_ERROR_RULES 配置无效，使用数据库配置或默认规则: {exc}")
        return None


async def get_upstream_error_rules() -> list[dict] | None:
    """Return the explicit custom rule array, or None to use the built-in preset rules."""
    rules = get_upstream_error_rules_env()
    if rules is not None:
        return rules
    value = await get_config_value("upstream_error_rules")
    if value is not None:
        try:
            return validate_upstream_error_rules(value)
        except ValueError as exc:
            log.warning(f"upstream_error_rules 配置无效，使用默认规则: {exc}")
    return None


def _parse_non_negative_int(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("必须是非负整数")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        text_val = value.strip()
        if not text_val:
            raise ValueError("必须是非负整数")
        parsed = int(text_val)
    else:
        raise ValueError("必须是非负整数")
    if parsed < 0:
        raise ValueError("必须大于等于 0")
    return parsed


def _upstream_max_retries_env_value(*, warn: bool = True) -> int | None:
    for env_var in ("UPSTREAM_MAX_RETRIES", "RETRY_429_MAX_RETRIES"):
        raw = os.getenv(env_var)
        if raw is None:
            continue
        try:
            return _parse_non_negative_int(raw)
        except ValueError as exc:
            if warn:
                log.warning(f"{env_var} 配置无效，使用数据库配置或默认值: {exc}")
        return None
    return None


def get_upstream_max_retries_env_locked_keys() -> set[str]:
    if _upstream_max_retries_env_value(warn=False) is not None:
        return set(UPSTREAM_MAX_RETRIES_KEYS | LEGACY_UPSTREAM_MAX_RETRIES_KEYS)
    return set()


async def get_upstream_max_retries() -> int:
    """最大上游错误重试次数：UPSTREAM_MAX_RETRIES → RETRY_429_MAX_RETRIES → 新库键 → 旧库键 → 5。"""
    if not _config_initialized:
        await init_config()
    env_value = _upstream_max_retries_env_value()
    if env_value is not None:
        return env_value
    for key in ("upstream_max_retries", "retry_429_max_retries"):
        if key not in _config_cache:
            continue
        try:
            return _parse_non_negative_int(_config_cache[key])
        except ValueError as exc:
            log.warning(f"{key} 配置无效，使用兼容配置或默认值: {exc}")
    return 5


async def get_retry_429_max_retries() -> int:
    """兼容旧调用方的别名。"""
    return await get_upstream_max_retries()


async def get_retry_429_enabled() -> bool:
    """Get automatic error retry switch (legacy setting name)."""
    env_value = os.getenv("RETRY_429_ENABLED")
    if env_value:
        return env_value.lower() in ("true", "1", "yes", "on")

    return bool(await get_config_value("retry_429_enabled", True))


async def get_retry_429_interval() -> float:
    """Get automatic error retry interval in seconds (legacy setting name)."""
    env_value = os.getenv("RETRY_429_INTERVAL")
    if env_value:
        try:
            return float(env_value)
        except ValueError:
            pass

    return float(await get_config_value("retry_429_interval", 1))


async def get_anti_truncation_max_attempts() -> int:
    """
    Get maximum attempts for anti-truncation continuation.

    Environment variable: ANTI_TRUNCATION_MAX_ATTEMPTS
    Database config key: anti_truncation_max_attempts
    Default: 3
    """
    env_value = os.getenv("ANTI_TRUNCATION_MAX_ATTEMPTS")
    if env_value:
        try:
            return int(env_value)
        except ValueError:
            pass

    return int(await get_config_value("anti_truncation_max_attempts", 3))


# Server Configuration
async def get_server_host() -> str:
    """
    Get server host setting.

    Environment variable: HOST
    Database config key: host
    Default: 0.0.0.0
    """
    return str(await get_config_value("host", "0.0.0.0", "HOST"))


async def get_server_port() -> int:
    """
    Get server port setting.

    Environment variable: PORT
    Database config key: port
    Default: 7861
    """
    env_value = os.getenv("PORT")
    if env_value:
        try:
            return int(env_value)
        except ValueError:
            pass

    return int(await get_config_value("port", 7861))


async def get_api_password() -> str:
    """
    Get API password setting for chat endpoints.

    Environment variable: API_PASSWORD
    Database config key: api_password
    Default: pwd
    """
    return str(await get_config_value("api_password", "pwd", "API_PASSWORD"))


async def get_panel_password() -> str:
    """
    Get panel password setting for web interface.

    Environment variable: PANEL_PASSWORD
    Database config key: panel_password
    Default: pwd
    """
    return str(await get_config_value("panel_password", "pwd", "PANEL_PASSWORD"))


async def get_credentials_dir() -> str:
    """
    Get credentials directory setting.

    Environment variable: CREDENTIALS_DIR
    Database config key: credentials_dir
    Default: ./creds
    """
    return str(await get_config_value("credentials_dir", "./creds", "CREDENTIALS_DIR"))

async def get_return_thoughts_to_frontend() -> bool:
    """
    Get return thoughts to frontend setting.

    控制是否将思维链返回到前端。
    启用后，思维链会在响应中返回；禁用后，思维链会在响应中被过滤掉。

    Environment variable: RETURN_THOUGHTS_TO_FRONTEND
    Database config key: return_thoughts_to_frontend
    Default: True
    """
    env_value = os.getenv("RETURN_THOUGHTS_TO_FRONTEND")
    if env_value:
        return env_value.lower() in ("true", "1", "yes", "on")

    return bool(await get_config_value("return_thoughts_to_frontend", True))


# ====================== 提示词身份改写 ======================

PROMPT_REWRITE_KEYS = frozenset({
    "prompt_rewrite_enabled", "prompt_rewrite_use_default_keywords", "prompt_rewrite_rules",
    "prompt_rewrite_cloak_enabled",
})
LEGACY_PROMPT_REWRITE_KEYS = frozenset({"sensitive_words_enabled", "sensitive_words"})


def _parse_prompt_rewrite_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1", "yes", "on"):
            return True
        if normalized in ("false", "0", "no", "off"):
            return False
    raise ValueError("必须是布尔值（true/false、1/0、yes/no 或 on/off）")


def migrate_sensitive_words(value: Any) -> list[list[str]]:
    """旧词表按字面量迁移；保留逗号/换行分隔的旧环境变量格式。"""
    if isinstance(value, str):
        value = re.split(r"[,\n]", value)
    if not isinstance(value, list) or not all(isinstance(word, str) for word in value):
        raise ValueError("旧词表必须是字符串数组或逗号/换行分隔的文本")
    return [[word.strip(), DEFAULT_REPLACEMENT] for word in value if word.strip()]


def _parse_prompt_rewrite_rules_env(value: str) -> list[list[str]]:
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError) as exc:
        raise ValueError("规则必须是 JSON 字符串二元组数组") from exc
    return validate_prompt_rewrite_rules(parsed)


def _prompt_rewrite_env_values(*, warn: bool = True) -> dict[str, Any]:
    candidates = (
        ("prompt_rewrite_enabled", (
            ("PROMPT_REWRITE_ENABLED", _parse_prompt_rewrite_bool),
            ("SENSITIVE_WORDS_ENABLED", _parse_prompt_rewrite_bool),
        )),
        ("prompt_rewrite_use_default_keywords", (
            ("PROMPT_REWRITE_USE_DEFAULT_KEYWORDS", _parse_prompt_rewrite_bool),
        )),
        ("prompt_rewrite_cloak_enabled", (
            ("PROMPT_REWRITE_CLOAK_ENABLED", _parse_prompt_rewrite_bool),
        )),
        ("prompt_rewrite_rules", (
            ("PROMPT_REWRITE_RULES", _parse_prompt_rewrite_rules_env),
            ("SENSITIVE_WORDS", migrate_sensitive_words),
        )),
    )
    # No awaits after capturing environment and database values: each request gets
    # one immutable configuration, even if a save reloads the cache during retries.
    environment = {name: os.getenv(name) for _, sources in candidates for name, _ in sources}
    overrides = {}
    for key, sources in candidates:
        for name, parser in sources:
            raw = environment[name]
            if raw is None:
                continue
            try:
                overrides[key] = parser(raw)
            except ValueError as exc:
                if warn:
                    log.warning(f"{name} 配置无效，使用数据库配置或默认值: {exc}")
                # An invalid environment value falls back to storage, and does
                # not lock the field or promote a lower-priority legacy variable.
            break
    return overrides


def get_prompt_rewrite_env_locked_keys() -> set[str]:
    locked = set(_prompt_rewrite_env_values(warn=False))
    if "prompt_rewrite_enabled" in locked:
        locked.add("sensitive_words_enabled")
    if "prompt_rewrite_rules" in locked:
        locked.add("sensitive_words")
    return locked


def _prompt_rewrite_storage_value(storage, key, parser, default, legacy_key=None, legacy_parser=None):
    for name, parse in ((key, parser), (legacy_key, legacy_parser)):
        if name is None or name not in storage:
            continue
        try:
            return parse(storage[name])
        except ValueError as exc:
            log.warning(f"{name} 配置无效，使用兼容配置或默认值: {exc}")
    return default


async def get_prompt_rewrite_config() -> PromptRewriteConfig:
    """新 ENV → 旧 ENV → 新数据库字段 → 旧数据库字段 → 默认值。"""
    if not _config_initialized:
        await init_config()
    storage = _config_cache
    overrides = _prompt_rewrite_env_values()
    enabled = overrides.get("prompt_rewrite_enabled")
    if enabled is None:
        enabled = _prompt_rewrite_storage_value(
            storage, "prompt_rewrite_enabled", _parse_prompt_rewrite_bool, False,
            "sensitive_words_enabled", _parse_prompt_rewrite_bool,
        )
    use_defaults = overrides.get("prompt_rewrite_use_default_keywords")
    if use_defaults is None:
        use_defaults = _prompt_rewrite_storage_value(
            storage, "prompt_rewrite_use_default_keywords", _parse_prompt_rewrite_bool, True,
        )
    rules = overrides.get("prompt_rewrite_rules")
    if rules is None:
        rules = _prompt_rewrite_storage_value(
            storage, "prompt_rewrite_rules", validate_prompt_rewrite_rules, [],
            "sensitive_words", migrate_sensitive_words,
        )
    cloak_enabled = overrides.get("prompt_rewrite_cloak_enabled")
    if cloak_enabled is None:
        cloak_enabled = _prompt_rewrite_storage_value(
            storage, "prompt_rewrite_cloak_enabled", _parse_prompt_rewrite_bool, False,
        )
    return PromptRewriteConfig(enabled, use_defaults, tuple(tuple(rule) for rule in rules), cloak_enabled)


async def get_prompt_rewrite_enabled() -> bool:
    return (await get_prompt_rewrite_config()).enabled


async def get_prompt_rewrite_use_default_keywords() -> bool:
    return (await get_prompt_rewrite_config()).use_default_keywords


async def get_prompt_rewrite_rules() -> list[list[str]]:
    return [list(rule) for rule in (await get_prompt_rewrite_config()).rules]


async def get_prompt_rewrite_cloak_enabled() -> bool:
    return (await get_prompt_rewrite_config()).cloak_enabled


async def get_sensitive_words_enabled() -> bool:
    """兼容旧配置读取入口，返回当前身份改写开关。"""
    return await get_prompt_rewrite_enabled()


async def get_sensitive_words() -> list[str]:
    """兼容旧词表读取入口，返回生效的自定义规则名称。"""
    return [name for name, _ in (await get_prompt_rewrite_config()).rules]


# ====================== IP 白名单 ======================

# IP 白名单规则缓存: (原始条目指纹, 解析结果 (rules, invalid))
_ip_whitelist_cache: dict = {"fingerprint": None, "result": ([], [])}


def parse_ip_whitelist_line(line: str):
    """
    解析单条白名单条目为 (lo, hi, version) 网络对象；无效时抛出 ValueError。

    支持格式（IPv4 / IPv6）：
    - 单个 IP: 192.168.1.1 / ::1
    - CIDR 网段: 192.168.1.0/24 / 2001:db8::/32
    - IP 起止范围（- 或 ~ 分隔）: 192.168.1.1-192.168.1.100 / ::1-::10
    """
    line = str(line).strip()
    if not line:
        raise ValueError("空条目")

    for sep in ("~", "-"):
        if sep in line:
            start_str, _, end_str = line.partition(sep)
            if start_str.strip() and end_str.strip():
                start = ipaddress.ip_address(start_str.strip())
                end = ipaddress.ip_address(end_str.strip())
                if start.version != end.version:
                    raise ValueError(f"起止 IP 版本不一致: {line}")
                if int(start) > int(end):
                    start, end = end, start
                return start, end, start.version

    if "/" in line:
        net = ipaddress.ip_network(line, strict=False)
        return net.network_address, net.broadcast_address, net.version

    addr = ipaddress.ip_address(line)
    return addr, addr, addr.version


def compile_ip_whitelist(entries: list):
    """
    解析白名单条目列表为规则列表（带缓存）。

    Returns:
        (rules, invalid)——rules 为 [(lo, hi, version), ...]，invalid 为解析失败的原始条目。
    """
    fingerprint = tuple(str(e) for e in entries)
    if _ip_whitelist_cache["fingerprint"] == fingerprint:
        return _ip_whitelist_cache["result"]

    rules = []
    invalid = []
    for entry in entries:
        entry = str(entry).strip()
        if not entry:
            continue
        try:
            rules.append(parse_ip_whitelist_line(entry))
        except ValueError:
            invalid.append(entry)

    result = (rules, invalid)
    _ip_whitelist_cache["fingerprint"] = fingerprint
    _ip_whitelist_cache["result"] = result
    return result


def ip_in_whitelist(client_ip: str, rules: list) -> bool:
    """判断客户端 IP 是否命中白名单规则（IPv4/IPv6 均支持）"""
    if not client_ip:
        return False
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    return any(lo.version == addr.version and lo <= addr <= hi for lo, hi, _ in rules)


async def get_ip_whitelist_enabled() -> bool:
    """
    IP 白名单开关。

    Environment variable: IP_WHITELIST_ENABLED
    Database config key: ip_whitelist_enabled
    Default: False
    """
    env_value = os.getenv("IP_WHITELIST_ENABLED")
    if env_value:
        return env_value.lower() in ("true", "1", "yes", "on")

    return bool(await get_config_value("ip_whitelist_enabled", False))


async def get_ip_whitelist() -> list:
    """
    IP 白名单列表，每行一条；空列表表示不限制。

    支持单个 IP、CIDR 网段、起止范围（- 或 ~ 分隔），IPv4/IPv6 均可。
    仅在开关开启时生效，命中白名单以外 IP 的所有请求（面板 + API）将直接返回 403。

    Environment variable: IP_WHITELIST (逗号或换行分隔)
    Database config key: ip_whitelist
    Default: []
    """
    env_value = os.getenv("IP_WHITELIST")
    if env_value is not None and env_value.strip():
        return [e.strip() for e in re.split(r"[,\n]", env_value) if e.strip()]

    value = await get_config_value("ip_whitelist")
    if isinstance(value, list):
        return [str(e).strip() for e in value if str(e).strip()]
    if isinstance(value, str) and value.strip():
        return [e.strip() for e in re.split(r"[,\n]", value) if e.strip()]
    return []


async def get_ip_whitelist_rules():
    """
    获取生效的 IP 白名单规则（供请求拦截中间件调用）。

    Returns:
        (enabled, rules)；开关关闭或白名单为空时不启用限制。
    """
    if not await get_ip_whitelist_enabled():
        return False, []
    entries = await get_ip_whitelist()
    if not entries:
        return False, []
    rules, invalid = compile_ip_whitelist(entries)
    if invalid:
        log.warning(f"IP 白名单中存在无效条目（已跳过）: {invalid}")
    return bool(rules), rules


# ====================== 模型名复写 ======================

# 模型名复写规则缓存: (指纹, (编译后的规则列表, 无效规则列表))
_model_rewrite_cache: dict = {"fingerprint": None, "result": ([], [])}


async def get_model_rewrite_enabled() -> bool:
    """
    模型名复写开关。

    Environment variable: MODEL_REWRITE_ENABLED
    Database config key: model_rewrite_enabled
    Default: False
    """
    env_value = os.getenv("MODEL_REWRITE_ENABLED")
    if env_value:
        return env_value.lower() in ("true", "1", "yes", "on")

    return bool(await get_config_value("model_rewrite_enabled", False))


async def get_model_rewrite_rules_config() -> list:
    """
    模型名复写规则列表，每条为 [pattern, replacement]。

    pattern 支持正则（对模型名做全匹配搜索，命中任意一处即替换），
    replacement 中可使用正则反向引用（如 \\1）。

    Environment variable: MODEL_REWRITE_RULES (JSON 数组，如 [["gpt-4","gemini-2.5-pro"]]；也支持 "pat->rep" 逗号分隔的简化格式)
    Database config key: model_rewrite_rules
    Default: []
    """
    env_value = os.getenv("MODEL_REWRITE_RULES")
    if env_value is not None and env_value.strip():
        parsed = _parse_model_rewrite_rules_value(env_value)
        if parsed is not None:
            return parsed

    value = await get_config_value("model_rewrite_rules")
    return _parse_model_rewrite_rules_value(value) or []


def _parse_model_rewrite_rules_value(value: Any) -> Optional[list]:
    """将配置值解析为 [[pattern, replacement], ...]；无法解析时返回 None"""
    if isinstance(value, list):
        rules = []
        for item in value:
            if isinstance(item, (list, tuple)) and len(item) == 2 and all(isinstance(x, str) for x in item):
                rules.append([item[0], item[1]])
            elif isinstance(item, dict) and isinstance(item.get("pattern"), str) and isinstance(item.get("replacement"), str):
                rules.append([item["pattern"], item["replacement"]])
        return rules
    if isinstance(value, str) and value.strip():
        # 优先尝试 JSON 数组格式（环境变量推荐格式）
        if value.strip().startswith("["):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, list):
                    inner = _parse_model_rewrite_rules_value(parsed)
                    if inner is not None:
                        return inner
            except (json.JSONDecodeError, ValueError):
                pass
        # 兼容 "pat->rep,pat->rep" 简化格式
        rules = []
        for pair in value.split(","):
            pair = pair.strip()
            if "->" in pair:
                pat, _, rep = pair.partition("->")
                rules.append([pat.strip(), rep.strip()])
        return rules or None
    return None


def compile_model_rewrite_rules(rules: list):
    """
    编译复写规则为 (pattern, replacement) 元组列表（带缓存）。

    Returns:
        (compiled, invalid)——invalid 为编译失败的原始规则。
    """
    fingerprint = tuple(tuple(r) for r in rules)
    if _model_rewrite_cache["fingerprint"] == fingerprint:
        return _model_rewrite_cache["result"]

    compiled = []
    invalid = []
    for rule in rules:
        if not (isinstance(rule, (list, tuple)) and len(rule) == 2):
            continue
        pattern, replacement = rule[0], rule[1]
        try:
            compiled.append((re.compile(str(pattern)), str(replacement)))
        except re.error:
            invalid.append(rule)

    result = (compiled, invalid)
    _model_rewrite_cache["fingerprint"] = fingerprint
    _model_rewrite_cache["result"] = result
    return result


def rewrite_model_name(model_name: str, compiled_rules: list) -> str:
    """
    按规则顺序应用模型名复写（命中第一条即停止）。

    使用 re.sub 全字符串搜索替换；replacement 支持 \\1 等反向引用。
    """
    for pattern, replacement in compiled_rules:
        if pattern.search(model_name):
            return pattern.sub(replacement, model_name)
    return model_name


async def get_model_rewrite_filter():
    """
    获取生效的模型名复写规则（供请求处理管道调用）。

    Returns:
        (enabled, compiled_rules)；未启用时 compiled_rules 为空列表。
    """
    if not await get_model_rewrite_enabled():
        return False, []
    rules = await get_model_rewrite_rules_config()
    if not rules:
        return False, []
    compiled, invalid = compile_model_rewrite_rules(rules)
    if invalid:
        log.warning(f"模型名复写规则中存在无效正则（已跳过）: {invalid}")
    return bool(compiled), compiled


# ====================== 请求日志 ======================

async def get_usage_log_enabled() -> bool:
    """
    请求日志（usage_log）开关。

    Environment variable: USAGE_LOG_ENABLED
    Database config key: usage_log_enabled
    Default: True
    """
    env_value = os.getenv("USAGE_LOG_ENABLED")
    if env_value:
        return env_value.lower() in ("true", "1", "yes", "on")

    return bool(await get_config_value("usage_log_enabled", True))


async def get_request_log_enabled() -> bool:
    """
    请求体详细日志开关。

    Environment variable: REQUEST_LOG_ENABLED
    Database config key: request_log_enabled
    Default: False
    """
    env_value = os.getenv("REQUEST_LOG_ENABLED")
    if env_value:
        return env_value.lower() in ("true", "1", "yes", "on")

    return bool(await get_config_value("request_log_enabled", False))


async def get_request_log_error_codes() -> list:
    """
    请求体详细日志记录的错误码列表（仅命中时写盘）。

    Environment variable: REQUEST_LOG_ERROR_CODES (逗号分隔, 如 "400,429")
    Database config key: request_log_error_codes
    Default: [400]
    """
    return await _get_error_codes("request_log_error_codes", "REQUEST_LOG_ERROR_CODES", [400]) or [400]


# ====================== 凭证选择模式 ======================

# 合法的凭证选择模式
CREDENTIAL_SELECT_MODES = ("random", "cache", "sticky")


async def get_credential_select_mode() -> str:
    """
    凭证选择模式:
    - random: 不保留亲和，在同等优先级的候选中随机选择
    - cache:  会话缓存匹配（默认）——相同会话内容复用同一凭证，命中上游 prompt cache
    - sticky: 凭证粘性——尽量保持同一凭证直到其进入 CD 或被禁用

    Environment variable: CREDENTIAL_SELECT_MODE
    Database config key: credential_select_mode
    Default: cache
    """
    value = await get_config_value("credential_select_mode", "cache", "CREDENTIAL_SELECT_MODE")
    value = str(value).strip().lower()
    if value not in CREDENTIAL_SELECT_MODES:
        log.warning(f"无效的凭证选择模式: {value}，回落为 cache")
        return "cache"
    return value


async def get_prefer_fewer_models() -> bool:
    """Prefer credentials with fewer verified models when otherwise equally eligible."""
    value = await get_config_value("prefer_fewer_models", False, "PREFER_FEWER_MODELS")
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return value is True


async def get_oauth_proxy_url() -> str:
    """
    Get OAuth proxy URL setting.

    用于Google OAuth2认证的代理URL。

    Environment variable: OAUTH_PROXY_URL
    Database config key: oauth_proxy_url
    Default: https://oauth2.googleapis.com
    """
    return str(
        await get_config_value(
            "oauth_proxy_url", "https://oauth2.googleapis.com", "OAUTH_PROXY_URL"
        )
    )


async def get_googleapis_proxy_url() -> str:
    """
    Get Google APIs proxy URL setting.

    用于Google APIs调用的代理URL。

    Environment variable: GOOGLEAPIS_PROXY_URL
    Database config key: googleapis_proxy_url
    Default: https://www.googleapis.com
    """
    return str(
        await get_config_value(
            "googleapis_proxy_url", "https://www.googleapis.com", "GOOGLEAPIS_PROXY_URL"
        )
    )


async def get_antigravity_api_url() -> str:
    """
    Get Antigravity API URL setting.

    用于Google Antigravity API的URL。

    Environment variable: ANTIGRAVITY_API_URL
    Database config key: antigravity_api_url
    Default: https://daily-cloudcode-pa.googleapis.com
    """
    return str(
        await get_config_value(
            "antigravity_api_url",
            "https://daily-cloudcode-pa.googleapis.com",
            "ANTIGRAVITY_API_URL",
        )
    )
