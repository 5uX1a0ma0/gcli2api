"""
Antigravity API Client - Handles communication with Google's Antigravity API
处理与 Google Antigravity API 的通信
"""

import asyncio
import hashlib
import json
import time
import traceback
import uuid
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Response
from config import (
    get_antigravity_api_url,
    get_request_log_enabled,
    get_request_log_error_codes,
    get_usage_log_enabled,
)
from log import log

from src.credential_manager import (
    CredentialSelection,
    oauth_refresh_policy,
    add_credential,
    get_available_model_ids,
    get_valid_credential,
    refresh_token,
    should_refresh_token,
)
from src.httpx_client import stream_post_async, post_async
from src.converter.antigravity_fix import _split_tools_single_function, resolve_profile
from src.models import Model, model_to_dict
from src.storage.database import get_database
from src.utils import ANTIGRAVITY_USER_AGENT
from src.session_cache import derive_session_key
from src.usage_log import (
    extract_usage_tokens,
    new_request_id,
    record_usage_log,
)
from src.request_body_log import record_request_body
from src.upstream_errors import ErrorPolicy, parse_upstream_failure

# 导入共同的基础功能
from src.api.utils import (
    get_retry_config,
    record_api_call_success,
    record_api_call_error,
)

# ==================== 全局凭证管理器 ====================


def _extract_first_user_text(request_payload: Dict[str, Any]) -> str:
    contents = request_payload.get("contents", [])
    if not isinstance(contents, list):
        return ""
    for content in contents:
        if not isinstance(content, dict) or content.get("role") != "user":
            continue
        parts = content.get("parts", [])
        if not isinstance(parts, list):
            continue
        for part in parts:
            if isinstance(part, dict) and part.get("text"):
                return str(part["text"])
    return ""


def _generate_request_id(session_id: str, step: int) -> str:
    """构造官方形态的 requestId：`agent/{conversationId}/{unixMs}/{trajectoryId}/{step}`。

    官方样本（3 份报文逐字核对），例如：
        agent/a89a2006-72b4-470d-8282-3f1e4c88dc29/1790410048596/d3a2e3d2-21f9-411b-967f-53811898c2cd/14

    - conversationId 段使用 sessionId 的单向哈希派生而非原文，同一会话稳定；
    - unixMs 段每次请求都不同 → 天然的幂等隔离，避免重试命中上一次的 429 / 旧缓存；
    - trajectoryId 段每请求唯一，与 unixMs 共同保证幂等隔离。
    """
    ts_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if session_id:
        conversation = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
    else:
        conversation = str(uuid.uuid4())
    trajectory = uuid.uuid4().hex[:8]
    return f"agent/{conversation}/{ts_ms}/{trajectory}/{step}"


def _build_labels(model: str, trajectory_id: str, step: int) -> Dict[str, str]:
    """构建官方上下文标签元数据（键序按官方字母序排布）。

    官方样本（HAR 抓包）：
    {
      "last_step_index": "2",
      "model_enum": "MODEL_PLACEHOLDER_M320",
      "request_id": "0917011e-4959-4da9-8554-20499ed72869-2",
      "trajectory_id": "0917011e-4959-4da9-8554-20499ed72869",
      "used_claude": "false",
      "used_claude_conservative": "false",
      "used_non_gemini_model": "false"
    }
    """
    model_lower = model.lower() if model else ""
    used_claude = "claude" in model_lower
    # used_non_gemini_model：Claude / gpt-oss 等非 Gemini 家族模型为 true
    used_non_gemini = used_claude or "gpt-oss" in model_lower or "grok" in model_lower
    return {
        "last_step_index": str(step),
        "model_enum": model,
        "request_id": f"{trajectory_id}-{step}",
        "trajectory_id": trajectory_id,
        "used_claude": str(used_claude).lower(),
        "used_claude_conservative": str(used_claude).lower(),
        "used_non_gemini_model": str(used_non_gemini).lower(),
    }


def _has_function_tool(tools: Any) -> bool:
    """判断 tools 列表中是否存在函数类工具声明。"""
    if not isinstance(tools, list):
        return False
    for tool in tools:
        if isinstance(tool, dict) and (
            tool.get("functionDeclarations") or tool.get("function_declarations")
        ):
            return True
    return False


def _contents_have_tool_interactions(contents: Any) -> bool:
    """判断 contents 历史中是否存在工具调用上下文。"""
    if not isinstance(contents, list):
        return False
    for content in contents:
        if not isinstance(content, dict):
            continue
        parts = content.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if isinstance(part, dict) and (
                "functionCall" in part
                or "function_call" in part
                or "functionResponse" in part
                or "function_response" in part
            ):
                return True
    return False


def _should_forward_antigravity_header(header_name: str) -> bool:
    """判断是否向 Antigravity 上游透传该请求头。

    对齐官方 Antigravity Hub 出站请求头（100% 同构）：
    - 严格过滤 x-session-id / x-client-name / x-client-version / x-machine-id /
      x-vscode-sessionid 等客户端或前端内部识别标头，规避 WAF 异常标记；
    - 仅放行官方链路使用的追踪类标头。
    """
    normalized = header_name.strip().lower()
    if not normalized:
        return False
    if normalized.startswith("x-b3-"):
        return True
    return normalized in {
        "traceparent",
        "tracestate",
        "x-cloud-trace-context",
        "x-goog-request-params",
        "x-goog-user-project",
        "x-request-id",
    }


def _sanitize_antigravity_headers(extra_headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    if not extra_headers:
        return {}
    sanitized: Dict[str, str] = {}
    for key, value in extra_headers.items():
        if _should_forward_antigravity_header(key):
            sanitized[key] = value
    return sanitized


async def wrap_cli_request(
    gemini_request: Dict[str, Any],
    model: str,
    project_id: str,
) -> Tuple[Dict[str, Any], str]:
    """
    将 Gemini 格式请求包装成 Antigravity CLI 格式（对齐官方 v1internal 信封）。
    返回 (payload, request_id)。

    顶层信封严格遵循官方键序: project -> requestId -> request -> model -> userAgent -> requestType。
    """
    # 浅拷贝 + 只重建需要修改的层（toolConfig/functionCallingConfig），
    # 避免对大 payload（长对话历史）做整体 deepcopy 的热路径开销；
    # contents 等未修改字段与调用方共享引用（调用方随后不再修改）
    inner = dict(gemini_request)
    first_user_text = _extract_first_user_text(inner)

    # 注入 sessionId（会话段使用首个 user 文本哈希派生，同会话稳定利于前缀缓存）
    session_id = str(inner.get("sessionId") or "").strip()
    if not session_id:
        if first_user_text:
            digest = hashlib.sha256(first_user_text.encode("utf-8")).digest()
            session_id_val = int.from_bytes(digest[:8], "big") & 0x7FFFFFFFFFFFFFFF
            session_id = f"-{session_id_val}"
        else:
            session_id = f"-{uuid.uuid4().int % 9_000_000_000_000_000_000}"
        inner["sessionId"] = session_id

    # step：以 contents 历史轮次为基准
    step = 1
    contents = inner.get("contents")
    if isinstance(contents, list) and contents:
        step = max(1, len(contents))

    # requestId：官方 5 段形态 agent/{conversationId}/{unixMs}/{trajectoryId}/{step}
    request_id = _generate_request_id(session_id, step)
    # trajectory_id 从 requestId 第 4 段提取（与顶层 requestId 严格同步一致）
    rid_parts = request_id.split("/")
    trajectory_id = rid_parts[3] if len(rid_parts) >= 5 else str(uuid.uuid4())

    # 注入 labels（last_step_index 即上一步已完成索引 step - 1）
    inner["labels"] = _build_labels(model, trajectory_id, max(0, step - 1))

    # requestType 与 toolConfig 对齐官方 agent 状态机：
    # - 常规智能体交互（有 tools 或含工具调用上下文）→ agent；
    # - 纯文本问答 / 补全 → chat，且绝不携带 tools/toolConfig（避免 Agent 资源池限流）。
    tools = inner.get("tools")
    has_tools = _has_function_tool(tools)
    has_tool_interactions = _contents_have_tool_interactions(inner.get("contents"))
    is_agent_request = has_tools or has_tool_interactions
    is_image_request = "image" in (model or "").lower()

    if is_agent_request and not is_image_request:
        # toolConfig 纯透传：客户端有就传，没有就不传（对齐官方 Antigravity 报文，
        # 绝不主动注入任何默认 mode），连同 allowedFunctionNames 等字段完整保留。
        # tools 兜底拆分为官方单函数独立切片形态（上游 normalize 已拆，此为最终出口保证）
        if isinstance(inner.get("tools"), list):
            inner["tools"] = _split_tools_single_function(inner["tools"])
        # 孤立悬挂的 toolConfig（无对应 tools）会引发上游 400 INVALID_ARGUMENT
        if not has_tools:
            inner.pop("toolConfig", None)
    else:
        # 无工具交互 / 图片生成：剥离客户端可能携带的 tools/toolConfig，对齐官方 chat 报文
        inner.pop("tools", None)
        inner.pop("toolConfig", None)

    # 内部 request 拓扑对齐官方键序:
    # contents -> systemInstruction -> tools -> toolConfig -> labels -> generationConfig -> sessionId -> 其余
    inner = _align_inner_request_topology(inner)

    payload = {
        "project": project_id,
        "requestId": request_id,
        "request": inner,
        "model": model,
        "userAgent": "antigravity",
        "requestType": "image_gen" if is_image_request else ("agent" if is_agent_request else "chat"),
    }
    return payload, request_id


def _align_inner_request_topology(inner: Dict[str, Any]) -> Dict[str, Any]:
    """内部 request 严格按官方键序重组:
    contents -> systemInstruction -> tools -> toolConfig -> labels -> generationConfig -> sessionId -> 其余
    """
    key_order = [
        "contents",
        "systemInstruction",
        "tools",
        "toolConfig",
        "labels",
        "generationConfig",
        "sessionId",
    ]
    reordered: Dict[str, Any] = {}
    for key in key_order:
        if key in inner:
            reordered[key] = inner.pop(key)
    # 其余未知/扩展字段保留在末尾
    for key, value in inner.items():
        if key not in reordered:
            reordered[key] = value
    return reordered


# ==================== 辅助函数 ====================

def build_antigravity_headers(
    access_token: str,
    extra_headers: Optional[Dict[str, str]] = None,
    model_name: str = "",
) -> Dict[str, str]:
    """构建 Antigravity CLI API 请求头（对齐官方 Hub 出站指纹）。"""
    headers = {
        "User-Agent": ANTIGRAVITY_USER_AGENT,
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Accept-Encoding": "gzip",
    }

    for key, value in _sanitize_antigravity_headers(extra_headers).items():
        headers.setdefault(key, value)

    return headers


# ==================== 新的流式和非流式请求函数 ====================

def _derive_session_key(model_name: str, body: Dict[str, Any]) -> Optional[str]:
    """从 API 请求体派生会话 key（凭证亲和 cache 模式使用）

    body 格式: {"model": ..., "request": <Gemini 规范化请求>}
    hash(模型 + systemInstruction 或 第一条 user 消息) —— 后者必须是经过所有格式处理后的内容
    """
    inner = body.get("request") if isinstance(body.get("request"), dict) else body
    return derive_session_key(model_name, inner)


def _base_log_entry(
    model_name: str,
    email: str,
    is_stream: bool,
    log_ctx: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构建请求日志条目的公共字段

    model_name: 后端实际使用的真实模型名（映射后）
    log_ctx.client_model: 客户端请求的原始模型名（可能带功能前缀）
    """
    ctx = log_ctx or {}
    return {
        "request_id": ctx.get("request_id") or new_request_id(),
        "api_format": ctx.get("api_format", ""),
        "client_ip": ctx.get("client_ip", ""),
        "model_name": ctx.get("client_model") or model_name,
        "upstream_model_name": model_name,
        "credential_email": email,
        "is_stream": is_stream,
    }


async def _record_request_body_detail(
    status_code: int,
    error_message: str,
    log_entry: Dict[str, Any],
    *,
    url: str,
    headers: Optional[Dict[str, str]],
    payload: Any,
    response_body: str,
    is_stream: bool,
) -> str:
    """
    请求体详细日志：开关开启且状态码命中配置错误码时写盘（JSON 文件），
    数据库只保存文件索引路径。任何异常不影响主流程。
    """
    try:
        if not await get_request_log_enabled():
            return ""
        if status_code not in await get_request_log_error_codes():
            return ""

        rel_path = await record_request_body(
            request_id=str(log_entry.get("request_id", "")),
            model_name=str(log_entry.get("model_name", "")),
            upstream_model_name=str(log_entry.get("upstream_model_name", "")),
            credential_email=str(log_entry.get("credential_email", "")),
            is_stream=is_stream,
            status_code=status_code,
            url=url,
            headers=headers,
            payload=payload,
            response_body=response_body,
            error_message=error_message,
        )
        return rel_path or ""
    except Exception as e:
        log.debug(f"请求体详细日志写入失败（不影响主流程）: {e}")
        return ""


GENERATION_TIMEOUT = 900.0


class GenerationDeadlineExceeded(Exception):
    pass


class GenerationContext:
    """One request's upstream deadline, policy and candidate selection."""

    def __init__(self):
        self.deadline = asyncio.get_running_loop().time() + GENERATION_TIMEOUT
        self.policy = None
        self.api_url = ""
        self.remaining_retries = 0
        self.retry_interval = 0.0
        self.selection = None
        self.excluded: set[str] = set()
        self.last_email = None

    async def wait(self, awaitable):
        deadline = asyncio.timeout_at(self.deadline)
        try:
            async with deadline:
                return await awaitable
        except TimeoutError as exc:
            if deadline.expired():
                raise GenerationDeadlineExceeded from exc
            raise

    async def configure(self):
        if self.policy is None:
            self.api_url = await get_antigravity_api_url()
            retry = await get_retry_config()
            self.remaining_retries = max(0, retry["max_retries"]) if retry["retry_enabled"] else 0
            self.retry_interval = max(0.0, retry["retry_interval"])
            self.policy = await ErrorPolicy.load()

    async def retry(self, source: str | None, hint: float | None = None) -> bool:
        if source is None or self.remaining_retries <= 0:
            return False
        delay = max(self.retry_interval, hint or 0.0) if source == "same" else self.retry_interval
        if asyncio.get_running_loop().time() + delay >= self.deadline:
            return False
        self.remaining_retries -= 1
        if delay:
            await asyncio.sleep(delay)
        return True


def _gateway_error(status: int, message: str) -> Response:
    return Response(json.dumps({"error": message}), status, media_type="application/json")


async def _read_stream(context: GenerationContext, upstream):
    try:
        while True:
            try:
                chunk = await context.wait(anext(upstream))
            except StopAsyncIteration:
                return
            yield chunk
            if isinstance(chunk, Response):
                return
    finally:
        await upstream.aclose()


async def _generation(body, headers, log_ctx, context, *, streaming: bool, native: bool = False):
    model_name = resolve_profile(body.get("model", "")).upstream
    session_key = _derive_session_key(model_name, body)
    log_entry = _base_log_entry(model_name, "", streaming, log_ctx)
    last_error = None
    retry_kind = None
    failed_email = None
    payload = None

    try:
        await context.wait(context.configure())
        endpoint = "streamGenerateContent?alt=sse" if streaming else "generateContent"
        url = f"{context.api_url}/v1internal:{endpoint}"
        while True:
            selected = await context.wait(_select_generation_credential(
                context, model_name, session_key, retry_kind, failed_email,
            ))
            if selected is None:
                if last_error is not None:
                    yield last_error
                else:
                    failure = context.selection.terminal_failure if context.selection else None
                    status = failure.status if failure else 503
                    message = "Upstream credential check failed" if failure else "No verified credentials available"
                    await record_usage_log({**log_entry, "status_code": status, "success": False,
                                            "error_message": message})
                    yield _gateway_error(status, message)
                return

            email, credential = selected
            context.last_email = email
            token = credential.get("access_token") or credential.get("token")
            project = credential.get("project_id", "")
            auth = build_antigravity_headers(token, headers, model_name)
            if payload is None:
                payload, _ = await context.wait(wrap_cli_request(body.get("request", body), model_name, project))
            else:
                payload["project"] = project
            started = time.time()
            sent = False
            error_response = None
            error_text = ""
            local_error = None
            tokens = {}

            async def log_attempt(status, success, message="", response_body=""):
                detail_path = await _record_request_body_detail(
                    status, message, log_entry, url=url, headers=auth, payload=payload,
                    response_body=response_body, is_stream=streaming,
                )
                await record_usage_log({**log_entry, "credential_email": email,
                                        "status_code": status, "success": success,
                                        "use_time": time.time() - started, "error_message": message[:500],
                                        "request_log_file": detail_path, **tokens})

            if streaming:
                try:
                    async with aclosing(_read_stream(context, stream_post_async(
                        url=url, body=payload, native=native, headers=auth,
                    ))) as chunks:
                        async for chunk in chunks:
                            if isinstance(chunk, Response):
                                error_response = chunk
                                break
                            if not sent:
                                await record_api_call_success(email, model_name=model_name,
                                                              previous_credential=credential)
                            sent = True
                            if not native and "usageMetadata" in chunk:
                                tokens.update(extract_usage_tokens(chunk))
                            yield chunk
                except (GeneratorExit, asyncio.CancelledError):
                    if sent:
                        await log_attempt(200, True)
                    raise
                except GenerationDeadlineExceeded:
                    await log_attempt(504, False, "Request deadline exceeded")
                    raise
                except Exception as exc:
                    log.warning(f"Generation stream failed: {type(exc).__name__}")
                    local_error = "Upstream stream interrupted" if sent else "Upstream stream failed"
                if error_response is None and local_error is None:
                    if sent:
                        await log_attempt(200, True)
                        return
                    local_error = "Empty response from API"
            else:
                try:
                    upstream = await context.wait(post_async(url=url, json=payload, headers=auth))
                except GenerationDeadlineExceeded:
                    await log_attempt(504, False, "Request deadline exceeded")
                    raise
                except Exception as exc:
                    log.warning(f"Generation request failed: {type(exc).__name__}")
                    local_error = "Upstream request failed"
                else:
                    if upstream.status_code != 200:
                        error_response = Response(upstream.content, upstream.status_code, dict(upstream.headers))
                    elif upstream.content:
                        await record_api_call_success(email, model_name=model_name, previous_credential=credential)
                        if await get_usage_log_enabled():
                            tokens.update(extract_usage_tokens(upstream.content))
                        await log_attempt(200, True)
                        yield Response(upstream.content, 200, dict(upstream.headers))
                        return
                    else:
                        local_error = "Empty response from API"

            retry_hint = None
            if error_response is not None:
                status = error_response.status_code
                error_text = error_response.body.decode("utf-8", errors="replace")
                failure = parse_upstream_failure("generation", status, error_text, error_response.headers)
                action = context.policy.action("generation", failure)
                if context.api_url == await get_antigravity_api_url():
                    await record_api_call_error(email, status, failure.quota_reset_at, model_name=model_name,
                                                error_message=error_text, previous_credential=credential)
                if action.disable:
                    await _disable_current_credential(email, credential, None, context.api_url)
                await log_attempt(status, False, error_text or f"HTTP {status}", error_text)
                last_error = error_response
                retry_kind, retry_hint = action.retry, failure.retry_after
            else:
                # This is a local transport/protocol failure, not an upstream status match.
                await log_attempt(500, False, local_error)
                last_error = _gateway_error(500, local_error)
                retry_kind = "same" if context.policy.retry_transport_failure else None

            if sent or not await context.wait(context.retry(retry_kind, retry_hint)):
                yield last_error
                return
            failed_email = email
            if retry_kind == "switch":
                context.excluded.add(email)
    except GenerationDeadlineExceeded:
        yield _gateway_error(504, "Request deadline exceeded")


async def _disable_current_credential(email, credential, status, api_url):
    if api_url == await get_antigravity_api_url():
        database = await get_database()
        await database.disable_credential_if_current(email, credential, status)


async def _select_generation_credential(context, model_name, session_key, retry_kind, failed_email):
    if context.selection is None:
        context.selection = CredentialSelection(model_name, context.api_url, policy=context.policy)
    kwargs = dict(model_name=model_name, session_key=session_key, selection=context.selection)
    if retry_kind == "same":
        return await get_valid_credential(**kwargs, preferred_email=failed_email, only_preferred=True,
                                          excluded_emails=context.excluded)
    excluded = context.excluded | ({failed_email} if retry_kind == "legacy" else set())
    selected = await get_valid_credential(**kwargs, preferred_email=context.last_email,
                                          excluded_emails=excluded)
    if selected is None and retry_kind == "legacy":
        selected = await get_valid_credential(**kwargs, preferred_email=failed_email, only_preferred=True,
                                              excluded_emails=context.excluded)
    return selected


async def stream_request(body: Dict[str, Any], native: bool = False,
                         headers: Optional[Dict[str, str]] = None, log_ctx: Optional[Dict[str, Any]] = None,
                         *, context: GenerationContext | None = None):
    async with aclosing(_generation(body, headers, log_ctx, context or GenerationContext(),
                                    streaming=True, native=native)) as result:
        async for item in result:
            yield item


async def non_stream_request(body: Dict[str, Any], headers: Optional[Dict[str, str]] = None,
                             log_ctx: Optional[Dict[str, Any]] = None) -> Response:
    async with aclosing(_generation(body, headers, log_ctx, GenerationContext(), streaming=False)) as result:
        return await anext(result)


# ==================== 模型和配额查询 ====================

# 模型列表白名单家族（名字包含即放行）
_MODEL_FAMILY_WHITELIST = ("claude", "gemini", "gpt", "argon")


def _is_listable_model(model_id: str) -> bool:
    """模型列表过滤：剔除 disabled 模型与白名单家族之外的杂牌模型"""
    lowered = (model_id or "").lower()
    if "disabled" in lowered:
        return False
    return any(family in lowered for family in _MODEL_FAMILY_WHITELIST)


async def fetch_credential_models(
    access_token: str, project_id: str = "", api_url: Optional[str] = None,
    *, on_failure=None,
) -> Optional[List[str]]:
    """查询指定凭证的真实模型能力；失败返回 None，成功的空列表仍为空集合。"""
    if not access_token:
        return None
    headers = build_antigravity_headers(access_token, model_name="agent")
    try:
        response = await post_async(
            url=f"{api_url or await get_antigravity_api_url()}/v1internal:fetchAvailableModels",
            json={"project": project_id} if project_id else {},
            headers=headers,
            timeout=15.0,
        )
        if response.status_code != 200:
            log.warning(f"[ANTIGRAVITY] Failed to fetch models ({response.status_code})")
            if on_failure is not None:
                await on_failure(parse_upstream_failure("discovery", response.status_code,
                                                       response.content, response.headers))
            return None
        data = response.json()
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, dict):
            log.warning("[ANTIGRAVITY] 模型能力响应缺少 models 字典")
            return None
        return sorted(
            model_id for model_id, info in models.items()
            if isinstance(model_id, str) and "disabled" not in model_id.lower()
            and not (isinstance(info, dict) and (
                info.get("disabled") is True or info.get("isDisabled") is True
            ))
        )
    except Exception as e:
        log.error(f"[ANTIGRAVITY] Failed to fetch models: {e}")
        return None


# 只管理正在运行的刷新任务，不保存模型能力结果。
_model_refresh_tasks: dict[tuple, asyncio.Task] = {}
_model_refresh_forced: set[tuple] = set()
_model_refresh_semaphore = asyncio.Semaphore(8)


async def refresh_credential_models(
    email: str, credential_data: Optional[Dict[str, Any]] = None,
    *, force: bool = True, api_url: Optional[str] = None,
    policy: ErrorPolicy | None = None, apply_policy: bool = True,
    probe_deadline: float | None = None, on_failure=None,
) -> Optional[List[str]]:
    """统一 token 校验、模型能力查询、过滤和落库。"""
    api_url = api_url or await get_antigravity_api_url()
    database = await get_database()
    snapshot = await database.get_credential_models_info(email, api_url)
    if snapshot is None:
        return None
    if probe_deadline is not None:
        async with asyncio.timeout_at(probe_deadline):
            return await _refresh_credential_models(
                email, database, api_url, None, policy, apply_policy,
                force=force, probe_deadline=probe_deadline, on_failure=on_failure,
            )
    key = (email, snapshot["models_context"], snapshot["credential_data"].get("_credential_identity"),
           apply_policy, id(policy))
    task = _model_refresh_tasks.get(key)
    if task is not None and task.done():
        _finish_model_refresh(key, task)
        task = None
    if force:
        _model_refresh_forced.add(key)
    if task is None:
        task = asyncio.create_task(_refresh_credential_models(email, database, api_url, key, policy, apply_policy))
        _model_refresh_tasks[key] = task
        task.add_done_callback(lambda completed: _finish_model_refresh(key, completed))
    return await asyncio.shield(task)


def _finish_model_refresh(key, completed):
    if _model_refresh_tasks.get(key) is completed:
        _model_refresh_tasks.pop(key, None)
        _model_refresh_forced.discard(key)


async def _refresh_credential_models(email, database, api_url: str, key, policy, apply_policy,
                                     *, force=False, probe_deadline=None, on_failure=None):
    async with _model_refresh_semaphore:
        # 排队后重读数据库，复用其他进程刚写入的结果。
        snapshot = await database.get_credential_models_info(email, api_url)
        if snapshot is None:
            return None
        credential_data = snapshot["credential_data"]
        force = force or key in _model_refresh_forced
        if not force and not snapshot["needs_refresh"] and not await should_refresh_token(credential_data):
            return snapshot["supported_models"]
        if not force and snapshot["models_retry_after"] and snapshot["models_retry_after"] > time.time():
            return None
        if apply_policy:
            policy = policy or await ErrorPolicy.load()
        if await should_refresh_token(credential_data):
            if not apply_policy:
                return None
            token = oauth_refresh_policy.set(policy)
            try:
                credential_data = await refresh_token(dict(credential_data), email)
            finally:
                oauth_refresh_policy.reset(token)
            if credential_data is None:
                await database.save_credential_models(email, snapshot, None)
                return None
            snapshot = await database.get_credential_models_info(email, api_url)
            if snapshot is None:
                return None
            credential_data = snapshot["credential_data"]
        failure = None

        async def capture_failure(value):
            nonlocal failure
            failure = value

        deadline = probe_deadline or asyncio.get_running_loop().time() + 15
        retry = await get_retry_config() if apply_policy else None
        retries = max(0, retry["max_retries"]) if retry and retry["retry_enabled"] else 0
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    failure = None
                    models = await fetch_credential_models(
                        credential_data["access_token"], credential_data["project_id"], api_url,
                        on_failure=capture_failure,
                    )
                    if failure is None or not apply_policy:
                        break
                    action = policy.matched_action("discovery", failure)
                    if action is None:
                        break
                    if action.disable:
                        await _disable_current_credential(email, credential_data, failure.status, api_url)
                    # Discovery is bound to this credential; the selector handles switching.
                    delay = max(retry["retry_interval"], failure.retry_after or 0)
                    if action.disable or action.retry != "same" or not retries or (
                        asyncio.get_running_loop().time() + delay >= deadline
                    ):
                        if on_failure is not None:
                            on_failure(failure, action)
                        break
                    retries -= 1
                    await asyncio.sleep(delay)
        except TimeoutError:
            models = None
        # API 配置在请求期间变化时，不写入旧端点的结果。
        if api_url != await get_antigravity_api_url():
            return None
        if models is None and not apply_policy:
            return None
        if not await database.save_credential_models(email, snapshot, models):
            return None
        if models is None:
            return None
        info = await database.get_credential_models_info(email, api_url)
        return info["supported_models"] if info else None


async def fetch_available_models() -> List[Dict[str, Any]]:
    """将所有启用凭证的模型并集转为 OpenAI 格式，并保留已有 Claude 别名。"""
    model_ids = {model_id for model_id in await get_available_model_ids()
                 if _is_listable_model(model_id)}
    if "claude-sonnet-4-6" in model_ids:
        model_ids.add("claude-sonnet-4-6-thinking")
    if "claude-opus-4-6-thinking" in model_ids:
        model_ids.add("claude-opus-4-6")
    current_timestamp = int(datetime.now(timezone.utc).timestamp())
    return [model_to_dict(Model(
        id=model_id, object="model", created=current_timestamp, owned_by="google"
    )) for model_id in sorted(model_ids)]


async def fetch_quota_info(access_token: str, project_id: str = "") -> Dict[str, Any]:
    """
    获取指定凭证的额度信息（使用 retrieveUserQuotaSummary 获取 weekly+5h 分组配额）

    Args:
        access_token: Antigravity 访问令牌
        project_id: 凭证对应的项目 ID

    Returns:
        包含额度信息的字典，格式为：
        {
            "success": True/False,
            "models": {
                "bucket_id": {
                    "remaining": 0.95,
                    "resetTime": "12-20 10:30",
                    "resetTimeRaw": "2025-12-20T02:30:00Z",
                    "resetDays": 5,
                    "window": "weekly",
                    "group": "gemini 3 pro"
                }
            },
            "minResetDays": 5,
            "accountTier": "pro"/"normal",
            "isPro": True/False,
            "quotaGroups": [...],
            "source": "retrieveUserQuotaSummary",
            "error": "错误信息" (仅在失败时)
        }
    """

    headers = build_antigravity_headers(access_token, model_name="agent")

    url = f"{await get_antigravity_api_url()}/v1internal:retrieveUserQuotaSummary"
    payload: Dict[str, Any] = {}
    if project_id:
        payload["project"] = project_id

    log.info(f"[ANTIGRAVITY QUOTA] fetch_quota_info: project={project_id}, url={url}")

    try:
        response = await post_async(
            url=url,
            json=payload,
            headers=headers,
            timeout=30.0
        )

        if response.status_code != 200:
            error_text = response.text[:500]
            log.error(f"[ANTIGRAVITY QUOTA] fetch_quota_info 失败: {response.status_code} - {error_text}")
            return {"success": False, "error": f"API返回错误: {response.status_code} - {error_text}"}

        data = response.json()
        log.debug(f"[ANTIGRAVITY QUOTA] Raw response: {json.dumps(data, ensure_ascii=False)[:500]}")

        # 解析分组配额（weekly + 5h 双窗口）
        quota_groups: List[Dict[str, Any]] = []
        for g in data.get("groups", []):
            buckets = []
            for b in g.get("buckets", []):
                buckets.append({
                    "bucketId": b.get("bucketId", ""),
                    "displayName": b.get("displayName", ""),
                    "window": b.get("window", ""),
                    "resetTime": b.get("resetTime", ""),
                    "remainingFraction": b.get("remainingFraction", 0),
                    "description": b.get("description"),
                })
            quota_groups.append({
                "displayName": g.get("displayName", ""),
                "description": g.get("description"),
                "buckets": buckets,
            })

        # 从分组配额中推断账号类型和重置天数
        min_reset_days = None
        for group in quota_groups:
            for bucket in group.get("buckets", []):
                reset_time = bucket.get("resetTime", "")
                if reset_time:
                    try:
                        reset_dt = datetime.fromisoformat(reset_time.replace('Z', '+00:00'))
                        now = datetime.now(timezone.utc)
                        delta = reset_dt - now
                        reset_days = max(0, delta.days)
                        if min_reset_days is None or reset_days < min_reset_days:
                            min_reset_days = reset_days
                    except Exception:
                        pass

        # 判断账号类型: 根据 weekly 窗口重置周期推断
        is_pro = min_reset_days is not None and min_reset_days <= 1
        account_tier = "pro" if is_pro else "normal"

        # 构建配额映射（从分组数据展开，兼容旧格式）
        quota_info: Dict[str, Dict[str, Any]] = {}
        for group in quota_groups:
            group_name = group.get("displayName", "").lower()
            for bucket in group.get("buckets", []):
                bucket_id = bucket.get("bucketId", "")
                remaining = bucket.get("remainingFraction", 0)
                reset_time = bucket.get("resetTime", "")
                window = bucket.get("window", "")

                # 转换为北京时间
                reset_time_beijing = 'N/A'
                reset_days = None
                if reset_time:
                    try:
                        utc_date = datetime.fromisoformat(reset_time.replace('Z', '+00:00'))
                        # 转换为北京时间 (UTC+8)
                        beijing_date = utc_date + timedelta(hours=8)
                        reset_time_beijing = beijing_date.strftime('%m-%d %H:%M')
                        now = datetime.now(timezone.utc)
                        delta = utc_date - now
                        reset_days = max(0, delta.days)
                    except Exception as e:
                        log.warning(f"[ANTIGRAVITY QUOTA] Failed to parse reset time: {e}")

                quota_info[bucket_id] = {
                    "remaining": remaining,
                    "resetTime": reset_time_beijing,
                    "resetTimeRaw": reset_time,
                    "resetDays": reset_days,
                    "window": window,
                    "group": group_name,
                }

        log.info(
            f"[ANTIGRAVITY QUOTA] 解析到 {len(quota_groups)} 个分组, "
            f"{len(quota_info)} 个配额桶, tier={account_tier}"
        )
        return {
            "success": True,
            "models": quota_info,
            "minResetDays": min_reset_days,
            "accountTier": account_tier,
            "isPro": is_pro,
            "quotaGroups": quota_groups,
            "source": "retrieveUserQuotaSummary",
        }
    except Exception as e:
        log.error(f"[ANTIGRAVITY QUOTA] Failed to fetch quota: {e}")
        log.error(f"[ANTIGRAVITY QUOTA] Traceback: {traceback.format_exc()}")
        return {
            "success": False,
            "error": str(e)
        }
