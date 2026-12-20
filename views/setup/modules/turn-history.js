import {getLanguage, t} from "./i18n.js";
import {isAuthDeniedError, parseBridgeError} from "./api.js";
import {fallbackReasonLabels, formatCompactTokens, formatDuration, formatFaultBrief, formatLocalShortDateTime, monitorAgo, monitorCount,
  monitorPercent, monitorTime, rebuildReasonLabels, stopReasonLabels, turnStatusLabels} from "./formatters.js";

export function mountTurnHistory({window, Option, dom: {$, el, syncSelects}, store, api, readMonitor, recover}) {
  let turnHistoryOpen = false, turnHistoryAnimToken = 0;
  let turnHistoryData = null, turnHistoryLoading = false, turnHistoryError = "";
  let turnHistoryInstance = "", turnHistoryStatus = "all", turnHistoryPage = 0, turnHistoryRenderSig = "";
  const turnHistoryExpandedRows = new Set();
  const TURN_HISTORY_PAGE_SIZE = 20;
  const listSignatures = new WeakMap();
  let turnHistoryRead, canShowFallback = true;
  let openingFrame;
  const abnormalStatuses = new Set(["error", "cancelled", "short_circuited"]);

  function getTurnCacheStats(turn) {
    if (!turn || typeof turn !== "object") {
      return {known: false, missingField: false, notSent: false, cached: null, hitRate: null};
    }
    if (turn.usage_status === "not_sent") {
      return {known: true, missingField: false, notSent: true, cached: 0, hitRate: null};
    }
    if (turn.usage_status !== "reported") {
      return {known: false, missingField: false, notSent: false, cached: null, hitRate: null};
    }
    if (turn.cache_fields_present?.cachedReadTokens === false) {
      return {known: false, missingField: true, notSent: false, cached: null, hitRate: null};
    }
    const cached = Number.isFinite(turn.input_cached) ? turn.input_cached : null;
    const other = Number.isFinite(turn.input_other) ? turn.input_other : null;
    if (cached === null) {
      return {known: false, missingField: false, notSent: false, cached: null, hitRate: null};
    }
    const totalInput = other !== null ? other + cached : null;
    const hitRate = totalInput !== null && totalInput > 0 ? cached / totalInput : null;
    return {known: true, missingField: false, notSent: false, cached, hitRate};
  }

  function getTurnHistorySource() {
    const snapshot = canShowFallback ? readMonitor() : null;
    const fallbackInstances = Array.isArray(snapshot?.instances) ? snapshot.instances : [];
    const fullInstances = turnHistoryData?.instances;
    const hasRecent = fallbackInstances.some(row => row?.recent_turns?.length);
    const usingFull = Boolean(fullInstances && (!turnHistoryError || !hasRecent));
    const rawInstances = usingFull ? fullInstances : fallbackInstances;
    const source = usingFull ? (turnHistoryError ? "stale" : "full") : snapshot ? "recent" : "none";

    const instanceMeta = [];
    const allRows = [];
    let totalReportedCount = 0;
    let totalKnown = source !== "none";

    rawInstances.forEach((inst) => {
      if (!inst || typeof inst !== "object") return;
      const providerId = typeof inst.provider_id === "string" ? inst.provider_id : "";
      const model = typeof inst.model === "string" ? inst.model : "";
      const turns = Array.isArray(usingFull ? inst.turns : inst.recent_turns)
        ? (usingFull ? inst.turns : inst.recent_turns)
        : [];
      const declaredTotal = usingFull ? inst.total_turns : inst.summary?.total_turns;
      if (inst.runtime_state === "active" || turns.length > 0) {
        const known = Number.isFinite(declaredTotal);
        totalKnown &&= known;
        if (known) totalReportedCount += Math.max(declaredTotal, turns.length);
        instanceMeta.push({
          provider_id: providerId,
          model,
          label: model && providerId && model !== providerId ? `${model} (${providerId})` : (model || providerId || t("未命名实例")),
          count: Number.isFinite(declaredTotal) ? Math.max(declaredTotal, turns.length) : null,
        });
      }
      turns.forEach((turn, idx) => {
        if (!turn || typeof turn !== "object") return;
        const stampMs = turn.recorded_at ? Date.parse(turn.recorded_at) : NaN;
        const rowKey = turn.turn_id
          ? `${providerId}:${turn.turn_id}`
          : `${providerId}:${turn.recorded_at || "unknown"}:${turn.elapsed_ms ?? ""}:${idx}`;
        allRows.push({
          ...turn,
          _providerId: providerId,
          _instanceLabel: model || providerId || t("未知实例"),
          _stampMs: Number.isFinite(stampMs) ? stampMs : -idx,
          _order: idx,
          _rowKey: rowKey,
        });
      });
    });

    allRows.sort((a, b) => (b._stampMs - a._stampMs) || (a._order - b._order));
    return {
      rows: allRows,
      instances: instanceMeta,
      usingFull, source,
      totalCount: totalKnown ? Math.max(totalReportedCount, allRows.length) : null,
    };
  }

  function formatTurnPreview(rows, totalCount) {
    if (!rows.length) return totalCount === 0 ? t("近 24 小时暂无记录") : "";
    const latest = rows[0];
    const parts = [t("最新 {0}", [formatDuration(latest.elapsed_ms)])];
    parts.push(Object.hasOwn(turnStatusLabels, latest.status) ? t(turnStatusLabels[latest.status]) : t("未知"));
    const cacheInfo = getTurnCacheStats(latest);
    if (cacheInfo.hitRate !== null) {
      parts.push(t("缓存命中 {0}", [monitorPercent(cacheInfo.hitRate)]));
    } else if (Number.isFinite(latest.input_other) || Number.isFinite(latest.output)) {
      const ioParts = [];
      if (Number.isFinite(latest.input_other)) ioParts.push(t("入 {0}", [formatCompactTokens(latest.input_other)]));
      if (Number.isFinite(latest.output)) ioParts.push(t("出 {0}", [formatCompactTokens(latest.output)]));
      if (ioParts.length) parts.push(ioParts.join(" · "));
    }
    return parts.join(" · ");
  }

  function buildTurnDetailRow(turn) {
    const tr = el("tr", "turn-detail-row");
    const td = el("td", "turn-detail-cell");
    td.colSpan = 8;
    td.setAttribute("colspan", "8");

    const grid = el("dl", "turn-detail-grid");
    const addDetail = (label, value) => {
      const item = el("div", "turn-detail-item");
      item.append(el("dt", "", label), el("dd", "", value));
      grid.append(item);
    };

    const cacheStats = getTurnCacheStats(turn);
    const inOther = Number.isFinite(turn.input_other) ? turn.input_other : null;
    const inCached = cacheStats.known ? cacheStats.cached : null;
    const output = Number.isFinite(turn.output) ? turn.output : null;

    let totalInText = t("未知");
    if (turn.usage_status === "not_sent") totalInText = t("0（未发送请求）");
    else if (inOther !== null && inCached !== null) totalInText = monitorCount(inOther + inCached);
    else if (inOther !== null && cacheStats.missingField) totalInText = t("{0}（未含未报告缓存）", [monitorCount(inOther)]);

    let totalTokText = t("未知");
    if (turn.usage_status === "not_sent") totalTokText = "0";
    else if (inOther !== null && inCached !== null && output !== null) totalTokText = monitorCount(inOther + inCached + output);
    else if (inOther !== null && output !== null && cacheStats.missingField) totalTokText = t("未知（缺缓存读取字段）");

    addDetail(t("总输入 Token"), totalInText);
    addDetail(t("总计 Token"), totalTokText);
    addDetail(t("上游协商模型"), turn.negotiated_model || t("未报告"));

    const ctxText = Number.isFinite(turn.context_used) && Number.isFinite(turn.context_window_size)
      ? `${monitorCount(turn.context_used)} / ${monitorCount(turn.context_window_size)}`
      : t("未报告");
    addDetail(t("上下文窗口采样"), ctxText);

    const bytes = value => Number.isSafeInteger(value) && value >= 0 ? monitorCount(value) + " B" : t("未知");
    const omitPart = Number.isFinite(turn.omitted_messages) && turn.omitted_messages > 0
      ? t(" · 裁剪 {0} 条", [monitorCount(turn.omitted_messages)])
      : "";
    addDetail(t("发送文本"), t("共 {0} · 本轮 {1} · 重放 {2} · 临时上下文 {3}{4}", [
      bytes(turn.prompt_bytes), bytes(turn.current_bytes),
      bytes(turn.current_bytes == null ? null : turn.replay_bytes), bytes(turn.transient_wire_bytes), omitPart,
    ]));

    const reasons = Array.isArray(turn.rebuild_reasons) && turn.rebuild_reasons.length
      ? turn.rebuild_reasons.map(r => t(rebuildReasonLabels[r]) || r).join("、")
      : (turn.usage_status === "not_sent" ? t("未发送请求") : turn.reused ? t("无（会话直接复用）") : t("无"));
    addDetail(t("会话重建原因"), reasons);

    if (Number.isFinite(turn.body_bytes) || Number.isFinite(turn.thought_bytes)) {
      const bodyText = Number.isFinite(turn.body_bytes) ? `${monitorCount(turn.body_bytes)} B` : t("未知");
      const thoughtText = Number.isFinite(turn.thought_bytes) ? `${monitorCount(turn.thought_bytes)} B` : t("未知");
      addDetail(t("输出字节（正文 / 思考）"), `${bodyText} / ${thoughtText}`);
    }
    if (turn.stop_reason) {
      addDetail(t("终止原因"), t(stopReasonLabels[turn.stop_reason]) || turn.stop_reason);
    }
    if (turn.fallback_reason) {
      addDetail(t("异常重放边界"), t(fallbackReasonLabels[turn.fallback_reason]) || turn.fallback_reason);
    }
    if (Number.isFinite(turn.filtered_notice_count) && turn.filtered_notice_count > 0) {
      addDetail(t("过滤告警数"), monitorCount(turn.filtered_notice_count));
    }
    if (Number.isFinite(turn.permission_denial_count) && turn.permission_denial_count > 0) {
      addDetail(t("工具权限拒绝数"), monitorCount(turn.permission_denial_count));
    }

    td.append(grid);
    tr.append(td);
    return tr;
  }

  function renderTurnHistory() {
    const card = $("turn-history-card");
    const toggleBtn = $("turn-history-toggle");
    const toggleText = $("turn-history-toggle-text");
    const refreshBtn = $("turn-history-refresh");
    const badgeEl = $("turn-history-badge");
    const previewEl = $("turn-history-preview");
    const alertEl = $("turn-history-alert");
    const instanceSelect = $("turn-history-instance");
    const summaryEl = $("turn-history-summary");
    const bodyEl = $("turn-history-body");
    const rangeInfoEl = $("turn-history-range-info");
    const prevBtn = $("turn-history-prev");
    const nextBtn = $("turn-history-next");

    card.classList.toggle("is-collapsed", !turnHistoryOpen);
    toggleBtn.setAttribute("aria-expanded", String(turnHistoryOpen));
    toggleText.textContent = turnHistoryOpen ? t("收起") : t("展开记录");
    refreshBtn.hidden = !turnHistoryOpen;
    refreshBtn.disabled = !turnHistoryOpen || turnHistoryLoading || !store.ready;
    refreshBtn.textContent = turnHistoryLoading ? t("刷新中…") : t("刷新记录");

    const source = getTurnHistorySource();
    badgeEl.textContent = source.totalCount === null ? t("未知") : t("{0} 条", [monitorCount(source.totalCount)]);
    badgeEl.dataset.state = source.totalCount > 0 ? "primary" : "";
    previewEl.textContent = turnHistoryOpen ? "" : formatTurnPreview(source.rows, source.totalCount);

    const availableKeys = new Set(source.rows.map(turn => turn._rowKey));
    for (const key of turnHistoryExpandedRows) {
      if (!availableKeys.has(key)) turnHistoryExpandedRows.delete(key);
    }
    if (!turnHistoryOpen) return;

    // 同步实例下拉框
    const instIds = source.instances.map(i => i.provider_id);
    if (turnHistoryInstance && !instIds.includes(turnHistoryInstance)) turnHistoryInstance = "";
    const instOptSig = JSON.stringify([getLanguage(), source.instances.map(i => [i.provider_id, i.label, i.count])]);
    if (listSignatures.get(instanceSelect) !== instOptSig) {
      instanceSelect.replaceChildren(
        new Option(t("全部实例"), ""),
        ...source.instances.map(i => new Option(`${i.label} (${monitorCount(i.count)})`, i.provider_id)),
      );
      listSignatures.set(instanceSelect, instOptSig);
    }
    if (instanceSelect.value !== turnHistoryInstance) instanceSelect.value = turnHistoryInstance;
    instanceSelect.disabled = source.instances.length <= 1;
    syncSelects?.("turn-history-instance");

    // 同步状态分段按钮
    for (const statusKey of ["all", "ok", "abnormal"]) {
      const btn = $(`turn-history-status-${statusKey}`);
      if (!btn) continue;
      const active = turnHistoryStatus === statusKey;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", String(active));
    }

    // 错误/降级提示
    if (turnHistoryError) {
      const fallback = source.source === "stale" ? t("（当前展示上次完整历史快照，数据已过期）")
        : source.source === "recent" && source.rows.length ? t("（当前回退展示最近 {0} 条监控快照）", [source.rows.length]) : "";
      const msg = turnHistoryError + fallback;
      const span = el("span", "", msg);
      const retryBtn = el("button", "btn btn-sm", t("重试"));
      retryBtn.type = "button";
      retryBtn.disabled = turnHistoryLoading;
      retryBtn.addEventListener("click", () => loadTurnHistory());
      alertEl.replaceChildren(span, retryBtn);
      alertEl.hidden = false;
    } else {
      alertEl.replaceChildren();
      alertEl.hidden = true;
    }

    const filtered = source.rows.filter((turn) => {
      if (turnHistoryInstance && turn._providerId !== turnHistoryInstance) return false;
      if (turnHistoryStatus === "ok" && turn.status !== "ok") return false;
      if (turnHistoryStatus === "abnormal" && !abnormalStatuses.has(turn.status)) return false;
      return true;
    });

    const totalPages = Math.max(1, Math.ceil(filtered.length / TURN_HISTORY_PAGE_SIZE));
    if (turnHistoryPage >= totalPages) turnHistoryPage = totalPages - 1;
    if (turnHistoryPage < 0) turnHistoryPage = 0;

    const pageStart = turnHistoryPage * TURN_HISTORY_PAGE_SIZE;
    const pageRows = filtered.slice(pageStart, pageStart + TURN_HISTORY_PAGE_SIZE);
    prevBtn.disabled = turnHistoryPage <= 0;
    nextBtn.disabled = turnHistoryPage + 1 >= totalPages;
    rangeInfoEl.textContent = filtered.length
      ? t("第 {0}–{1} / {2} 条", [pageStart + 1, pageStart + pageRows.length, filtered.length])
      : t("0 条匹配");

    // 计算当前筛选集的汇总指标（未知绝不填 0）
    let okCount = 0, abnormalCount = 0;
    let timedCount = 0, sumMs = 0, maxMs = 0;
    let sumInputOther = 0, hasInputOther = false;
    let sumOutput = 0, hasOutput = false;
    let sumCached = 0, hasCached = false;
    let checkedInputOther = 0, checkedCached = 0, reportedCount = 0, missingCacheCount = 0;

    filtered.forEach((turn) => {
      if (turn.status === "ok") okCount++;
      else if (abnormalStatuses.has(turn.status)) abnormalCount++;
      if (Number.isFinite(turn.elapsed_ms)) {
        timedCount++;
        sumMs += turn.elapsed_ms;
        if (turn.elapsed_ms > maxMs) maxMs = turn.elapsed_ms;
      }
      if (turn.usage_status === "reported") reportedCount++;
      if (Number.isFinite(turn.input_other)) {
        sumInputOther += turn.input_other;
        hasInputOther = true;
      }
      if (Number.isFinite(turn.output)) {
        sumOutput += turn.output;
        hasOutput = true;
      }
      const cs = getTurnCacheStats(turn);
      if (cs.missingField) missingCacheCount++;
      if (cs.known && cs.cached !== null) {
        sumCached += cs.cached;
        hasCached = true;
        if (!cs.notSent && Number.isFinite(turn.input_other)) {
          checkedInputOther += turn.input_other;
          checkedCached += cs.cached;
        }
      }
    });

    const renderSig = JSON.stringify([
      getLanguage(), pageRows, turnHistoryInstance, turnHistoryStatus, turnHistoryPage,
      [...turnHistoryExpandedRows], source.usingFull, turnHistoryLoading,
    ]);
    if (turnHistoryRenderSig === renderSig) return;
    turnHistoryRenderSig = renderSig;

    const checkedTotalInput = checkedInputOther + checkedCached;
    const avgMs = timedCount > 0 ? Math.round(sumMs / timedCount) : null;
    const hitRateText = checkedTotalInput > 0 ? monitorPercent(checkedCached / checkedTotalInput) : t("未知");

    const makeSummaryItem = (label, value, sub) => {
      const box = el("div", "turn-summary-item");
      box.append(el("span", "turn-summary-label", label), el("span", "turn-summary-value", value));
      if (sub) box.append(el("span", "turn-summary-sub", sub));
      return box;
    };

    const canSumAllReported = hasInputOther && hasOutput && missingCacheCount === 0;
    const summaryItems = [
      makeSummaryItem(
        t("调用次数"),
        t("{0} 次", [monitorCount(filtered.length)]),
        filtered.length ? t("成功 {0} · 异常 {1}", [monitorCount(okCount), monitorCount(abnormalCount)]) : t("无匹配样本"),
      ),
      makeSummaryItem(
        t("平均用时"),
        avgMs !== null ? formatDuration(avgMs) : t("未知"),
        timedCount > 0 ? t("峰值 {0} · {1} 轮有计时", [formatDuration(maxMs), timedCount]) : t("暂无计时数据"),
      ),
      makeSummaryItem(
        t("非缓存输入"),
        hasInputOther ? monitorCount(sumInputOther) : t("未知"),
        reportedCount > 0 ? t("已上报 {0} 轮", [monitorCount(reportedCount)]) : t("暂无上报用量"),
      ),
      makeSummaryItem(
        t("缓存命中"),
        hasCached ? monitorCount(sumCached) : (reportedCount > 0 && reportedCount === missingCacheCount ? t("未报告") : t("未知")),
        checkedTotalInput > 0 ? t("缓存命中率 {0}", [hitRateText]) : (missingCacheCount > 0 ? t("{0} 轮缺缓存字段", [monitorCount(missingCacheCount)]) : t("暂无命中率样本")),
      ),
      makeSummaryItem(
        t("输出 Token"),
        hasOutput ? monitorCount(sumOutput) : t("未知"),
        canSumAllReported ? t("输入+输出 {0}", [formatCompactTokens(sumInputOther + (hasCached ? sumCached : 0) + sumOutput)]) : t("含已报告输出"),
      ),
    ];

    summaryEl.replaceChildren(...summaryItems);

    if (turnHistoryLoading && !source.rows.length) {
      bodyEl.replaceChildren(el("div", "turn-history-empty", t("正在加载历史调用记录…")));
      return;
    }

    if (!filtered.length) {
      bodyEl.replaceChildren(el("div", "turn-history-empty", source.rows.length ? t("当前筛选条件下没有匹配的调用记录。") : t("近 24 小时暂无本地调用记录。")));
      return;
    }

    const wrap = el("div", "turn-history-table-wrap");
    wrap.setAttribute("tabindex", "0");
    wrap.setAttribute("role", "region");
    wrap.setAttribute("aria-labelledby", "turn-history-heading");

    const table = el("table", "turn-history-table");
    const thead = el("thead");
    const headRow = el("tr");
    [
      [t("时间"), ""],
      [t("状态"), ""],
      [t("模型与会话"), ""],
      [t("耗时"), "col-num"],
      [t("非缓存输入"), "col-num"],
      [t("缓存命中"), "col-num"],
      [t("输出"), "col-num"],
      [t("明细"), "col-num"],
    ].forEach(([label, cls]) => {
      const th = el("th", cls, label);
      th.setAttribute("scope", "col");
      headRow.append(th);
    });
    thead.append(headRow);

    const tbody = el("tbody");
    const showInstanceTag = source.instances.length > 1 && !turnHistoryInstance;

    pageRows.forEach((turn) => {
      const tr = el("tr", "turn-row");

      // 1. 时间（表头单元格，移动端作为卡片标题）
      const timeTh = el("th");
      timeTh.setAttribute("scope", "row");
      const parsedTime = turn.recorded_at ? new Date(turn.recorded_at) : null;
      const mainTimeText = parsedTime && Number.isFinite(parsedTime.getTime())
        ? formatLocalShortDateTime(parsedTime) + ":" + String(parsedTime.getSeconds()).padStart(2, "0")
        : t("时间未知");
      timeTh.append(el("span", "turn-row-main", mainTimeText));
      const timeSub = el("div", "turn-row-sub");
      timeSub.append(el("span", "", monitorAgo(turn.recorded_at)));
      if (turn.historical) timeSub.append(el("span", "turn-chip", t("重启前")));
      if (showInstanceTag && turn._providerId) timeSub.append(el("span", "turn-chip", turn._providerId));
      timeTh.append(timeSub);

      // 2. 状态
      const statusTd = el("td");
      const statusBadge = el("span", "badge");
      if (turn.status === "ok") {
        statusBadge.textContent = t("成功");
        statusBadge.dataset.state = "ready";
      } else if (turn.status === "cancelled") {
        statusBadge.textContent = t("已取消");
        statusBadge.dataset.state = "warn";
      } else if (turn.status === "short_circuited") {
        statusBadge.textContent = turn.error_code ? t("拦截 · {0}", [formatFaultBrief(turn.error_code)]) : t("预检拦截");
        statusBadge.dataset.state = "warn";
      } else if (turn.status === "error") {
        statusBadge.textContent = turn.error_code ? t("失败 · {0}", [formatFaultBrief(turn.error_code)]) : t("失败");
        statusBadge.dataset.state = "error";
      } else {
        statusBadge.textContent = t("未知");
      }
      statusTd.append(statusBadge);

      // 3. 模型与会话复用
      const modelTd = el("td");
      const modelCell = el("div", "turn-model-cell");
      modelCell.append(el("span", "turn-model-name", turn.model || t("未知模型")));
      const metaTags = el("div", "turn-meta-tags");
      metaTags.append(el("span", "turn-chip", turn.mode === "tools" ? t("工具模式") : turn.mode === "chat" ? t("纯聊天") : t("未知模式")));
      if (turn.usage_status === "not_sent") {
        metaTags.append(el("span", "turn-chip is-warn", t("未发请求")));
      } else if (turn.reused) {
        metaTags.append(el("span", "turn-chip is-ok", t("会话复用")));
      } else {
        const reason = Array.isArray(turn.rebuild_reasons) && turn.rebuild_reasons.length
          ? (t(rebuildReasonLabels[turn.rebuild_reasons[0]]) || turn.rebuild_reasons[0])
          : t("新建会话");
        metaTags.append(el("span", "turn-chip is-primary", t("重建 · {0}", [reason])));
      }
      modelCell.append(metaTags);
      modelTd.append(modelCell);

      // 4. 用时
      const durTd = el("td", "col-num");
      durTd.append(el("span", "turn-num-strong", Number.isFinite(turn.elapsed_ms) ? formatDuration(turn.elapsed_ms) : t("未知")));

      // 5. 非缓存输入 Token
      const inOtherTd = el("td", "col-num");
      if (turn.usage_status === "not_sent") {
        inOtherTd.append(el("span", "turn-num-strong", "0"), el("span", "turn-num-sub", t("未发送")));
      } else if (Number.isFinite(turn.input_other)) {
        inOtherTd.append(el("span", "turn-num-strong", monitorCount(turn.input_other)));
      } else {
        inOtherTd.append(el("span", "turn-num-sub", t("未知")));
      }

      // 6. 缓存命中 Token 与命中率
      const cachedTd = el("td", "col-num");
      const cacheInfo = getTurnCacheStats(turn);
      if (cacheInfo.notSent) {
        cachedTd.append(el("span", "turn-num-strong", "0"), el("span", "turn-num-sub", t("未发送")));
      } else if (cacheInfo.missingField) {
        cachedTd.append(el("span", "turn-num-sub", t("未报告")));
      } else if (cacheInfo.known && cacheInfo.cached !== null) {
        cachedTd.append(el("span", "turn-num-strong", monitorCount(cacheInfo.cached)));
        if (cacheInfo.hitRate !== null) {
          cachedTd.append(el("span", "turn-num-sub", t("命中 {0}", [monitorPercent(cacheInfo.hitRate)])));
        }
      } else {
        cachedTd.append(el("span", "turn-num-sub", t("未知")));
      }

      // 7. 输出 Token
      const outTd = el("td", "col-num");
      if (turn.usage_status === "not_sent") {
        outTd.append(el("span", "turn-num-strong", "0"), el("span", "turn-num-sub", t("未发送")));
      } else if (Number.isFinite(turn.output)) {
        outTd.append(el("span", "turn-num-strong", monitorCount(turn.output)));
      } else {
        outTd.append(el("span", "turn-num-sub", t("未知")));
      }

      // 8. 展开详情按钮
      const actTd = el("td", "col-num");
      const expanded = turnHistoryExpandedRows.has(turn._rowKey);
      const detailBtn = el("button", "btn btn-ghost btn-sm turn-detail-btn", expanded ? t("收起") : t("详情"));
      detailBtn.type = "button";
      detailBtn.setAttribute("aria-expanded", String(expanded));
      detailBtn.addEventListener("click", () => {
        if (turnHistoryExpandedRows.has(turn._rowKey)) turnHistoryExpandedRows.delete(turn._rowKey);
        else turnHistoryExpandedRows.add(turn._rowKey);
        turnHistoryRenderSig = "";
        renderTurnHistory();
      });
      actTd.append(detailBtn);

      tr.append(timeTh, statusTd, modelTd, durTd, inOtherTd, cachedTd, outTd, actTd);
      tbody.append(tr);
      if (expanded) {
        tbody.append(buildTurnDetailRow(turn));
      }
    });

    table.append(thead, tbody);
    wrap.append(table);
    bodyEl.replaceChildren(wrap);
  }

  function toggleTurnHistory(forceOpen) {
    if (!store.isLive()) return;
    const next = typeof forceOpen === "boolean" ? forceOpen : !turnHistoryOpen;
    if (next === turnHistoryOpen) return;
    turnHistoryOpen = next;
    window.cancelAnimationFrame?.(openingFrame);
    const token = ++turnHistoryAnimToken;
    const panel = $("turn-history-panel");
    turnHistoryRenderSig = "";

    if (next) {
      panel.hidden = false;
      const activate = () => {
        if (store.isLive() && turnHistoryOpen && token === turnHistoryAnimToken) {
          panel.classList.add("is-open");
        }
      };
      if (typeof window.requestAnimationFrame === "function") openingFrame = window.requestAnimationFrame(activate);
      else activate();
      renderTurnHistory();
      loadTurnHistory();
    } else {
      panel.classList.remove("is-open");
      resetHistoryRead();
      renderTurnHistory();
      const transitions = typeof panel.getAnimations === "function"
        ? panel.getAnimations().filter(anim => anim.transitionProperty === "block-size" || anim.transitionProperty === "opacity")
        : [];
      if (transitions.length) {
        Promise.allSettled(transitions.map(t => t.finished)).then(() => {
          if (store.isLive() && !turnHistoryOpen && token === turnHistoryAnimToken) {
            panel.hidden = true;
            syncSelects?.("turn-history-instance");
          }
        });
      } else {
        panel.hidden = true;
        syncSelects?.("turn-history-instance");
      }
    }
  }

  $("turn-history-toggle").onclick = () => toggleTurnHistory();
  $("turn-history-refresh").onclick = () => loadTurnHistory();
  $("turn-history-instance").onchange = () => {
    turnHistoryInstance = $("turn-history-instance").value;
    turnHistoryPage = 0;
    turnHistoryRenderSig = "";
    renderTurnHistory();
  };
  $("turn-history-status-all").onclick = () => {
    if (turnHistoryStatus !== "all") { turnHistoryStatus = "all"; turnHistoryPage = 0; turnHistoryRenderSig = ""; renderTurnHistory(); }
  };
  $("turn-history-status-ok").onclick = () => {
    if (turnHistoryStatus !== "ok") { turnHistoryStatus = "ok"; turnHistoryPage = 0; turnHistoryRenderSig = ""; renderTurnHistory(); }
  };
  $("turn-history-status-abnormal").onclick = () => {
    if (turnHistoryStatus !== "abnormal") { turnHistoryStatus = "abnormal"; turnHistoryPage = 0; turnHistoryRenderSig = ""; renderTurnHistory(); }
  };
  $("turn-history-prev").onclick = () => {
    if (turnHistoryPage > 0) { turnHistoryPage--; turnHistoryRenderSig = ""; renderTurnHistory(); }
  };
  $("turn-history-next").onclick = () => {
    turnHistoryPage++;
    turnHistoryRenderSig = "";
    renderTurnHistory();
  };
  function resetHistoryRead() {
    turnHistoryRead = null;
    turnHistoryLoading = false;
    turnHistoryRenderSig = "";
  }

  function invalidateHistory({clear = false, denied = false} = {}) {
    resetHistoryRead();
    window.cancelAnimationFrame?.(openingFrame);
    ++turnHistoryAnimToken;
    const panel = $("turn-history-panel");
    panel.hidden = !turnHistoryOpen;
    panel.classList.toggle("is-open", turnHistoryOpen);
    if (clear || denied) {
      turnHistoryData = null;
      turnHistoryError = denied ? t("无权读取历史调用记录或登录已过期，请使用 AstrBot 管理员账号登录后重试。") : "";
      canShowFallback = !denied;
      turnHistoryInstance = "";
      turnHistoryPage = 0;
      turnHistoryExpandedRows.clear();
      $("turn-history-body").replaceChildren();
      $("turn-history-summary").replaceChildren();
      $("turn-history-range-info").textContent = "";
    }
    renderTurnHistory();
  }

  function loadTurnHistory() {
    if (!store.canReadMonitor() || !turnHistoryOpen) return;
    if (turnHistoryRead) return turnHistoryRead.promise;
    const read = store.ticket();
    turnHistoryRead = read;
    turnHistoryLoading = true;
    renderTurnHistory();
    const current = () => turnHistoryRead === read && turnHistoryOpen && store.isCurrent(read) && store.canReadMonitor();
    read.promise = (async () => {
      try {
        const data = await api.get("monitor/turns");
        if (!current()) return;
        if (data?.schema_version !== 1 || !Array.isArray(data.instances)
          || data.instances.some(row => !row || typeof row !== "object")) throw new Error("turns schema");
        turnHistoryData = data;
        turnHistoryError = "";
        canShowFallback = true;
      } catch (error) {
        if (!current()) return;
        const parsed = parseBridgeError(error);
        if (isAuthDeniedError(error)) {
          invalidateHistory({denied: true});
          return;
        }
        if (parsed.code === "CLOSED" || (!parsed.code && parsed.status === 503)) {
          turnHistoryError = t("插件已停用，请启用插件后重试。");
        } else if (parsed.code === "CSRF_EXPIRED") {
          turnHistoryError = t("页面已过期，请刷新页面后重试。");
          recover(error);
        } else {
          turnHistoryError = t("完整历史记录拉取失败，请稍后重试。");
        }
      } finally {
        if (current()) {
          turnHistoryRead = null;
          turnHistoryLoading = false;
          turnHistoryRenderSig = "";
          renderTurnHistory();
        }
      }
    })();
    return read.promise;
  }

  return {renderTurnHistory, toggleTurnHistory, loadTurnHistory, invalidateHistory};
}
