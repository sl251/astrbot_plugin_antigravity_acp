export function mountTheme({window, document, $}) {
  let themeMode = "auto", nextManualTheme = "dark";
  const themeKey = "agy-acp.setup.theme";
  try { const saved = window.localStorage?.getItem(themeKey); if (["auto", "light", "dark"].includes(saved)) themeMode = saved; } catch {}

  function applyTheme() {
    const root = document.documentElement;
    if (!root) return;
    // 手动模式写入 data-theme-mode；data-theme 保留给宿主主题同步
    root.dataset.themeMode = themeMode;
    if (themeMode === "light" || themeMode === "dark") {
      nextManualTheme = themeMode === "dark" ? "light" : "dark";
    }
    const labels = {auto: "主题：自动", light: "主题：浅色", dark: "主题：深色"};
    const btn = $("theme-toggle");
    if (btn) btn.textContent = labels[themeMode];
  }

  function cycleTheme() {
    themeMode = themeMode === "auto" ? nextManualTheme : "auto";
    try { window.localStorage?.setItem(themeKey, themeMode); } catch {}
    applyTheme();
  }

  $("theme-toggle").onclick = cycleTheme;
  applyTheme();

  return {applyTheme};
}
