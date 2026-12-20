import {t} from "./i18n.js";
import {toolsModeLabels} from "./formatters.js";

function instanceState(provider) {
  if (provider.enabled === false) return t("已停用");
  if (provider.runtime_active === false) return t("实例未加载");
  if (provider.config_drifted) return t("需同步");
  if (provider.enabled !== true || provider.runtime_active !== true || provider.config_drifted !== false) {
    return t("状态未知");
  }
  return "";
}

// Only project loaded settings. Neither an unsaved draft nor a saved policy
// pending reload can tell us which tools AstrBot will offer on the next turn.
function previewValues(provider, setup, blocked, isToolReloadRequired) {
  const policy = setup.tool_policy;
  const unknown = t("未知");
  const off = t("关闭");
  const mode = provider.tools_mode;
  const master = policy?.enable_tools;
  const modalities = Array.isArray(provider.modalities) ? provider.modalities : [];
  const toolsOff = mode === "chat" || master === false;
  const toolsKnown = master === true && setup.global_enable_tools === true
    && ["inherit", "tools"].includes(mode) && provider.effective_tools === true
    && modalities.includes("tool_use");

  function toolStatus(id, allowed) {
    if (blocked) return unknown;
    if (toolsOff) return off;
    if (!toolsKnown || !Array.isArray(policy?.tools)) return unknown;
    const row = policy.tools.find(tool => tool.id === id);
    if (!row || typeof row.effective !== "boolean") return unknown;
    if (row.capability === "unverified") return t("未验证");
    if (row.capability === "unsupported") return t("暂不支持");
    if (!["supported", "experimental"].includes(row.capability)) return unknown;
    const current = row.effective ? t(allowed) : off;
    return isToolReloadRequired(row, policy) ? t("{0}（待重载）", [current]) : current;
  }

  const image = blocked ? unknown : setup.global_enable_images === false ? off
    : setup.global_enable_images === true && modalities.includes("image") ? t("已启用") : unknown;
  return [
    [t("图片输入"), image],
    [t("AstrBot MCP 工具"), toolStatus("astrbot_mcp", "取决于宿主")],
    [t("CLI 联网搜索"), toolStatus("search_web", "允许")],
    [t("CLI 文本读取"), toolStatus("read_file", "单次允许")],
  ];
}

export function mountToolPreview({Option, dom: {$, kvItem, syncSelects}, store, isToolReloadRequired}) {
  const select = $("tool-preview-instance");
  const list = $("tool-preview-capabilities");
  let pinned = "", optionsSig = "", valuesSig = "";

  function render() {
    const setup = store.setup;
    const rows = (setup?.providers || []).filter(p => typeof p?.id === "string" && p.id);
    const selected = rows.find(p => p.id === pinned);
    if (!selected) pinned = "";
    const current = selected || rows.find(p => p.is_default) || rows.find(p => p.enabled) || rows[0];
    const options = rows.map(p => [p.model && p.model !== p.id ? p.model + " · " + p.id : p.id, p.id]);
    if (!options.length) options.push([t(setup?.providers ? "尚未添加模型" : "状态未知"), ""]);
    // Polls must not reset an open picker or repeatedly announce unchanged values.
    const nextOptions = JSON.stringify(options);
    if (optionsSig !== nextOptions) {
      select.replaceChildren(...options.map(([name, id]) => new Option(name, id)));
      optionsSig = nextOptions;
    }
    select.disabled = !current;
    if (select.value !== (current?.id || "")) select.value = current?.id || "";
    syncSelects?.("tool-preview-instance");
    const state = current && instanceState(current);
    const values = current ? previewValues(current, setup, state, isToolReloadRequired) : [];
    const mode = current?.tools_mode;
    const modeText = current && (Object.hasOwn(toolsModeLabels, mode) ? t(toolsModeLabels[mode]) : t("模式未知"));
    const nextValues = JSON.stringify([current?.id, modeText, state, values]);
    if (nextValues === valuesSig) return;
    valuesSig = nextValues;
    $("tool-preview-mode").textContent = [modeText, state].filter(Boolean).join(" · ");
    list.hidden = !current;
    list.replaceChildren(...values.map(([label, value]) => kvItem(label, value)));
  }

  select.onchange = () => {
    pinned = select.value;
    render();
  };
  return render;
}
