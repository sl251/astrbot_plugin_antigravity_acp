import {getLanguage, t} from "./i18n.js";
import {activeLogin, diagError, effortLabels, faultLabels, formatDiagBool, formatDiagCapabilities,
  formatVerifiedChecks, loginStates, minimalToolsLabels, stages, supervisionLabels, transportLabels} from "./formatters.js";

export function mountEnvironment({window, dom: {$, badge, dialogs, el, kvItem, setInputValue}, store, action, copy, copyText, toast}) {
  let previousInstallError, loginTicket, loginOwner;

  function clearAuthorization() {
    loginTicket = loginOwner = undefined;
    $("auth-code").value = "";
    $("auth-url").value = "";
    $("authorization").hidden = true;
    $("submit-code").disabled = true;
  }

  function openAuthorization() {
    const url = $("auth-url").value;
    if (!url || !store.isLive()) return;
    let popup;
    try {
      // 与 CLI 登录解析使用相同的 HTTPS Google 帐号域名。
      if (/^https:\/\/accounts\.google\.com\/[^\s"'<>\x00-\x1f]{1,8192}$/.exec(url)?.[0] === url) {
        // 先打开空白页以识别拦截，在导航到外部页面前断开 opener。
        popup = window.open("about:blank", "_blank");
        if (popup) {
          popup.opener = null;
          popup.location.replace(url);
          return;
        }
      }
    } catch {
      popup?.close();
    }
    toast(t("请复制授权链接，在浏览器中手动打开"), "warn");
  }

  function renderSetupProgress(data, passed) {
    const configured = data.providers || [];
    const steps = [
      [t("运行环境"), Boolean(data.report.cli_version)],
      [t("账号认证"), passed],
      [t("模型配置"), configured.length > 0],
      [t("启用实例"), configured.some(p => p.enabled)],
    ];
    const current = steps.findIndex(([, done]) => !done);
    $("setup-progress").replaceChildren(...steps.map(([label, done], index) => {
      const item = el("li", done ? "is-done" : index === current ? "is-current" : "");
      item.append(el("span", "step-dot", done ? "✓" : String(index + 1)), el("span", "step-label", label));
      return item;
    }));
  }

  function renderEnvironment(data, busy) {
    const r = data.report, login = data.login;
    const passed = r.status === "passed";
    renderSetupProgress(data, passed);
    $("environment").textContent = `${data.environment.system || t("未知")} · Python ${data.environment.python || t("未知")}${data.environment.container ? t(" · 容器环境") : ""}`;
    $("discovery-hint").textContent = data.environment.discovery_hint || "";
    $("install-hint").textContent = data.environment.install_hint || "";
    setInputValue("install-url", data.environment.install_url);

    $("facts").replaceChildren(...[
      r.cli_version ? `CLI ${r.cli_version}` : null,
      Number.isFinite(r.model_count) ? t("{0} 个可用模型", [r.model_count]) : null,
      Number.isInteger(r.exit_code) ? t("CLI 退出码：{0}", [r.exit_code]) : null,
      r.error_code && t(stages[r.stage]) ? t("失败阶段：{0}", [t(stages[r.stage])]) : null,
    ].filter(Boolean).map(text => el("span", "fact", text)));

    $("global-policy-summary").textContent = t("插件全局策略：思考 {0} · 工具 {1} · 识图 {2}", [t(effortLabels[data.global_effort]) || t("未知"), formatDiagBool(data.global_enable_tools, t("开启"), t("关闭")), formatDiagBool(data.global_enable_images, t("开启"), t("关闭"))]);

    const localHint = $("local-image-hint");
    localHint.hidden = data.environment.local_image_paths_supported !== false;
    localHint.textContent = localHint.hidden ? ""
      : t("当前运行环境不支持本地图片路径。配置 media_roots 也无法启用，请使用内嵌 PNG/JPEG 或可访问的图片链接。");

    const caps = r.advertised_capabilities;
    $("env-diag-list").replaceChildren(...[
      r.customizations_mode ? kvItem(t("组件模式"), r.customizations_mode) : null,
      r.cli_flags ? kvItem(t("CLI 帮助声明"), t("精简={0} · 禁用遥测={1}", [formatDiagBool(r.cli_flags.include_default_customizations, t("列出"), t("未列出")), formatDiagBool(r.cli_flags.disable_telemetry, t("列出"), t("未列出"))])) : null,
      r.minimal_tools_status ? kvItem(t("精简状态"), t(minimalToolsLabels[r.minimal_tools_status]) || r.minimal_tools_status) : null,
      r.tool_bridge_transport ? kvItem(t("工具桥 / Socket"), t(transportLabels[r.tool_bridge_transport]) || t("未知")) : null,
      r.process_supervision ? kvItem(t("进程托管"), t(supervisionLabels[r.process_supervision]) || t("未知")) : null,
      r.proxy_mode ? kvItem(t("代理配置"), `${r.proxy_mode}${data.environment.proxy_mode_note ? `（${data.environment.proxy_mode_note}）` : ""}`) : null,
      r.auth_bridge !== undefined ? kvItem(t("认证桥接"), formatDiagBool(r.auth_bridge, t("开启"), t("关闭"))) : null,
      caps ? kvItem(t("ACP 能力声明"), formatDiagCapabilities(caps)) : null,
      r.verified_checks ? kvItem(t("无生成实测"), formatVerifiedChecks(r.verified_checks)) : null,
    ].filter(Boolean));

    const errorLabels = {NOT_INSTALLED: t("未找到 CLI"), COMMAND_NOT_FOUND: t("配置路径无效"), STARTUP_EXIT: t("握手前退出"), CLI_WRAPPER: t("启动脚本不兼容"), CLI_CHANGED: t("CLI 已变更"), PERMISSION: t("CLI 权限异常"), AUTH: t("认证检查未通过")};
    badge("check-badge", data.busy ? t(stages[r.stage]) || t("正在检测") : passed ? t("环境就绪") : errorLabels[r.error_code] || t(faultLabels[r.error_code]) || r.error_code || t("等待检测"), passed ? "ready" : r.error_code ? "error" : "");
    $("check-hint").textContent = data.busy
      ? t("正在{0}…", [t(stages[r.stage]) || t("检查环境")])
      : passed
        ? (r.minimal_tools_status === "unsupported" ? data.hint : "")
        : data.hint;
    $("check").textContent = data.busy ? t("检测中…") : t("重新检测");
    $("check").disabled = busy;
    $("copy-diagnostics").disabled = false;
    if (r.error_code !== previousInstallError && ["NOT_INSTALLED", "COMMAND_NOT_FOUND", "STARTUP_EXIT", "CLI_WRAPPER"].includes(r.error_code)) $("install-details").open = true;
    previousInstallError = r.error_code;

    const loginCheckFailed = login.state === "failed" && login.cli_login_completed === true;
    const loginStatus = loginCheckFailed ? t("登录后检查未通过") : t(loginStates[login.state]) || t("待验证");
    badge("login-badge", passed ? t("已连接") : loginStatus, passed ? "ready" : login.state === "failed" ? "error" : "");
    $("login").disabled = busy || !r.cli_version;
    $("login").textContent = passed ? t("重新登录") : t("开始官方登录");
    $("cancel-login").hidden = !activeLogin(login) || !login.owned;
    $("cancel-login").disabled = store.actionPending;
    $("login-hint").textContent = activeLogin(login)
      ? `${!login.owned ? t("另一位管理员正在登录") : login.state === "verifying" ? t("正在验证，请稍候") : t("请在浏览器完成授权")}${Number.isFinite(login.expires_in) ? t("（剩余 {0}s）", [login.expires_in]) : ""}`
      : passed ? ""
      : loginCheckFailed ? t("官方登录命令已完成，后续检查未通过（{0}）。请根据上方检测提示排查。", [diagError(login.error_code)])
      : login.state === "failed" ? t("官方登录操作未完成（{0}），请排查后重试。", [diagError(login.error_code)])
      : r.status === "blocked" ? ""
      : t("请启动官方登录并在浏览器完成授权。");
    const ownedWaiting = store.isLive() && login.owned === true && login.state === "waiting" && Boolean(login.ticket)
      && store.actionName !== "login-code" && store.actionName !== "login-cancel";
    if (!ownedWaiting || login.ticket !== loginTicket || login.owner !== loginOwner) clearAuthorization();
    loginTicket = ownedWaiting ? login.ticket : undefined;
    loginOwner = ownedWaiting ? login.owner : undefined;
    $("authorization").hidden = !ownedWaiting || !login.url;
    setInputValue("auth-url", ownedWaiting ? login.url : "");
    $("submit-code").disabled = store.actionPending || !ownedWaiting;
  }

  $("check").onclick = () => action("check");

  $("login").onclick = () => action("login");
  $("cancel-login").onclick = () => {
    const login = store.setup?.login;
    if (login?.owned && login.ticket) return action("login-cancel", {ticket: login.ticket});
  };
  $("open-auth").onclick = openAuthorization;
  $("copy-auth").onclick = () => copy($("auth-url"), $("copy-auth"));
  $("copy-install").onclick = () => copy($("install-url"), $("copy-install"));

  $("code-form").onsubmit = async event => {
    event.preventDefault();
    const code = $("auth-code").value; $("auth-code").value = "";
    const login = store.setup?.login;
    if (code && login?.owned && login.state === "waiting" && login.ticket) {
      $("auth-url").value = "";
      $("authorization").hidden = true;
      await action("login-code", {ticket: login.ticket, code});
    }
  };

  const listSignatures = new WeakMap();
  const adminCommands = [
    {cmd: "/agy help", copy: "/agy help", desc: "列出全部指令"},
    {cmd: "/agy setup", copy: "/agy setup", desc: "面板入口与已有实例"},
    {cmd: "/agy use <provider_id>", copy: "/agy use ", desc: "切换当前会话模型实例"},
    {cmd: "/agy cost", copy: "/agy cost", desc: "近 24 小时成本与复用统计"},
    {cmd: "/agy doctor", copy: "/agy doctor", desc: "环境与连接自检"},
    {cmd: "/agy quota", copy: "/agy quota", desc: "查询官方 CLI 账号剩余额度"},
    {cmd: "/agy status", copy: "/agy status", desc: "查看已加载实例与运行状态"},
    {cmd: "/agy models", copy: "/agy models", desc: "查看已配置模型与切换命令"},
    {cmd: "/agy usage [30|90|365]", copy: "/agy usage 90", desc: "本地每日用量与 28 天热力图"},
  ];

  function renderCommandsModal() {
    const list = $("commands-list");
    if (listSignatures.get(list) === getLanguage()) return;
    list.replaceChildren(...adminCommands.map((item) => {
      const row = el("div", "command-row");
      const main = el("div", "command-main");
      main.append(el("code", "command-code", item.cmd), el("span", "small", t(item.desc)));
      const btn = el("button", "btn btn-ghost btn-sm", t("复制"));
      btn.type = "button";
      btn.addEventListener("click", () => copyText(item.copy, btn));
      row.append(main, btn);
      return row;
    }));
    listSignatures.set(list, getLanguage());
  }

  function openCommandsModal() {
    if (!store.isLive()) return;
    renderCommandsModal();
    dialogs.open("modal-commands", "commands-close", $("open-commands"));
  }

  function closeCommandsModal(restore = true) {
    dialogs.close("modal-commands", restore);
  }

  $("open-commands").onclick = openCommandsModal;
  $("commands-close").onclick = () => closeCommandsModal();

  return {refreshLocale: renderCommandsModal, renderEnvironment, clearAuthorization, closeCommandsModal};
}
