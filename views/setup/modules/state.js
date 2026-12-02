export function createSetupStore(document) {
  let setup, action, ready = false, disposed = false, suspended = false, resyncing = false;
  let activeTab = "monitor", page = 0, instance = 0, revision = 0;

  function ticket() {
    return {page, instance, csrf: setup?.csrf};
  }

  function isLive() {
    return !disposed && !suspended;
  }

  function isCurrent(request) {
    // 初次连接的监控读取可以先于 setup/status，此时还没有 CSRF 可比对。
    return isLive() && request.page === page && request.instance === instance
      && (request.csrf === undefined || request.csrf === setup?.csrf);
  }

  function acceptSetup(data) {
    if (!data || typeof data.csrf !== "string" || !data.csrf) throw new Error("setup schema");
    const previous = setup;
    const rotated = Boolean(previous && data.csrf !== previous.csrf);
    if (rotated) {
      ++instance;
      ++revision;
      action = null;
    }
    resyncing = false;
    setup = {
      ...data, report: data.report || {}, environment: data.environment || {},
      login: data.login || {}, providers: Array.isArray(data.providers) ? data.providers : null,
    };
    return {previous, rotated};
  }

  function beginAction(name) {
    if (!isLive() || resyncing || !setup?.csrf || action) return;
    ++revision;
    action = {...ticket(), name};
    return action;
  }

  function finishAction(request) {
    if (action !== request || !isCurrent(request)) return false;
    action = null;
    ++revision;
    return true;
  }

  function hide(persisted) {
    ++page;
    action = null;
    suspended = persisted;
    disposed = !persisted;
    resyncing = false;
    clearLogin();
    if (disposed) setup = undefined;
  }

  function clearLogin() {
    if (setup) setup = {...setup, login: {}};
  }

  return {
    ticket, isLive, isCurrent, acceptSetup, beginAction, finishAction, hide, clearLogin,
    canReadMonitor: () => isLive() && ready && !document.hidden && activeTab === "monitor",
    resume: () => { suspended = false; resyncing = true; },
    markReady: () => { ready = true; },
    updateToolPolicy: policy => { if (setup) setup = {...setup, tool_policy: policy}; },
    advanceWrite: () => ++revision,
    switchTab: tab => { activeTab = tab; },
    get setup() { return setup; },
    get actionPending() { return Boolean(action); },
    get actionName() { return action?.name; },
    get ready() { return ready; },
    get disposed() { return disposed; },
    get resyncing() { return resyncing; },
    get revision() { return revision; },
    get activeTab() { return activeTab; },
  };
}
