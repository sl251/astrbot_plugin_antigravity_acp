import {isAuthDeniedError, parseBridgeError} from "./api.js";
import {activeLogin, diagChoice, diagCount, diagError, diagTimestamp, diagUnknown, diagVersion, formatDiagBool,
  formatLocalShortDateTime, formatQuotaError, formatQuotaFraction, formatQuotaReset,
  formatQuotaWindow, quotaBucketNameLabels} from "./formatters.js";

function extractQuotaDiag(raw) {
  if (!raw || typeof raw !== "object") return null;
  const fetched = diagTimestamp(raw.fetched_at);
  const error = Object.hasOwn(raw, "error_code") ? raw.error_code : raw.error === null ? null : raw.error?.code;
  const capability = diagChoice(raw.capability, ["supported", "unsupported"]);
  const knownError = diagError(error) !== diagUnknown;
  const noResult = raw.fetched_at === null && (knownError || (error === null && raw.capability === "unknown"));
  return {
    capability,
    cli_version: diagVersion(raw.cli_version),
    fetched_at: fetched?.toISOString() ?? (noResult ? "无成功查询记录" : diagUnknown),
    stale: fetched || knownError ? formatDiagBool(raw.stale) : diagUnknown,
    groups_count: fetched ? diagCount(raw.groups_count ?? (Array.isArray(raw.groups) ? raw.groups.length : null)) : diagUnknown,
    error_code: error === null && fetched ? "无" : diagError(error),
  };
}

export function mountQuota({dom: {$, badge, el}, store, api, setTimeout, clearTimeout, recover}) {
  let quotaSnapshot = null, quotaDiagSnapshot = null, quotaLoading = false, quotaRequestError = "";
  let quotaCountdownTimer, quotaRead, quotaPost, quotaVisitPending = true;
  let quotaSequence = 0, quotaAccepted = 0, quotaCliRevision, resetRows = [], bodyKey;

  function nextRequest() {
    return ++quotaSequence;
  }

  // 额度卡片、诊断和是否自动查询共用一次接收判定。
  function acceptQuota(raw, request, full = false) {
    const cliRevision = raw?.cli_revision;
    if (Number.isInteger(cliRevision) && quotaCliRevision !== undefined && cliRevision < quotaCliRevision) {
      return false;
    }
    const cliChanged = Number.isInteger(cliRevision) && cliRevision !== quotaCliRevision;
    if (request <= quotaAccepted && !cliChanged) return false;
    if (full && (raw?.schema_version !== 1 || !Array.isArray(raw.groups)
      || raw.groups.some(group => !group || typeof group !== "object"
        || (Array.isArray(group.buckets) && group.buckets.some(bucket => !bucket || typeof bucket !== "object"))))) {
      throw new Error("quota schema");
    }
    const diagnostic = extractQuotaDiag(raw);
    const sameDiag = JSON.stringify(diagnostic) === JSON.stringify(quotaDiagSnapshot);
    if (!full && quotaRead && sameDiag && !cliChanged) {
      // 等价的轮询摘要不应覆盖尚未返回的首次完整 monitor/quota 读取。
      return false;
    }
    if (cliChanged) {
      quotaCliRevision = cliRevision;
      if (!full) {
        quotaSnapshot = null;
        quotaRequestError = "";
        bodyKey = undefined;
      }
    }
    if (full) quotaSnapshot = raw;
    else if (!sameDiag) {
      quotaSnapshot = null;
      if (quotaRead) quotaVisitPending = true;
    }
    quotaDiagSnapshot = diagnostic;
    quotaAccepted = Math.max(request, quotaAccepted);
    return true;
  }

  function acceptSetupDiagnostic(data, request) {
    // 活跃的 CLI 查询在完成时取样；期间的轮询可能仅含查询前的摘要。
    if (request && (!quotaPost || quotaPost.invalid)) acceptQuota(data, request);
    renderQuota();
  }

  function invalidateQuota({clearDiagnostic = false, detachPost = false, repaint = true, resetCliRevision = false} = {}) {
    quotaRead = null;
    if (quotaPost) quotaPost.invalid = true;
    if (detachPost) quotaPost = null;
    quotaLoading = false;
    quotaSnapshot = null;
    quotaRequestError = "";
    quotaVisitPending = true;
    if (resetCliRevision) quotaCliRevision = undefined;
    if (clearDiagnostic) {
      quotaDiagSnapshot = null;
      quotaAccepted = nextRequest();
    }
    clearTimeout(quotaCountdownTimer);
    resetRows = [];
    bodyKey = undefined;
    if (repaint) renderQuota();
  }

  function scheduleQuotaCountdown() {
    clearTimeout(quotaCountdownTimer);
    if (!canReadQuota() || !resetRows.some(({time}) => Date.parse(time) > Date.now())) return;
    quotaCountdownTimer = setTimeout(() => {
      if (!canReadQuota()) return;
      for (const {node, time} of resetRows) node.textContent = formatQuotaReset(time).text;
      scheduleQuotaCountdown();
    }, 60_000);
  }

  function renderQuota(nextData, request) {
    if (nextData !== undefined) {
      if (!canReadQuota() || !acceptQuota(nextData, request ?? nextRequest(), true)) return false;
      quotaRequestError = "";
    }

    const card = $("quota-card");
    const alertEl = $("quota-alert");
    const bodyEl = $("quota-body");
    const metaEl = $("quota-meta");
    const updatedEl = $("quota-updated");
    const refreshBtn = $("quota-refresh");

    refreshBtn.disabled = Boolean(quotaPost) || !canReadQuota();
    refreshBtn.textContent = quotaLoading ? "查询中…" : "刷新额度";

    const snap = quotaSnapshot;
    const groups = Array.isArray(snap?.groups) ? snap.groups : [];
    const hasGroups = groups.length > 0;
    const snapError = snap?.error && typeof snap.error === "object" ? snap.error : null;
    const isStale = Boolean(snap?.stale || (quotaRequestError && hasGroups));
    const isUnsupported = snap?.capability === "unsupported" || snapError?.code === "UNSUPPORTED";
    const isUnqueried = !snap || (snap.fetched_at === null && !snapError && !hasGroups && !isUnsupported);
    const fetchedDate = diagTimestamp(snap?.fetched_at);
    const statusKnown = Boolean(fetchedDate) && typeof snap.stale === "boolean";

    card.dataset.stale = String(isStale);
    updatedEl.textContent = fetchedDate
      ? `更新于 ${formatLocalShortDateTime(fetchedDate)}`
      : "";

    // 状态徽标
    if (quotaLoading) {
      badge("quota-badge", hasGroups ? "更新中" : "查询中", "");
    } else if (quotaRequestError) {
      badge("quota-badge", hasGroups ? "数据过期" : "查询失败", hasGroups ? "warn" : "error");
    } else if (isUnsupported) {
      badge("quota-badge", "暂不支持", "warn");
    } else if (snapError) {
      badge("quota-badge", hasGroups ? "数据过期" : "查询失败", hasGroups ? "warn" : "error");
    } else if (isUnqueried) {
      badge("quota-badge", "未查询", "");
    } else if (isStale) {
      badge("quota-badge", "数据过期", "warn");
    } else if (!statusKnown) {
      badge("quota-badge", "状态未知");
    } else {
      badge("quota-badge", "已更新", "ready");
    }

    const errorText = quotaLoading ? "" : quotaRequestError || formatQuotaError(snapError);
    alertEl.className = "alert alert-error";
    alertEl.textContent = errorText;
    alertEl.hidden = !errorText;

    metaEl.textContent = hasGroups ? "同组模型共享额度" : "";
    const emptyText = quotaLoading ? "正在查询额度…"
      : isUnsupported || snapError || quotaRequestError ? "暂无额度数据"
      : isUnqueried ? "尚未查询账号额度"
      : statusKnown ? "本次查询未返回可用额度组。" : "额度数据未知";
    const nextBodyKey = hasGroups ? snap : emptyText;
    if (nextBodyKey === bodyKey) return true;
    bodyKey = nextBodyKey;
    resetRows = [];

    // 主体内容
    if (hasGroups) {
      const grid = el("div", "quota-groups");
      groups.forEach((group) => {
        const box = el("article", "quota-group");
        const head = el("div", "quota-group-head");
        head.append(el("h3", "quota-group-title", group.name || "未命名额度池"));
        const shared = Array.isArray(group.models_shared) ? group.models_shared.filter(Boolean) : [];
        if (shared.length > 3) {
          const drawer = el("details", "quota-models-drawer");
          drawer.append(el("summary", "small", `适用 ${shared.length} 个模型`));
          const chips = el("div", "quota-models");
          shared.forEach(modelName => chips.append(el("span", "quota-model-chip", modelName)));
          drawer.append(chips);
          head.append(drawer);
        } else if (shared.length) {
          const chips = el("div", "quota-models");
          shared.forEach(modelName => chips.append(el("span", "quota-model-chip", modelName)));
          head.append(chips);
        } else {
          head.append(el("p", "small", "同组模型共享以下额度窗口"));
        }
        box.append(head);

        const bucketsWrap = el("div", "quota-buckets");
        const buckets = Array.isArray(group.buckets) ? group.buckets : [];
        if (!buckets.length) {
          bucketsWrap.append(el("p", "small", "未返回可用额度窗口"));
        } else {
          buckets.forEach((bucket) => {
            const item = el("div", "quota-bucket");
            const frac = formatQuotaFraction(bucket.remaining_fraction);
            const winLabel = formatQuotaWindow(bucket.window);

            const bHead = el("div", "quota-bucket-head");
            const titleWrap = el("div", "quota-bucket-title");
            const rawBucketName = bucket.name || bucket.id || "额度窗口";
            titleWrap.append(el("span", "", quotaBucketNameLabels[rawBucketName] || rawBucketName));
            if (winLabel) titleWrap.append(el("span", "badge", winLabel));
            const pctEl = el("span", "quota-pct", frac.text);
            pctEl.dataset.level = frac.level;
            bHead.append(titleWrap, pctEl);
            item.append(bHead);

            if (frac.valid) {
              const progress = el("progress", "quota-progress");
              progress.max = 100;
              progress.value = Number(frac.pct.toFixed(1));
              progress.dataset.level = frac.level;
              progress.setAttribute("aria-label", `${group.name || "额度池"} ${bucket.name || ""} 剩余 ${frac.text}`);
              item.append(progress);
            } else {
              const placeholder = el("div", "quota-progress-unknown");
              placeholder.setAttribute("role", "img");
              placeholder.setAttribute("aria-label", "剩余额度未知");
              item.append(placeholder);
            }

            const resetRow = el("div", "quota-reset");
            const resetLabel = el("span", "", formatQuotaReset(bucket.reset_time).text);
            resetRows.push({node: resetLabel, time: bucket.reset_time});
            resetRow.append(resetLabel);
            item.append(resetRow);
            bucketsWrap.append(item);
          });
        }
        box.append(bucketsWrap);
        grid.append(box);
      });
      bodyEl.replaceChildren(grid);
    } else {
      bodyEl.replaceChildren(el("div", "quota-empty", emptyText));
    }

    scheduleQuotaCountdown();
    return true;
  }

  function canReadQuota() {
    return store.canReadMonitor() && Boolean(store.setup?.csrf) && !activeLogin(store.setup.login);
  }

  function checkQuotaOnEntry() {
    if (!quotaVisitPending || quotaRead || (quotaPost && !quotaPost.invalid) || !canReadQuota()) return;
    quotaVisitPending = false;
    return refreshQuotaCache();
  }

  async function refreshQuotaCache() {
    if (quotaRead || !canReadQuota()) return;
    const read = {...store.ticket(), request: nextRequest()};
    quotaRead = read;
    const current = () => quotaRead === read && store.isCurrent(read) && canReadQuota();
    try {
      const data = await api.get("monitor/quota");
      if (!current() || !renderQuota(data, read.request)) return;
      if (data.fetched_at === null || data.stale === true) {
        quotaRead = null;
        if (quotaPost?.invalid) quotaVisitPending = true;
        else await refreshQuota(false);
      }
    } catch (error) {
      if (!current() || read.request <= quotaAccepted) return;
      if (error?.message === "quota schema") {
        quotaRequestError = "额度缓存格式异常，请点击「刷新额度」重试。";
        renderQuota();
        return;
      }
      acceptQuota(null, read.request);
      quotaSnapshot = null;
      const parsed = parseBridgeError(error);
      if (isAuthDeniedError(error)) {
        quotaRequestError = parsed.code === "UNAUTHENTICATED"
          ? "无权读取账号额度或登录已过期，请重新登录后重试。"
          : "无权读取账号额度，请使用 AstrBot 管理员账号登录后重试。";
      } else if (parsed.code === "CLOSED") {
        quotaRequestError = "插件已停用，请确认插件已启用后重试。";
      } else if (parsed.code === "QUOTA_UNAVAILABLE") {
        quotaRequestError = "额度服务暂不可用，请稍后再试。";
      } else if (parsed.code === "STORAGE_UNAVAILABLE") {
        quotaRequestError = "本地统计暂不可用，请稍后再试。";
      } else if (parsed.code === "CSRF_EXPIRED") {
        quotaRequestError = "页面已过期，请刷新页面后重试。";
        recover(error);
      } else if (parsed.code === "LOGIN_BUSY") {
        quotaRequestError = "官方登录正在进行中，请等待登录完成后再刷新额度。";
      } else if (parsed.code === "BUSY") {
        quotaRequestError = "其他操作正在进行中，请稍后再试。";
      } else if (!parsed.code && parsed.status === 503) {
        quotaRequestError = "插件当前已停用或服务不可用（503），请确认插件已启用后重试。";
      } else if (!parsed.code && parsed.status === 409) {
        quotaRequestError = "官方登录正在进行中，请等待登录完成后再刷新额度。";
      } else {
        quotaRequestError = "暂时无法读取额度缓存，请点击「刷新额度」重试。";
      }
      renderQuota();
    } finally {
      if (quotaRead === read) quotaRead = null;
    }
  }

  function refreshQuotaManual() {
    return refreshQuota(true);
  }

  async function refreshQuota(force) {
    if (quotaPost || !canReadQuota()) return;
    quotaRead = null;
    quotaVisitPending = false;
    const post = {...store.ticket(), request: nextRequest()};
    quotaPost = post;
    const current = () => quotaPost === post && !post.invalid && store.isCurrent(post) && canReadQuota();
    quotaLoading = true;
    quotaRequestError = "";
    renderQuota();
    try {
      const data = await api.post("setup/quota-refresh", force ? {csrf: store.setup.csrf} : {csrf: store.setup.csrf, force});
      if (!current()) return;
      renderQuota(data, post.request);
    } catch (error) {
      if (!current() || post.request <= quotaAccepted) return;
      if (error?.message === "quota schema") {
        quotaRequestError = "额度刷新返回格式异常，请稍后重试。";
        return;
      }
      acceptQuota(null, post.request);
      quotaSnapshot = null;
      const parsed = parseBridgeError(error);
      if (isAuthDeniedError(error)) {
        quotaRequestError = "无权刷新账号额度或登录已过期，请重新登录后重试。";
      } else if (parsed.code === "CSRF_EXPIRED") {
        quotaRequestError = "页面已过期，请刷新页面后再试。";
        recover(error);
      } else if (parsed.code === "LOGIN_BUSY") {
        quotaRequestError = "官方登录正在进行中，请等待登录完成后再刷新额度。";
      } else if (parsed.code === "BUSY") {
        quotaRequestError = "其他操作正在进行中，请稍后再试。";
      } else if (parsed.code === "CLOSED") {
        quotaRequestError = "插件已停用，请启用插件后再刷新额度。";
      } else if (parsed.code === "QUOTA_UNAVAILABLE") {
        quotaRequestError = "额度服务暂不可用，请稍后再试。";
      } else if (parsed.code === "STORAGE_UNAVAILABLE") {
        quotaRequestError = "本地统计暂不可用，请稍后再试。";
      } else if (parsed.code === "CONFIG" || parsed.code === "UNSUPPORTED") {
        quotaRequestError = "当前操作不被允许，请刷新页面后重试。";
      } else if (!parsed.code && parsed.status === 409) {
        quotaRequestError = "官方登录正在进行中，请等待登录完成后再刷新额度。";
      } else if (!parsed.code && parsed.status === 503) {
        quotaRequestError = "插件当前已停用（503），请启用插件后再刷新额度。";
      } else {
        quotaRequestError = "额度刷新请求失败，请稍后重试。";
      }
    } finally {
      if (quotaPost === post) {
        quotaPost = null;
        if (!post.invalid) quotaLoading = false;
        if (canReadQuota()) {
          renderQuota();
          checkQuotaOnEntry();
        }
      }
    }
  }

  $("quota-refresh").onclick = refreshQuotaManual;

  return {renderQuota, refreshQuotaCache, refreshQuotaManual, checkQuotaOnEntry, invalidateQuota, nextRequest, acceptSetupDiagnostic,
    get diagnostic() {return quotaDiagSnapshot;}};
}
