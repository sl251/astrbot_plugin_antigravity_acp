import {formatPanelError, isAuthDeniedError, parseBridgeError} from "./api.js";
import {activeLogin, toolCapabilityLabels, toolPolicyChoiceLabels, toolRiskLabels, toolSourceSections} from "./formatters.js";

export function mountToolPolicy({Option, dom: {$, badge, el}, store, api, recover, toast}) {
  let toolPolicyServer = null, toolPolicyDraft = {}, toolPolicyDirty = false, toolPolicySaving = false;
  let toolPolicyFeedback = {message: "", kind: ""}, toolPolicyRenderSig = "";

  function isToolEditable(tool) {
    return Boolean(
      tool
      && (tool.capability === "supported" || tool.capability === "experimental")
      && Array.isArray(tool.choices)
      && tool.choices.length > 1
    );
  }

  function isBinaryAllowSwitch(tool) {
    return Boolean(
      isToolEditable(tool)
      && tool.choices.length === 2
      && tool.choices.includes("deny")
      && tool.choices.includes("allow")
    );
  }

  function isToolReloadRequired(tool, policy) {
    if (typeof tool?.reload_required === "boolean") return tool.reload_required;
    if (!policy?.reload_required) return false;
    return (tool?.effective === true && tool?.policy === "deny")
      || (tool?.effective === false && Boolean(tool?.policy) && tool?.policy !== "deny");
  }

  function formatPendingTargetLabel(policyValue, isSwitch) {
    if (policyValue === "deny") return "关闭";
    if (policyValue === "allow") return isSwitch ? "开启" : "允许";
    return toolPolicyChoiceLabels[policyValue] || policyValue || "变更";
  }

  function recomputeToolPolicyDirty() {
    const tools = Array.isArray(toolPolicyServer?.tools) ? toolPolicyServer.tools : [];
    toolPolicyDirty = tools.some(t => isToolEditable(t) && toolPolicyDraft[t.id] !== t.policy);
  }

  function syncToolPolicyFromServer(policyData) {
    if (toolPolicySaving) {
      renderToolPolicy();
      return;
    }
    if (!policyData || typeof policyData !== "object" || !Array.isArray(policyData.tools)) {
      if (!toolPolicyDirty && !toolPolicySaving) {
        toolPolicyServer = null;
        toolPolicyDraft = {};
        renderToolPolicy();
      }
      return;
    }
    toolPolicyServer = policyData;
    if (!toolPolicyDirty && !toolPolicySaving) {
      const nextDraft = {};
      for (const tool of policyData.tools) {
        if (isToolEditable(tool)) nextDraft[tool.id] = tool.policy;
      }
      toolPolicyDraft = nextDraft;
    }
    recomputeToolPolicyDirty();
    renderToolPolicy();
  }

  function renderToolPolicy() {
    const masterAlert = $("tool-policy-master-alert");
    const reloadAlert = $("tool-policy-reload-alert");
    const listEl = $("tool-policy-list");
    const feedbackEl = $("tool-policy-feedback");
    const actionsEl = $("tool-policy-actions");
    const dirtyBadge = $("tool-policy-dirty-badge");
    const resetBtn = $("tool-policy-reset");
    const saveBtn = $("tool-policy-save");

    const busy = store.actionPending || store.resyncing || Boolean(store.setup?.busy) || activeLogin(store.setup?.login);
    const policy = toolPolicyServer;

    // 保存反馈区
    if (toolPolicyFeedback.message) {
      feedbackEl.className = `alert ${toolPolicyFeedback.kind === "ok" ? "alert-ok" : "alert-error"}`;
      feedbackEl.textContent = toolPolicyFeedback.message;
      feedbackEl.hidden = false;
    } else {
      feedbackEl.textContent = "";
      feedbackEl.hidden = true;
    }

    dirtyBadge.hidden = !toolPolicyDirty;

    if (!policy) {
      badge("tool-policy-master-badge", "状态未知", "");
      masterAlert.hidden = true;
      reloadAlert.hidden = true;
      actionsEl.hidden = true;
      const emptySig = "empty-policy";
      if (toolPolicyRenderSig !== emptySig) {
        listEl.replaceChildren(el("p", "small", "尚未获取到工具策略信息，等待后端状态返回。"));
        toolPolicyRenderSig = emptySig;
      }
      return;
    }

    const masterEnabled = policy.enable_tools === true;
    const masterKnown = typeof policy.enable_tools === "boolean";
    badge(
      "tool-policy-master-badge",
      !masterKnown ? "总闸状态未知" : masterEnabled ? "总闸已开启" : "总闸已关闭",
      !masterKnown ? "" : masterEnabled ? "ready" : "warn",
    );

    if (masterKnown && !masterEnabled) {
      masterAlert.textContent = "全局工具总闸当前已关闭，以下工具策略均不生效。如需启用，请在 AstrBot 插件配置中开启工具总闸并重载插件。";
      masterAlert.hidden = false;
    } else {
      masterAlert.hidden = true;
    }

    if (policy.reload_required) {
      reloadAlert.textContent = "已保存新的内置工具策略，请重载插件使其生效。";
      reloadAlert.hidden = false;
    } else {
      reloadAlert.hidden = true;
    }

    const tools = Array.isArray(policy.tools) ? policy.tools : [];
    const hasEditable = tools.some(isToolEditable);
    actionsEl.hidden = !hasEditable;
    resetBtn.disabled = !toolPolicyDirty || toolPolicySaving;
    saveBtn.disabled = !toolPolicyDirty || toolPolicySaving || busy || !store.setup?.csrf;
    saveBtn.textContent = toolPolicySaving ? "保存中…" : "保存策略";

    const sig = JSON.stringify([policy, toolPolicyDraft, toolPolicySaving, busy]);
    if (toolPolicyRenderSig === sig) return;
    toolPolicyRenderSig = sig;

    if (!tools.length) {
      listEl.replaceChildren(el("p", "small", "后端未返回任何工具项。"));
      return;
    }

    // 按 source 动态分组（区分 MCP 与 CLI 内置工具，兼容未来新分组）
    const grouped = new Map();
    for (const tool of tools) {
      const src = typeof tool.source === "string" && tool.source ? tool.source : "other";
      if (!grouped.has(src)) grouped.set(src, []);
      grouped.get(src).push(tool);
    }
    const orderedSources = ["mcp", "builtin", ...[...grouped.keys()].filter(s => s !== "mcp" && s !== "builtin")];

    const groupNodes = [];
    for (const src of orderedSources) {
      const items = grouped.get(src);
      if (!items?.length) continue;
      const secInfo = toolSourceSections[src] || {title: `其他工具（${src}）`, desc: ""};
      const groupEl = el("div", "tool-group");
      const gHead = el("div", "tool-group-head");
      gHead.append(el("h3", "", secInfo.title));
      if (secInfo.desc) gHead.append(el("p", "small", secInfo.desc));
      groupEl.append(gHead);

      const primaryRows = [];
      const lockedUnsupportedRows = [];
      items.forEach((tool) => {
        const row = el("article", "tool-row");
        const top = el("div", "tool-row-top");
        const info = el("div", "tool-row-info");

        const isSwitch = isBinaryAllowSwitch(tool);
        const editable = isToolEditable(tool);
        const currentVal = editable ? (toolPolicyDraft[tool.id] ?? tool.policy) : tool.policy;
        const rowReloadRequired = isToolReloadRequired(tool, policy);
        const isLockedDeny = !editable && !rowReloadRequired && tool.source !== "mcp" && currentVal === "deny";
        if (!editable && !rowReloadRequired) row.dataset.readonly = "true";

        const titleRow = el("div", "tool-row-title");
        titleRow.append(el("strong", "", tool.purpose || tool.id || "未命名工具"));
        if (tool.id) titleRow.append(el("code", "", tool.id));

        // 仅对可配置工具展示风险徽标；宿主管控与固定拒绝项保持精简
        if (!isLockedDeny && tool.risk && tool.risk !== "host") {
          const riskInfo = toolRiskLabels[tool.risk];
          if (riskInfo) {
            const riskBadge = el("span", "badge", riskInfo.text);
            if (riskInfo.state) riskBadge.dataset.state = riskInfo.state;
            titleRow.append(riskBadge);
          } else {
            titleRow.append(el("span", "badge", String(tool.risk)));
          }
        }

        // 能力状态徽标（experimental / unverified / unsupported）
        if (tool.capability && tool.capability !== "supported") {
          const capInfo = toolCapabilityLabels[tool.capability] || {text: "能力未知", state: "warn"};
          const capBadge = el("span", "badge", capInfo.text);
          if (capInfo.state) capBadge.dataset.state = capInfo.state;
          titleRow.append(capBadge);
        }

        // 生效状态徽标（固定拒绝项已有状态与右侧标签，不重复堆叠「未生效」）
        let effText = "", effState = "";
        if (masterKnown && !masterEnabled) {
          if (!isLockedDeny) {
            effText = "未生效（总闸关闭）";
          }
        } else if (rowReloadRequired) {
          const currentStateText = tool.effective === true ? "当前生效" : tool.effective === false ? "当前未生效" : "待重载";
          const nextStateText = formatPendingTargetLabel(tool.policy, isSwitch);
          effText = `${currentStateText} · 重载后${nextStateText}`;
          effState = "warn";
        } else if (tool.effective === true) {
          effText = "当前生效";
          effState = "ready";
        } else if (tool.effective === false && !isLockedDeny) {
          effText = "未生效";
        }
        if (rowReloadRequired && (!masterKnown || masterEnabled)) {
          row.dataset.reloadPending = "true";
        }
        if (effText) {
          const effBadge = el("span", "badge", effText);
          if (effState) effBadge.dataset.state = effState;
          titleRow.append(effBadge);
        }

        info.append(titleRow);

        // 策略控件：由 capability 与 choices 驱动；二元 deny/allow 渲染独立开关，其余渲染分段切换
        const controlWrap = el("div", "tool-row-control");

        if (isSwitch) {
          const isOn = currentVal === "allow";
          const wrap = el("div", "tool-switch-wrap");
          const stateText = el("span", isOn ? "tool-switch-state is-on" : "tool-switch-state", isOn ? "开启" : "关闭");
          const sw = el("button", "tool-switch");
          sw.type = "button";
          sw.setAttribute("role", "switch");
          sw.setAttribute("aria-checked", String(isOn));
          sw.setAttribute("aria-label", `${tool.purpose || tool.id}开关`);
          sw.disabled = toolPolicySaving || busy;
          const thumb = el("span", "tool-switch-thumb");
          thumb.setAttribute("aria-hidden", "true");
          sw.append(thumb);
          sw.addEventListener("click", () => {
            toolPolicyDraft[tool.id] = isOn ? "deny" : "allow";
            recomputeToolPolicyDirty();
            if (toolPolicyFeedback.kind === "ok") toolPolicyFeedback = {message: "", kind: ""};
            renderToolPolicy();
          });
          wrap.append(stateText, sw);
          controlWrap.append(wrap);
        } else if (editable) {
          const seg = el("div", "seg-group");
          seg.setAttribute("role", "group");
          seg.setAttribute("aria-label", `${tool.purpose || tool.id} 策略`);
          tool.choices.forEach((choice) => {
            const btn = el("button", "seg-btn", toolPolicyChoiceLabels[choice] || choice);
            btn.type = "button";
            const active = currentVal === choice;
            btn.classList.toggle("is-active", active);
            if (active && choice === "allow_once" && tool.risk === "high") btn.classList.add("is-danger");
            btn.setAttribute("aria-pressed", String(active));
            btn.disabled = toolPolicySaving || busy;
            btn.addEventListener("click", () => {
              toolPolicyDraft[tool.id] = choice;
              recomputeToolPolicyDirty();
              if (toolPolicyFeedback.kind === "ok") toolPolicyFeedback = {message: "", kind: ""};
              renderToolPolicy();
            });
            seg.append(btn);
          });
          controlWrap.append(seg);
        } else {
          const roLabel = tool.source === "mcp"
            ? "宿主管控"
            : (currentVal === "deny" ? "已拒绝" : (toolPolicyChoiceLabels[currentVal] || currentVal || "已拒绝"));
          controlWrap.append(el("span", "policy-readonly", roLabel));
        }

        top.append(info, controlWrap);
        row.append(top);

        // 精简提示：仅在存在事后拦截或可执行高风险范围时保留一行诚实说明
        const isPostObservation = tool.pre_execution_approval === false || tool.enforcement === "post_observation";
        const limitationText = typeof tool.limitation === "string" ? tool.limitation.trim() : "";
        if (isPostObservation && tool.risk === "network") {
          const noteText = currentVal === "allow"
            ? "事后拦截：自动触发并计入工具调用次数，超限尽量中止，已发出请求无法撤回。"
            : "事后拦截：发现时请求可能已经发出，不能保证百分之百拦住；开启后计入工具调用次数。";
          row.append(el("div", "tool-risk-note", noteText));
        } else if (limitationText) {
          row.append(el("div", "tool-risk-note", limitationText));
        } else if (isPostObservation) {
          row.append(el("div", "tool-risk-note", "事后拦截：发现时操作可能已执行，无法在执行前拦住。"));
        } else if (tool.risk === "high" && (editable || currentVal === "allow_once")) {
          row.append(el("div", "tool-risk-note", "仅限隔离工作区顶层 .txt，支持按行读取与无 MCP 独立启用，与 MCP 共用调用次数上限。"));
        }

        if (isLockedDeny && tool.capability === "unsupported") {
          lockedUnsupportedRows.push(row);
        } else {
          primaryRows.push(row);
        }
      });

      if (primaryRows.length > 0 && lockedUnsupportedRows.length > 0) {
        const ul = el("div", "tool-list");
        primaryRows.forEach((row) => ul.append(row));
        const drawer = el("details", "drawer tool-locked-drawer");
        drawer.append(el("summary", "", `固定拒绝的内置工具（${lockedUnsupportedRows.length} 项）`));
        const drawerBody = el("div", "drawer-body");
        const lockedUl = el("div", "tool-list");
        lockedUnsupportedRows.forEach((row) => lockedUl.append(row));
        drawerBody.append(lockedUl);
        drawer.append(drawerBody);
        groupEl.append(ul, drawer);
      } else {
        const ul = el("div", "tool-list");
        [...primaryRows, ...lockedUnsupportedRows].forEach((row) => ul.append(row));
        groupEl.append(ul);
      }
      groupNodes.push(groupEl);
    }

    listEl.replaceChildren(...groupNodes);
  }

  async function saveToolPolicy() {
    if (!store.isLive() || store.resyncing || store.actionPending || !store.setup?.csrf || !toolPolicyServer || toolPolicySaving || !toolPolicyDirty) return;
    const tools = Array.isArray(toolPolicyServer.tools) ? toolPolicyServer.tools : [];
    const payload = {csrf: store.setup.csrf};
    let count = 0;
    for (const tool of tools) {
      if (isToolEditable(tool)) {
        const nextVal = toolPolicyDraft[tool.id] ?? tool.policy;
        if (nextVal !== tool.policy) {
          payload[tool.id] = nextVal;
          count++;
        }
      }
    }
    if (!count) return;

    const write = store.ticket();
    store.advanceWrite();
    toolPolicySaving = write;
    toolPolicyFeedback = {message: "", kind: ""};
    renderToolPolicy();
    try {
      const saved = await api.post("setup/tool-policy", payload);
      if (toolPolicySaving !== write || !store.isCurrent(write)) return;
      store.advanceWrite();
      if (!saved || typeof saved !== "object" || !Array.isArray(saved.tools)) {
        throw new Error("返回的工具策略格式异常");
      }
      toolPolicySaving = false;
      toolPolicyServer = saved;
      store.updateToolPolicy(saved);
      const nextDraft = {};
      for (const tool of saved.tools) {
        if (isToolEditable(tool)) nextDraft[tool.id] = tool.policy;
      }
      toolPolicyDraft = nextDraft;
      toolPolicyDirty = false;
      toolPolicyFeedback = {
        message: saved.reload_required ? "工具策略已保存，请重载插件使其生效。" : "工具策略已保存。",
        kind: "ok",
      };
      renderToolPolicy();
      toast("工具策略已保存", "ok");
    } catch (error) {
      if (toolPolicySaving !== write || !store.isCurrent(write)) return;
      store.advanceWrite();
      toolPolicySaving = false;
      // 保存失败：严格保留 toolPolicyDraft 与 toolPolicyDirty，不丢失用户编辑内容
      const parsed = parseBridgeError(error);
      let msg;
      if (parsed.code === "CSRF_EXPIRED") {
        msg = "页面已过期，请刷新页面后重试（已保留当前编辑内容）。";
      } else if (isAuthDeniedError(error)) {
        msg = parsed.code === "FORBIDDEN"
          ? "无权修改工具策略，请确认当前账号为 AstrBot 面板管理员（已保留当前编辑内容）。"
          : !parsed.code && parsed.status === 403
            ? "保存失败：登录态或安全令牌已过期，请刷新页面后重试（已保留当前编辑内容）。"
            : "无权修改工具策略或登录已过期，请重新登录后重试（已保留当前编辑内容）。";
      } else if (parsed.code === "CLOSED" || (!parsed.code && parsed.status === 503)) {
        msg = "插件已停用，无法保存策略，请启用插件后重试（已保留当前编辑内容）。";
      } else if (parsed.code === "LOGIN_BUSY") {
        msg = "官方登录正在进行中，请等待登录完成后再保存（已保留当前编辑内容）。";
      } else if (parsed.code === "BUSY" || (!parsed.code && parsed.status === 409)) {
        msg = "其他操作正在进行中，请稍后再试（已保留当前编辑内容）。";
      } else if (parsed.code === "STORAGE_UNAVAILABLE") {
        msg = "本地统计暂不可用，请稍后再试（已保留当前编辑内容）。";
      } else {
        const fallback = parsed.status === 500 ? "持久化写入失败" : "保存工具策略失败";
        msg = `${formatPanelError(error, fallback)}（已保留当前编辑内容，可修正后重试）`;
      }
      toolPolicyFeedback = {message: msg, kind: "error"};
      renderToolPolicy();
      recover(error);
    }
  }

  function resetToolPolicyDraft() {
    if (!toolPolicyServer || toolPolicySaving) return;
    const nextDraft = {};
    for (const tool of toolPolicyServer.tools || []) {
      if (isToolEditable(tool)) nextDraft[tool.id] = tool.policy;
    }
    toolPolicyDraft = nextDraft;
    toolPolicyDirty = false;
    toolPolicyFeedback = {message: "", kind: ""};
    renderToolPolicy();
  }

  $("tool-policy-save").onclick = saveToolPolicy;
  $("tool-policy-reset").onclick = resetToolPolicyDraft;
  function invalidatePolicy({clear = false} = {}) {
    toolPolicySaving = false;
    if (clear) {
      toolPolicyServer = null;
      toolPolicyDraft = {};
      toolPolicyDirty = false;
      toolPolicyFeedback = {message: "", kind: ""};
      toolPolicyRenderSig = "";
    }
    renderToolPolicy();
  }

  return {renderToolPolicy, syncToolPolicyFromServer, saveToolPolicy, invalidatePolicy,
    get snapshot() {return toolPolicyServer;}, get saving() {return Boolean(toolPolicySaving);}};
}
