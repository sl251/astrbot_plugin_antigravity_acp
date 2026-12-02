import {isAuthDeniedError, parseBridgeError} from "./api.js";
import {formatCompactTokens, monitorCount} from "./formatters.js";

export function mountDailyUsage({Option, dom: {$, el}, store, api, recover}) {
  let dailyDays = 90, dailyMetric = "requests", dailyModel = "";
  let dailyData = null, dailyLoading = false, dailyError = "";
  let dailySelectedDate = null, dailyHoverDate = null, dailyRenderedSelectedDate = null, dailyCellButtons = new Map();
  const listSignatures = new WeakMap();
  let dailyRead;
  let dailyTabDate = null;

  function parseIsoDay(str) {
    const match = typeof str === "string" ? /^(\d{4})-(\d{2})-(\d{2})$/.exec(str) : null;
    if (!match) return null;
    return Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
  }

  function formatIsoDay(utcMs) {
    const d = new Date(utcMs);
    const y = d.getUTCFullYear();
    const m = String(d.getUTCMonth() + 1).padStart(2, "0");
    const day = String(d.getUTCDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  function getFilteredDayEntry(dayRow, modelFilter) {
    if (!dayRow) return null;
    if (!modelFilter) return dayRow;
    if (dayRow.by_model && Object.hasOwn(dayRow.by_model, modelFilter)) {
      return dayRow.by_model[modelFilter];
    }
    return null;
  }

  function computePositiveThresholds(values) {
    if (!values.length) return [1, 2, 3];
    const sorted = values.slice().sort((a, b) => a - b);
    const max = sorted[sorted.length - 1];
    const distinct = new Set(sorted).size;
    if (distinct < 4) {
      return [max * 0.25, max * 0.5, max * 0.75];
    }
    const at = p => sorted[Math.min(sorted.length - 1, Math.floor((sorted.length - 1) * p))];
    return [at(0.25), at(0.5), at(0.75)];
  }

  function getHeatmapLevel(entry, metric, thresholds) {
    if (!entry) return "empty";
    const value = metric === "tokens" ? entry.total_tokens : entry.requests;
    if (value === null || value === undefined || !Number.isFinite(value)) return "unknown";
    if (value <= 0) return "zero";
    if (value <= thresholds[0]) return "1";
    if (value <= thresholds[1]) return "2";
    if (value <= thresholds[2]) return "3";
    return "4";
  }

  function formatDayDetailText(dateStr, entry) {
    if (!dateStr) return "悬停或点击任意日期查看详情";
    if (!entry) return `${dateStr}：无记录`;
    const reqPart = `${monitorCount(entry.requests)} 次请求（成功 ${monitorCount(entry.success)} · 失败 ${monitorCount(entry.failed)}）`;
    const inText = Number.isFinite(entry.input_tokens) ? monitorCount(entry.input_tokens) : "未知";
    const cachePart = Number.isFinite(entry.cached_tokens) ? `（含缓存 ${monitorCount(entry.cached_tokens)}）` : "";
    const outText = Number.isFinite(entry.output_tokens) ? monitorCount(entry.output_tokens) : "未知";
    const totalText = Number.isFinite(entry.total_tokens) ? monitorCount(entry.total_tokens) : "未知";
    const unknownPart = Number.isFinite(entry.usage_unknown_turns) && entry.usage_unknown_turns > 0
      ? ` · ${monitorCount(entry.usage_unknown_turns)} 轮用量未知`
      : "";
    return `${dateStr}：${reqPart} · 输入 ${inText}${cachePart} · 输出 ${outText} · 合计 ${totalText} Token${unknownPart}`;
  }

  function syncDailyControls() {
    for (const days of [30, 90, 365]) {
      const btn = $(`daily-range-${days}`);
      if (!btn) continue;
      const active = dailyDays === days;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", String(active));
      btn.disabled = dailyLoading && active;
    }
    const reqBtn = $("daily-metric-requests");
    const tokBtn = $("daily-metric-tokens");
    reqBtn.classList.toggle("is-active", dailyMetric === "requests");
    reqBtn.setAttribute("aria-pressed", String(dailyMetric === "requests"));
    tokBtn.classList.toggle("is-active", dailyMetric === "tokens");
    tokBtn.setAttribute("aria-pressed", String(dailyMetric === "tokens"));
  }

  function updateDailyDetail(dayMap) {
    const detailEl = $("daily-detail");
    const targetDate = dailyHoverDate || dailySelectedDate;
    const entry = targetDate ? (dayMap.get(targetDate) || null) : null;
    detailEl.textContent = formatDayDetailText(targetDate, entry);
    if (dailyRenderedSelectedDate !== dailySelectedDate) {
      const prevBtn = dailyRenderedSelectedDate ? dailyCellButtons.get(dailyRenderedSelectedDate) : null;
      if (prevBtn) {
        prevBtn.classList.remove("is-selected");
        prevBtn.setAttribute("aria-pressed", "false");
      }
      const nextBtn = dailySelectedDate ? dailyCellButtons.get(dailySelectedDate) : null;
      if (nextBtn) {
        nextBtn.classList.add("is-selected");
        nextBtn.setAttribute("aria-pressed", "true");
      }
      dailyRenderedSelectedDate = dailySelectedDate;
    }
  }

  function renderDaily(nextData) {
    if (nextData !== undefined) {
      if (!nextData || nextData.schema_version !== 1 || !Array.isArray(nextData.days) || !Number.isInteger(nextData.range?.days)) {
        throw new Error("daily schema");
      }
      dailyData = nextData;
      dailyError = "";
    }

    syncDailyControls();

    const alertEl = $("daily-alert");
    const summaryEl = $("daily-summary");
    const heatmapEl = $("daily-heatmap");
    const legendEl = $("daily-legend");
    const detailEl = $("daily-detail");
    const modelSelect = $("daily-model-filter");

    // 错误提示条（含重试按钮）或部分数据不完整提醒
    if (dailyError) {
      const span = el("span", "", dailyError);
      const retryBtn = el("button", "btn btn-sm", "重试");
      retryBtn.type = "button";
      retryBtn.disabled = dailyLoading;
      retryBtn.addEventListener("click", () => loadDailyUsage(dailyDays));
      alertEl.replaceChildren(span, retryBtn);
      alertEl.hidden = false;
    } else if (dailyData?.partial_data) {
      const affected = Array.isArray(dailyData.partial_days) ? dailyData.partial_days.length : 0;
      const msg = affected > 0
        ? `所选区间有 ${affected} 天曾发生本地统计写入失败，当前展示数据可能不完整。`
        : "所选区间曾发生本地统计写入失败，当前展示数据可能不完整。";
      alertEl.replaceChildren(el("span", "", msg));
      alertEl.hidden = false;
    } else {
      alertEl.replaceChildren();
      alertEl.hidden = true;
    }

    // 同步模型筛选选项
    const models = Array.isArray(dailyData?.models) ? dailyData.models.filter(Boolean) : [];
    if (dailyModel && !models.includes(dailyModel)) dailyModel = "";
    const modelOptSig = JSON.stringify(models);
    if (listSignatures.get(modelSelect) !== modelOptSig) {
      modelSelect.replaceChildren(
        new Option("全部模型", ""),
        ...models.map(m => new Option(m, m)),
      );
      listSignatures.set(modelSelect, modelOptSig);
    }
    if (modelSelect.value !== dailyModel) modelSelect.value = dailyModel;
    modelSelect.disabled = dailyLoading || !models.length;

    if (dailyLoading && !dailyData) {
      summaryEl.replaceChildren();
      heatmapEl.replaceChildren(el("p", "small", "正在加载每日使用统计…"));
      detailEl.textContent = "";
      legendEl.replaceChildren();
      return;
    }

    if (!dailyData) {
      summaryEl.replaceChildren();
      heatmapEl.replaceChildren(el("p", "small", dailyError ? "暂无可展示的每日统计数据。" : "等待加载每日使用统计…"));
      detailEl.textContent = "";
      legendEl.replaceChildren();
      return;
    }

    const startMs = parseIsoDay(dailyData.range.start);
    const endMs = parseIsoDay(dailyData.range.end);
    const rangeDays = Number.isFinite(dailyData.range.days) ? dailyData.range.days : dailyDays;
    const todayStr = dailyData.range.end || "";

    // 构建日期 → 过滤后记录映射（缺失即为「无记录」）
    const dayMap = new Map();
    for (const row of dailyData.days) {
      if (!row?.date) continue;
      const entry = getFilteredDayEntry(row, dailyModel);
      if (entry) dayMap.set(row.date, entry);
    }

    // 汇总统计（未知列保持未知，绝不填成 0）
    let activeDays = 0;
    let sumRequests = 0, sumSuccess = 0, sumFailed = 0, sumUnknownTurns = 0;
    let requestsKnown = true, successKnown = true, failedKnown = true;
    let sumInput = 0, hasInput = false;
    let sumCached = 0, hasCached = false;
    let sumOutput = 0, hasOutput = false;
    let sumTotal = 0, hasTotal = false;
    const positiveMetricValues = [];

    for (const entry of dayMap.values()) {
      activeDays++;
      if (Number.isFinite(entry.requests)) sumRequests += entry.requests;
      else requestsKnown = false;
      if (Number.isFinite(entry.success)) sumSuccess += entry.success;
      else successKnown = false;
      if (Number.isFinite(entry.failed)) sumFailed += entry.failed;
      else failedKnown = false;
      if (Number.isFinite(entry.usage_unknown_turns)) sumUnknownTurns += entry.usage_unknown_turns;
      if (Number.isFinite(entry.input_tokens)) { sumInput += entry.input_tokens; hasInput = true; }
      if (Number.isFinite(entry.cached_tokens)) { sumCached += entry.cached_tokens; hasCached = true; }
      if (Number.isFinite(entry.output_tokens)) { sumOutput += entry.output_tokens; hasOutput = true; }
      if (Number.isFinite(entry.total_tokens)) { sumTotal += entry.total_tokens; hasTotal = true; }
      const mv = dailyMetric === "tokens" ? entry.total_tokens : entry.requests;
      if (Number.isFinite(mv) && mv > 0) positiveMetricValues.push(mv);
    }

    const todayEntry = todayStr ? (dayMap.get(todayStr) || null) : null;

    // 4 张紧凑汇总 KPI 卡
    const kpiTodayReq = el("div", "kpi");
    kpiTodayReq.append(
      el("span", "kpi-label", "今日请求"),
      el("span", "kpi-value", todayEntry ? monitorCount(todayEntry.requests) : "无记录"),
      el("span", "kpi-sub", todayEntry
        ? `成功 ${monitorCount(todayEntry.success)} · 失败 ${monitorCount(todayEntry.failed)}`
        : `${todayStr || "今日"} 暂无本地记录`),
    );

    const kpiTodayTok = el("div", "kpi");
    if (!todayEntry) {
      kpiTodayTok.append(
        el("span", "kpi-label", "今日 Token"),
        el("span", "kpi-value", "无记录"),
        el("span", "kpi-sub", "输入 — · 输出 —"),
      );
    } else {
      const todayIn = Number.isFinite(todayEntry.input_tokens) ? formatCompactTokens(todayEntry.input_tokens) : "未知";
      const todayOut = Number.isFinite(todayEntry.output_tokens) ? formatCompactTokens(todayEntry.output_tokens) : "未知";
      const todayUnk = Number.isFinite(todayEntry.usage_unknown_turns) && todayEntry.usage_unknown_turns > 0
        ? ` · ${todayEntry.usage_unknown_turns} 轮未知`
        : "";
      kpiTodayTok.append(
        el("span", "kpi-label", "今日 Token"),
        el("span", "kpi-value", Number.isFinite(todayEntry.total_tokens) ? formatCompactTokens(todayEntry.total_tokens) : "未知"),
        el("span", "kpi-sub", `入 ${todayIn} · 出 ${todayOut}${todayUnk}`),
      );
    }

    const kpiRange = el("div", "kpi");
    kpiRange.append(el("span", "kpi-label", `近 ${rangeDays} 天累计`));
    if (activeDays === 0) {
      kpiRange.append(
        el("span", "kpi-value", "暂无记录"),
        el("span", "kpi-sub", dailyModel ? `模型 ${dailyModel} 在此区间无记录` : "此区间内无已完成的本地轮次"),
      );
    } else if (dailyMetric === "tokens") {
      kpiRange.append(
        el("span", "kpi-value", hasTotal ? formatCompactTokens(sumTotal) : "未知"),
        el("span", "kpi-sub", `共 ${monitorCount(requestsKnown ? sumRequests : null)} 次 · 入 ${hasInput ? formatCompactTokens(sumInput) : "未知"}${hasCached ? `（缓存 ${formatCompactTokens(sumCached)}）` : ""} · 出 ${hasOutput ? formatCompactTokens(sumOutput) : "未知"}`),
      );
    } else {
      kpiRange.append(
        el("span", "kpi-value", `${monitorCount(requestsKnown ? sumRequests : null)} 次`),
        el("span", "kpi-sub", `Token ${hasTotal ? formatCompactTokens(sumTotal) : "未知"} · 成功 ${monitorCount(successKnown ? sumSuccess : null)} / 失败 ${monitorCount(failedKnown ? sumFailed : null)}`),
      );
    }

    const kpiActive = el("div", "kpi");
    kpiActive.append(
      el("span", "kpi-label", "活跃天数 / 活跃日均"),
      el("span", "kpi-value", `${activeDays} / ${rangeDays} 天`),
    );
    if (activeDays === 0) {
      kpiActive.append(el("span", "kpi-sub", "日均：无记录"));
    } else if (dailyMetric === "tokens") {
      const avgTokText = hasTotal ? `日均 ${formatCompactTokens(Math.round(sumTotal / activeDays))} Token` : "日均 Token：未知";
      kpiActive.append(el("span", "kpi-sub", `${avgTokText}${sumUnknownTurns > 0 ? ` · ${sumUnknownTurns} 轮未知` : ""}`));
    } else {
      const avgReq = requestsKnown ? `${(sumRequests / activeDays).toFixed(1)} 次` : "未知";
      const avgTok = hasTotal ? `${formatCompactTokens(Math.round(sumTotal / activeDays))} Token/天` : "Token 未知";
      kpiActive.append(el("span", "kpi-sub", `日均 ${avgReq} · ${avgTok}`));
    }

    summaryEl.replaceChildren(kpiTodayReq, kpiTodayTok, kpiRange, kpiActive);

    // 构建 GitHub Contributions 风格日历网格
    dailyCellButtons = new Map();
    if (startMs === null || endMs === null || startMs > endMs) {
      heatmapEl.replaceChildren(el("p", "small", "日期范围无效，无法渲染热力图。"));
      detailEl.textContent = "";
      legendEl.replaceChildren();
      return;
    }

    const thresholds = computePositiveThresholds(positiveMetricValues);
    const calendarDates = [];
    for (let ms = startMs; ms <= endMs; ms += 86_400_000) {
      calendarDates.push({date: formatIsoDay(ms), utcMs: ms, dow: new Date(ms).getUTCDay()});
    }

    // 默认选中今天或最近活跃日期
    const validDateSet = new Set(calendarDates.map(d => d.date));
    if (!dailySelectedDate || !validDateSet.has(dailySelectedDate)) {
      const recordedDates = [...dayMap.keys()].filter(d => validDateSet.has(d)).sort();
      dailySelectedDate = recordedDates.length ? recordedDates[recordedDates.length - 1] : todayStr;
    }
    if (dailyHoverDate && !validDateSet.has(dailyHoverDate)) dailyHoverDate = null;
    if (!validDateSet.has(dailyTabDate)) dailyTabDate = dailySelectedDate;

    const leadingPads = calendarDates[0].dow; // 0=周日 .. 6=周六
    const totalSlots = leadingPads + calendarDates.length;
    const totalWeeks = Math.ceil(totalSlots / 7);

    const board = el("div", "heatmap-board");

    // 月份标签行：相邻两列宽度仅 19px，避免首周不足一周跨月时（如 10月/11月）发生文本重叠
    const monthsRow = el("div", "heatmap-months");
    monthsRow.setAttribute("aria-hidden", "true");
    const weekMonths = [];
    for (let w = 0; w < totalWeeks; w++) {
      const dayIdx = w * 7 - leadingPads;
      const cellInfo = calendarDates[dayIdx < 0 ? 0 : dayIdx];
      weekMonths.push(cellInfo ? new Date(cellInfo.utcMs).getUTCMonth() + 1 : -1);
    }
    let lastMonth = -1;
    let lastLabelWeek = -99;
    for (let w = 0; w < totalWeeks; w++) {
      const m = weekMonths[w];
      const span = el("span", "heatmap-month-label", "");
      const nextWeekChangesMonth = w + 1 < totalWeeks && weekMonths[w + 1] !== m;
      if (m !== -1 && m !== lastMonth) {
        lastMonth = m;
        if (!(w === 0 && nextWeekChangesMonth) && w - lastLabelWeek >= 2) {
          span.textContent = `${m}月`;
          lastLabelWeek = w;
        }
      }
      monthsRow.append(span);
    }
    board.append(monthsRow);

    // 星期列（仅标 一 / 三 / 五，对齐 GitHub 风格）
    const weekdaysCol = el("div", "heatmap-weekdays");
    weekdaysCol.setAttribute("aria-hidden", "true");
    ["", "一", "", "三", "", "五", ""].forEach(label => weekdaysCol.append(el("span", "heatmap-weekday", label)));
    board.append(weekdaysCol);

    // 日期格子网格（由网格容器统一处理 mouseleave，消除跨越 4px 间隙时的详情闪烁）
    const grid = el("div", "heatmap-grid");
    grid.setAttribute("role", "group");
    grid.setAttribute("aria-label", `近 ${rangeDays} 天每日${dailyMetric === "tokens" ? " Token " : "请求"}热力图`);
    grid.addEventListener("mouseleave", () => {
      if (dailyHoverDate !== null) {
        dailyHoverDate = null;
        updateDailyDetail(dayMap);
      }
    });

    for (let i = 0; i < leadingPads; i++) {
      const pad = el("span", "hm-pad");
      pad.setAttribute("aria-hidden", "true");
      pad.addEventListener("mouseenter", () => {
        if (dailyHoverDate !== null) {
          dailyHoverDate = null;
          updateDailyDetail(dayMap);
        }
      });
      grid.append(pad);
    }

    let hasUnknownCell = false;
    dailyRenderedSelectedDate = dailySelectedDate;
    calendarDates.forEach(({date}, idx) => {
      const entry = dayMap.get(date) || null;
      const level = getHeatmapLevel(entry, dailyMetric, thresholds);
      if (level === "unknown") hasUnknownCell = true;
      const btn = el("button", "hm-cell");
      btn.type = "button";
      btn.dataset.date = date;
      btn.dataset.level = level;
      btn.setAttribute("aria-label", formatDayDetailText(date, entry));
      btn.setAttribute("aria-pressed", String(date === dailySelectedDate));
      btn.tabIndex = date === dailyTabDate ? 0 : -1;
      if (date === dailySelectedDate) btn.classList.add("is-selected");
      btn.addEventListener("mouseenter", () => {
        if (dailyHoverDate !== date) {
          dailyHoverDate = date;
          updateDailyDetail(dayMap);
        }
      });
      btn.addEventListener("focus", () => {
        const previous = dailyCellButtons.get(dailyTabDate);
        if (previous) previous.tabIndex = -1;
        dailyTabDate = date;
        btn.tabIndex = 0;
        if (dailyHoverDate !== date) {
          dailyHoverDate = date;
          updateDailyDetail(dayMap);
        }
      });
      btn.addEventListener("blur", (event) => {
        const next = event?.relatedTarget;
        if (next && typeof grid.contains === "function" && grid.contains(next)) return;
        if (dailyHoverDate === date) {
          dailyHoverDate = null;
          updateDailyDetail(dayMap);
        }
      });
      btn.addEventListener("click", () => {
        dailySelectedDate = date;
        dailyHoverDate = null;
        updateDailyDetail(dayMap);
      });
      btn.addEventListener("keydown", (event) => {
        let delta = 0;
        if (event.key === "ArrowUp") delta = -1;
        else if (event.key === "ArrowDown") delta = 1;
        else if (event.key === "ArrowLeft") delta = -7;
        else if (event.key === "ArrowRight") delta = 7;
        if (!delta) return;
        const target = calendarDates[idx + delta];
        if (!target) return;
        event.preventDefault?.();
        dailyCellButtons.get(target.date)?.focus?.();
      });
      dailyCellButtons.set(date, btn);
      grid.append(btn);
    });

    board.append(grid);
    heatmapEl.replaceChildren(board);
    if (typeof heatmapEl.scrollWidth === "number" && typeof heatmapEl.clientWidth === "number") {
      heatmapEl.scrollLeft = Math.max(0, heatmapEl.scrollWidth - heatmapEl.clientWidth);
    }

    // 图例（清晰区分无记录 / 零消耗 / 用量未知 / 少→多）
    const addSwatch = (level, label) => {
      const item = el("span", "heatmap-legend-item");
      const box = el("span", "hm-swatch");
      box.dataset.level = level;
      box.setAttribute("aria-hidden", "true");
      item.append(box);
      if (label) item.append(el("span", "", label));
      return item;
    };
    const legendItems = [
      addSwatch("empty", "无记录"),
      addSwatch("zero", dailyMetric === "tokens" ? "0 Token" : "0 次"),
    ];
    if (dailyMetric === "tokens" || hasUnknownCell) {
      legendItems.push(addSwatch("unknown", "用量未知"));
    }
    const scaleWrap = el("span", "heatmap-legend-item");
    scaleWrap.append(el("span", "", "少"));
    for (const lvl of ["1", "2", "3", "4"]) {
      const s = el("span", "hm-swatch");
      s.dataset.level = lvl;
      s.setAttribute("aria-hidden", "true");
      scaleWrap.append(s);
    }
    scaleWrap.append(el("span", "", "多"));
    legendItems.push(scaleWrap);
    legendEl.replaceChildren(...legendItems);

    updateDailyDetail(dayMap);
  }

  $("daily-range-30").onclick = () => { if (dailyDays !== 30) loadDailyUsage(30); };
  $("daily-range-90").onclick = () => { if (dailyDays !== 90) loadDailyUsage(90); };
  $("daily-range-365").onclick = () => { if (dailyDays !== 365) loadDailyUsage(365); };
  $("daily-metric-requests").onclick = () => {
    if (dailyMetric !== "requests") { dailyMetric = "requests"; renderDaily(); }
  };
  $("daily-metric-tokens").onclick = () => {
    if (dailyMetric !== "tokens") { dailyMetric = "tokens"; renderDaily(); }
  };
  $("daily-model-filter").onchange = () => {
    dailyModel = $("daily-model-filter").value;
    renderDaily();
  };
  function invalidateDaily({clear = false, denied = false} = {}) {
    dailyRead = null;
    dailyLoading = false;
    dailyHoverDate = null;
    if (clear || denied) {
      dailyData = null;
      dailyError = denied ? "无权读取每日统计或登录已过期，请使用 AstrBot 管理员账号登录后重试。" : "";
      dailySelectedDate = dailyRenderedSelectedDate = null;
      dailyTabDate = null;
      dailyCellButtons.clear();
    }
    renderDaily();
  }

  async function loadDailyUsage(days = dailyDays) {
    if (!store.canReadMonitor()) return;
    const range = [30, 90, 365].includes(days) ? days : 90;
    if (dailyRead?.range === range) return;
    if (dailyDays !== range) {
      dailyDays = range;
      dailyData = null;
      dailySelectedDate = dailyHoverDate = dailyRenderedSelectedDate = null;
      dailyTabDate = null;
      dailyCellButtons.clear();
    }
    const read = {...store.ticket(), range};
    dailyRead = read;
    dailyLoading = true;
    dailyError = "";
    renderDaily();
    const current = () => dailyRead === read && store.isCurrent(read) && store.canReadMonitor();
    try {
      const data = await api.get(`monitor/daily/${range}`);
      if (!current()) return;
      if (data?.range?.days !== range) throw new Error("daily range");
      dailyLoading = false;
      renderDaily(data);
    } catch (error) {
      if (!current()) return;
      dailyLoading = false;
      const parsed = parseBridgeError(error);
      if (isAuthDeniedError(error)) {
        invalidateDaily({denied: true});
        return;
      } else if (parsed.code === "CLOSED") {
        dailyError = "插件已停用，请启用插件后重试。";
      } else if (parsed.code === "STORAGE_UNAVAILABLE") {
        dailyError = "本地统计暂不可用，请检查插件数据目录权限或磁盘空间后稍后再试。";
      } else if (parsed.code === "CSRF_EXPIRED") {
        dailyError = "页面已过期，请刷新页面后重试。";
        recover(error);
      } else if (parsed.code === "LOGIN_BUSY" || parsed.code === "BUSY") {
        dailyError = "操作正在进行中，请稍后再试。";
      } else if (!parsed.code && parsed.status === 503) {
        dailyError = "本地统计存储当前不可用（503），请检查插件数据目录权限或磁盘空间后重试。";
      } else {
        dailyError = "每日统计读取失败，请稍后重试。";
      }
      renderDaily();
    } finally {
      if (dailyRead === read) dailyRead = null;
    }
  }

  return {renderDaily, loadDailyUsage, invalidateDaily};
}
