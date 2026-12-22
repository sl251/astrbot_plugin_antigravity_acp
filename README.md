<div align="center">
  <img src="logo.png" width="128" alt="AstrBot Antigravity ACP" />

  <h1>AstrBot Antigravity ACP</h1>

  <p>简体中文 · <a href="README_EN.md">English</a></p>

  <p>
    <strong>免反代 · 免 API Key · 官方 CLI 接入</strong><br />
    通过 ACP 协议，让 AstrBot 直接使用 Google Antigravity 中的 Gemini 模型。<br />
    支持深度思考、图片识别、MCP 工具调用，内置可视化管理面板，轻松管理模型、会话和账号额度。
  </p>

  <p>
    <a href="https://github.com/sl251/astrbot_plugin_antigravity_acp/releases/latest"><img src="https://img.shields.io/github/v/release/sl251/astrbot_plugin_antigravity_acp?label=Version&amp;color=3c96ca&amp;style=flat-square" alt="Latest Release" /></a>
    <img src="https://img.shields.io/badge/AstrBot-%3E%3D4.29.4%2C%3C4.31-f59e0b?style=flat-square" alt="AstrBot >=4.29.4,<4.31" />
    <img src="https://img.shields.io/badge/Python-3.11%2B-3b82f6?style=flat-square" alt="Python 3.11+" />
    <img src="https://img.shields.io/badge/Platform-Linux%20%7C%20macOS%20%7C%20Windows%20%7C%20Docker-64748b?style=flat-square" alt="Platform" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-16a34a?style=flat-square" alt="MIT License" /></a>
  </p>

  <p>
    <a href="#why-acp">为什么用 ACP</a> ·
    <a href="#features">核心特性</a> ·
    <a href="#quick-start">三步上手</a> ·
    <a href="#commands">管理员指令</a> ·
    <a href="#faq">常见问题</a> ·
    <a href="CHANGELOG.md">更新日志</a>
  </p>
</div>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/demo-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/demo-light.webp" />
    <img src="docs/assets/demo-light.webp" width="100%" alt="Antigravity ACP WebUI 动态演示：实时运行监控、单会话受控重建、账号额度与每日热力图、模型原位编辑、工具权限熔断" />
  </picture>
</p>

<sub>历史界面演示（v0.10.0）；实际设置和下拉框以当前版本为准。</sub>

---

<a id="why-acp"></a>
## 为什么走官方 CLI + ACP，而不做反代？

相比反代和直接调用非公开接口，本插件选择了更简单的接入方式：通过 ACP 协议与本机官方 `agy` 客户端通信，将 Antigravity 的模型能力接入 AstrBot。

整个过程无需 API Key 或第三方中转，账号认证由官方客户端负责，工具调用则交由 AstrBot 管理。

![ACP 架构图：用户经 AstrBot 和 ACP 插件连接官方 agy CLI，MCP 工具由宿主审批，CLI 高危工具默认拒绝](docs/assets/acp-architecture.svg)

| 支持的功能 | 设计边界 |
| :--- | :--- |
| 调用本机官方 `agy` 客户端，走标准 stdio / ACP 通信 | 使用当前登录账号，不提供号池或多号轮询 |
| 桥接 AstrBot 对话上下文、多模态图片与 MCP 技能工具 | 使用官方客户端，不提供破限或客户端伪造功能 |
| 提供 WebUI 设置向导、运行监控、额度查询与会话管理 | 登录凭证由官方客户端管理 |
| 独立会话目录、进程清理与工具防重放 | CLI 内置终端、写文件和浏览器操作保持禁用 |

## 账号风险与使用边界

Google 允许通过受支持的 ACP 接口接入第三方应用，账号仍可能被要求验证、限流、限制或停用。请阅读 [Google 官方条款](https://antigravity.google/terms) 和 [官方 FAQ](https://antigravity.google/docs/faq/)。建议仅用本人账号自用，遵守配额，不共享凭据，不高频调用或滥用自动化。遇到验证或限制提示请停止重试，在官方客户端核对账号状态。

**首次在 WebUI 创建或启用实例前，需阅读并主动确认风险说明。** 选择「稍后」可从页顶重新打开，已有实例仍可聊天。插件提供本地节流、明确受限后的自动重试拦截和脱敏诊断，无法保证账号不被限制或封禁。参见[使用与申诉诊断](docs/security-hygiene.md#账号风险限流与申诉诊断)及[社区反馈 #62](https://github.com/sl251/astrbot_plugin_antigravity_acp/issues/62)。

---

<a id="features"></a>
## ✨ 核心特性

- **官方 CLI 接入**：原生 stdio 直连 `agy acp`，支持思考强度调节（`default` / `low` / `medium` / `high` / `xhigh`，可用档位由模型决定）、用户直接发送图片的识别（Vision）与 MCP 工具调用；纯聊天走官方默认 Agent，保持常规额度倍率。 MCP 工具返回的图片走另一条链路，见下方[工具返图限制](#mcp-image-output)。
- **WebUI 管理面板**：对齐 AstrBot 4.x 设计风格、部署无需 Node.js；内置实时监控（会话池、复用率、缓存占比、Token 构成与耗时分布）、单会话脱敏诊断与受控重建（0 消耗且不删聊天历史）、官方额度窗口（支持 CLI ≥ 1.5.22 自动刷新及 60/120/300 秒间隔调整）、30/90/365 天本地用量热力图、模型原位编辑与一键复制脱敏诊断报告。
- **工具权限与会话隔离**：内置工具默认全部拒绝，外部工具经 MCP 交由 AstrBot 宿主审批；开启总闸后仅在 Linux CLI `1.5.17` / `1.5.18` / `1.6.0` 支持按需单次授权读取隔离工作区顶层 `.txt`（或独立开启实验性 `search_web`），终端、写文件与浏览器永久锁定拒绝。
- **稳定性与宿主兼容**：支持 `AstrBot >=4.29.4, <4.31`（含 4.30.0 生产实机验收），具备 429 熔断与候选归因、交付正文/工具后防重放拦截、超时迟到工具结果无工具收尾、上下文防误压缩与斜杠命令防劫持。

---

<a id="quick-start"></a>
## 🚀 三步快速上手

### 1. 安装官方 `agy` 客户端

在运行 AstrBot 的机器上以**同一个系统用户**安装 Google 官方命令行工具 `agy`（参考 [Google 官方文档](https://antigravity.google/docs/getting-started)），安装后在终端确认：

```bash
agy --version
agy acp --help
```

> 插件不会自动下载或更新 CLI；升级 CLI 后在面板点击「重新检测」或发送 `/agy doctor` 即可无消耗复检。Windows 需使用原生 `agy.exe`，不支持 `.cmd` / `.bat` 包装脚本。

### 2. 安装本插件

推荐在 AstrBot WebUI 插件管理页上传 [最新 Release](https://github.com/sl251/astrbot_plugin_antigravity_acp/releases/latest) 中的插件安装包（已剔除测试与文档资产）。也可以使用 [主分支源码 ZIP](https://github.com/sl251/astrbot_plugin_antigravity_acp/archive/refs/heads/main.zip)，或在 AstrBot 目录下克隆：

```bash
git clone --branch main https://github.com/sl251/astrbot_plugin_antigravity_acp.git data/plugins/astrbot_plugin_antigravity_acp
```

安装完成后重载或重启插件。

**升级到 [v0.16.0](CHANGELOG.md#01602026-12-21)** 可沿用现有配置。本版将设置页全部下拉框替换为页面内自绘控件、加固官方 AGY CLI 1.6.1 协议与权限拒绝防重试处理，并新增默认关闭的实验性跨重启 ACP 会话恢复（同时修复 AstrBot 4.30.x 流式终态早关导致检查点丢失的问题）。重载后发送 `/agy status` 核对版本。下拉框支持方向键、按键搜索选项、Enter 确认及 Escape 先关闭列表再关闭弹窗；底部空间不足时上翻，触发器滚出视口/弹窗或可用宽高不足 44px 时自动收起。原故障环境（Windows 高 DPI 的 Edge Canary 162 / AstrBot 4.30.5）仍待原生实机确认。想了解长对话为何重建，可在「运行监控」展开调用明细。需要核对某个模型的工具设置时，打开「工具权限 → 实例能力预览」。

### 3. 在 WebUI 完成登录与选模

打开 **AstrBot WebUI → 插件 → Antigravity ACP → 首次设置**（或由管理员私聊发送 `/agy setup`）：

1. **环境检测**：自动探测本机 `agy` 路径、版本与 ACP 握手能力（零额度消耗）。
2. **官方登录**：点击「开始官方登录」并在浏览器完成授权；手动回填时仅粘贴单行授权码（切勿发到公开群聊）。
3. **添加模型**：从账号实际可用目录挑选模型、思考档位与模式（纯聊天建议选 `chat` 避免工具 schema 占上下文），保存并设为全局默认即可开始对话。

#### 装完必看：3 项高频配置

| 场景 | 配置位置 | 说明 |
| :--- | :--- | :--- |
| **国内网络代理** | 插件 `proxy_mode=custom` + `proxy_url` | 仅注入给 `agy` 子进程（如 `http://127.0.0.1:7890`），不影响其他国内模型；Docker 内请填容器实际可达的代理地址；只有已配置且可解析时才使用 `host.docker.internal`。 |
| **开启工具 / 识图** | 插件 `enable_tools` / `enable_images`<br />+ 宿主模型勾选 `tool_use` / `image` | **两处均需开启**，然后重载插件；可按实例通过 `agy_tools_mode`（`chat` / `tools` / `inherit`）分流。 |
| **本地附图授权目录** | 插件 `media_roots` | 在支持本地路径的环境中，加入宿主落盘目录（Linux 容器通常为 `/AstrBot/data/temp`）后重载。原生 Windows 请用内嵌 PNG/JPEG 或可访问的图片链接。 |

启用工具后，可在 `eager_mcp_tools` 填入需要提前加载完整参数表的宿主工具名，或填 `*` 加载全部工具，然后重载插件。留空沿用 CLI 默认行为。选择性加载已在 AGY CLI 1.5.26 验证，仅影响工具声明的加载方式，不扩展权限或修改原始 schema。AGY CLI 1.6.1 已核验懒加载/直调 MCP 协议及权限拒绝空终态，但未专项验收其内置 `read_file`，不要据此扩大已验证版本范围。

如需延长会话复用时间或在重建时保留更多历史，请在 AstrBot 的 Antigravity ACP 插件配置中调整以下配置，保存后重载插件。

| 配置 | 允许范围 | 默认值 |
| :--- | :--- | :--- |
| 空闲会话回收时间（`idle_ttl`） | 30–86400 秒（最长 24 小时） | 600 秒 |
| 历史重放字节预算（`history_bytes`） | 4096–180224 字节（最大 176 KiB） | 160000 字节 |
| 历史图片保留窗口（`keep_recent_image_turns`） | 0–8 轮 | 2 轮 |

新聊天在池满时仍可回收空闲会话。查询模型优先使用 5 分钟内的握手结果。缓存失效且没有空位时，刷新可能返回 `BUSY`，已有聊天会话会保留。

`history_bytes` 按最终发送的 UTF-8 文本计量，包含命令转义、历史包装、图片标注和临时上下文。重建时优先保留当前输入和最近的完整历史轮次。必需内容单独超限时返回 `INPUT_LIMIT`。上限依据 AGY CLI 1.5.27 的实测选定，更大的测试请求出现了尾部输入丢失。实际可用上下文取决于 CLI 和所选模型，调大预算会增加重放耗时和模型输入量。

开启图片输入后，重建会话时会尝试回放最近 N 条历史用户消息里的本地或内嵌图片。纯文本用户消息也占一轮，工具结果附图按续轮规则处理。设为 `0` 时，历史图片仅保留哈希占位。插件不会重新下载历史链接。历史图片有独立的数量、字节和总超时预算，只在保留完整文本后还有余量容纳图片标注时才附上。同一会话中已校验且身份未变的历史图片在复用时可跳过重复解码，重建时会重新校验需要回放的图片。

> 官方 CLI 按白名单接收用户目录、PATH、临时目录、代理和 CA 路径等环境变量。登录、ACP 和额度查询还会保留对应平台的认证会话信息。使用带凭据的代理时，CLI 会收到完整的代理 URL。Docker 内的代理地址和 CA 路径必须在容器内可用。详见 [子进程环境隔离](docs/security-hygiene.md#cli-子进程环境隔离)。

### 可选：实验性跨重启会话恢复

`experimental_session_resume` 默认关闭（`false`），仅适用于受信任的单用户、单账号部署。已有持久实例身份、稳定会话身份及干净完成且历史、模型、工具和认证等条件一致的会话，才可能在重启、热重载、空闲回收或池容量淘汰后通过 `session/resume` 恢复；条件不符时仍冷重建，不等于永久记忆。

1. 在 AstrBot 的 Antigravity ACP 插件配置中找到「跨重启恢复会话（实验性，默认关闭）」，确认数据目录不会与其他账号或不受信任用户共用，再开启、保存并重载。
2. 固定会话、模型及档位，连续发送两条不含私人信息的测试文字；比较「运行监控」中的 `reused` 与 `replay_bytes`。正常重载插件或重启宿主后继续同一会话，核对是否仍为 `reused=true`、`replay_bytes=0`，以及能否回忆此前内容。真实对话会产生模型用量。
3. 若仍重建，先检查历史裁剪、实例和会话身份、认证、配置变更及目录权限。检查点在发包前必须可靠撤销；磁盘满、只读目录或锁失败可能使本轮报 `CLOSED` 并禁止自动重试。不要直接重放已可能产生副作用的请求。
4. 不再使用时关闭该项并重载，核对插件数据目录中的 `resume/` 恢复状态是否已清理。异常退出、目录权限或清理失败可能留下文件，应先停服再检查并处理残留。插件内官方登录切换会使旧状态失效；开启时不支持在插件外直接执行 `agy login` 换号，应先关闭、重载、停服并确认恢复目录已清理。

检查点有效期为 24 小时；恢复槽上限为每实例 `max(max_sessions × 4, 16)`，按 LRU 淘汰，索引有 16 MiB 字节预算。**这是索引预算，不是轨迹文件的总磁盘上限。** 保存前会清除已知 OAuth 认证文件，但 CLI 本地轨迹可能含聊天正文、图片、工具输出、日志及数据库；请将恢复目录作为私密数据保护。参见[配置说明](docs/api.md#实验性会话恢复配置)和[安全说明](docs/security-hygiene.md#实验性会话恢复的本地数据)。

历史验收：Linux Docker / AstrBot 4.30.4 / 官方 CLI 1.6.1 在真实 webchat 重启后命中恢复，一次样本为 `reused=true`、`replay_bytes=0`、`input_cached=20682`、`input_other=2548`。这不是所有模型或用户的缓存收益保证；原生 Windows/macOS 跨重启、真实多步工具交接跨重启及长期磁盘占用仍待验证。详见 [v0.16.0 历史验收](docs/testing.md#agy-161-协议与跨重启恢复验收123)。

---

<a id="commands"></a>
## 💬 管理员聊天指令

需 AstrBot 管理员身份，且插件在当前会话配置中已勾选启用：

| 指令 | 说明 |
| :--- | :--- |
| `/agy setup` · `/agy models` | 获取面板入口与已配置模型实例清单 |
| `/agy use <provider_id>` | 切换当前会话使用的 ACP 模型实例 |
| `/agy doctor` · `/agy status` | 无损环境/握手自检（0 消耗）与加载状态 |
| `/agy cost` | 近 24 小时缓存复用、Token 与会话池摘要（跨重载保留） |
| `/agy quota [refresh]` | 查询官方 CLI 账号额度（加 `refresh` 跳过 60s 缓存与冷却） |
| `/agy usage [30\|90\|365]` | 本地每日用量统计与最近 28 天文本热力图 |
| `/agy`, `/agy help` | 列出全部可用指令 |

---

<a id="faq"></a>
## 🛟 常见问题与排障

- **使用本插件会封号吗？触发 429 等于被封了吗？**<br />
  有账号限制风险，具体见上方风险提示和 [Issue #62](https://github.com/sl251/astrbot_plugin_antigravity_acp/issues/62)。`429` 通常与额度或频率限制有关，不等于封号；若出现明确的账号禁用或违规提示，请停止使用。
- **哪些操作不耗额度？**<br />
  面板内的「环境检测」「官方登录」「刷新目录」「`/agy doctor`」及「单会话受控重建」均**不发起模型生成、零消耗**；但 AstrBot 原生提供商列表里的「连通测试」会发一条真实问候消息并消耗少量额度。
- **账号额度数据从哪来？**<br />
  CLI ≥ 1.5.22 使用官方独立无生成子命令 `agy usage --json`，CLI 1.5.17～1.5.21 保留兼容旧版 `-p "/usage"` 查询。进入监控页时先检查 60 秒缓存按需刷新；在支持新版 `agy usage` 的 CLI 上，监控页默认开启页面可见时自动刷新（60/120/300 秒可调，默认 60 秒；离开页面或切换标签页后自动暂停），并在额度重置倒计时到期时自动触发一次刷新。目前仍为按需/页面可见时查询，不常驻后台轮询。
- **搜图成功后，回复却报 `TOOL_CONTEXT`？**<br />
  如果是 `meme_manager` 等插件在同一轮用完即移除工具，请升级至 `v0.10.3`。已完成的工具结果可以正常回填，被移除的工具不会再执行。其他原因见[续轮排障](docs/troubleshooting.md#tool_context-after-tool)。
- **触发 429 限流怎么排查？**<br />
  插件已自动过滤 AstrBot 4.29.4 / 4.30 已知失实本地能力声明，并对 Safe Mode 第 4 条规则做等义改写以消除已知伪 429。若开启「使用电脑能力 → 本机环境」后仍频繁 429，可暂切回「不允许任何环境」作临时对照排查（非通用修复）。

- **遇到 `REGION` 或账号验证提示**：`REGION` 停止本轮自动重试；未交付内容时宿主仍可能切换模型。账号级限制不会触发备用重放。各错误的短暂冷却与诊断口径见[账号风险与诊断](docs/security-hygiene.md#账号风险限流与申诉诊断)。
- **权限拒绝后返回空正文**：CLI 1.6.1 的已验证行为是拒绝后仍可返回空 `end_turn`，已知内置工具被拒且没有既往交付或工具副作用时，插件交付本地提示而不重放；其他权限拒绝归类为 `TOOL_PERMISSION` 并禁止自动重试（`no_retry`）。仅仍具备 fallback 资格的未交付、未执行工具、无副作用失败才可能由宿主显式 fallback。已输出正文、已交接工具、已记为工具使用、进入工具结果续轮或疑似已触发自动内置搜索（`auto_builtin_possible`）时禁止 fallback 重放（`no_fallback`）。
- **Windows 钥匙串登录后，切换账号仍显示旧额度**：成功快照按当前用户和配置目录缓存，最多保留 60 秒。若在插件外切换账号，手动刷新额度。[#105](https://github.com/sl251/astrbot_plugin_antigravity_acp/issues/105)
- **AstrBot 4.30.x 某个插件注入临时图文后每轮重建**：v0.15.4 会核对并恢复 `extra_user_content_parts` 临时标记；真实改写或无法可靠匹配时仍可能重建。见[会话复用排障](docs/troubleshooting.md#会话复用与历史重写)。

<details>
<summary><strong>展开更多具体报错排障（图片目录 / 工具超时 / 历史重写 / 工具看图 / 斜杠劫持 / QQ 私聊指令）</strong></summary>

- **带图消息报 `IMAGE_PATH`** 时，先看「环境与认证」里的平台提示。原生 Windows 设置 `media_roots` 也无法启用本地路径。Linux 容器请检查实际落盘目录和授权范围（[#50](https://github.com/sl251/astrbot_plugin_antigravity_acp/issues/50)）。
- **某个模型用不了工具** 时，在「工具权限 → 实例能力预览」选择该实例。下方的全局策略适用于所有允许工具的实例。显示「需同步」时先核对模型配置。关闭联网搜索后，CLI 仍可能在插件观察到调用前发出请求（[#100](https://github.com/sl251/astrbot_plugin_antigravity_acp/issues/100)）。
- **复用率偏低** 时，在「运行监控」查看 `history_relation`（历史关系）、重建原因及 `reused`，展开调用明细核对 `replay_bytes` 与 `input_cached`。会话复用率不是上游 Token 缓存命中率。宿主轮数裁剪（`history_host_trim`）或摘要替换均可能触发重建；放大 `history_bytes` 仅调整插件自身的出站文本预算（包括冷重放），不会消除真实历史变化。核对宿主 `max_turns` / `trim_turns` 和摘要设置，见[历史裁剪排障](docs/troubleshooting.md#频繁出现-history_host_trim)。
- **主动消息或带图投影导致重建**：#115 起，在前缀一致且无其他重建原因的普通用户轮，可桥接宿主追加的最多 8 条、正文共 16 KiB UTF-8 的纯文本助手消息；工具字段、非纯文本或超预算仍需重建。#121 提供可信宿主扩展的可选 `agy_persisted_user` 对齐接口，不改变实际出站图文及工具续轮限制，开发者见[持久化副本契约](docs/architecture.md#当前用户消息的持久化副本)。
- **工具耗时久后报 `TOOL_STALE` / `TOOL_TIMEOUT`**：确认版本 ≥ `v0.8.6`。满足同运行与历史前缀校验的迟到结果将重建一次无工具总结，禁止重复执行工具。详见[宿主工具执行超时后的回填](docs/troubleshooting.md#宿主工具执行超时后的回填)。
- **同一会话连续出现 `history_rewrite`**：确认版本 ≥ `v0.8.2` 并检查续聊轮是否 `reused=true`；真实历史编辑仍会触发重建。详见[会话复用与历史重写](docs/troubleshooting.md#会话复用与历史重写)。
- <a id="mcp-image-output"></a>**工具回看图片报 `TOOL_HISTORY`，或模型看不到 MCP 工具返回的图片**：从 `v0.9.0` 起，插件支持 `assistant / tool / user(图片)` 续轮校验及 MCP 图片回传。CLI 可能将工具返图保存为本地文件。这些文件仍受原生读取权限限制，模型可能无法看到图片。用户直接发图走独立链路。v0.15.1 起兼容 AstrBot 4.30 的合法拼图或缩放预览标签，图片和原工具结果仍须匹配。[#103](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/103) · [#78](https://github.com/sl251/astrbot_plugin_antigravity_acp/issues/78)
- **回复被 `/learn`、`/plan` 等指令块劫持或死循环**：升级至 `v0.9.3+`，已对历史 JSON 包装体转义 `/` 并隔离纯文本命中的注册命令（已知边界见 [`CHANGELOG 0.9.3`](CHANGELOG.md#0932026-11-30)）。
- **QQ 私聊发送 `/agy cost` 被当成普通聊天**：请在该会话实际使用的 AstrBot 配置「可用插件」中勾选 `astrbot_plugin_antigravity_acp` 并保存后再试。

</details>

> 💡 **遇到疑难报错或想参与二开？**<br />
> 在 WebUI「环境与认证 → 高级诊断」点击**复制脱敏诊断报告**（自动脱敏，提交前仍需检查私人内容和环境标识，勿附授权码、凭据或原始私人日志），随 [Bug 模板](.github/ISSUE_TEMPLATE/bug_report.yml) 提交；或者直接把本仓库与诊断报告丢给你的 AI 助手并让它先读 [`AGENTS.md`](AGENTS.md)，它就能按排障索引定位问题，然后烧你的 token 帮我修插件（目移）。

---

## 📚 相关文档与协议

- **开发者与排障文档**：[`AGENTS.md`](AGENTS.md) · [`更新日志`](CHANGELOG.md) · [`架构说明`](docs/architecture.md) · [`WebUI 接口`](docs/api.md) · [`排障索引`](docs/troubleshooting.md#故障定位索引) · [`兼容登记`](docs/compatibility.md)
- **灵感来源**：感谢 L 站大佬的 `dsh-antigravity-acp` 插件提供的思路。
- **开源协议**：MIT License，详见 [`LICENSE`](LICENSE) 与 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
- **免责声明**：本项目是独立开发的协议适配插件，与 Google 官方无关。使用时请遵守 Google Antigravity 官方服务条款。
