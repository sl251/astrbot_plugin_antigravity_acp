export function createClipboard({document, navigator, $, setTimeout, clearTimeout, store}) {
  let copyAttempt = 0, toastTimer;
  const buttonFeedback = new Map();
  const pending = new Map(), manualFields = new Map();

  let lastToastMessage = "";

  function toast(message, kind) {
    clearTimeout(toastTimer);
    const status = $("copy-status");
    status.dataset.state = kind;
    const nextMessage = message && message === lastToastMessage ? `${message}\u00A0` : message;
    lastToastMessage = nextMessage;
    status.textContent = nextMessage;
    toastTimer = setTimeout(() => { status.textContent = ""; }, 3000);
  }

  function showCopyFeedback(button, copied, selected) {
    const previous = buttonFeedback.get(button);
    const label = previous?.label ?? button.textContent;
    clearTimeout(previous?.timer);
    button.textContent = copied ? "已复制 ✓" : selected ? "请手动复制" : "复制失败";
    const t = setTimeout(() => {
      button.textContent = label;
      buttonFeedback.delete(button);
    }, 2000);
    buttonFeedback.set(button, {label, timer: t});
    toast(copied ? "已复制" : selected ? "已选中，请按 Ctrl+C / ⌘C 复制" : "复制失败，请重试", copied ? "ok" : "warn");
  }

  function copyText(text, button, fallbackInput = null, options = {}) {
    if (pending.has(button)) return pending.get(button);
    const request = performCopy(text, button, fallbackInput, options);
    pending.set(button, request);
    const finish = () => { if (pending.get(button) === request) pending.delete(button); };
    request.then(finish, finish);
    return request;
  }

  async function performCopy(text, button, fallbackInput, options) {
    if (!text || !store.isLive()) return false;
    const {revealFallback = false} = options;
    const attempt = ++copyAttempt;
    // 在同一次用户手势内尝试两种方式；同步复制成功后无需再写一次剪贴板。
    const field = document.createElement("textarea");
    let copied = false;
    try {
      field.value = text;
      field.readOnly = true;
      field.className = "copy-buffer";
      document.body.appendChild(field);
      field.focus({preventScroll: true});
      field.select();
      copied = document.execCommand("copy");
    } catch {
      // 浏览器或宿主策略可能禁用同步复制。
    } finally {
      field.remove?.();
      button?.focus?.({preventScroll: true});
    }

    if (!copied) {
      try {
        if (navigator.clipboard?.writeText) {
          await navigator.clipboard.writeText(text);
          copied = true;
        }
      } catch { /* 浏览器也可能拒绝异步复制。 */ }
    }
    if (!store.isLive() || attempt !== copyAttempt) return false;
    if (fallbackInput && !revealFallback && fallbackInput.value !== text) return false;
    if (!fallbackInput) {
      manualFields.get(button)?.remove();
      manualFields.delete(button);
      if (!copied && button.parentElement) {
        fallbackInput = document.createElement("textarea");
        fallbackInput.readOnly = true;
        fallbackInput.className = "diag-fallback";
        fallbackInput.rows = 2;
        fallbackInput.setAttribute("aria-label", "手动复制命令");
        fallbackInput.value = text;
        button.parentElement.appendChild(fallbackInput);
        manualFields.set(button, fallbackInput);
      }
    }
    if (fallbackInput && revealFallback) {
      fallbackInput.value = copied ? "" : text;
      fallbackInput.hidden = copied;
    }
    const selected = !copied && Boolean(fallbackInput);
    if (selected) {
      fallbackInput.focus();
      fallbackInput.select();
    }
    showCopyFeedback(button, copied, selected);
    return copied;
  }

  async function copy(input, button) {
    return copyText(input.value, button, input);
  }

  function clearFeedback() {
    ++copyAttempt;
    clearTimeout(toastTimer);
    for (const [button, {label, timer}] of buttonFeedback) {
      clearTimeout(timer);
      button.textContent = label;
    }
    buttonFeedback.clear();
    pending.clear();
    for (const field of manualFields.values()) {
      field.value = "";
      field.remove();
    }
    manualFields.clear();
    $("copy-status").textContent = "";
    lastToastMessage = "";
  }

  return {copyText, copy, toast, clearFeedback};
}
