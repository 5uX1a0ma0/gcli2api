# 模型能力与按需刷新

本分支整合上游 PR #452，并合并本地已获取的上游提交至 `f602621`。原上游 `su-kaka/agy2api` 在 2026-11-22 返回 404，此次合并使用已有 `origin/master`，不能据此确认远端已同步到最新版本。

模型能力保存在数据库中，所有路由、模型展示、OAuth 校验和手动刷新复用 `refresh_credential_models`；进程内只管理正在运行的刷新任务，不缓存模型集合。

## 能力如何更新

- `supported_models` 保存真实上游 ID；展示时补充现有 Claude 别名。`models_checked_at` 为 `NULL` 表示未知，成功的空列表表示没有可用模型。
- `models_context` 绑定 API 地址、项目与 OAuth 授权（Refresh Token）。没有 Refresh Token 的凭证仍按 Access Token 区分。上下文改变后，旧能力不参与路由或展示；同一授权下匹配的旧指纹仍兼容。散列不导出到客户端。
- 已验证的能力没有固定有效期。导入、检验、手动刷新，以及生成选号时刷新 OAuth Access Token 后都会探测。模型列表和生成选号仍可补查未知能力，没有定时扫描。
- 查询携带 project，超时 15 秒；过滤名称含 `disabled` 和详情中 `disabled` / `isDisabled` 为 `true` 的模型，保留零额度模型。
- 未知能力探测失败后退避 30 秒，不凭未知能力生成。已有能力的凭证补查失败时保留同上下文上次成功的能力和检查时间；只有新 Token 可用、凭证未禁用且已确认支持目标模型时才可继续生成。
- 单进程全局最多并发 8 个发现探测。不受生成探测时限约束、使用相同配置的同上下文刷新可合并；生成探测受本次请求的截止时间约束。手动刷新绕过退避。
- 条件写入拒绝已更换 Token、Project ID、API 地址或凭证版本的迟到结果。其他进程新写入的成功能力不会被更早的失败覆盖。

## 路由与凭证选择

每个生成请求读取一次候选快照，使用前逐项重读当前记录。排除已禁用、目标家族正在冷却或本次请求已排除的凭证后，依次尝试已确认支持且 Token 可用的凭证、已确认支持但需刷新 Token 的凭证、能力未知的凭证。最多为两个未知候选探测；已确认支持的凭证不占这两个名额。从第一次需要刷新或探测起共用 15 秒，排队、OAuth 刷新、模型发现和等待重试均计入。补查成功但上游不再返回目标模型时，该凭证不参与此次生成。

随机模式在同一候选层随机选择；会话缓存和 sticky 模式优先复用符合目标模型要求的原绑定。本次请求临时排除某凭证不会覆盖其绑定。Tier 只作为元信息，不决定模型能力或账号优先级。

旧 `disabled_credential_models` 表及其数据只为回滚保留，不再写入、读取或合并用于路由、模型展示或并集。生成或发现的 404 不会新增临时或永久模型禁用，也不会删除当前模型能力。生成 404 默认返回原始错误；只有成功发现的结果才更新能力列表。

## 上游错误规则

未配置覆盖时，使用以下规则；没有匹配的 HTTP 错误不默认重试或禁用凭证：

| 阶段 | 上游错误 | 默认动作 |
| --- | --- | --- |
| `generation`（生成） | 401、403 | `disable_and_switch` |
| `generation` | 429，`QUOTA_EXHAUSTED` | `switch` |
| `generation` | 429，`RATE_LIMIT_EXCEEDED` | `retry` |
| `generation` | 500、502、503 | `retry` |
| `discovery`（模型发现） | 401、403 | `disable_and_switch` |
| `oauth`（刷新 Token） | 400，`invalid_grant` | `disable_and_switch` |

`retry` 只重试同一凭证，重试前重新校验，失去资格时不隐式切换；`switch` 只在其他已验证候选上重试，不回退到本次已排除的凭证。`disable` 禁用当前凭证后停止，`disable_and_switch` 禁用后再切换，`return` 停止。禁用的是整张凭证，不是某个模型；禁用更新不会作用于已被替换的凭证。发现或 OAuth 是针对当前凭证的操作，不自行换账号；在选取生成凭证时，`switch` 由选取器继续尝试其他候选。

“配置管理 → 上游错误处理”或 `UPSTREAM_ERROR_RULES` 可设置规则数组。规则包含 `stage`、整数 `status`（400–599）、可选 `reason` 和 `action`。同阶段、状态下优先匹配原因（忽略大小写），省略 `reason` 则匹配任意原因；重复的匹配条件不允许。生成与发现只读取 Antigravity 的结构化 `ErrorInfo.reason`，OAuth 只读取 `/token` 响应的 JSON `error` 字段；不通过错误文案推断原因，也不会把本地连接异常或空回复当成上游 HTTP 错误来禁用凭证。

优先级为有效的 `UPSTREAM_ERROR_RULES` 环境变量、数据库自定义规则、内置规则。自定义数组完整替换内置规则；`[]` 表示没有 HTTP 错误规则。旧 `AUTO_BAN_ERROR_CODES`、`RETRY_ERROR_CODES` 及同名面板字段已下线，数据库中已有的值不再参与决策。使用过旧覆盖策略的实例，升级时需要改成自定义规则。不影响独立的请求日志错误码。

`AUTO_BAN` 默认开启，关闭只跳过禁用动作。`RETRY_429_ENABLED` 默认开启，`RETRY_429_INTERVAL` 默认 1 秒。最大重试次数依次读取 `UPSTREAM_MAX_RETRIES`、旧环境变量 `RETRY_429_MAX_RETRIES`（仅在新变量未设置时）、数据库 `upstream_max_retries`、旧数据库键 `retry_429_max_retries`，默认 5，设为 `0` 不重试。面板只保存新键；有效环境变量会锁定该字段。

同凭证重试至少等待配置的间隔，有有效上游重试提示时取较长者。生成、等待和流式抗截断续传共用一次 900 秒截止时间和生成重试次数，不因换凭证或续传重置；实际达到生成截止时间时返回 504。连接异常或空回复可按本地故障有限重试，不触发自动禁用。关闭重试、次数耗尽或无可用替代凭证时不继续尝试；已经输出内容的流中断后不重放。

## 限流冷却

生成请求返回带结构化 `QUOTA_EXHAUSTED` 原因的 429，且给出有效的未来配额重置时间时，先持久化该账号的模型家族冷却，再执行错误规则。没有可信时间时不写冷却，但默认仍可切换其他支持原模型的账号；本次没有可用替代时返回原始 429。冷却独立于重试和自动禁用开关，不改变模型列表。

冷却时间只取匹配的 `ErrorInfo.metadata.quotaResetTimeStamp` / `quotaResetTimestamp`，或有效的 `quotaResetDelay`；无有效值时不补一个固定冷却时间。`RetryInfo.retryDelay` 或 HTTP `Retry-After` 是同凭证重试的等待提示，不是持久冷却依据。`RATE_LIMIT_EXCEEDED`、原因不明的 429、503 都不写配额冷却。

同一账号的同一家族保留最长冷却时间，并发写入不同家族时合并保存。成功请求只清理已过期冷却，迟到的成功不会撤销刚收到的冷却。流已输出内容后发生符合条件的配额耗尽，仍记录冷却并返回错误，但不重放已有内容。

## 面板和兼容

- `POST /creds/refresh-models/{email}` 手动刷新并返回模型列表、数量和检查时间。
- `/creds/batch-action` 接受 `refresh_models`；面板批量刷新复用批量任务的进度、停止和互斥逻辑。
- 凭证摘要提供有效 `supported_models` 和 `models_checked_at`。模型弹窗展示数量、时间、列表、刷新和错误状态，支持键盘、手机和横屏。
- 模型列表查询补查能力未知且不在退避期的启用凭证后返回已确认模型的并集，不受生成请求的两个探测名额限制。家族冷却和旧模型禁用归档不影响展示。
- OAuth 添加、检验、JSON 和 ZIP 导入都会探测能力；发现失败不阻断凭证保存。导入复用未过期 Token，探测失败可沿用同一上下文的已验证能力；导入文件自带的模型列表不会用于路由。
- 导出增加 `supported_models` 和 `models_checked_at`，旧格式仍可导入。同上下文已有的有效数据库能力不被导入列表覆盖。
- 去重合并模型冷却，不合并不同凭证的能力列表或旧模型禁用归档。归档仍留在原邮箱下；保留项的授权或 Project ID 改变后，原能力失效。
- SQLite 和 PostgreSQL 启动时补齐能力列和 `credential_revision`，并移除旧 `paid` / `paid_checked_at` 字段及 `free_account_priority_enabled` 配置；保留凭证、其他配置、请求日志和旧模型禁用归档。旧免费优先环境变量不再参与配置，旧面板提交该配置时忽略它。

## 本次验证

后端全量回归 735 项通过，未设置 `GCLI_TEST_POSTGRESQL_URI`，跳过 1 项 PostgreSQL 迁移测试。10 项 Node 单测、`pnpm build` 和 Chromium 面板回归均通过。上游 HTTP/OAuth 响应均为模拟，没有对真实账号发起生成或能力探测。

## 历史验证记录（2026-11-23）

Python 使用仓库现有 `.venv/Scripts/python.exe`，前端使用 `pnpm`，没有更换依赖管理方式或创建虚拟环境。

```bash
# GCLI_TEST_POSTGRESQL_URI 必须指向隔离的测试数据库
GCLI_TEST_POSTGRESQL_URI=<isolated-test-uri> .venv/Scripts/python.exe -m pytest tests -q --tb=short
node --test tests/test_batch_verification.mjs tests/test_error_codes.mjs tests/test_prompt_rewrite_rules.mjs
cd frontend
pnpm build
cd ..
node tests/credential-browser.mjs
```

回归覆盖按模型分配账号、会话和粘性绑定、模型刷新、永久禁用、限流冷却、数据库迁移、凭证去重和身份改写。浏览器覆盖模型弹窗、成功空列表、刷新失败与恢复、批量刷新停止/部分失败、批量校验、配置保存、键盘、桌面、手机、横屏及减少动态效果。

后端 693 项通过，SQLite 和隔离 PostgreSQL 16 上的旧字段清理、能力补列和数据保留均通过验证。Node 回归和 `pnpm build` 通过；浏览器回归通过并保存 31 张截图，确认旧标记、筛选、优先级开关和识别请求均已移除。

浏览器脚本将报告和截图保存到 `/tmp/gcli-credential-browser-proof/`。后端全量回归输出为 `/tmp/gcli-paid-removal-python-tests-final.log`。`dist` 由本次 `pnpm build` 重新生成。

当时的验证使用模拟上游 HTTP/OAuth 响应，没有对真实账号发起生成或能力探测。
