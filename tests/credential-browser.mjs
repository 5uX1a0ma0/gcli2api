/** Run after pnpm build; uses the existing Chromium and mocked panel endpoints. */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import http from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../", import.meta.url));
const output = process.env.GCLI_BROWSER_PROOF_DIR || "/tmp/gcli-credential-browser-proof";
await mkdir(output, { recursive: true });
const accounts = Array.from({ length: 12 }, (_, index) => ({
  email: index === 8 ? "very-long-account-identifier-with-1234567890-and-many-segments@example.test"
    : `account-${index}@example.test`,
  disabled: index === 3, error_codes: index === 3 ? [403] : [], model_cooldowns: {},
  tier: "pro", project_id: "original-project",
  supported_models: ["claude-sonnet-4-6", "gemini-3.8-flash"], models_checked_at: Date.now() / 1000,
}));
const settings = {
  auto_ban_enabled: true, credential_select_mode: "cache",
  auto_ban_error_codes: [403], retry_error_codes: [400, 403, 429, 500, 503],
  request_log_error_codes: [400], request_log_enabled: true,
  prompt_rewrite_enabled: false, prompt_rewrite_use_default_keywords: true,
  prompt_rewrite_cloak_enabled: false,
  prompt_rewrite_rules: [["Legacy Client", "Antigravity"]],
  sensitive_words_enabled: false, sensitive_words: ["Legacy Client"],
  model_rewrite_enabled: true, model_rewrite_rules: [["^gpt-4$", "gemini-2.5-flash"]],
};
const upstreamPreset = [
  { stage: "generation", status: 401, action: "disable_and_switch" },
  { stage: "generation", status: 429, reason: "QUOTA_EXHAUSTED", action: "switch" },
  { stage: "oauth", status: 400, reason: "invalid_grant", action: "disable_and_switch" },
];
const diagnostics = [];
let diagnosticOutcome = "verified";
let envLocked = [], dedupScenario = "partial";
const dedupRequests = [];
let scenario = "partial", active = 0, peak = 0, summaries = 0, empty = false;
const checks = [], saves = [], unexpected = [], exceptions = [], captures = [];
const modelChecks = [];
let modelScenario = "success", modelActive = 0, modelPeak = 0;
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, "http://localhost");
  const send = (body, status = 200) => {
    if (!res.destroyed) { res.writeHead(status, { "content-type": "application/json" }); res.end(JSON.stringify(body)); }
  };
  try {
    if (url.pathname === "/version/info") return send({ version: "test" });
    if (url.pathname === "/config/get") return send({ config: settings, env_locked: envLocked,
      upstream_error_rule_defaults: upstreamPreset });
    if (url.pathname === "/config/save") {
      let body = ""; for await (const chunk of req) body += chunk;
      const config = JSON.parse(body).config; saves.push(config);
      const saved = Object.fromEntries(Object.entries(config).filter(([key]) => !envLocked.includes(key)));
      Object.assign(settings, saved);
      if (saved.upstream_error_rules === null) delete settings.upstream_error_rules;
      settings.sensitive_words_enabled = settings.prompt_rewrite_enabled;
      settings.sensitive_words = settings.prompt_rewrite_rules.map(([name]) => name);
      return send({ message: "配置保存成功", saved_config: saved });
    }
    if (url.pathname === "/creds/status") {
      assert.equal(url.searchParams.has("paid_filter"), false);
      summaries++;
      return send({ items: empty ? [] : accounts, total: empty ? 0 : accounts.length,
        stats: { total: accounts.length, normal: accounts.filter((account) => !account.disabled).length,
          disabled: accounts.filter((account) => account.disabled).length } });
    }
    if (url.pathname === "/creds/deduplicate") {
      assert.equal(req.method, "POST");
      let raw = ""; for await (const chunk of req) raw += chunk;
      const body = JSON.parse(raw); dedupRequests.push(body);
      if (dedupScenario === "slow") await delay(2000);
      if (dedupScenario === "error") return send({ detail: "扫描失败，请重试" }, 500);
      if (!body.dry_run && dedupScenario === "conflict") {
        return send({ detail: "凭证已变化，请重新扫描后再去重" }, 409);
      }
      const scope = body.emails ?? accounts.map((account) => account.email);
      const duplicates = scope.length > 8 ? [scope[1], scope[8]] : [scope[1]];
      const groups = dedupScenario === "empty" || scope.length < 2 ? [] : [{
        actual_email: "actual-account-with-a-long-identifier-and-many-segments@example.test",
        keep_email: scope[0], duplicate_emails: duplicates,
      }];
      const errors = dedupScenario !== "empty" && scope.length > 2
        ? [{ email: scope[2], message: "查询实际邮箱失败，已保留凭证" }] : [];
      const duplicateCount = groups.length ? duplicates.length : 0;
      if (!body.dry_run) {
        assert.equal(body.preview, "test-preview");
        for (const group of groups) for (const email of group.duplicate_emails) {
          accounts.splice(accounts.findIndex((account) => account.email === email), 1);
        }
      }
      return send({ dry_run: body.dry_run, total_count: scope.length,
        verified_count: scope.length - errors.length, duplicate_count: duplicateCount,
        removed_count: body.dry_run ? 0 : duplicateCount, groups, errors, preview: "test-preview" });
    }
    if (url.pathname.startsWith("/creds/verify-project/")) {
      assert.equal(req.method, "POST");
      const email = decodeURIComponent(url.pathname.slice("/creds/verify-project/".length));
      const index = accounts.findIndex((account) => account.email === email); assert(index >= 0);
      checks.push(email); peak = Math.max(peak, ++active); const current = scenario;
      await delay(current === "partial" ? (index < 4 ? 350 : 1400) : 650); active--;
      if (current === "partial" && index === 1) return send({ detail: "上游暂时不可用" }, 500);
      if (current === "partial" && index === 2) return send({ success: false, error: "Project ID 检验失败" });
      Object.assign(accounts[index], { project_id: `verified-${index}`, tier: "ultra", disabled: false, error_codes: [] });
      return send({ success: true, email, project_id: accounts[index].project_id, subscription_tier: "ultra" });
    }
    if (url.pathname.startsWith("/creds/refresh-models/")) {
      assert.equal(req.method, "POST");
      const email = decodeURIComponent(url.pathname.slice("/creds/refresh-models/".length));
      const account = accounts.find((item) => item.email === email); assert(account);
      const current = modelScenario;
      modelChecks.push(email); modelPeak = Math.max(modelPeak, ++modelActive);
      await delay(current === "batch" ? 650 : 250); modelActive--;
      if (current === "failure" || (current === "batch" && email === "account-1@example.test")) {
        return send({ detail: "刷新模型失败，请重试" }, 503);
      }
      Object.assign(account, {
        supported_models: current === "empty" ? [] : ["claude-opus-5-5-high", "gemini-4-argon-high",
          "gemini-very-long-upstream-model-identifier-with-many-characters-for-mobile-overflow-verification"],
        models_checked_at: Date.now() / 1000,
      });
      return send({ success: true, email, supported_models: account.supported_models,
        models_checked_at: account.models_checked_at, count: account.supported_models.length });
    }
    if (url.pathname.startsWith("/creds/test/")) {
      const email = decodeURIComponent(url.pathname.slice("/creds/test/".length));
      diagnostics.push(email);
      const hint = {
        verified: { success: true, status_code: 200, message: "模型已返回文本，生成验证通过。" },
        quota_exhausted: { success: false, status_code: 429, message: "此模型额度已用尽，未验证生成。",
          reason: "QUOTA_EXHAUSTED", quota_reset_at: Date.now() / 1000 + 60 },
        rate_limited: { success: false, status_code: 429, message: "上游限制了请求速率，未验证生成。",
          reason: "RATE_LIMIT_EXCEEDED", retry_after: 5 },
        unknown_429: { success: false, status_code: 429, message: "上游返回 429，原因不明，未验证生成。" },
        upstream_error: { success: false, status_code: 401, message: "上游拒绝了生成请求，未验证生成。" },
      }[diagnosticOutcome];
      return send({ ...hint, outcome: diagnosticOutcome, model: "gemini-3.8-flash", email });
    }
    if (url.pathname.startsWith("/creds/model-status/")) {
      unexpected.push(url.pathname); return send({ detail: "Unexpected model request" }, 500);
    }
    const name = url.pathname === "/" ? "index.html" : url.pathname.slice(1);
    const data = await readFile(path.join(root, "dist", name));
    res.writeHead(200, { "content-type": name.endsWith(".js") ? "text/javascript"
      : name.endsWith(".css") ? "text/css" : "text/html" }); res.end(data);
  } catch (error) { send({ detail: String(error) }, 500); }
});
await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
const browser = spawn(process.env.CHROMIUM_BINARY || "chromium", [
  "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
  "--disable-background-networking", "--remote-debugging-port=0",
  `--user-data-dir=${output}/browser-${process.pid}`, "about:blank",
], { stdio: ["ignore", "ignore", "pipe"] });
let browserLog = ""; browser.stderr.on("data", (chunk) => { browserLog += chunk; });
let socket;
try {
  const deadline = Date.now() + 15000;
  while (!/DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/.test(browserLog)) {
    if (Date.now() > deadline || browser.exitCode != null) throw Error(`Browser launch failed: ${browserLog}`);
    await delay(100);
  }
  const port = browserLog.match(/DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/)[1];
  const tabs = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  socket = new WebSocket(tabs.find((tab) => tab.type === "page").webSocketDebuggerUrl);
  await new Promise((resolve, reject) => { socket.addEventListener("open", resolve); socket.addEventListener("error", reject); });
  let sequence = 0; const pending = new Map();
  socket.addEventListener("message", ({ data }) => {
    const message = JSON.parse(data);
    if (message.method === "Runtime.exceptionThrown") exceptions.push(message.params.exceptionDetails);
    const request = pending.get(message.id);
    if (request) { pending.delete(message.id); message.error ? request.reject(message.error) : request.resolve(message.result); }
  });
  const cdp = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++sequence; pending.set(id, { resolve, reject }); socket.send(JSON.stringify({ id, method, params }));
  });
  const evaluate = async (expression) => {
    const result = await cdp("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
    if (result.exceptionDetails) throw Error(JSON.stringify(result.exceptionDetails));
    return result.result.value;
  };
  const waitFor = async (condition, label) => {
    const until = Date.now() + 15000;
    while (Date.now() < until) { if (await condition()) return; await delay(50); }
    throw Error(`Timeout: ${label}`);
  };
  const hasText = (text) => evaluate(`document.body?.innerText.includes(${JSON.stringify(text)}) ?? false`);
  const button = (text) => `[...document.querySelectorAll('button')].find(b=>b.textContent.trim()===${JSON.stringify(text)})`;
  const click = (text) => evaluate(`(()=>{const b=${button(text)};if(!b||b.disabled)throw Error('Unavailable button');b.click();})()`);
  const listReady = () => waitFor(() => evaluate(`document.querySelectorAll('input[aria-label^=\"选择凭证 \" ]').length===${accounts.length}
    && ${button("刷新状态")}?.disabled===false
    && [...document.querySelectorAll('button[title="点击查看或刷新该凭证支持的模型列表"]')].every(b=>!b.disabled)`), "credential list ready for interaction");
  const select = async (count) => {
    await evaluate(`document.querySelectorAll('input[aria-label^="选择凭证 "]').forEach((i,index)=>{if(index<${count}&&!i.checked)i.click();})`);
    await waitFor(() => hasText(`已选 ${count} 项`), "selection");
  };
  const viewport = (width, height, mobile = false) => cdp("Emulation.setDeviceMetricsOverride", { width, height, mobile, deviceScaleFactor: 1 });
  const capture = async (name, full = false, target = "[role=progressbar]") => {
    await evaluate("document.fonts.ready.then(() => true)");
    if (full) await evaluate("window.scrollTo(0,0)");
    else await evaluate(`document.querySelector(${JSON.stringify(target)})?.scrollIntoView({block:'center'})`);
    await delay(250);
    const params = { format: "png", captureBeyondViewport: full };
    if (full) { const { cssContentSize: size } = await cdp("Page.getLayoutMetrics");
      params.clip = { x: 0, y: 0, width: size.width, height: size.height, scale: 1 }; }
    const data = await cdp("Page.captureScreenshot", params);
    const file = path.join(output, `${name}.png`); await writeFile(file, Buffer.from(data.data, "base64")); captures.push(file);
  };
  await cdp("Runtime.enable"); await cdp("Page.enable");
  await cdp("Page.addScriptToEvaluateOnNewDocument", { source: "localStorage.setItem('panelToken','browser-test')" });
  await viewport(1440, 1000); await cdp("Page.navigate", { url: `http://127.0.0.1:${server.address().port}/` });
  await waitFor(() => hasText("凭证管理"), "navigation"); await click("凭证管理"); await listReady();
  assert.equal(await hasText("Paid"), false); assert.equal(modelChecks.length, 0);
  assert.equal(await evaluate(`${button("批量检验")}.disabled`), true);
  await capture("desktop-before", true);
  const openModels = async (index) => {
    await evaluate(`document.querySelectorAll('button[title="点击查看或刷新该凭证支持的模型列表"]')[${index}].click()`);
    await waitFor(() => evaluate("!!document.querySelector('[role=dialog]')"), "models dialog");
  };
  await openModels(0); assert(await hasText("模型数：2")); assert(await hasText("更新时间："));
  await capture("desktop-models-before", false, "[role=dialog]");
  modelScenario = "empty"; await click("刷新模型列表");
  await waitFor(() => hasText("该凭证暂无可用模型。"), "known empty models");
  assert(await hasText("模型数：0")); assert(await hasText("模型 0"));
  modelScenario = "failure"; await click("刷新模型列表");
  await waitFor(() => hasText("刷新模型失败，请重试"), "model refresh failure");
  assert(await hasText("模型数：0")); await capture("desktop-models-error", false, "[role=dialog]");
  modelScenario = "success"; await click("刷新模型列表");
  await waitFor(async () => await hasText("模型数：3") && await hasText("claude-opus-5-5-high"), "models refreshed and visible");
  assert(await hasText("claude-opus-5-5-high")); assert.equal(accounts[0].supported_models.length, 3);
  await capture("desktop-models-after", false, "[role=dialog]");
  await click("关闭"); await listReady();
  await viewport(390, 844, true); await openModels(8);
  await click("刷新模型列表"); await waitFor(() => hasText("模型数：3"), "mobile models refreshed");
  assert.equal(await evaluate("document.documentElement.scrollWidth<=innerWidth"), true);
  await capture("mobile-models", false, "[role=dialog]");
  await viewport(844, 390, true); await capture("landscape-models", false, "[role=dialog]");
  assert.equal(await evaluate("document.documentElement.scrollWidth<=innerWidth"), true);
  assert.equal(await evaluate("(()=>{const rect=document.querySelector('[role=dialog]').getBoundingClientRect();return rect.top>=16&&rect.bottom<=innerHeight-16})()"), true);
  await cdp("Input.dispatchKeyEvent", { type: "keyDown", key: "Escape", code: "Escape", windowsVirtualKeyCode: 27 });
  await waitFor(() => evaluate("!document.querySelector('[role=dialog]')"), "keyboard close models");
  await viewport(1440, 1000); await listReady();
  assert.equal(await hasText("Paid"), false);
  await select(8); const before = summaries;
  await click("批量检验"); await waitFor(() => checks.length === 4, "first workers");
  assert.equal(await evaluate(`${button("刷新状态")}.disabled`), true);
  assert.equal(await evaluate("[...document.querySelectorAll('button[aria-haspopup=listbox]')].every(b=>b.disabled)"), true);
  await waitFor(() => evaluate("Number(document.querySelector('[role=progressbar]')?.getAttribute('aria-valuenow'))===4"), "progress");
  await capture("desktop-running"); await waitFor(() => hasText("批量检验完成"), "completion");
  assert.equal(checks.length, 8); assert.equal(peak, 4); assert.equal(summaries, before + 1);
  assert(await hasText("成功 6")); assert(await hasText("失败 2")); assert.equal(accounts[10].project_id, "original-project");
  await click("查看检验结果"); assert(await hasText("上游暂时不可用")); assert(await hasText("Project ID 检验失败"));
  assert.equal(await evaluate("document.querySelectorAll('#batch-verification-results li').length"), 8);
  await capture("desktop-results");
  scenario = "success"; const beforeStop = checks.length; await select(12); await click("批量检验");
  await waitFor(() => checks.length === beforeStop + 4, "stop workers"); await click("停止后续检验");
  await waitFor(() => hasText("批量检验已停止"), "stopping"); assert.equal(checks.length, beforeStop + 4); assert(await hasText("未检验 8"));
  await capture("desktop-stopped");
  const beforeUnmount = checks.length; await select(12); await click("批量检验");
  await waitFor(() => checks.length === beforeUnmount + 4, "unmount workers"); await click("批量导入");
  await delay(900); assert.equal(checks.length, beforeUnmount + 4);
  await click("配置管理"); const toggle = "document.querySelector('[role=switch][aria-label=\"启用自动封禁\"]')";
  await waitFor(() => evaluate(`!!${toggle}`), "config toggle"); assert.equal(await evaluate(`${toggle}.getAttribute('aria-checked')`), "true");
  assert.equal(await hasText("免费账户优先"), false);
  await click("缓存匹配（推荐）"); await click("完全随机");
  await evaluate(`${toggle}.click()`); await waitFor(() => evaluate(`${toggle}.getAttribute('aria-checked')==='false'`), "toggle changed");
  await click("保存配置"); await waitFor(() => hasText("配置保存成功"), "saved"); assert.equal(saves[0].auto_ban_enabled, false);
  assert.equal(saves[0].credential_select_mode, "random"); assert.equal("free_account_priority_enabled" in saves[0], false);
  await click("关闭"); await click("凭证管理"); await listReady(); await click("配置管理");
  await waitFor(() => evaluate(`${toggle}?.getAttribute('aria-checked')==='false'`), "saved reentry");
  assert(await hasText("完全随机")); assert.equal(await hasText("免费账户优先"), false);
  await evaluate(`${toggle}.focus()`); await cdp("Input.dispatchKeyEvent", { type: "keyDown", key: " ", code: "Space", windowsVirtualKeyCode: 32 });
  await cdp("Input.dispatchKeyEvent", { type: "keyUp", key: " ", code: "Space", windowsVirtualKeyCode: 32 });
  await waitFor(() => evaluate(`${toggle}.getAttribute('aria-checked')==='true'`), "keyboard toggle");
  await viewport(390, 844, true); await evaluate(`${toggle}.scrollIntoView({block:'center'})`); await capture("mobile-settings");
  await cdp("Emulation.setEmulatedMedia", { features: [{ name: "prefers-reduced-motion", value: "reduce" }] });
  await click("凭证管理"); await listReady(); await select(12); const beforeMobile = checks.length;
  await click("批量检验"); await waitFor(() => checks.length === beforeMobile + 4, "mobile workers");
  assert.equal(await evaluate("getComputedStyle(document.querySelector('[role=progressbar]>div')).transitionProperty"), "none");
  assert.equal(await evaluate("[...document.querySelectorAll('svg.animate-spin')].every(svg=>getComputedStyle(svg).animationName==='none')"), true);
  await capture("mobile-running"); await waitFor(() => hasText("批量检验完成"), "mobile done"); await click("查看检验结果");
  assert.equal(await evaluate("document.documentElement.scrollWidth<=innerWidth"), true); await capture("mobile-results", true);
  await viewport(844, 390, true); await capture("landscape-results"); assert.equal(await evaluate("document.documentElement.scrollWidth<=innerWidth"), true);

  // Model refresh shares progress, cancellation and mutual exclusion with verification.
  await viewport(1440, 1000); modelScenario = "batch";
  await select(12); const beforeModels = modelChecks.length;
  await click("批量刷新模型"); await waitFor(() => modelChecks.length === beforeModels + 4, "model batch workers");
  assert.equal(await evaluate(`${button("批量检验")}.disabled`), true);
  assert.equal(await evaluate(`${button("邮箱去重")}.disabled`), true);
  await click("停止后续刷新"); await waitFor(() => hasText("批量刷新已停止"), "model batch stopped");
  assert.equal(modelChecks.length, beforeModels + 4); assert(await hasText("未刷新 8"));
  await select(12); await click("批量刷新模型");
  await waitFor(() => hasText("批量刷新完成"), "model batch complete");
  assert(await hasText("成功 11")); assert(await hasText("失败 1"));
  await click("查看刷新结果"); assert(await hasText("刷新模型失败，请重试"));
  assert.equal(modelPeak, 4); await capture("desktop-model-batch-results");
  await viewport(390, 844, true); await capture("mobile-model-batch-results");
  assert.equal(await evaluate("document.documentElement.scrollWidth<=innerWidth"), true);

  await viewport(1440, 1000); await listReady();
  for (const [outcome, title, detail] of [
    ["verified", "生成验证通过", "模型已返回文本"],
    ["quota_exhausted", "模型额度已用尽", "额度重置："],
    ["rate_limited", "请求速率受限", "上游建议等待 5 秒"],
    ["unknown_429", "上游 429：原因不明", "未验证生成"],
    ["upstream_error", "未验证生成", "上游 HTTP 401"],
  ]) {
    diagnosticOutcome = outcome;
    await evaluate("document.querySelector('button[title=测试凭证]').click()");
    await waitFor(() => hasText(`${title}: ${accounts[0].email}`), `diagnostic: ${outcome}`);
    assert(await hasText(detail) && await hasText("模型：gemini-3.8-flash"));
    assert.equal(diagnostics.at(-1), accounts[0].email);
    if (outcome !== "verified") assert.equal(await hasText(`生成验证通过: ${accounts[0].email}`), false);
    if (outcome === "quota_exhausted") await capture("credential-diagnostic-quota");
    await click("关闭");
    await listReady();
  }

  // All error-code fields preserve invalid drafts, block save, and normalize valid input.
  await viewport(1440, 1000); await click("配置管理");
  await waitFor(() => evaluate("!!document.getElementById('retry_error_codes')"), "retry code setting");
  const inputValue = async (id, value) => {
    await evaluate(`(()=>{const input=document.getElementById(${JSON.stringify(id)});input.focus();
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,${JSON.stringify(value)});
      input.dispatchEvent(new Event('input',{bubbles:true}));})()`);
    await waitFor(() => evaluate(`document.getElementById(${JSON.stringify(id)}).value===${JSON.stringify(value)}`), "input draft");
  };
  const saveCount = saves.length;
  for (const id of ["auto_ban_error_codes", "retry_error_codes", "request_log_error_codes"]) {
    await inputValue(id, "[403, 429");
    assert.equal(await evaluate(`document.getElementById(${JSON.stringify(id)}).getAttribute('aria-invalid')`), "true");
    assert.equal(await evaluate(`${button("保存配置")}.disabled`), true);
    await evaluate(`document.getElementById(${JSON.stringify(id)}).blur()`);
    assert.equal(await evaluate(`document.getElementById(${JSON.stringify(id)}).value`), "[403, 429");
  }
  await capture("desktop-code-errors", false, "#request_log_error_codes");
  assert.equal(saves.length, saveCount);
  await inputValue("auto_ban_error_codes", "403,400,403");
  await inputValue("retry_error_codes", "403,");
  assert.equal(await evaluate("document.getElementById('retry_error_codes').value"), "403,");
  await inputValue("retry_error_codes", "[502,429,502]");
  await inputValue("request_log_error_codes", "400oops,429");
  assert.equal(await evaluate("document.getElementById('request_log_error_codes').getAttribute('aria-invalid')"), "true");
  await viewport(390, 844, true); await capture("mobile-code-error", false, "#request_log_error_codes");
  assert.equal(await evaluate("document.documentElement.scrollWidth<=innerWidth"), true);
  await inputValue("request_log_error_codes", "[429,400]");
  assert.equal(await evaluate(`${button("保存配置")}.disabled`), false);
  await click("保存配置"); await waitFor(() => hasText("配置保存成功"), "normalized codes saved");
  assert.deepEqual(saves.at(-1).auto_ban_error_codes, [400, 403]);
  assert.deepEqual(saves.at(-1).retry_error_codes, [429, 502]);
  assert.deepEqual(saves.at(-1).request_log_error_codes, [400, 429]);
  assert.equal(Object.hasOwn(saves.at(-1), "upstream_error_rules"), false);
  await click("关闭");
  assert.equal(await evaluate("document.getElementById('retry_error_codes').value"), "429, 502");
  await capture("mobile-codes-valid", false, "#retry_error_codes");
  await inputValue("retry_error_codes", "[]");
  assert(await hasText("空列表，不按状态码自动重试"));
  await inputValue("request_log_error_codes", "");
  assert(await hasText("留空使用默认错误码 400"));
  await click("保存配置"); await waitFor(() => hasText("配置保存成功"), "empty codes saved");
  assert.deepEqual(saves.at(-1).retry_error_codes, []);
  await click("关闭");
  envLocked = ["retry_error_codes"];
  await click("刷新配置");
  await waitFor(() => hasText("该配置已被环境变量锁定"), "environment locked codes");
  assert.equal(await evaluate("document.getElementById('retry_error_codes') == null"), true);
  assert(await hasText("该配置已被环境变量锁定"));
  envLocked = []; await click("刷新配置");
  await waitFor(() => evaluate("!!document.getElementById('retry_error_codes')"), "unlocked codes");

  assert(await hasText("内置规则") && await hasText("QUOTA_EXHAUSTED"));
  await click("自定义规则"); await click("新增上游错误规则");
  assert.equal(await evaluate(`${button("保存配置")}.disabled`), true);
  await evaluate("document.querySelector('#upstream_error_rules [aria-label=\"规则 4\"] input[type=number]').id='browser-rule-status'");
  await inputValue("browser-rule-status", "418");
  assert.equal(await evaluate(`${button("保存配置")}.disabled`), false);
  assert.equal(await evaluate("document.documentElement.scrollWidth<=innerWidth"), true);
  await capture("mobile-custom-upstream-rules", false, "#upstream_error_rules");
  await click("保存配置"); await waitFor(() => hasText("配置保存成功"), "custom rules saved");
  assert.deepEqual(saves.at(-1).upstream_error_rules, [...upstreamPreset,
    { stage: "generation", status: 418, action: "return" }]);
  assert.equal(Object.hasOwn(saves.at(-1), "retry_error_codes"), false);
  await click("关闭");
  await click("恢复默认规则"); await click("保存配置");
  await waitFor(() => hasText("配置保存成功"), "upstream defaults restored");
  assert.equal(saves.at(-1).upstream_error_rules, null);
  assert.deepEqual(settings.retry_error_codes, []);
  await click("关闭");
  envLocked = ["upstream_error_rules"]; settings.upstream_error_rules = upstreamPreset;
  await click("刷新配置");
  await waitFor(() => hasText("已由环境变量锁定"), "locked upstream rules");
  assert.equal(await evaluate("document.querySelector('#upstream_error_rules button') == null"), true);
  delete settings.upstream_error_rules; envLocked = []; await click("刷新配置");
  await waitFor(() => evaluate(`!!${button("自定义规则")}`), "unlocked upstream rules");

  // Identity mappings reuse the editor, with literal names and their own validation.
  await viewport(1440, 1000);
  assert(await hasText("提示词身份改写")); assert(await hasText("旧词条已迁移"));
  assert.equal(await evaluate("document.getElementById('prompt_rewrite_enabled').getAttribute('aria-checked')"), "false");
  assert.equal(await evaluate("document.getElementById('prompt_rewrite_use_default_keywords').getAttribute('aria-checked')"), "true");
  assert.equal(await evaluate("document.getElementById('prompt_rewrite_cloak_enabled').getAttribute('aria-checked')"), "false");
  assert.equal(await evaluate("document.getElementById('prompt_rewrite_rules-0-name').value"), "Legacy Client");
  assert.equal(await evaluate("document.getElementById('prompt_rewrite_rules-0-name').placeholder"), "例如 Codex");
  assert.equal(await evaluate("document.getElementById('prompt_rewrite_rules-0-replacement').placeholder"), "留空表示删除");
  assert.equal(await evaluate("document.getElementById('model_rewrite_rules-0-name').placeholder"), "匹配正则，如 ^gpt-4$");
  assert.equal(await evaluate("document.getElementById('prompt-rewrite-settings').textContent.includes('正则')"), false);
  assert.equal(await evaluate("getComputedStyle(document.getElementById('prompt_rewrite_enabled-note')).color"), "rgb(156, 163, 175)");
  await capture("desktop-prompt-before", false, "#prompt-rewrite-settings");
  await evaluate("document.getElementById('prompt_rewrite_enabled').click()");
  await waitFor(() => evaluate("document.getElementById('prompt_rewrite_enabled').getAttribute('aria-checked')==='true'"), "identity rewrite enabled");
  await inputValue("prompt_rewrite_rules-0-name", " Codex ");
  await inputValue("prompt_rewrite_rules-0-replacement", "");
  assert.equal(await evaluate("document.getElementById('prompt_rewrite_rules-0-replacement').getAttribute('aria-invalid')"), "false");
  assert.equal(await evaluate(`${button("保存配置")}.disabled`), false);
  await click("保存配置"); await waitFor(() => hasText("配置保存成功"), "empty replacement saved");
  assert.deepEqual(saves.at(-1).prompt_rewrite_rules, [["Codex", ""]]);
  await click("关闭");
  await waitFor(() => evaluate("document.getElementById('prompt_rewrite_rules-0-name')?.value==='Codex'"), "saved deletion mapping");
  assert.equal(await evaluate("document.getElementById('prompt_rewrite_rules-0-replacement').value"), "");
  await capture("desktop-prompt-deletion", false, "#prompt-rewrite-settings");
  await inputValue("prompt_rewrite_rules-0-name", "");
  assert.equal(await evaluate("document.getElementById('prompt_rewrite_rules-0-name').getAttribute('aria-invalid')"), "true");
  assert(await hasText("客户端名称不能为空；替换文本留空表示删除"));
  assert.equal(await evaluate(`${button("保存配置")}.disabled`), true);
  const beforeInvalidRules = saves.length;
  await capture("desktop-prompt-error", false, "#prompt-rewrite-settings");
  assert.equal(saves.length, beforeInvalidRules);
  await inputValue("prompt_rewrite_rules-0-name", " Codex ");
  await inputValue("prompt_rewrite_rules-0-replacement", " Bridge ");
  const addPromptRule = async () => {
    await evaluate("[...document.getElementById('prompt_rewrite_rules').querySelectorAll('button')].find(b=>b.textContent.trim()==='新增规则').click()");
  };
  await addPromptRule();
  await waitFor(() => evaluate("!!document.getElementById('prompt_rewrite_rules-1-name')"), "second identity mapping");
  assert.equal(await evaluate(`${button("保存配置")}.disabled`), true);
  await inputValue("prompt_rewrite_rules-1-name", "cOdEx");
  await inputValue("prompt_rewrite_rules-1-replacement", "Antigravity");
  assert.equal(await evaluate("document.getElementById('prompt_rewrite_rules-1-name').getAttribute('aria-label')"), "客户端名称，第 2 条");
  assert.equal(await evaluate(`${button("保存配置")}.disabled`), false);
  await evaluate("document.getElementById('prompt_rewrite_cloak_enabled').click()");
  await click("保存配置"); await waitFor(() => hasText("配置保存成功"), "identity mappings saved");
  assert.equal(saves.at(-1).prompt_rewrite_enabled, true);
  assert.equal(saves.at(-1).prompt_rewrite_cloak_enabled, true);
  assert.deepEqual(saves.at(-1).prompt_rewrite_rules, [["Codex", "Bridge"], ["cOdEx", "Antigravity"]]);
  assert.equal(Object.hasOwn(saves.at(-1), "sensitive_words"), false);
  assert.equal(Object.hasOwn(saves.at(-1), "sensitive_words_enabled"), false);
  await click("关闭");
  await waitFor(() => evaluate("document.getElementById('prompt_rewrite_rules-0-name')?.value==='Codex'"), "canonical saved identity rules");
  assert.equal(await evaluate("(()=>{const r=document.getElementById('prompt_rewrite_rules-1-replacement').getBoundingClientRect();return r.top>=120&&r.bottom<=innerHeight})()"), true);
  await capture("desktop-prompt-after", false, "#prompt-rewrite-settings");
  await viewport(390, 844, true); await capture("mobile-prompt-rules", false, "#prompt-rewrite-settings");
  assert.equal(await evaluate("document.documentElement.scrollWidth<=innerWidth"), true);
  assert.equal(await evaluate("getComputedStyle(document.getElementById('prompt_rewrite_enabled').querySelector('span:last-child')).transitionProperty"), "none");
  const removePromptRule = async () => evaluate("document.getElementById('prompt_rewrite_rules').querySelector('button[title=\"删除该规则\"]').click()");
  await removePromptRule(); await removePromptRule();
  await waitFor(() => hasText("暂无自定义规则；默认词表开启时仍会生效。"), "default keywords with empty custom rules");
  assert.equal(await evaluate(`${button("保存配置")}.disabled`), false);
  await evaluate("document.getElementById('prompt_rewrite_use_default_keywords').click()");
  await evaluate("document.getElementById('prompt_rewrite_enabled').click()");
  await click("保存配置"); await waitFor(() => hasText("配置保存成功"), "empty identity policy saved");
  assert.deepEqual(saves.at(-1).prompt_rewrite_rules, []);
  assert.equal(saves.at(-1).prompt_rewrite_use_default_keywords, false);
  assert.equal(saves.at(-1).prompt_rewrite_enabled, false);
  assert.equal(saves.at(-1).prompt_rewrite_cloak_enabled, true);
  await click("关闭");
  await evaluate("document.getElementById('prompt_rewrite_use_default_keywords').click()");
  await click("保存配置"); await waitFor(() => hasText("配置保存成功"), "built-in identity keywords saved");
  await click("关闭"); await capture("mobile-prompt-empty", false, "#prompt-rewrite-settings");
  envLocked = ["prompt_rewrite_enabled", "prompt_rewrite_use_default_keywords", "prompt_rewrite_rules", "prompt_rewrite_cloak_enabled", "sensitive_words_enabled", "sensitive_words"];
  await click("刷新配置");
  await waitFor(() => evaluate("document.getElementById('prompt-rewrite-settings')?.querySelectorAll('button').length===0"), "locked identity settings");
  assert.equal(await evaluate("document.getElementById('prompt-rewrite-settings').textContent.split('该配置已被环境变量锁定').length-1"), 4);
  await capture("mobile-prompt-locked", false, "#prompt-rewrite-settings");
  envLocked = []; await click("刷新配置");
  await waitFor(() => evaluate("!!document.getElementById('prompt_rewrite_enabled')"), "unlocked identity settings");

  // Scan selected records first; handle conflict, cancellation, errors and empty results.
  await viewport(1440, 1000); await click("凭证管理"); await listReady(); await select(3);
  await click("邮箱去重");
  assert.equal(await evaluate("document.querySelector('input[name=deduplication-scope][value=selected]').checked"), true);
  await click("扫描重复凭证"); await waitFor(() => hasText("可清理 1 项"), "selected preview");
  assert.deepEqual(dedupRequests.at(-1).emails, accounts.slice(0, 3).map((account) => account.email));
  assert.equal(accounts.length, 12); assert(await hasText("保留：account-0@example.test"));
  await capture("desktop-dedup-preview", false, "#credential-deduplication");
  await select(4); await waitFor(() => hasText("所选凭证已变化，请重新扫描"), "changed selection");
  assert.equal(await evaluate(`${button("确认去重（1 项）")} == null`), true);
  await evaluate("document.querySelectorAll('input[aria-label^=\"选择凭证 \" ]')[3].click()");
  await waitFor(() => hasText("已选 3 项"), "restored selection");
  await click("扫描重复凭证"); await waitFor(() => hasText("可清理 1 项"), "updated selected preview");
  dedupScenario = "conflict"; await click("确认去重（1 项）");
  await waitFor(() => hasText("凭证已变化，请重新扫描后再去重"), "stale preview");
  assert.equal(await evaluate(`${button("确认去重（1 项）")} == null`), true);
  assert.equal(accounts.length, 12); await capture("desktop-dedup-conflict", false, "#credential-deduplication");
  dedupScenario = "slow"; const beforeSlow = dedupRequests.length;
  await click("扫描重复凭证"); await waitFor(() => dedupRequests.length === beforeSlow + 1, "slow scan");
  assert.equal(await evaluate(`${button("刷新状态")}.disabled`), true);
  assert.equal(await evaluate("[...document.querySelectorAll('button[aria-haspopup=listbox]')].every(b=>b.disabled)"), true);
  await capture("desktop-dedup-running", false, "#credential-deduplication");
  await click("停止扫描"); await waitFor(() => hasText("扫描已停止，没有清理任何凭证"), "scan cancelled");
  assert.equal(accounts.length, 12);
  dedupScenario = "error"; await click("扫描重复凭证");
  await waitFor(() => hasText("扫描失败，请重试"), "scan error");
  dedupScenario = "empty"; await click("扫描重复凭证");
  await waitFor(() => hasText("未发现可清理的重复凭证"), "no duplicates");
  assert.equal(await evaluate(`${button("确认去重（1 项）")} == null`), true);
  dedupScenario = "partial";
  await evaluate("document.querySelector('input[name=deduplication-scope][value=all]').click()");
  await viewport(390, 844, true); await click("扫描重复凭证");
  await waitFor(() => hasText("可清理 2 项"), "all records preview");
  assert.equal(dedupRequests.at(-1).emails, null);
  await evaluate("document.querySelector('#credential-deduplication details').open=true");
  assert(await hasText("查询实际邮箱失败，已保留凭证"));
  await capture("mobile-dedup-preview", false, "#credential-deduplication");
  assert.equal(await evaluate("document.documentElement.scrollWidth<=innerWidth"), true);
  const beforeApply = summaries;
  await click("确认去重（2 项）"); await waitFor(() => hasText("邮箱去重完成，已清理 2 项"), "cleanup complete");
  await listReady(); assert.equal(accounts.length, 10); assert.equal(summaries, beforeApply + 1);
  assert(await hasText("已选 0 项"));
  assert.equal(dedupRequests.at(-1).dry_run, false); assert.equal(dedupRequests.at(-1).preview, "test-preview");
  const resultVisible = await evaluate("(()=>{const node=[...document.querySelectorAll('#credential-deduplication [role=status] span')].find(n=>n.textContent.includes('邮箱去重完成'));const rect=node.getBoundingClientRect();return rect.top>=0&&rect.bottom<=innerHeight})()");
  assert.equal(resultVisible, true);
  await capture("mobile-dedup-complete", false, "#credential-deduplication");
  await viewport(844, 390, true); await capture("landscape-dedup-complete", false, "#credential-deduplication");
  assert.equal(await evaluate("document.documentElement.scrollWidth<=innerWidth"), true);
  await evaluate("document.querySelector('button[aria-label=\"关闭邮箱去重\"]').click()");
  assert.equal(await evaluate(`${button("邮箱去重")}.getAttribute('aria-expanded')`), "false");
  empty = true; await click("刷新状态"); await waitFor(() => hasText("没有凭证"), "empty list");
  assert.deepEqual(unexpected, []); assert.deepEqual(exceptions, []);
  const report = { passed: true, checked: checks.length, peakConcurrency: peak, summaries,
     configSaves: saves.length, modelRefreshes: modelChecks.length, modelPeak, deduplicationRequests: dedupRequests.length,
     credentialDiagnostics: diagnostics.length, captures,
    states: ["model list", "model empty", "model failure", "model refresh", "model long names", "removed Paid UI", "model selection setting", "model batch stop", "model batch partial failure", "selected", "running", "partial failure", "stopped", "unmount", "saved setting", "keyboard", "mobile", "landscape", "reduced motion", "empty",
       "invalid code drafts", "normalized code save", "empty codes", "environment lock", "upstream rule defaults", "custom upstream rules", "restore upstream rules", "locked upstream rules", "credential diagnostic outcomes",
      "identity migration", "identity mapping edit", "identity empty replacement", "identity invalid name", "identity duplicate names",
      "identity save", "identity saved scroll position", "identity empty rules", "identity defaults off", "identity defaults on", "identity cloak independent", "identity environment lock",
      "selected deduplication", "changed selection", "all deduplication", "dedup preview", "conflict", "scan cancellation", "scan error", "no duplicates", "cleanup"] };
  await writeFile(path.join(output, "report.json"), JSON.stringify(report, null, 2)); console.log(JSON.stringify(report, null, 2));
} finally {
  socket?.close(); browser.kill(); await new Promise((resolve) => server.close(resolve));
}
