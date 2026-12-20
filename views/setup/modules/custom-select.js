// 自绘下拉控件（页面内固定定位 listbox），用于替代 iframe 内原生 <select> 弹层，
// 避免高 DPI / Edge Canary 等环境下原生弹层飘顶或被压成单行，并保持完整键盘与无障碍体验。

export const ENHANCED_SELECT_IDS = [
  "language-select",
  "turn-history-instance",
  "daily-model-filter",
  "tool-preview-instance",
  "model",
  "effort",
  "tools-mode",
  "impact-mig-select",
];

const COMPACT_SELECT_IDS = new Set([
  "turn-history-instance",
  "daily-model-filter",
  "tool-preview-instance",
]);

function safeClosest(node, selector) {
  if (!node || typeof node.closest !== "function") return null;
  try {
    return node.closest(selector);
  } catch {
    return null;
  }
}

function containsNode(container, target) {
  if (!container || !target) return false;
  if (container === target) return true;
  if (typeof container.contains === "function") return container.contains(target);
  let cur = target;
  while (cur) {
    if (cur === container) return true;
    cur = cur.parentElement || cur.parent || null;
  }
  return false;
}

function readOptions(select) {
  const raw = select.options ? Array.from(select.options) : Array.isArray(select.children) ? select.children : [];
  return raw
    .filter(opt => {
      if (!opt) return false;
      const tag = String(opt.tagName || opt.tag || "").toLowerCase();
      return !tag || tag === "option";
    })
    .map(opt => {
      const parentTag = String(opt.parentElement?.tagName || opt.parentElement?.tag || "").toLowerCase();
      return {
        value: String(opt.value ?? ""),
        label: typeof opt.textContent === "string" && opt.textContent !== ""
          ? opt.textContent
          : typeof opt.text === "string"
            ? opt.text
            : String(opt.label ?? opt.textContent ?? ""),
        disabled: Boolean(opt.disabled || (parentTag === "optgroup" && opt.parentElement?.disabled)),
      };
    });
}

function createChevron(svgNode) {
  const svg = svgNode("svg", {
    viewBox: "0 0 16 16",
    width: "16",
    height: "16",
    fill: "none",
    "aria-hidden": "true",
    focusable: "false",
  });
  svg.append(svgNode("path", {
    d: "M4 6l4 4 4-4",
    stroke: "currentColor",
    "stroke-width": "1.6",
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
  }));
  return svg;
}

function createCheckmark(svgNode) {
  const svg = svgNode("svg", {
    viewBox: "0 0 16 16",
    width: "14",
    height: "14",
    fill: "none",
    "aria-hidden": "true",
    focusable: "false",
  });
  svg.append(svgNode("path", {
    d: "M3.5 8.5l3 3 6-6.5",
    stroke: "currentColor",
    "stroke-width": "1.8",
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
  }));
  return svg;
}

function scrollOptionIntoView(listbox, optionEl) {
  if (!listbox || !optionEl) return;
  if (typeof optionEl.offsetTop === "number" && typeof listbox.clientHeight === "number" && listbox.clientHeight > 0) {
    const top = optionEl.offsetTop;
    const bottom = top + (optionEl.offsetHeight || 0);
    if (top < listbox.scrollTop) {
      listbox.scrollTop = Math.max(0, top - 4);
    } else if (bottom > listbox.scrollTop + listbox.clientHeight) {
      listbox.scrollTop = Math.max(0, bottom - listbox.clientHeight + 4);
    }
  } else {
    optionEl.scrollIntoView?.({block: "nearest"});
  }
}

export function mountCustomSelects({
  window,
  document,
  dom: {$, el, svgNode},
  setTimeout = globalThis.setTimeout,
  clearTimeout = globalThis.clearTimeout,
}) {
  const entries = new Map();
  const bySelect = new WeakMap();
  let openEntry = null;
  let disposed = false;
  let typeaheadOwner = null;
  let typeaheadBuffer = "";
  let typeaheadTimer = null;
  let repositionRaf = null;
  let suppressPointerHover = false;
  let lastPointerX = null;
  let lastPointerY = null;

  function clearTypeahead() {
    clearTimeout(typeaheadTimer);
    typeaheadTimer = null;
    typeaheadOwner = null;
    typeaheadBuffer = "";
  }

  function emitChange(select) {
    if (typeof select.dispatchEvent === "function" && typeof window?.Event === "function") {
      select.dispatchEvent(new window.Event("change", {bubbles: true}));
    } else if (typeof select.dispatch === "function") {
      select.dispatch("change");
    } else {
      select.onchange?.({target: select, currentTarget: select});
    }
  }

  function detectVariant(id, select) {
    if (id === "language-select" || select.classList?.contains?.("btn-ghost")) return "ghost";
    if (COMPACT_SELECT_IDS.has(id) || select.classList?.contains?.("select-sm")) return "sm";
    return "default";
  }

  function findNextEnabled(options, startIndex, step) {
    if (!options.length) return -1;
    let index = startIndex;
    for (let i = 0; i < options.length; i++) {
      if (index < 0 || index >= options.length) break;
      if (!options[index].disabled) return index;
      index += step;
    }
    return -1;
  }

  function firstEnabledIndex(options) {
    return findNextEnabled(options, 0, 1);
  }

  function lastEnabledIndex(options) {
    return findNextEnabled(options, options.length - 1, -1);
  }

  function resolveSelectedIndex(entry) {
    const count = entry.options.length;
    if (!count) return -1;
    if (typeof entry.select.selectedIndex === "number") {
      return entry.select.selectedIndex >= 0 && entry.select.selectedIndex < count
        ? entry.select.selectedIndex
        : -1;
    }
    const selectedValue = String(entry.select.value ?? "");
    return entry.options.findIndex(opt => opt.value === selectedValue);
  }

  function setActiveIndex(entry, nextIndex, {scroll = true, fromKeyboard = false} = {}) {
    const count = entry.optionNodes.length;
    if (!count || nextIndex < 0 || nextIndex >= count || entry.options[nextIndex]?.disabled) {
      entry.activeIndex = -1;
      entry.trigger.removeAttribute("aria-activedescendant");
      for (const node of entry.optionNodes) node.classList.remove("is-active");
      return;
    }
    entry.activeIndex = nextIndex;
    entry.optionNodes.forEach((node, index) => {
      node.classList.toggle("is-active", index === nextIndex);
    });
    const activeNode = entry.optionNodes[nextIndex];
    entry.trigger.setAttribute("aria-activedescendant", activeNode.id);
    if (scroll) {
      // 键盘滚动期间屏蔽静止光标下方行触发的 mouseenter，避免高亮被指针拉回。
      if (fromKeyboard) suppressPointerHover = true;
      scrollOptionIntoView(entry.listbox, activeNode);
    }
  }

  function syncSelectedState(entry) {
    const selectedIndex = resolveSelectedIndex(entry);
    const matched = selectedIndex >= 0 ? entry.options[selectedIndex] : null;
    const nextLabel = matched ? matched.label : "";
    if (entry.valueEl.textContent !== nextLabel) entry.valueEl.textContent = nextLabel;
    entry.optionNodes.forEach((node, index) => {
      node.setAttribute("aria-selected", String(index === selectedIndex));
    });
  }

  function syncAccessibleLabels(entry) {
    const {select, trigger, listbox, labelEl, a11yLabelEl} = entry;
    const rawAriaLabel = select.getAttribute("aria-label");
    if (labelEl) {
      if (!labelEl.id) labelEl.id = `${entry.id}-label`;
      trigger.setAttribute("aria-labelledby", `${labelEl.id} ${entry.valueEl.id}`);
      listbox.setAttribute("aria-labelledby", labelEl.id);
    } else if (a11yLabelEl) {
      a11yLabelEl.textContent = rawAriaLabel || "";
      if (rawAriaLabel) {
        trigger.setAttribute("aria-labelledby", `${a11yLabelEl.id} ${entry.valueEl.id}`);
        listbox.setAttribute("aria-label", rawAriaLabel);
      } else {
        trigger.removeAttribute("aria-labelledby");
        listbox.removeAttribute("aria-label");
      }
    }
    const describedBy = select.getAttribute("aria-describedby");
    if (describedBy) trigger.setAttribute("aria-describedby", describedBy);
    else trigger.removeAttribute("aria-describedby");
  }

  function rebuildOptions(entry, nextOptions) {
    const previousActiveValue = entry.activeIndex >= 0 ? entry.options[entry.activeIndex]?.value : null;
    entry.options = nextOptions;
    const nodes = nextOptions.map((opt, index) => {
      const optionEl = el("div", "custom-select-option");
      optionEl.id = `${entry.id}-opt-${index}`;
      optionEl.setAttribute("role", "option");
      optionEl.setAttribute("aria-selected", String(opt.value === String(entry.select.value ?? "")));
      optionEl.dataset.value = opt.value;
      optionEl.dataset.index = String(index);
      if (opt.disabled) optionEl.setAttribute("aria-disabled", "true");
      const labelSpan = el("span", "custom-select-option-label", opt.label);
      const checkSpan = el("span", "custom-select-option-check");
      checkSpan.setAttribute("aria-hidden", "true");
      checkSpan.append(createCheckmark(svgNode));
      optionEl.append(labelSpan, checkSpan);

      // 阻止选项 mousedown 抢走触发器焦点，避免点击提交与焦点管理竞争；
      // 仅绑定在选项行上，不拦截 listbox 自身滚动条拖拽。
      optionEl.addEventListener("mousedown", event => {
        event.preventDefault?.();
      });
      optionEl.addEventListener("pointermove", event => {
        if (event?.pointerType === "touch") return;
        const moved = event?.clientX !== lastPointerX || event?.clientY !== lastPointerY;
        if (!moved) return;
        lastPointerX = event.clientX;
        lastPointerY = event.clientY;
        suppressPointerHover = false;
        if (!opt.disabled && entry.open && entry.activeIndex !== index) {
          setActiveIndex(entry, index, {scroll: false});
        }
      });
      optionEl.addEventListener("mouseenter", () => {
        if (suppressPointerHover) return;
        if (!opt.disabled && entry.open) setActiveIndex(entry, index, {scroll: false});
      });
      optionEl.addEventListener("click", event => {
        event.preventDefault?.();
        if (opt.disabled || entry.trigger.disabled) return;
        commitIndex(entry, index, {closeAfter: true, restoreFocus: true});
      });
      return optionEl;
    });
    entry.optionNodes = nodes;
    entry.listbox.replaceChildren(...nodes);
    if (entry.open) {
      const keptIndex = previousActiveValue !== null
        ? nextOptions.findIndex(opt => opt.value === previousActiveValue && !opt.disabled)
        : -1;
      const selectedIndex = resolveSelectedIndex(entry);
      const validSelected = selectedIndex >= 0 && !nextOptions[selectedIndex]?.disabled ? selectedIndex : -1;
      const fallback = firstEnabledIndex(nextOptions);
      setActiveIndex(entry, keptIndex >= 0 ? keptIndex : validSelected >= 0 ? validSelected : fallback, {scroll: false});
    }
  }

  function positionPopup(entry) {
    if (!entry.open) return;
    const {trigger, listbox} = entry;
    if (typeof trigger.getBoundingClientRect !== "function") return;
    const rect = trigger.getBoundingClientRect();
    // 优先使用不含滚动条的布局视口尺寸，防止 Windows 经典垂直滚动条遮挡靠右弹层。
    const docEl = document.documentElement;
    const vw = (docEl?.clientWidth > 0 ? docEl.clientWidth : 0) || window.innerWidth || 1024;
    const vh = (docEl?.clientHeight > 0 ? docEl.clientHeight : 0) || window.innerHeight || 768;

    // 触发器不可见或已被滚出当前视口时自动收起，防止弹层悬空错位。
    if ((rect.width <= 0 && rect.height <= 0) || rect.bottom <= 0 || rect.top >= vh || rect.right <= 0 || rect.left >= vw) {
      close(entry, false);
      return;
    }

    const modalCard = safeClosest(trigger, ".modal-card");
    if (modalCard && typeof modalCard.getBoundingClientRect === "function") {
      const cardRect = modalCard.getBoundingClientRect();
      if (rect.bottom <= cardRect.top || rect.top >= cardRect.bottom) {
        close(entry, false);
        return;
      }
    }

    const gap = 6;
    const margin = 8;
    const maxCap = 280;
    const maxViewportWidth = Math.floor(vw - margin * 2);
    const maxViewportHeight = Math.floor(vh - margin * 2);
    // 空间连一行可操作选项都无法容纳时，不制造不可操作或越界的浮层。
    if (maxViewportWidth < 44 || maxViewportHeight < 44) {
      close(entry, false);
      return;
    }
    const desiredMin = entry.variant === "ghost" ? Math.max(rect.width, 128) : rect.width;
    const minWidth = Math.min(Math.ceil(desiredMin), maxViewportWidth);
    const maxWidth = entry.variant === "default"
      ? Math.min(Math.max(Math.ceil(rect.width), 260), maxViewportWidth)
      : Math.min(Math.max(Math.ceil(desiredMin), 320), maxViewportWidth);

    const style = listbox.style;
    if (!style) return;
    style.minWidth = `${minWidth}px`;
    style.maxWidth = `${maxWidth}px`;
    style.left = `${margin}px`;
    style.right = "auto";

    const spaceBelow = Math.max(0, vh - rect.bottom - gap - margin);
    const spaceAbove = Math.max(0, rect.top - gap - margin);
    const rowHeight = entry.variant === "default" ? 36 : 32;
    const fallbackEstimate = Math.max(44, entry.options.length * rowHeight + 10);
    const measuredContentHeight = typeof listbox.scrollHeight === "number" && listbox.scrollHeight > 0
      ? listbox.scrollHeight + 2
      : 0;
    const estimatedHeight = Math.min(maxCap, Math.max(fallbackEstimate, measuredContentHeight));
    const minComfort = Math.min(estimatedHeight, 152);
    const openAbove = spaceBelow < minComfort && spaceAbove > spaceBelow;
    const availableHeight = openAbove ? spaceAbove : spaceBelow;

    if (availableHeight >= 44) {
      const maxHeight = Math.min(maxCap, Math.floor(availableHeight));
      style.maxHeight = `${maxHeight}px`;
      if (openAbove) {
        style.top = "auto";
        style.bottom = `${Math.max(margin, Math.round(vh - rect.top + gap))}px`;
        listbox.dataset.placement = "top";
      } else {
        style.bottom = "auto";
        style.top = `${Math.max(margin, Math.round(rect.bottom + gap))}px`;
        listbox.dataset.placement = "bottom";
      }
    } else {
      // 极矮视口上下皆不足以容纳单行选项时，收敛在视口安全边距内避免被 iframe 裁切。
      const maxHeight = Math.min(maxCap, maxViewportHeight);
      style.maxHeight = `${maxHeight}px`;
      style.top = `${margin}px`;
      style.bottom = "auto";
      listbox.dataset.placement = openAbove ? "top" : "bottom";
    }

    const measuredWidth = typeof listbox.getBoundingClientRect === "function"
      ? Math.ceil(listbox.getBoundingClientRect().width) || minWidth
      : minWidth;
    let left = Math.round(rect.left);
    // 靠近视口右缘的任意下拉（语言选择、每日筛选等）优先与触发器右缘对齐，避免贴靠或越过滚动条。
    if (left + measuredWidth > vw - margin && rect.right <= vw - margin && rect.right - measuredWidth >= margin) {
      left = Math.round(rect.right - measuredWidth);
    }
    if (left + measuredWidth > vw - margin) {
      left = Math.max(margin, Math.round(vw - margin - measuredWidth));
    }
    if (left < margin) left = margin;
    style.left = `${left}px`;
  }

  function scheduleReposition() {
    if (!openEntry || disposed) return;
    if (typeof window?.requestAnimationFrame === "function") {
      if (repositionRaf !== null) return;
      repositionRaf = window.requestAnimationFrame(() => {
        repositionRaf = null;
        if (openEntry) positionPopup(openEntry);
      });
    } else {
      positionPopup(openEntry);
    }
  }

  function syncEntry(entry) {
    if (!entry || disposed) return;
    const nextOptions = readOptions(entry.select);
    const nextSig = JSON.stringify(nextOptions);
    if (entry.optionsSig !== nextSig) {
      entry.optionsSig = nextSig;
      rebuildOptions(entry, nextOptions);
    }
    entry.trigger.disabled = Boolean(entry.select.disabled);
    if (entry.trigger.disabled && typeaheadOwner === entry) clearTypeahead();
    syncSelectedState(entry);
    syncAccessibleLabels(entry);
    if (entry.open) {
      const hiddenAncestor = Boolean(safeClosest(entry.trigger, "[hidden]"));
      const hasEnabled = entry.options.some(opt => !opt.disabled);
      if (entry.trigger.disabled || hiddenAncestor || !hasEnabled) {
        close(entry, false);
      } else {
        positionPopup(entry);
      }
    }
  }

  function sync(...ids) {
    if (disposed) return;
    if (!ids.length) {
      for (const entry of entries.values()) syncEntry(entry);
      return;
    }
    for (const id of ids) {
      const entry = typeof id === "string" ? entries.get(id) : bySelect.get(id);
      if (entry) syncEntry(entry);
    }
  }

  function close(entry = openEntry, restoreFocus = false) {
    if (!entry || !entry.open) return false;
    if (typeaheadOwner === entry) clearTypeahead();
    entry.open = false;
    entry.listbox.hidden = true;
    entry.listbox.remove?.();
    entry.trigger.setAttribute("aria-expanded", "false");
    entry.trigger.removeAttribute("aria-controls");
    entry.trigger.removeAttribute("aria-activedescendant");
    for (const node of entry.optionNodes) node.classList.remove("is-active");
    entry.activeIndex = -1;
    suppressPointerHover = false;
    if (openEntry === entry) openEntry = null;
    if (repositionRaf !== null && typeof window?.cancelAnimationFrame === "function") {
      window.cancelAnimationFrame(repositionRaf);
      repositionRaf = null;
    }
    if (restoreFocus && !entry.trigger.disabled && entry.trigger.isConnected !== false) {
      entry.trigger.focus?.({preventScroll: true});
    }
    return true;
  }

  function closeAll(restoreFocus = false) {
    clearTypeahead();
    return close(openEntry, restoreFocus);
  }

  function open(entry, initialIndex = null, {fromKeyboard = false} = {}) {
    if (!entry || disposed) return false;
    syncEntry(entry);
    if (entry.trigger.disabled || safeClosest(entry.trigger, "[hidden]")) return false;
    if (!entry.options.some(opt => !opt.disabled)) return false;
    if (openEntry && openEntry !== entry) close(openEntry, false);
    clearTypeahead();

    suppressPointerHover = fromKeyboard;
    entry.open = true;
    openEntry = entry;
    // 弹窗外层是语义 dialog；弹层与滚动卡片同级，不受卡片 overflow 裁切。
    const popupRoot = safeClosest(entry.trigger, '[role="dialog"][aria-modal="true"]') || document.body;
    if (entry.listbox.parentElement !== popupRoot) {
      popupRoot?.appendChild?.(entry.listbox);
    }
    entry.listbox.hidden = false;
    entry.trigger.setAttribute("aria-expanded", "true");
    entry.trigger.setAttribute("aria-controls", entry.listbox.id);
    positionPopup(entry);
    // 若触发器不可见或已滚出视口，positionPopup 会自动收起，此时必须中止避免写入残留活动态。
    if (!entry.open) return false;

    const selectedIndex = resolveSelectedIndex(entry);
    const validSelected = selectedIndex >= 0 && !entry.options[selectedIndex]?.disabled ? selectedIndex : -1;
    const targetIndex = initialIndex !== null && initialIndex >= 0 && !entry.options[initialIndex]?.disabled
      ? initialIndex
      : validSelected >= 0
        ? validSelected
        : firstEnabledIndex(entry.options);
    setActiveIndex(entry, targetIndex, {scroll: true, fromKeyboard});
    return true;
  }

  function commitIndex(entry, index, {closeAfter = true, restoreFocus = true} = {}) {
    const opt = entry.options[index];
    if (!opt || opt.disabled) return false;
    const prevIndex = resolveSelectedIndex(entry);
    const prevValue = String(entry.select.value ?? "");
    const changed = prevValue !== opt.value || (typeof entry.select.selectedIndex === "number" && prevIndex !== index);
    if (changed) {
      if (typeof entry.select.selectedIndex === "number") entry.select.selectedIndex = index;
      entry.select.value = opt.value;
    }
    syncSelectedState(entry);
    // 对齐原生 <select> 时序：先关闭弹层并归还焦点，再触发 change，避免 onchange 内的同步引发多余重排或焦点竞争。
    if (closeAfter) close(entry, restoreFocus);
    if (changed) emitChange(entry.select);
    return changed;
  }

  function findTypeaheadMatch(entry, query, startFrom) {
    const normalized = query.toLowerCase();
    const count = entry.options.length;
    if (!count || !normalized) return -1;
    for (let offset = 0; offset < count; offset++) {
      const idx = (startFrom + offset) % count;
      const opt = entry.options[idx];
      if (!opt.disabled && opt.label.trim().toLowerCase().startsWith(normalized)) {
        return idx;
      }
    }
    return -1;
  }

  function handleTypeahead(entry, key) {
    if (typeaheadOwner !== entry) {
      clearTypeahead();
      typeaheadOwner = entry;
    }
    const prevBuffer = typeaheadBuffer;
    const isSpace = key === " ";
    if (isSpace && !prevBuffer) return false;
    const repeatedSingle = !isSpace && prevBuffer.length === 1 && prevBuffer.toLowerCase() === key.toLowerCase();
    typeaheadBuffer = repeatedSingle ? key : prevBuffer + key;
    clearTimeout(typeaheadTimer);
    typeaheadTimer = setTimeout(() => {
      typeaheadBuffer = "";
      typeaheadTimer = null;
      typeaheadOwner = null;
    }, 500);

    const currentIndex = entry.open
      ? entry.activeIndex
      : resolveSelectedIndex(entry);
    const startFrom = repeatedSingle || typeaheadBuffer.length === 1
      ? (currentIndex >= 0 ? (currentIndex + 1) % entry.options.length : 0)
      : Math.max(0, currentIndex);

    let match = findTypeaheadMatch(entry, typeaheadBuffer, startFrom);
    if (match < 0 && typeaheadBuffer.length > 1) {
      if (!isSpace) {
        typeaheadBuffer = key;
        match = findTypeaheadMatch(entry, key, currentIndex >= 0 ? (currentIndex + 1) % entry.options.length : 0);
      } else {
        typeaheadBuffer = prevBuffer;
      }
    }
    if (match < 0) return false;
    if (entry.open) {
      setActiveIndex(entry, match, {scroll: true, fromKeyboard: true});
    } else {
      commitIndex(entry, match, {closeAfter: false, restoreFocus: false});
    }
    return true;
  }

  function handleTriggerKeyDown(entry, event) {
    if (entry.trigger.disabled || disposed) return;
    if (event.isComposing || event.key === "Process" || event.keyCode === 229) return;
    const key = event.key;
    const hasCtrlOrMeta = Boolean(event.ctrlKey || event.metaKey);
    const isPrintable = typeof key === "string" && key.length === 1 && !hasCtrlOrMeta && !event.altKey;

    if (!entry.open) {
      if (hasCtrlOrMeta) return;
      if (
        key === "ArrowDown"
        || (!event.altKey && (key === "ArrowUp" || key === "Enter" || key === " "))
      ) {
        event.preventDefault();
        open(entry, null, {fromKeyboard: true});
      } else if (!event.altKey && key === "Home") {
        event.preventDefault();
        syncEntry(entry);
        open(entry, firstEnabledIndex(entry.options), {fromKeyboard: true});
      } else if (!event.altKey && key === "End") {
        event.preventDefault();
        syncEntry(entry);
        open(entry, lastEnabledIndex(entry.options), {fromKeyboard: true});
      } else if (isPrintable && key !== " ") {
        syncEntry(entry);
        if (handleTypeahead(entry, key)) event.preventDefault();
      }
      return;
    }

    if (key === "Escape") {
      event.preventDefault();
      event.stopPropagation?.();
      clearTypeahead();
      close(entry, true);
    } else if (hasCtrlOrMeta) {
      return;
    } else if (key === "ArrowDown") {
      event.preventDefault();
      const next = entry.activeIndex < 0
        ? firstEnabledIndex(entry.options)
        : findNextEnabled(entry.options, entry.activeIndex + 1, 1);
      if (next >= 0) setActiveIndex(entry, next, {scroll: true, fromKeyboard: true});
    } else if (key === "ArrowUp") {
      event.preventDefault();
      if (event.altKey) {
        clearTypeahead();
        close(entry, true);
        return;
      }
      const prev = entry.activeIndex < 0
        ? lastEnabledIndex(entry.options)
        : findNextEnabled(entry.options, entry.activeIndex - 1, -1);
      if (prev >= 0) setActiveIndex(entry, prev, {scroll: true, fromKeyboard: true});
    } else if (key === "Home") {
      event.preventDefault();
      const first = firstEnabledIndex(entry.options);
      if (first >= 0) setActiveIndex(entry, first, {scroll: true, fromKeyboard: true});
    } else if (key === "End") {
      event.preventDefault();
      const last = lastEnabledIndex(entry.options);
      if (last >= 0) setActiveIndex(entry, last, {scroll: true, fromKeyboard: true});
    } else if (key === "PageDown") {
      event.preventDefault();
      const base = entry.activeIndex >= 0 ? entry.activeIndex : 0;
      const target = Math.min(entry.options.length - 1, base + 8);
      const next = findNextEnabled(entry.options, target, 1) >= 0
        ? findNextEnabled(entry.options, target, 1)
        : lastEnabledIndex(entry.options);
      if (next >= 0) setActiveIndex(entry, next, {scroll: true, fromKeyboard: true});
    } else if (key === "PageUp") {
      event.preventDefault();
      const base = entry.activeIndex >= 0 ? entry.activeIndex : 0;
      const target = Math.max(0, base - 8);
      const prev = findNextEnabled(entry.options, target, -1) >= 0
        ? findNextEnabled(entry.options, target, -1)
        : firstEnabledIndex(entry.options);
      if (prev >= 0) setActiveIndex(entry, prev, {scroll: true, fromKeyboard: true});
    } else if (key === "Enter" || (key === " " && !typeaheadBuffer)) {
      event.preventDefault();
      clearTypeahead();
      if (entry.activeIndex >= 0) commitIndex(entry, entry.activeIndex, {closeAfter: true, restoreFocus: true});
      else close(entry, true);
    } else if (key === "Tab") {
      clearTypeahead();
      // 若焦点此前因拖动滚动条停留在 listbox，先同步归还触发器以保持模态框与页面正常 Tab 顺序。
      if (document.activeElement && containsNode(entry.listbox, document.activeElement)) {
        entry.trigger.focus?.({preventScroll: true});
      }
      close(entry, false);
    } else if (isPrintable) {
      // Typeahead 进行中按下空格一律阻止默认行为，避免释放空格误触发按钮 click 关闭弹层。
      if (key === " ") event.preventDefault();
      if (handleTypeahead(entry, key)) event.preventDefault();
    }
  }

  function enhanceSelect(id, select) {
    if (!select || entries.has(id)) return;
    const variant = detectVariant(id, select);

    const trigger = el("button", variant === "ghost"
      ? "btn btn-ghost btn-sm custom-select-trigger custom-select-trigger-ghost"
      : variant === "sm"
        ? "custom-select-trigger custom-select-trigger-sm"
        : "custom-select-trigger");
    trigger.id = `${id}-trigger`;
    trigger.type = "button";
    trigger.setAttribute("role", "combobox");
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");

    const escapedId = String(id).replace(/["\\]/g, "\\$&");
    const labelEl = typeof document.querySelector === "function"
      ? document.querySelector(`label[for="${escapedId}"]`)
      : null;
    let a11yLabelEl = null;
    if (!labelEl) {
      a11yLabelEl = el("span", "custom-select-sr-only");
      a11yLabelEl.id = `${id}-a11y-label`;
      trigger.append(a11yLabelEl);
    }

    const valueEl = el("span", "custom-select-value");
    valueEl.id = `${id}-value`;
    const chevronEl = el("span", "custom-select-chevron");
    chevronEl.setAttribute("aria-hidden", "true");
    chevronEl.append(createChevron(svgNode));
    trigger.append(valueEl, chevronEl);

    const listbox = el("div", variant === "default"
      ? "custom-select-listbox"
      : "custom-select-listbox custom-select-listbox-sm");
    listbox.id = `${id}-listbox`;
    listbox.setAttribute("role", "listbox");
    listbox.tabIndex = -1;
    listbox.hidden = true;

    select.classList.add("custom-select-native");
    select.tabIndex = -1;
    select.setAttribute("tabindex", "-1");

    if (typeof select.after === "function") select.after(trigger);
    else if (select.parentElement?.appendChild) select.parentElement.appendChild(trigger);

    const entry = {
      id,
      select,
      variant,
      trigger,
      valueEl,
      listbox,
      labelEl,
      a11yLabelEl,
      options: [],
      optionNodes: [],
      optionsSig: "",
      open: false,
      activeIndex: -1,
      observer: null,
      onLabelClick: null,
      onSelectChange: null,
    };

    trigger.addEventListener("click", event => {
      event.preventDefault?.();
      if (trigger.disabled) return;
      trigger.focus?.({preventScroll: true});
      if (entry.open) close(entry, false);
      else open(entry);
    });
    trigger.addEventListener("keydown", event => handleTriggerKeyDown(entry, event));
    // 滚动条拖动或点击弹层空白会将焦点转入 listbox，转发按键并在释放后归还触发器焦点以维持完整键盘导航。
    listbox.addEventListener("keydown", event => handleTriggerKeyDown(entry, event));
    const restoreTriggerFocus = event => {
      if (event?.target === entry.listbox && entry.open && !entry.trigger.disabled) {
        entry.trigger.focus?.({preventScroll: true});
      }
    };
    listbox.addEventListener("pointerup", restoreTriggerFocus);
    listbox.addEventListener("click", restoreTriggerFocus);

    if (labelEl) {
      entry.onLabelClick = event => {
        event.preventDefault?.();
        if (trigger.disabled) return;
        trigger.focus?.({preventScroll: true});
      };
      labelEl.addEventListener("click", entry.onLabelClick);
    }

    entry.onSelectChange = () => syncEntry(entry);
    select.addEventListener("change", entry.onSelectChange);

    if (typeof window?.MutationObserver === "function") {
      entry.observer = new window.MutationObserver(() => syncEntry(entry));
      entry.observer.observe(select, {
        childList: true,
        subtree: true,
        characterData: true,
        attributes: true,
        attributeFilter: ["disabled", "aria-label", "aria-describedby"],
      });
    }

    entries.set(id, entry);
    bySelect.set(select, entry);
    syncEntry(entry);
  }

  function onDocumentPointerDown(event) {
    const target = event.target;
    if (typeaheadOwner && !containsNode(typeaheadOwner.trigger, target) && !containsNode(typeaheadOwner.listbox, target)) {
      clearTypeahead();
    }
    if (!openEntry) return;
    if (containsNode(openEntry.trigger, target) || containsNode(openEntry.listbox, target)) return;
    close(openEntry, false);
  }

  function onDocumentFocusIn(event) {
    const target = event.target;
    if (typeaheadOwner && !containsNode(typeaheadOwner.trigger, target) && !containsNode(typeaheadOwner.listbox, target)) {
      clearTypeahead();
    }
    if (!openEntry) return;
    if (containsNode(openEntry.trigger, target) || containsNode(openEntry.listbox, target)) return;
    close(openEntry, false);
  }

  function onAnyScroll(event) {
    if (!openEntry) return;
    // 弹层自身内部滚动不应触发重定位或收起。
    if (event?.target === openEntry.listbox || containsNode(openEntry.listbox, event?.target)) return;
    scheduleReposition();
  }

  function onWindowResize() {
    if (!openEntry) return;
    scheduleReposition();
  }

  function onWindowBlur() {
    clearTypeahead();
    if (!openEntry) return;
    close(openEntry, false);
  }

  const candidateIds = new Set(ENHANCED_SELECT_IDS);
  if (typeof document.querySelectorAll === "function") {
    for (const node of document.querySelectorAll("select[id]")) {
      if (node?.id) candidateIds.add(node.id);
    }
  }
  for (const id of candidateIds) {
    let select = null;
    try {
      select = $(id);
    } catch {
      select = null;
    }
    if (select) enhanceSelect(id, select);
  }

  document.addEventListener("pointerdown", onDocumentPointerDown, true);
  document.addEventListener("focusin", onDocumentFocusIn);
  document.addEventListener("scroll", onAnyScroll, true);
  window.addEventListener("resize", onWindowResize);
  window.addEventListener("blur", onWindowBlur);
  window.visualViewport?.addEventListener?.("resize", onWindowResize);
  window.visualViewport?.addEventListener?.("scroll", onWindowResize);

  return {
    sync,
    syncAll: () => sync(),
    closeAll,
    getTrigger: id => entries.get(id)?.trigger || null,
    getListbox: id => entries.get(id)?.listbox || null,
    resolveFocus(node) {
      if (!node) return node;
      const entry = typeof node === "string" ? entries.get(node) : bySelect.get(node);
      return entry ? entry.trigger : node;
    },
    handleEscape(event) {
      if (!openEntry) return false;
      event?.preventDefault?.();
      clearTypeahead();
      close(openEntry, true);
      return true;
    },
    isOpen: id => (id ? Boolean(entries.get(id)?.open) : Boolean(openEntry)),
    dispose() {
      if (disposed) return;
      disposed = true;
      closeAll(false);
      document.removeEventListener("pointerdown", onDocumentPointerDown, true);
      document.removeEventListener("focusin", onDocumentFocusIn);
      document.removeEventListener("scroll", onAnyScroll, true);
      window.removeEventListener("resize", onWindowResize);
      window.removeEventListener("blur", onWindowBlur);
      window.visualViewport?.removeEventListener?.("resize", onWindowResize);
      window.visualViewport?.removeEventListener?.("scroll", onWindowResize);
      for (const entry of entries.values()) {
        entry.observer?.disconnect?.();
        entry.select.removeEventListener("change", entry.onSelectChange);
        if (entry.labelEl && entry.onLabelClick) {
          entry.labelEl.removeEventListener("click", entry.onLabelClick);
        }
        entry.select.classList.remove("custom-select-native");
        entry.select.tabIndex = 0;
        entry.select.removeAttribute("tabindex");
        entry.trigger.remove?.();
        entry.listbox.remove?.();
      }
      entries.clear();
    },
  };
}
