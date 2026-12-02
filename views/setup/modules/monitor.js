import {isAuthDeniedError, parseBridgeError} from "./api.js";
import {activeLogin, formatCompactTokens, formatDuration, formatEffortBadge, formatFaultBrief,
  monitorAgo, monitorCount, monitorPercent, monitorShortTime, monitorTime, panelRouting, toolsModeLabels,
  turnStatusLabels} from "./formatters.js";

export function mountMonitor({dom: {$, badge, el, kvItem, svgNode}, store, api, setTimeout, clearTimeout, action, switchTab, recover, sessions, onSnapshot, onDenied}) {
  let monitorTimer, monitorSnapshot, monitorSignature, monitorPending;
  let monitorRefreshQueued = false, historyRefreshQueued = false, providerWriting = false, monitorReadRev = 0;
  const listSignatures = new WeakMap();
  const alerts = new Map();

  function getCurrentFault(recent) {
    if (!Array.isArray(recent) || !recent.length) return null;
    const latest = recent[0];
    if (!latest || latest.historical || latest.status === "ok" || latest.status === "cancelled") return null;
    if (latest.error_code === "CANCELLED") return null;
    if (latest.error_code || latest.status === "error" || latest.status === "short_circuited") return latest;
    return null;
  }

  const RING_R = 15;
  const RING_C = 2 * Math.PI * RING_R;

  function ringSvg(rate, strokeColor) {
    const svg = svgNode("svg", {class: "gauge-svg", viewBox: "0 0 40 40", "aria-hidden": "true"});
    const valid = Number.isFinite(rate);
    svg.append(svgNode("circle", {
      cx: 20, cy: 20, r: RING_R, fill: "none", stroke: "var(--chart-track)", "stroke-width": 4.5,
      ...(valid ? {} : {"stroke-dasharray": "3 3"}),
    }));
    if (valid) {
      const clamped = Math.max(0, Math.min(1, rate));
      svg.append(svgNode("circle", {
        cx: 20, cy: 20, r: RING_R, fill: "none", stroke: strokeColor, "stroke-width": 4.5, "stroke-linecap": "round",
        "stroke-dasharray": `${(clamped * RING_C).toFixed(2)} ${RING_C.toFixed(2)}`,
        transform: "rotate(-90 20 20)",
      }));
    }
    return svg;
  }

  // 环形占比卡片：复用率 / 缓存命中
  function renderRingTile(label, rate, subText, emptyLabel, strokeColor) {
    const tile = el("div", "kpi");
    const valid = Number.isFinite(rate);
    tile.append(el("span", "kpi-label", label));
    const wrap = el("div", "ring-wrap");
    wrap.append(ringSvg(rate, strokeColor), el("span", "ring-value", valid ? monitorPercent(rate) : "—"));
    tile.append(wrap);
    const note = valid ? subText : emptyLabel;
    if (note) tile.append(el("span", "kpi-sub", note));
    return tile;
  }

  // 会话池：分段占用条
  function renderPoolTile(pool) {
    const tile = el("div", "kpi");
    tile.append(el("span", "kpi-label", "活动会话"));
    if (!pool) {
      tile.append(el("span", "kpi-value", "未知"));
      return tile;
    }
    tile.append(el("span", "kpi-value", `${monitorCount(pool.active_sessions)} / ${monitorCount(pool.max_sessions)}`));
    if (Number.isFinite(pool.active_sessions) && Number.isFinite(pool.max_sessions) && pool.max_sessions > 0) {
      const segments = Math.min(pool.max_sessions, 12);
      const ratio = Math.min(1, pool.active_sessions / pool.max_sessions);
      let filled = Math.round(ratio * segments);
      if (pool.active_sessions > 0) filled = Math.max(1, filled);
      const gap = 2;
      const width = 120;
      const segW = (width - gap * (segments - 1)) / segments;
      const svg = svgNode("svg", {
        class: "seg-svg", viewBox: `0 0 ${width} 8`, preserveAspectRatio: "none", "aria-hidden": "true",
      });
      for (let i = 0; i < segments; i++) {
        svg.append(svgNode("rect", {
          x: (i * (segW + gap)).toFixed(2), y: 0, width: segW.toFixed(2), height: 8, rx: 2,
          fill: i < filled ? (ratio >= 0.9 ? "var(--warn)" : "var(--accent)") : "var(--chart-track)",
        }));
      }
      tile.append(svg);
    }
    tile.append(el("span", "kpi-sub", `存活进程 ${monitorCount(pool.live_processes)} · 续轮 ${monitorCount(pool.active_tool_turns)}`));
    return tile;
  }

  // 近 24h 请求：成功 / 失败环形图
  function renderRequestsTile(summary) {
    const tile = el("div", "kpi");
    tile.append(el("span", "kpi-label", "近 24h 请求"));
    const total = Number.isFinite(summary?.total_turns) ? summary.total_turns : null;
    const success = Number.isFinite(summary?.success_turns) ? summary.success_turns : null;
    const failed = Number.isFinite(summary?.failed_turns) ? summary.failed_turns : null;
    const wrap = el("div", "ring-wrap");
    const svg = svgNode("svg", {class: "donut-svg", viewBox: "0 0 40 40", "aria-hidden": "true"});
    svg.append(svgNode("circle", {cx: 20, cy: 20, r: RING_R, fill: "none", stroke: "var(--chart-track)", "stroke-width": 4.5}));
    if (total > 0) {
      let cursor = 0;
      [[success, "var(--chart-cached)"], [failed, "var(--error)"]].forEach(([count, color]) => {
        if (!Number.isFinite(count) || count <= 0) return;
        const len = Math.min(count / total, 1) * RING_C;
        svg.append(svgNode("circle", {
          cx: 20, cy: 20, r: RING_R, fill: "none", stroke: color, "stroke-width": 4.5,
          "stroke-dasharray": `${len.toFixed(2)} ${(RING_C - len).toFixed(2)}`,
          "stroke-dashoffset": (-cursor).toFixed(2),
          transform: "rotate(-90 20 20)",
        }));
        cursor += len;
      });
    }
    wrap.append(svg, el("span", "ring-value", summary ? monitorCount(total) : "—"));
    tile.append(wrap);
    if (summary && total > 0) {
      const split = el("div", "kpi-split");
      split.append(el("span", "kpi-sub", "成功 / 失败"), el("span", failed > 0 ? "kpi-strong tone-warn" : "kpi-strong", `${monitorCount(success)} / ${monitorCount(failed)}`));
      tile.append(split);
      const sent = summary.request_sent_turns;
      if (Number.isFinite(sent) && sent !== total) tile.append(el("span", "kpi-sub", `实际发送 ${monitorCount(sent)}`));
    } else {
      tile.append(el("span", "kpi-sub", total === 0 ? "暂无样本" : "未知"));
    }
    return tile;
  }

  function renderTokenChart(summary) {
    const reported = summary?.reported_usage_turns;
    const missingCache = summary?.missing_cache_field_turns;
    if (!Number.isFinite(reported) || reported <= 0) return null;

    const other = Number.isFinite(summary.total_input_other) ? summary.total_input_other : null;
    const hasCached = reported > missingCache && Number.isFinite(summary.total_input_cached);
    const cached = hasCached ? summary.total_input_cached : 0;
    const output = Number.isFinite(summary.total_output) ? summary.total_output : null;
    const total = (other ?? 0) + cached + (output ?? 0);
    if (total <= 0) return null;

    const block = el("div", "panel chart-block");
    const head = el("div", "panel-head");
    head.append(el("span", "panel-title", "24h Token 构成"), el("span", "panel-meta", `已上报 ${reported} 轮`));
    block.append(head);

    const width = 300;
    const parts = [
      {key: "input", label: "非缓存输入", value: other, color: "var(--chart-input)"},
      ...(hasCached ? [{key: "cached", label: "缓存读取", value: cached, color: "var(--chart-cached)"}] : []),
      {key: "output", label: "输出", value: output, color: "var(--chart-output)"},
    ];
    const svg = svgNode("svg", {
      class: "token-stack-svg", role: "img", viewBox: `0 0 ${width} 14`, preserveAspectRatio: "none",
      "aria-label": `24h Token 构成：${parts.map(p => `${p.label} ${monitorCount(p.value)}`).join("，")}`,
    });
    svg.append(svgNode("title", {}, parts.map(p => `${p.label} ${monitorCount(p.value)}`).join(" · ")));

    let cursor = 0;
    const active = parts.filter(p => p.value > 0);
    active.forEach((part, index) => {
      const remaining = width - cursor;
      const w = index === active.length - 1
        ? Math.max(0, remaining)
        : Math.min(remaining, Math.max(2, Math.round((part.value / total) * width)));
      if (w > 0) {
        svg.append(svgNode("rect", {x: cursor, y: 0, width: w, height: 14, fill: part.color}));
        cursor += w;
      }
    });
    block.append(svg);

    const legend = el("div", "chart-legend");
    const addLegend = (dotClass, text) => {
      const item = el("span", "legend-item");
      item.append(el("span", `legend-dot ${dotClass}`), el("span", "", text));
      legend.append(item);
    };
    const amount = value => value === null ? "未知" : `${monitorCount(value)} (${((value / total) * 100).toFixed(1)}%)`;
    addLegend("input", `非缓存输入 ${amount(other)}`);
    addLegend("cached", hasCached ? `缓存读取 ${monitorCount(cached)} (${((cached / total) * 100).toFixed(1)}%)` : "缓存读取 上游未报告");
    addLegend("output", `输出 ${amount(output)}`);
    block.append(legend);
    return block;
  }

  function renderLatencyChart(recent) {
    const timed = recent.slice().reverse().filter(turn => Number.isFinite(turn.elapsed_ms));
    if (!timed.length) return null;
    const block = el("div", "panel chart-block");
    const head = el("div", "panel-head");
    const maxMs = Math.max(...timed.map(t => t.elapsed_ms), 1);
    const avgMs = Math.round(timed.reduce((sum, t) => sum + t.elapsed_ms, 0) / timed.length);
    const latestMs = timed[timed.length - 1].elapsed_ms;
    head.append(
      el("span", "panel-title", `近期耗时（近 ${timed.length} 轮）`),
      el("span", "panel-meta", `最新 ${formatDuration(latestMs)} · 均值 ${formatDuration(avgMs)}`),
    );
    block.append(head);

    const width = 600;
    const baseY = 60;
    const maxBarH = 52;
    const svg = svgNode("svg", {
      class: "latency-svg", role: "img", viewBox: `0 0 ${width} 64`, preserveAspectRatio: "none",
      "aria-label": `最近 ${timed.length} 轮请求耗时分布，峰值 ${formatDuration(maxMs)}，均值 ${formatDuration(avgMs)}`,
    });
    const avgY = baseY - Math.max(4, Math.round((avgMs / maxMs) * maxBarH));
    svg.append(
      svgNode("line", {x1: 0, y1: baseY, x2: width, y2: baseY, stroke: "var(--border-strong)", "stroke-width": 1}),
    );

    const slot = width / Math.max(timed.length, 8);
    const bw = Math.min(28, Math.max(8, slot * 0.56));
    timed.forEach((turn, idx) => {
      const barH = Math.max(4, Math.round((turn.elapsed_ms / maxMs) * maxBarH));
      const x = (idx * slot + (slot - bw) / 2).toFixed(1);
      const y = (baseY - barH).toFixed(1);
      const color = {
        ok: "var(--chart-input)", cancelled: "var(--warn)",
        error: "var(--error)", short_circuited: "var(--error)",
      }[turn.status];
      const statusText = Object.hasOwn(turnStatusLabels, turn.status) ? turnStatusLabels[turn.status] : "未知";
      const rect = svgNode("rect", {class: "latency-bar", x, y, width: bw.toFixed(1), height: barH, rx: 3,
        fill: typeof color === "string" ? color : "var(--muted)"});
      rect.append(svgNode("title", {}, `${formatDuration(turn.elapsed_ms)} · ${statusText} · ${monitorAgo(turn.recorded_at)}`));
      svg.append(rect);
    });
    svg.append(svgNode("line", {x1: 0, y1: avgY, x2: width, y2: avgY, stroke: "var(--muted)", "stroke-dasharray": "6 5", "stroke-width": 1, opacity: 0.7}));
    block.append(svg);

    const axis = el("div", "chart-axis");
    axis.append(el("span", "", "较早"), el("span", "", `峰值 ${formatDuration(maxMs)}`), el("span", "", "最新"));
    block.append(axis);
    return block;
  }

  function renderRouting(routing) {
    const panel = $("routing-summary");
    const known = value => typeof value === "string" && value ? value : "未报告";
    const fields = routing && typeof routing === "object" ? [
      ["配置主模型", known(routing.configured_primary_id)],
      ["实际解析主模型", known(routing.resolved_primary_id)],
      ["最近服务观测", known(routing.last_observed_provider_id)],
      ["观测时间", routing.last_observed_at ? monitorTime(routing.last_observed_at) : "未报告"],
      ["显式备用模型", Array.isArray(routing.explicit_fallback_ids) ? routing.explicit_fallback_ids.join("、") || "无" : "未报告"],
    ] : [["路由状态", "未报告"]];
    const sig = JSON.stringify(fields);
    if (listSignatures.get(panel) !== sig) {
      panel.replaceChildren(...fields.map(([label, value]) => kvItem(label, value)));
      listSignatures.set(panel, sig);
    }

    const providers = store.setup?.providers || [];
    const primaryId = routing?.configured_primary_id;
    const matched = providers.find(p => p.id === primaryId);
    const stripText = $("routing-strip-text");
    const stripMeta = $("routing-strip-meta");
    if (!routing || typeof routing !== "object" || routing.resolution_reason === "unknown") {
      stripText.textContent = providers.length ? "未报告" : "尚未添加模型";
      badge("routing-strip-badge", "未知", "");
      stripMeta.textContent = "";
      return;
    }
    if (routing.resolution_reason === "configured_primary") {
      stripText.textContent = matched
        ? `${matched.model} · ${formatEffortBadge(matched.thought_level || "default", store.setup?.global_effort)} · ${toolsModeLabels[matched.tools_mode] || "跟随总闸"}`
        : (routing.resolved_primary_id || "未知");
      badge("routing-strip-badge", "生效中", "ready");
    } else if (routing.resolution_reason === "implicit_first_provider") {
      stripText.textContent = primaryId ? `已失效 (${primaryId})` : "未设置";
      badge("routing-strip-badge", `回退：${routing.resolved_primary_id || "未知"}`, "error");
    } else if (routing.resolution_reason === "non_local_runner") {
      stripText.textContent = "非本地 runner";
      badge("routing-strip-badge", "非本地", "warn");
    } else if (routing.resolution_reason === "missing_primary") {
      stripText.textContent = "未设置默认模型";
      badge("routing-strip-badge", "未命中", "error");
    } else {
      stripText.textContent = "路由状态未知";
      badge("routing-strip-badge", "未知");
    }
    const extras = [];
    if (Array.isArray(routing.explicit_fallback_ids) && routing.explicit_fallback_ids.length) {
      extras.push(`备用 ${routing.explicit_fallback_ids.length} 项`);
    }
    if (Number.isSafeInteger(routing.non_default_profile_overrides) && routing.non_default_profile_overrides > 0) {
      extras.push(`${routing.non_default_profile_overrides} 个独立 Profile 覆盖`);
    }
    stripMeta.textContent = extras.join(" · ");
  }

  function updateAlert(id, message, label, onClick, disabled = false) {
    const node = $(id);
    node.hidden = !message;
    if (!message) return;
    let row = alerts.get(id);
    if (!row) {
      const text = el("span");
      const button = el("button", "btn btn-sm");
      button.type = "button";
      row = {text, button};
      button.addEventListener("click", () => row.onClick());
      alerts.set(id, row);
      node.replaceChildren(text, button);
    }
    row.text.textContent = message;
    row.button.textContent = label;
    row.button.disabled = disabled;
    row.onClick = onClick;
  }

  function renderAlerts(data) {
    const routing = data.routing ?? monitorSnapshot?.routing;
    const providers = data.providers || [];
    const enabledAcp = providers.find(p => p.enabled);
    const busy = store.actionPending || data.busy || activeLogin(data.login);

    const routeWarning = routing?.resolution_reason === "implicit_first_provider"
      ? `全局默认配置（${routing.configured_primary_id || "未设置"}）未命中，当前隐式路由至 ${routing.resolved_primary_id || "未知"}。`
      : routing?.resolution_reason === "missing_primary" && enabledAcp ? "当前未设置可用全局默认模型。" : "";
    updateAlert("route-alert", routeWarning, enabledAcp ? `切换为 ${enabledAcp.model}` : "前往设置", () => {
      if (enabledAcp) action("provider-default", {provider_id: enabledAcp.id, confirm: true});
      else switchTab("models");
    }, busy);

    const drifted = providers.filter(p => p.config_drifted);
    updateAlert("drift-alert", drifted.length ? `${drifted.length} 个模型配置与当前全局总闸或 ACP 规范不一致。` : "",
      "一键同步", () => action("provider-repair", {all: true}), busy);

    const scopeAlert = $("command-scope-alert");
    const scopeWarning = typeof data.command_scope_warning === "string" ? data.command_scope_warning.trim() : "";
    scopeAlert.textContent = scopeWarning;
    scopeAlert.hidden = !scopeWarning;

    const needsOnboarding = !data.busy && !activeLogin(data.login)
      && data.report?.status === "blocked" && !providers.length;
    updateAlert("setup-guide-alert", needsOnboarding ? "尚未完成运行环境检测或账号认证，请先前往「环境与认证」完成初始配置。" : "",
      "前往配置 →", () => switchTab("setup"));
  }

  function renderMonitor(data) {
    if (![1, 2].includes(data?.schema_version) || !Array.isArray(data.instances)
      || data.instances.some(row => !row || typeof row !== "object")) throw new Error("monitor schema");
    renderRouting(panelRouting(store.setup?.routing, data.routing));
    sessions?.syncInstances(data.instances);
    const providerMeta = store.setup?.providers || [];
    const signature = JSON.stringify([data.instances, data.routing, providerMeta]);
    if (monitorSignature === signature) {
      $("monitor").dataset.stale = "false";
      badge("monitor-badge", "正常", data.instances.length ? "ready" : "");
      $("monitor-message").textContent = data.instances.length ? "" : "尚未添加模型，请前往「模型管理」添加。";
      $("monitor-updated").textContent = `更新于 ${monitorShortTime(data.sampled_at)}`;
      monitorSnapshot = data;
      return false;
    }
    const cards = data.instances.map((row) => {
      const card = el("article", "monitor-instance");

      const recent = Array.isArray(row.recent_turns) ? row.recent_turns : [];
      const pool = row.pool;
      const summary = row.summary;
      const currentFault = getCurrentFault(recent);
      const extraMeta = providerMeta.find(p => p.id === row.provider_id);

      const head = el("div", "monitor-instance-head");
      const idGroup = el("div", "monitor-id-group");
      idGroup.append(el("h3", "", row.model || row.provider_id || "未选择模型"));
      if (row.provider_id && row.model && row.provider_id !== row.model) {
        idGroup.append(el("p", "monitor-model", row.provider_id));
      }
      const badges = el("div", "monitor-badges");
      if (extraMeta?.is_default) {
        const defBadge = el("span", "badge", "默认");
        defBadge.dataset.state = "primary";
        badges.append(defBadge);
      }
      if (extraMeta?.thought_level) {
        badges.append(el("span", "badge", formatEffortBadge(extraMeta.thought_level, store.setup?.global_effort)));
      }
      if (extraMeta?.config_drifted) {
        const driftBadge = el("span", "badge", "需同步");
        driftBadge.dataset.state = "warn";
        badges.append(driftBadge);
      }
      const enabledBadge = el("span", "badge", row.enabled === true ? (row.runtime_state === "active" ? "运行中" : "已启用") : row.enabled === false ? "已停用" : "状态未知");
      if (row.enabled && row.runtime_state === "active") enabledBadge.dataset.state = "ready";
      const modeLabel = row.effective_mode === "tools" ? "工具模式" : row.effective_mode === "chat" ? "纯聊天" : "模式未知";
      badges.append(enabledBadge, el("span", "badge", modeLabel));
      if (row.history_storage === "memory_only") {
        const storageBadge = el("span", "badge", "仅内存统计");
        storageBadge.dataset.state = "warn";
        badges.append(storageBadge);
      }
      head.append(idGroup, badges);
      card.append(head);

      if (row.runtime_state !== "active") {
        card.append(el("p", "monitor-empty", row.runtime_state === "configured" ? "已配置未初始化，暂无运行统计。" : "运行状态未知。"));
      } else if (summary?.total_turns === 0 && !recent.length) {
        const activeSess = monitorCount(pool?.active_sessions);
        const maxSess = pool ? monitorCount(pool.max_sessions) : "未知";
        const liveProc = monitorCount(pool?.live_processes);
        card.append(el("p", "monitor-empty", `已就绪，近 24h 暂无请求样本 · 会话 ${activeSess} / ${maxSess} · 存活进程 ${liveProc}`));
        if (row.enabled && row.instance_id && sessions) card.append(sessions.sessionDisclosure(row.instance_id));
      } else {
        const overview = el("div", "monitor-overview");

        if (currentFault) {
          const banner = el("div", "fault-banner");
          banner.setAttribute("role", "status");
          banner.append(
            el("strong", "", `当前异常：${formatFaultBrief(currentFault.error_code)}`),
            el("span", "", monitorAgo(currentFault.recorded_at)),
          );
          overview.append(banner);
        }

        const sentTurns = summary?.request_sent_turns;
        const missingCache = summary?.missing_cache_field_turns;
        const reportedTurns = summary?.reported_usage_turns;
        const grid = el("div", "kpi-grid");
        grid.append(
          renderPoolTile(pool),
          renderRequestsTile(summary),
          renderRingTile(
            "会话复用率",
            summary?.reuse_rate,
            sentTurns > 0 ? `基于 ${monitorCount(sentTurns)} 次实际发送` : "",
            sentTurns === 0 ? "暂无样本" : "未知",
            "var(--chart-input)",
          ),
          renderRingTile(
            "缓存读取占比",
            summary?.cache_token_ratio,
            missingCache > 0 ? `${monitorCount(missingCache)} 轮缺缓存字段` : reportedTurns > 0 ? `基于 ${monitorCount(reportedTurns)} 轮已上报` : "",
            reportedTurns > 0 && reportedTurns === missingCache ? "未报告缓存字段"
              : reportedTurns === 0 ? "暂无样本" : "未知",
            "var(--chart-cached)",
          ),
        );
        overview.append(grid);
        if (row.enabled && row.instance_id && sessions) overview.append(sessions.sessionDisclosure(row.instance_id));

        const tokenChart = renderTokenChart(summary);
        const latencyChart = renderLatencyChart(recent);
        if (tokenChart || latencyChart) {
          const panels = el("div", "panel-row");
          if (tokenChart) panels.append(tokenChart);
          if (latencyChart) panels.append(latencyChart);
          overview.append(panels);
        }
        card.append(overview);
      }

      return card;
    });

    $("monitor-instances").replaceChildren(...cards);
    monitorSignature = signature;
    $("monitor").dataset.stale = "false";
    badge("monitor-badge", "正常", cards.length ? "ready" : "");
    $("monitor-message").textContent = cards.length ? "" : "尚未添加模型，请前往「模型管理」添加。";
    $("monitor-updated").textContent = `更新于 ${monitorShortTime(data.sampled_at)}`;
    monitorSnapshot = data;
    return true;
  }

  function syncRefreshButton() {
    $("monitor-refresh").disabled = Boolean(monitorPending) || providerWriting || !store.canReadMonitor();
    $("monitor-refresh").textContent = monitorPending ? "刷新中…" : "刷新";
  }

  function invalidate({clear = false} = {}) {
    sessions?.closeSessions();
    clearTimeout(monitorTimer);
    monitorPending = null;
    monitorRefreshQueued = historyRefreshQueued = false;
    providerWriting = false;
    ++monitorReadRev;
    syncRefreshButton();
    if (clear) {
      monitorSnapshot = monitorSignature = undefined;
      $("monitor-instances").replaceChildren();
      $("monitor-updated").textContent = "";
      $("monitor-message").textContent = "正在读取…";
      $("monitor").dataset.stale = "false";
      badge("monitor-badge", "正在加载");
      renderRouting(panelRouting(store.setup?.routing));
    }
  }

  function beginProviderWrite() {
    ++monitorReadRev;
    providerWriting = true;
    clearTimeout(monitorTimer);
    syncRefreshButton();
  }

  function finishProviderWrite() {
    providerWriting = false;
    syncRefreshButton();
    return refreshMonitor({queue: true});
  }

  async function refreshMonitor({queue = false, history = false} = {}) {
    if (!store.canReadMonitor()) return;
    if (monitorPending || providerWriting) {
      monitorRefreshQueued ||= queue;
      historyRefreshQueued ||= history;
      return;
    }
    clearTimeout(monitorTimer);
    const read = {...store.ticket(), rev: monitorReadRev};
    monitorPending = read;
    syncRefreshButton();
    const current = () => monitorPending === read && read.rev === monitorReadRev
      && store.isCurrent(read) && store.canReadMonitor();
    let changed = false, denied = false;
    try {
      const data = await api.get("monitor/status");
      if (current()) changed = renderMonitor(data);
    } catch (error) {
      if (!current()) return;
      const parsed = parseBridgeError(error);
      $("monitor").dataset.stale = "true";
      badge("monitor-badge", "数据过期", "error");
      denied = isAuthDeniedError(error);
      if (denied || ["CLOSED", "CSRF_EXPIRED"].includes(parsed.code) || parsed.status === 503) {
        sessions?.closeSessions();
      }
      if (denied) {
        $("monitor-message").textContent = "无权读取监控或登录已过期，请使用 AstrBot 管理员账号登录后刷新。";
        $("monitor-instances").replaceChildren();
        $("monitor-updated").textContent = "";
        monitorSnapshot = monitorSignature = undefined;
        renderRouting(panelRouting(store.setup?.routing));
        onDenied();
      } else if (parsed.code === "CLOSED" || (!parsed.code && parsed.status === 503)) {
        $("monitor-message").textContent = "插件已停用，请启用插件后刷新。";
      } else if (parsed.code === "CSRF_EXPIRED") {
        $("monitor-message").textContent = "页面已过期，请刷新页面后重试。";
        recover(error);
      } else {
        $("monitor-message").textContent = monitorSnapshot ? "监控读取失败，以下为过期快照。" : "暂时无法读取监控数据，请稍后刷新。";
      }
    } finally {
      if (current()) onSnapshot({refreshHistory: !denied && (changed || history)});
      if (monitorPending === read) {
        monitorPending = null;
        syncRefreshButton();
        if (store.canReadMonitor() && !providerWriting) {
          if (monitorRefreshQueued) {
            const refreshHistory = historyRefreshQueued || history;
            monitorRefreshQueued = historyRefreshQueued = false;
            refreshMonitor({history: refreshHistory});
          } else {
            monitorTimer = setTimeout(refreshMonitor, 10000);
          }
        }
      }
    }
  }

  function syncSetup(data) {
    renderRouting(panelRouting(data.routing, monitorSnapshot?.routing));
    renderAlerts(data);
    if (monitorSnapshot && $("monitor").dataset.stale !== "true") renderMonitor(monitorSnapshot);
  }

  function acceptMonitor(data) {
    renderMonitor(data);
    onSnapshot({refreshHistory: false});
  }

  return {refreshMonitor, renderMonitor: acceptMonitor, syncSetup, invalidate, beginProviderWrite, finishProviderWrite,
    get snapshot() {return monitorSnapshot;}, get stale() {return $("monitor").dataset.stale === "true";}};
}
