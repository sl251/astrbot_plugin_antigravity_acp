const AGY_ERROR_PREFIX = /^\[AGY:([A-Z][A-Z0-9_]*)\] /;

export function parseBridgeError(error) {
  const rawMessage = typeof error === "string" ? error : typeof error?.message === "string" ? error.message : "";
  const match = AGY_ERROR_PREFIX.exec(rawMessage);
  let code = "";
  let message = rawMessage;
  if (match) {
    code = match[1];
    message = rawMessage.slice(match[0].length);
  } else if (typeof error?.data?.code === "string" && /^[A-Z][A-Z0-9_]*$/.test(error.data.code)) {
    code = error.data.code;
  } else if (typeof error?.code === "string" && /^[A-Z][A-Z0-9_]*$/.test(error.code)) {
    code = error.code;
  }
  const rawStatus = error?.status ?? error?.statusCode ?? error?.status_code;
  const status = Number.isInteger(rawStatus) ? rawStatus : null;
  return {code, message: message.trim(), rawMessage, status};
}

export function isAuthDeniedError(error) {
  const parsed = parseBridgeError(error);
  if (parsed.code) {
    return parsed.code === "UNAUTHENTICATED" || parsed.code === "FORBIDDEN";
  }
  if (parsed.status !== null) {
    return parsed.status === 401 || parsed.status === 403;
  }
  return /登录|权限|管理员|unauthorized|forbidden/i.test(parsed.message);
}

export function formatPanelError(error, fallback = "请求失败，请稍后重试。") {
  const parsed = parseBridgeError(error);
  switch (parsed.code) {
    case "UNAUTHENTICATED":
      return "无权访问或登录已过期，请使用 AstrBot 管理员账号重新登录。";
    case "FORBIDDEN":
      return "无权执行此操作，请确认当前账号为 AstrBot 面板管理员。";
    case "CSRF_EXPIRED":
      return "页面已过期，请刷新页面后重试。";
    case "LOGIN_BUSY":
      return "官方登录正在进行中，请等待登录完成后再试。";
    case "BUSY":
      return "检测、登录或保存正在进行中，请稍后再试。";
    case "CLOSED":
      return "插件已停用，请启用或刷新页面后再试。";
    case "STORAGE_UNAVAILABLE":
      return "本地统计存储暂不可用，请稍后再试。";
    case "QUOTA_UNAVAILABLE":
      return "额度服务暂不可用，请稍后再试。";
    case "CONFIG":
      return "插件配置未通过校验，请核对设置。";
    case "UNSUPPORTED":
      return "请先完成受支持 CLI 的版本检测。";
    case "INTERNAL":
      return "AGY 本地操作失败，请重新检测或查看插件配置。";
    case "BRIDGE_TIMEOUT":
      return "面板连接超时，请刷新页面后重试。";
    case "READ_TIMEOUT":
      return "读取超时，请稍后刷新。";
    case "WRITE_TIMEOUT":
      return "操作结果未知，正在重新读取状态，请核对后再操作。";
    default: break;
  }
  if (parsed.status === 401) return "无权访问或登录已过期，请使用 AstrBot 管理员账号重新登录。";
  if (parsed.status === 403) return "无权执行此操作或页面已过期，请刷新页面或重新登录后重试。";
  if (parsed.status === 409) return "操作冲突或登录正在进行中，请稍后再试。";
  if (parsed.status === 503) return "插件已停用或服务暂不可用，请稍后再试。";
  if (isAuthDeniedError(error)) return "无权访问或登录已过期，请使用 AstrBot 管理员账号重新登录。";
  return fallback;
}

export function createApi(bridge, {setTimeout, clearTimeout}) {
  const pending = new Set();

  function withDeadline(run, delay, code) {
    return new Promise((resolve, reject) => {
      const settle = (complete, result) => {
        if (!pending.delete(cancel)) return;
        clearTimeout(timer);
        complete(result);
      };
      const cancel = () => settle(reject, {code: "PAGE_INACTIVE"});
      const timer = setTimeout(() => settle(reject, {code}), delay);
      pending.add(cancel);
      try {
        Promise.resolve(run()).then(
          value => settle(resolve, value),
          error => settle(reject, error),
        );
      } catch (error) {
        settle(reject, error);
      }
    });
  }

  return {
    ready: () => withDeadline(() => bridge.ready(), 15_000, "BRIDGE_TIMEOUT"),
    get: (path, params) => withDeadline(() => params === undefined ? bridge.apiGet(path) : bridge.apiGet(path, params), 20_000, "READ_TIMEOUT"),
    post: (path, body, {readOnly = false} = {}) => withDeadline(() => bridge.apiPost(path, body),
      readOnly ? 20_000 : 180_000, readOnly ? "READ_TIMEOUT" : "WRITE_TIMEOUT"),
    // SDK 没有取消接口。页面退出只取消本地等待与定时器。
    cancelPending: () => { for (const cancel of pending) cancel(); },
  };
}
