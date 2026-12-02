import {diagChoice, diagCount, diagError, diagPattern, diagTimestamp, diagUnknown, diagVersion, effortLabels, fallbackReasonLabels, formatDiagBool, formatDiagCapabilities,
  formatVerifiedChecks, latestServiceObservation, minimalToolsLabels, monitorPercent,
  permissionDetails, rebuildReasonLabels, stages, stopReasonLabels, supervisionLabels, toolsModeLabels, transportLabels} from "./formatters.js";

const diagConfigErrors = ["INVALID_THOUGHT_LEVEL", "INVALID_TOOLS_MODE", "UNSUPPORTED_AUDIO_MODALITY",
  "MODALITIES_DRIFT", "MISSING_SOURCE", "RUNTIME_CONFIG_DRIFT"];
const diagTurnFailures = ["error", "cancelled", "short_circuited"];
// 只保留已知的公开 Gemini 型号结构；目录也可能返回不透明 ID 或自定义别名。
const diagModelPattern = /^(?:models\/)?gemini-[0-9]{1,2}(?:\.[0-9]{1,2})?-(?:flash(?:-lite)?|pro|hydrogen|neon)(?:-(?:low|medium|high|xhigh|preview|exp|latest))?$/;
const diagKey = (value, labels) => typeof value === "string" && Object.hasOwn(labels, value) ? value : diagUnknown;
const diagModel = value => diagPattern(value, diagModelPattern) ? value : value ? "[已脱敏]" : diagUnknown;
const diagElapsed = value => diagCount(value) === diagUnknown ? diagUnknown : `${value}ms`;
const diagRatio = value => Number.isFinite(value) && value >= 0 && value <= 1 ? monitorPercent(value) : diagUnknown;
const diagList = (values, format) => Array.isArray(values) ? values.map(format).join(", ") || "无" : diagUnknown;



function formatDiagFallback(record) {
  const reason = diagKey(record?.fallback_reason, fallbackReasonLabels);
  const allowed = formatDiagBool(record?.fallback_allowed, "允许", "禁止");
  return reason === diagUnknown ? allowed : `${allowed}(${reason})`;
}

export function buildDiagnosticReport({setup, monitor: monitorSnapshot, monitorStale, quota: quotaDiag, policy = setup?.tool_policy, now} = {}) {
  const generatedAt = now instanceof Date ? now : diagTimestamp(now);
  const data = setup || {};
  const env = data.environment && typeof data.environment === "object" ? data.environment : {};
  const report = data.report && typeof data.report === "object" ? data.report : {};
  const routing = data.routing;
  const observed = latestServiceObservation(routing, monitorSnapshot?.routing);
  const ids = new Map(), tags = new Map();
  const monitorIds = new Map();
  const monitorRows = Array.isArray(monitorSnapshot?.instances) ? monitorSnapshot.instances : null;
  const providers = Array.isArray(data.providers) ? data.providers : [];
  const fallbacks = Array.isArray(routing?.explicit_fallback_ids) ? routing.explicit_fallback_ids : [];
  for (const id of [...providers.map(p => p?.id), routing?.configured_primary_id, routing?.resolved_primary_id, ...fallbacks]) {
    if (typeof id !== "string") continue;
    // 监控接口将 provider_id 截到 256 个 Unicode 码点。
    const prefix = [...id].slice(0, 256).join("");
    monitorIds.set(prefix, monitorIds.has(prefix) && monitorIds.get(prefix) !== id ? null : id);
  }
  const seenMonitorIds = new Set();
  for (const row of monitorRows ?? []) {
    const id = row?.provider_id;
    if (!id || typeof id !== "string") continue;
    if (seenMonitorIds.has(id)) monitorIds.set(id, null);
    seenMonitorIds.add(id);
  }
  const monitorId = id => monitorIds.has(id) ? monitorIds.get(id) : id;
  let instanceCount = 0;
  const instance = (id, tag = null) => {
    const hasId = typeof id === "string" && id.length > 0;
    const hasTag = diagPattern(tag, /^[0-9a-f]{32}$/);
    if (!hasId && !hasTag) return diagUnknown;
    const label = ids.get(id) || tags.get(tag) || `实例 #${++instanceCount}`;
    if (hasId) ids.set(id, label);
    if (hasTag) tags.set(tag, label);
    return label;
  };
  const timestamp = value => diagTimestamp(value) ? value.replace(/\+00:00$/, "Z") : diagUnknown;
  const lines = [
    "Antigravity ACP 脱敏诊断报告",
    `生成时间: ${Number.isFinite(generatedAt?.getTime()) ? generatedAt.toISOString() : diagUnknown}`,
    "",
    "[版本与平台]",
    `插件版本: ${diagVersion(env.plugin_version)}`,
    `AstrBot 版本: ${diagVersion(env.host_version)}`,
    `AGY CLI 版本（自检）: ${report.cli_version === "unrecognized" ? "无法识别" : diagVersion(report.cli_version)}`,
    `运行平台: ${diagChoice(env.system, ["Linux", "Windows", "Darwin", "FreeBSD", "OpenBSD", "NetBSD"])} · Python ${diagVersion(env.python)} · 容器=${formatDiagBool(env.container)}`,
  ];

  const doctorStatusLabels = {passed: "通过", blocked: "未通过", checking: "检测中", pending: "待检测"};
  const stage = diagKey(report.stage, stages);
  const stageText = stage === diagUnknown ? diagChoice(report.stage, ["configuration", "interrupted"]) : `${stage} (${stages[stage]})`;
  const doctorError = report.status === "pending" ? "未执行" : report.status === "checking" ? "检测中"
    : report.status === "passed" && report.error_code == null ? "无" : diagError(report.error_code);
  const permissionDetail = report.error_code === "PERMISSION" ? diagKey(report.permission_detail, permissionDetails) : diagUnknown;

  lines.push(
    "",
    "[环境自检]",
    `自检状态: ${doctorStatusLabels[diagKey(report.status, doctorStatusLabels)] ?? diagUnknown} · 阶段: ${stageText}`,
    `错误码: ${doctorError} · 退出码=${Number.isSafeInteger(report.exit_code) ? report.exit_code : diagUnknown}${data.action_error ? ` · 最近操作错误=${diagError(data.action_error)}` : ""}`,
    ...(permissionDetail === diagUnknown ? [] : [`CLI 权限: ${permissionDetails[permissionDetail]}`]),
    `可用模型数: ${diagCount(report.model_count)}`,
    `代理模式: ${diagChoice(report.proxy_mode, ["inherit", "custom", "direct"])} · 认证桥接: ${formatDiagBool(report.auth_bridge, "开启", "关闭")}`,
    `组件模式: ${diagChoice(report.customizations_mode, ["inherit", "minimal"])} · 精简状态: ${diagKey(report.minimal_tools_status, minimalToolsLabels)}`,
    `工具桥: ${diagKey(report.tool_bridge_transport, transportLabels)} · 进程托管: ${diagKey(report.process_supervision, supervisionLabels)}`,
    `ACP 能力声明: ${formatDiagCapabilities(report.advertised_capabilities)} · 内置读文件版本门槛=${formatDiagBool(report.verified_read, "已验证版本", "未验证")}`,
    `无生成实测: ${formatVerifiedChecks(report.verified_checks)}`,
    `插件范围告警: ${data.command_scope_warning === null || data.command_scope_warning === "" ? "无" : typeof data.command_scope_warning === "string" ? "存在" : diagUnknown}`,
  );

  lines.push(
    "",
    "[模型与工具策略]",
    `全局策略: 思考=${diagKey(data.global_effort, effortLabels)} · 工具总闸=${formatDiagBool(data.global_enable_tools, "开启", "关闭")} · 识图=${formatDiagBool(data.global_enable_images, "开启", "关闭")}`,
  );
  if (policy && Array.isArray(policy.tools)) {
    const notableTools = policy.tools
      .filter(t => ["read_file", "search_web"].includes(t?.id))
      .map(t => `${t.id}=${diagChoice(t.policy, ["deny", t.id === "read_file" ? "allow_once" : "allow"])}(cap=${diagChoice(t.capability, ["supported", "unsupported", "unverified", "experimental"])}, eff=${formatDiagBool(t.effective)})`);
    lines.push(
      `内置工具策略: ${notableTools.join(" · ") || diagUnknown} · 待重载=${formatDiagBool(policy.reload_required)}`,
    );
  } else {
    lines.push("内置工具策略: 未知");
  }
  if (!Array.isArray(data.providers)) {
    lines.push("已配置实例: 未知");
  } else if (!providers.length) {
    lines.push("已配置实例 (0):");
    lines.push("- 无");
  } else {
    lines.push(`已配置实例 (${providers.length}):`);
    providers.forEach((p) => {
      lines.push(
        `- ${instance(p?.id)} | model=${diagModel(p?.model)} | effort=${diagKey(p?.thought_level, effortLabels)} | mode=${diagKey(p?.tools_mode, toolsModeLabels)} | enabled=${formatDiagBool(p?.enabled)} | default=${formatDiagBool(p?.is_default)} | drifted=${formatDiagBool(p?.config_drifted)} | runtime=${formatDiagBool(p?.runtime_active, "active", "inactive")} · errors=${diagList(p?.config_errors, e => diagChoice(e, diagConfigErrors))}`,
      );
    });
  }

  lines.push("", "[当前全局路由（配置快照）]");
  const routeReason = diagChoice(routing?.resolution_reason, ["configured_primary", "implicit_first_provider", "missing_primary", "non_local_runner"]);
  if (routeReason === "non_local_runner") {
    lines.push("当前 runner 未使用本地路由 (reason=non_local_runner)");
  } else {
    const configRead = routeReason !== diagUnknown || typeof routing?.primary_exists === "boolean";
    lines.push(
      `配置主模型: ${routing?.configured_primary_id === null && configRead ? "未设置" : instance(routing?.configured_primary_id)}`,
      `实际解析主模型: ${routing?.resolved_primary_id === null && routeReason === "missing_primary" ? "未解析" : instance(routing?.resolved_primary_id)} (reason=${routeReason})`,
      `显式备用模型: ${configRead ? diagList(routing?.explicit_fallback_ids, id => instance(id)) : diagUnknown} · 独立 Profile 覆盖: ${routeReason === diagUnknown ? diagUnknown : diagCount(routing?.non_default_profile_overrides)}`,
    );
    lines.push(`主实例存在=${formatDiagBool(routing?.primary_exists)} · 已启用=${formatDiagBool(routing?.primary_enabled)} · 解析为 ACP=${formatDiagBool(routing?.is_acp)}`);
    lines.push(`无效备用模型: ${configRead ? diagList(routing?.invalid_fallback_ids, id => instance(id)) : diagUnknown}`);
  }
  lines.push(`最近服务观测（插件历史）: ${observed ? `${instance(monitorId(observed.last_observed_provider_id))} @ ${timestamp(observed.last_observed_at)}` : diagUnknown}`);

  lines.push("", "[运行监控（近 24 小时）]");
  if (!monitorRows) {
    lines.push("运行监控快照: 未知（尚未加载）");
  } else {
    lines.push(`快照时间: ${timestamp(monitorSnapshot.sampled_at)}${monitorStale ? "（最近一次读取失败）" : ""}`);
    if (!monitorRows.length) {
      lines.push("- 无实例快照");
    } else {
      monitorRows.forEach((inst) => {
        const pool = inst.pool && typeof inst.pool === "object" ? inst.pool : null;
        const summary = inst.summary && typeof inst.summary === "object" ? inst.summary : null;
        const poolText = pool
          ? `会话=${diagCount(pool.active_sessions)}/${diagCount(pool.max_sessions)} · 进程=${diagCount(pool.live_processes)} · 续轮=${diagCount(pool.active_tool_turns)}`
          : "会话池=未知";
        lines.push(
          `- ${instance(monitorId(inst.provider_id), inst.provider_tag)} | model=${diagModel(inst.model)} | mode=${diagChoice(inst.effective_mode, ["chat", "tools"])} | runtime=${diagChoice(inst.runtime_state, ["active", "configured"])} | storage=${diagChoice(inst.history_storage, ["available", "memory_only"])} | ${poolText}`,
        );
        if (summary) {
          const rebuilds = diagList(summary.rebuild_reasons, entry => Array.isArray(entry)
            ? `${diagKey(entry[0], rebuildReasonLabels)}×${diagCount(entry[1])}` : diagUnknown);
          lines.push(
            `  统计: 总轮次=${diagCount(summary.total_turns)} (发往上游=${diagCount(summary.request_sent_turns)}, 成功=${diagCount(summary.success_turns)}, 失败=${diagCount(summary.failed_turns)}) · 复用率=${diagRatio(summary.reuse_rate)} · 缓存占比=${diagRatio(summary.cache_token_ratio)} · 用量未知=${diagCount(summary.unavailable_usage_turns)}`,
            `  会话重建原因: ${rebuilds}`,
          );
        }
        const recent = Array.isArray(inst.recent_turns) ? inst.recent_turns : [];
        const abnormal = recent.filter(t => diagTurnFailures.includes(t?.status)).slice(0, 5);
        if (abnormal.length) {
          lines.push("  近期异常轮次:");
          abnormal.forEach((turn) => {
            lines.push(
              `  * ${timestamp(turn.recorded_at)} | status=${turn.status} | code=${diagError(turn.error_code)} | elapsed=${diagElapsed(turn.elapsed_ms)} | stop=${diagKey(turn.stop_reason, stopReasonLabels)} | fallback=${formatDiagFallback(turn)} | tool_handoff=${formatDiagBool(turn.tool_handed_off)} | rebuild=${diagList(turn.rebuild_reasons, r => diagKey(r, rebuildReasonLabels))}${turn.historical === true ? " | historical" : ""}`,
            );
          });
        }
      });
    }
  }

  lines.push("", "[持久失败记录（近 7 天）]");
  if (!monitorSnapshot) {
    lines.push("失败记录状态: 未知（监控尚未加载）");
  } else {
    const retention = monitorSnapshot.failure_retention && typeof monitorSnapshot.failure_retention === "object"
      ? monitorSnapshot.failure_retention
      : null;
    const storage = diagChoice(retention?.storage_state, ["available", "unavailable"]);
    lines.push(`存储状态: ${storage}`);
    const events = monitorSnapshot.failure_events;
    if (!Array.isArray(events) || !events.length) {
      lines.push(Array.isArray(events) && storage === "available" ? "- 无" : "- 未知");
    } else {
      events.slice(0, 5).forEach((ev) => {
        lines.push(
          `- ${timestamp(ev?.recorded_at)} | ${instance(null, ev?.provider_tag)} | status=${diagChoice(ev?.status, diagTurnFailures)} | code=${diagError(ev?.error_code)} | mode=${diagChoice(ev?.mode, ["chat", "tools"])} | elapsed=${diagElapsed(ev?.elapsed_ms)} | attempt=${diagCount(ev?.attempt)} | stop=${diagKey(ev?.stop_reason, stopReasonLabels)} | fallback=${formatDiagFallback(ev)} | tool_handoff=${formatDiagBool(ev?.tool_handed_off)} | perm_denials=${diagCount(ev?.permission_denial_count)}`,
        );
      });
    }
  }

  lines.push("", "[额度查询诊断（已加载快照）]");
  if (!quotaDiag) {
    lines.push("额度诊断: 未知");
  } else {
    lines.push(
      `能力状态: ${quotaDiag.capability} · CLI 版本: ${quotaDiag.cli_version}`,
      `额度获取时间: ${quotaDiag.fetched_at} · 快照标记过期=${quotaDiag.stale} · 额度组数=${quotaDiag.groups_count}`,
      `错误码: ${quotaDiag.error_code}`,
    );
  }

  return lines.join("\n");
}

export function mountDiagnosticCopy({$, copyText, store, readReport}) {
  let diagnosticCopy;
  $("copy-diagnostics").onclick = copyDiagnostics;

  function clear() {
    diagnosticCopy = null;
    $("diag-report-fallback").value = "";
    $("diag-report-fallback").hidden = true;
  }

  async function copyDiagnostics() {
    if (!store.isLive() || !store.setup) return false;
    if (diagnosticCopy) return diagnosticCopy;
    const text = readReport();
    const attempt = copyText(text, $("copy-diagnostics"), $("diag-report-fallback"), {revealFallback: true});
    diagnosticCopy = attempt;
    try {
      return await attempt;
    } finally {
      if (diagnosticCopy === attempt) diagnosticCopy = null;
    }
  }

  return {copyDiagnostics, clear};
}
