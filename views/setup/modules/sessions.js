import {parseBridgeError} from "./api.js";
import {fallbackReasonLabels, monitorCount, rebuildReasonLabels} from "./formatters.js";

const sessionBlocks = {
  BUSY: "会话正在使用或回收",
  TOOL_RESULT_PENDING: "正在等待工具结果",
  FINALIZATION_PENDING: "正在等待工具收尾",
  CLEANUP_PENDING: "清理尚未完成",
  PROVIDER_INACTIVE: "实例尚未启用或加载",
  SESSION_NOT_FOUND: "会话已失效",
  PROVIDER_NOT_FOUND: "实例已失效",
};

const sessionStateLabels = {
  idle: "空闲",
  busy: "忙碌",
  retiring: "回收中",
  cleanup_failed: "清理失败",
};

export function mountSessions({dom: {$, el}, store, api, recover}) {
  let sessionView = null, sessionSeq = 0, confirmIndex = null;

  function closeSessionConfirm() {
    confirmIndex = null;
    if ($("session-confirm").open) $("session-confirm").close();
  }

  function closeSessions() {
    ++sessionSeq;
    closeSessionConfirm();
    if (!sessionView) return;
    sessionView.handles.length = 0;
    sessionView.list.replaceChildren();
    sessionView.toggle.setAttribute("aria-expanded", "false");
    sessionView.toggle.textContent = "查看当前会话";
    sessionView = null;
  }

  function syncInstances(instances) {
    if (!sessionView) return;
    const active = Array.isArray(instances) && instances.some(
      row => row && row.instance_id === sessionView.instance && row.enabled && row.runtime_state === "active",
    );
    if (!active) closeSessions();
  }

  function sessionRow(view, row, index, seq) {
    const details = el("details");
    const summary = el("summary");
    const idle = Number.isFinite(row.idle_seconds) ? `${monitorCount(row.idle_seconds)} 秒` : "未知";
    summary.append(
      row.session_tag,
      el("span", "badge", sessionStateLabels[row.state] || "未知"),
      `${row.negotiated_model || "未知模型"} · ${monitorCount(row.completed_turns)} 轮 · 空闲 ${idle}`,
    );
    const turn = row.last_turn;
    const reason = turn?.reused ? "已复用" : rebuildReasonLabels[turn?.primary_reason] || "未知";
    const handoff = turn?.tool_handed_off === true ? "已交接" : turn?.tool_handed_off === false ? "未交接" : "未知";
    const context = `${monitorCount(row.context?.context_used)} / ${monitorCount(row.context?.context_window_size)}`;
    details.append(summary, el("p", "small", `上下文 ${context} · 最近一轮：${reason} · 工具：${handoff}`));
    if (turn?.tool_result_supplied) details.append(el("p", "small", "已回填工具结果"));
    if (turn?.fallback_reason) details.append(el("p", "small", fallbackReasonLabels[turn.fallback_reason] || "备用模型资格未知"));
    if (row.block_code) details.append(el("p", "small", sessionBlocks[row.block_code] || "暂不可重建"));
    if (row.can_rebuild === true && view.handles[index]) {
      const button = el("button", "btn btn-sm", "重建");
      button.type = "button";
      button.onclick = () => {
        if (seq !== sessionSeq || view !== sessionView || view.submitting || !store.setup?.csrf || !store.canReadMonitor()) return;
        confirmIndex = index;
        $("session-confirm").showModal();
      };
      details.append(button);
    }
    return details;
  }

  async function loadSessions(view, notice = "") {
    const seq = ++sessionSeq, ticket = store.ticket();
    const current = () => view === sessionView && seq === sessionSeq && store.isCurrent(ticket) && store.canReadMonitor();
    view.handles.length = 0;
    const status = el("p", "small", notice || "正在读取会话…");
    status.setAttribute("role", "status");
    view.list.replaceChildren(status);
    try {
      const data = await api.get("monitor/sessions", {instance: view.instance});
      if (!current()) return;
      if (data?.schema_version !== 1 || data.instance !== view.instance || !Array.isArray(data.sessions)) {
        throw new Error("sessions schema");
      }
      status.textContent = [notice, data.sessions.length ? "" : "当前没有会话"].filter(Boolean).join(" · ");
      view.list.append(...data.sessions.map(({session_handle, ...row}, index) => {
        if (row.can_rebuild === true && typeof session_handle === "string") view.handles[index] = session_handle;
        return sessionRow(view, row, index, seq);
      }));
    } catch (error) {
      if (current()) {
        status.textContent = [notice, sessionBlocks[parseBridgeError(error).code] || "暂时无法读取会话"].filter(Boolean).join(" · ");
      }
    }
  }

  function sessionDisclosure(instanceId) {
    if (sessionView?.instance === instanceId) return sessionView.panel;
    const panel = el("div", "session-panel");
    const toggle = el("button", "btn btn-ghost btn-sm", "查看当前会话");
    const list = el("div", "session-list");
    toggle.type = "button";
    toggle.setAttribute("aria-expanded", "false");
    toggle.onclick = () => {
      const collapse = sessionView?.panel === panel;
      closeSessions();
      if (collapse || !store.canReadMonitor()) return;
      sessionView = {instance: instanceId, panel, toggle, list, handles: [], submitting: false};
      toggle.setAttribute("aria-expanded", "true");
      toggle.textContent = "收起当前会话";
      return loadSessions(sessionView);
    };
    panel.append(toggle, list);
    return panel;
  }

  async function submitSessionRebuild() {
    const view = sessionView, index = confirmIndex, seq = sessionSeq, ticket = store.ticket();
    closeSessionConfirm();
    if (!view || index === null || view.submitting || !view.handles[index] || !ticket.csrf || !store.isCurrent(ticket)) return;
    view.submitting = true;
    let notice = "会话已释放", refresh = true;
    try {
      await api.post("setup/session-rebuild", {
        csrf: ticket.csrf,
        instance: view.instance,
        session_handle: view.handles[index],
        confirm: true,
      });
    } catch (error) {
      const {code, status} = parseBridgeError(error);
      notice = sessionBlocks[code] || (code === "CSRF_EXPIRED" ? "页面已过期，请刷新" : "重建未确认，请重新查看会话");
      refresh = [404, 409].includes(status) || Object.hasOwn(sessionBlocks, code);
      if (code === "CSRF_EXPIRED") recover(error);
    } finally {
      view.submitting = false;
    }
    if (view !== sessionView || seq !== sessionSeq || !store.isCurrent(ticket) || !store.canReadMonitor()) return;
    if (refresh) await loadSessions(view, notice);
    else {
      view.handles.length = 0;
      view.list.replaceChildren(el("p", "small", notice));
    }
  }

  $("session-cancel").onclick = closeSessionConfirm;
  $("session-confirm").oncancel = () => { confirmIndex = null; };
  $("session-submit").onclick = submitSessionRebuild;

  return {sessionDisclosure, closeSessions, closeSessionConfirm, syncInstances};
}
