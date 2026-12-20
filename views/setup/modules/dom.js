const SVG_NS = "http://www.w3.org/2000/svg";

export function createDom(document) {
  const $ = (id) => document.getElementById(id);

  function badge(id, text, kind = "") {
    const node = $(id);
    if (!node) return;
    node.textContent = text;
    node.dataset.state = kind;
  }

  function setInputValue(id, value) {
    const input = $(id);
    const text = value ?? "";
    if (input.value !== text) input.value = text;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function svgNode(tag, attrs = {}, text) {
    const node = typeof document.createElementNS === "function"
      ? document.createElementNS(SVG_NS, tag)
      : document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value !== undefined && value !== null) node.setAttribute(key, String(value));
    }
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function kvItem(label, value) {
    const item = el("div", "kv-item");
    item.append(el("dt", "", label), el("dd", "", value));
    return item;
  }

  let current;
  let focusResolver = node => node;
  let beforeDialogToggle = null;
  let selectSyncer = null;

  function setSelectBridge({resolveFocus, closeAll, sync} = {}) {
    focusResolver = typeof resolveFocus === "function" ? resolveFocus : (node => node);
    beforeDialogToggle = typeof closeAll === "function" ? closeAll : null;
    selectSyncer = typeof sync === "function" ? sync : null;
  }

  function syncSelects(...ids) {
    selectSyncer?.(...ids);
  }

  const dialogs = {
    open(id, initialFocus, trigger = document.activeElement) {
      beforeDialogToggle?.(false);
      if (current) dialogs.close(current.id, false);
      current = {id, trigger};
      $(id).hidden = false;
      document.body.classList.add("has-modal");
      const rawFocus = $(initialFocus);
      const resolvedFocus = focusResolver(rawFocus) || rawFocus;
      resolvedFocus.focus({preventScroll: true});
    },
    close(id, restore = true) {
      beforeDialogToggle?.(false);
      $(id).hidden = true;
      if (current?.id !== id) return;
      const {trigger} = current;
      current = null;
      document.body.classList.remove("has-modal");
      if (!restore) return;
      const fallback = $("tab-btn-models");
      const target = trigger && trigger.isConnected !== false && !trigger.disabled ? trigger : fallback;
      target.focus({preventScroll: true});
    },
    handleKey(event, close) {
      if (!current) return;
      if (event.key === "Escape") {
        event.preventDefault();
        close(current.id);
      } else if (event.key === "Tab") {
        const modal = $(current.id);
        const items = [...modal.querySelectorAll("button, input, select, textarea, a[href], [tabindex]")]
          .filter(node => !node.disabled && node.tabIndex >= 0 && !node.closest("[hidden]"));
        const first = items[0], last = items.at(-1);
        if (!first) return;
        const focused = document.activeElement;
        if (!items.includes(focused) || focused === (event.shiftKey ? first : last)) {
          event.preventDefault();
          (event.shiftKey ? last : first).focus();
        }
      }
    },
  };

  return {$, badge, setInputValue, el, svgNode, kvItem, dialogs, setSelectBridge, syncSelects};
}
