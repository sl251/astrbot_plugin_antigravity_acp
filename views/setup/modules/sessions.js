import {t} from "./i18n.js";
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
    sessionView.toggle.textContent = t("查看当前会话");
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
    const idle = Number.isFinite(row.idle_seconds) ? t("{0} 秒", [monitorCount(row.idle_seconds)]) : "未知";
    summary.append(
      row.session_tag,
      el("span", "badge", t(sessionStateLabels[row.state]) || "未知"),
      t("{0} · {1} 轮 · 空闲 {2}", [row.negotiated_model || t("未知模型"), monitorCount(row.completed_turns), idle]),
    );
    const turn = row.last_turn;
    const reuseLabel = turn?.history_relation === "host_append" ? t("已复用（宿主追加消息）") : t("已复用");
    const reason = turn?.reused ? reuseLabel : t(rebuildReasonLabels[turn?.primary_reason]) || "未知";
    const handoff = turn?.tool_handed_off === true ? t("已交接") : turn?.tool_handed_off === false ? t("未交接") : "未知";
    const context = `${monitorCount(row.context?.context_used)} / ${monitorCount(row.context?.context_window_size)}`;
    details.append(summary, el("p", "small", t("上下文 {0} · 最近一轮：{1} · 工具：{2}", [context, reason, handoff])));
    if (turn?.tool_result_supplied) details.append(el("p", "small", t("已回填工具结果")));
    if (turn?.fallback_reason) details.append(el("p", "small", t(fallbackReasonLabels[turn.fallback_reason]) || t("备用模型资格未知")));
    if (row.block_code) details.append(el("p", "small", t(sessionBlocks[row.block_code]) || t("暂不可重建")));
    if (row.can_rebuild === true && view.handles[index]) {
      const button = el("button", "btn btn-sm", t("重建"));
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
    view.rows = null;
    const status = el("p", "small", notice || t("正在读取会话…"));
    status.setAttribute("role", "status");
    view.list.replaceChildren(status);
    try {
      const data = await api.get("monitor/sessions", {instance: view.instance});
      if (!current()) return;
      if (data?.schema_version !== 1 || data.instance !== view.instance || !Array.isArray(data.sessions)) {
        throw new Error("sessions schema");
      }
      status.textContent = [notice, data.sessions.length ? "" : t("当前没有会话")].filter(Boolean).join(" · ");
      view.rows = data.sessions.map(({session_handle, ...row}, index) => {
        if (row.can_rebuild === true && typeof session_handle === "string") view.handles[index] = session_handle;
        return row;
      });
      view.list.append(...view.rows.map((row, index) => sessionRow(view, row, index, seq)));
    } catch (error) {
      if (current()) {
        status.textContent = [notice, t(sessionBlocks[parseBridgeError(error).code]) || t("暂时无法读取会话")].filter(Boolean).join(" · ");
      }
    }
  }

  function sessionDisclosure(instanceId) {
    if (sessionView?.instance === instanceId) return sessionView.panel;
    const panel = el("div", "session-panel");
    const toggle = el("button", "btn btn-ghost btn-sm", t("查看当前会话"));
    const list = el("div", "session-list");
    toggle.type = "button";
    toggle.setAttribute("aria-expanded", "false");
    toggle.onclick = () => {
      const collapse = sessionView?.panel === panel;
      closeSessions();
      if (collapse || !store.canReadMonitor()) return;
      sessionView = {instance: instanceId, panel, toggle, list, handles: [], submitting: false};
      toggle.setAttribute("aria-expanded", "true");
      toggle.textContent = t("收起当前会话");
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
    let notice = t("会话已释放"), refresh = true;
    try {
      await api.post("setup/session-rebuild", {
        csrf: ticket.csrf,
        instance: view.instance,
        session_handle: view.handles[index],
        confirm: true,
      });
    } catch (error) {
      const {code, status} = parseBridgeError(error);
      notice = t(sessionBlocks[code]) || (code === "CSRF_EXPIRED" ? t("页面已过期，请刷新") : t("重建未确认，请重新查看会话"));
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

  function refreshLocale() {
    const view = sessionView;
    if (!view) return;
    view.toggle.textContent = t("\u6536\u8d77\u5f53\u524d\u4f1a\u8bdd");
    if (!view.rows?.length) return;
    // Re-render the existing snapshot. Do not fetch, replace handles or cancel
    // a rebuild confirmation merely because the UI language changed.
    const status = view.list.children[0];
    const open = [...view.list.children].slice(1).map(node => node.open);
    const rows = view.rows.map((row, index) => {
      const node = sessionRow(view, row, index, sessionSeq);
      node.open = Boolean(open[index]);
      return node;
    });
    view.list.replaceChildren(status, ...rows);
  }

  $("session-cancel").onclick = closeSessionConfirm;
  $("session-confirm").oncancel = () => { confirmIndex = null; };
  $("session-submit").onclick = submitSessionRebuild;

  return {refreshLocale, sessionDisclosure, closeSessions, closeSessionConfirm, syncInstances};
}
