# 测试、验收与交付规范

从[故障定位索引](troubleshooting.md#故障定位索引) 找测试。以下命令在仓库根目录执行。Python 3.11+，[CI](../.github/workflows/test.yml) 使用 Ubuntu / Windows × Python 3.11 / 3.12、Node 22；[AstrBot 替身](../tests/astrbot_stub.py) 和 [CLI 夹具](../tests/fake_cli.py) 无需登录。

## 开发流程

1. 写清任务范围、基线 SHA、复现与验收条件。先看 Issue 正文和评论，保护原有改动，避免无关重构。历史描述需用源码核对。并行 Agent 各用独立分支或 worktree，约定模块与文件归属、接口依赖及集成顺序。
2. 用合成输入固定失败阶段，保留改动前证据；行为修复加必要回归，保持认证、权限、隔离和防重放断言。先跑定向测试，确认加载了预期用例。CLI 探测、缺失或降级路径的离线测试须把 `PATH`、`HOME`/`Path.home()`、`LOCALAPPDATA` 等默认查找目录显式隔离到临时空目录；仅 mock `shutil.which` 时底层 `stat` 探针仍会命中宿主机真实 CLI。
3. 行为变更再做全量离线检查。文档专项执行下方文档检查，按需要选择少量验证，通常无需全量回归或实机重测。
4. 交付写明改动、依据、基线/交付 SHA、命令和结果、未知项、回滚方式。离线、CI、真实 CLI、宿主实机和生产分别记录。维护者补做实机后，在关联 PR 或当前证据索引更新日期、部署 SHA、环境、步骤及实际结果，缺项标未知。
5. 高风险或指定任务须另附独立 Agent 审读，经维护者验收后方可合并，作者自审不能代替。

内部 Agent 调度 Issue 用于分工和收口，维护者可主动终止低优先级任务。外部反馈单独保留复现、影响与处理结论。关闭原因和验收证据分别记录，历史清单无需全部实现。见[计划状态](plan-status.md)。

## 定向回归

按任务选一行。前端改动加 `node --check views/setup/app.js` 和 `node --test tests/setup.test.mjs`。

| 任务 | 仓库根目录命令 |
| --- | --- |
| #36 模型、路由、配置漂移和迁移 | `python -m unittest tests.test_onboarding tests.test_routing tests.test_main_init -v` |
| #38 / #41 原生权限、共享预算、无 MCP、聊天指令 | `python -m unittest tests.test_issue38_permissions tests.test_issue41_readonly_builtins tests.test_mcp_permissions tests.test_permission_attribution tests.test_commands -v` |
| #91 / #93 / #94 宿主工具直调与懒加载、提前加载配置、额度重置字段 | `python -m unittest tests.test_mcp_permissions tests.test_auth_config tests.test_issue38_quota -v` |
| #13 / #77 原始与模型 schema、正则与方言 | `python -m unittest tests.test_tool_schemas tests.test_issue77_schema_compat -v` |
| #38 / #43 额度刷新、每日用量和明细恢复 | `python -m unittest tests.test_issue38_quota tests.test_issue38_daily tests.test_onboarding tests.test_monitoring tests.test_telemetry tests.test_turn_history -v` |
| #45 超时回填、收尾、防重放 | `python -m unittest tests.test_tool_pipeline tests.test_host_replay tests.test_b06_side_effects -v` |
| #33 会话和持久历史 | `python -m unittest tests.test_tools_mode tests.test_tool_pipeline tests.test_sessions -v` |
| #14 / #19 告警与定点 system 兼容 | `python -m unittest tests.test_system_prompt tests.test_safe_mode_rule tests.test_content_429 tests.test_notices tests.test_failure_guard -v` |
| #24 / #32 / #95 当前图片与历史回放 | `python -m unittest tests.test_prompt_images tests.test_media tests.test_b07_b08_regressions tests.test_recent_images_and_offload_read -v` |
| #101 模型目录、上下文预算、历史图片与监控 | `python -m unittest tests.test_catalog_pool tests.test_sessions tests.test_recent_images_and_offload_read tests.test_monitoring tests.test_turn_history -v` |
| AstrBot 日志与插件市场分发 | `python -m unittest tests.test_acp tests.test_issue38_quota tests.test_release_hygiene -v` |
| CLI、登录与无生成检测 | `python -m unittest tests.test_acp tests.test_child_env tests.test_process_hardening tests.test_auth_config tests.test_login tests.test_diagnostics tests.test_onboarding tests.test_issue38_quota -v` |
| #98 架构分层边界、状态所有权与单轮清理契约 | `python -m unittest tests.test_architecture_boundaries tests.test_state_ownership tests.test_turn_boundaries -v` |
| #123 AGY 1.6.1 协议与实验性跨重启会话恢复 | `python -m unittest tests.test_agy_161_protocol tests.test_session_resume tests.test_sessions tests.test_tool_pipeline tests.test_onboarding tests.test_paths -v` |

改动运行时日志或导入时，在未加载宿主依赖的环境运行 `python -S -m agy_provider.probe --help` 和 `python -S -c "import agy_provider.mcp_bridge"`，检查预检命令入口和 relay 模块能否独立导入。

### 宿主源码离线检查

CI 独立运行 `python -m tests.host_runner_contract`，将 `AGY_HOST_RUNNER_SOURCE` 指向 [AstrBot v4.29.4 固定提交](https://github.com/AstrBotDevs/AstrBot/tree/61335414433db721b3f7ecc93f90deafe0a59d78) 的 `astrbot/core/agent/runners/tool_loop_agent_runner.py`。本地可以用同一命令；缺文件、源码不匹配、关键用例未运行或有跳过均失败。用例加载真实 fallback、部分 Provider 调用方法和 `step_until_done`，覆盖正文或工具交接后拒绝重放、正常 fallback、混合工具 schema、迟到回填及步数耗尽。宿主 I/O、CLI、模型和工具执行由夹具提供。

普通全量或 #45 定向回归仍可离线运行；`test_host_replay`、`test_tool_pipeline` 和 `test_b06_side_effects` 均读取 `AGY_HOST_RUNNER_SOURCE`，缺失时使用替身或跳过对应的真实源码用例（B06 仍可使用历史 `evidence/astrbot-v4.29.4` 路径）。

路由契约测试读取 `AGY_HOST_MANAGER_SOURCE` 指定的 4.29.4 原版 `manager.py`。检查 4.30.0-beta.2 或 4.30.0 正式版时，将 `AGY_HOST_430_RUNNER_SOURCE` 和 `AGY_HOST_430_MANAGER_SOURCE` 分别指向同一版本的 runner 和 manager，再运行 `python -m unittest tests.test_host_replay tests.test_routing -v`。依赖这些源码的用例在缺少源码时可跳过。CLI 与模型由离线夹具模拟。

CI 另行检出 [AstrBot 4.30.0 正式版](https://github.com/AstrBotDevs/AstrBot/tree/b6dfe22bc16042b224f9ca7ea953f822ac949340) 的 runner、manager 和三份模板源码。运行 `python -m tests.host_runner_contract --astrbot-430 <AstrBot 源码根目录>` 可在本地执行同样的五项强制检查。文件缺失、SHA-256 不匹配、遗漏或跳过用例均会失败。

4.30.0 正式版另有 `python -m unittest tests.test_astrbot_430_contract -v`，覆盖图片结果索引、压缩 Provider 的无工具边界与会话身份。将 `AGY_HOST_430_RELEASE_RUNNER_SOURCE` 指向官方 `b6dfe22` checkout 下的 `astrbot/core/agent/runners/tool_loop_agent_runner.py`，runner 签名和真实模板检查会从同一源码树取材。未设置时该源码用例跳过。[正式版契约测试](../tests/test_astrbot_430_contract.py)

v0.9.5 发布前已在 Linux 宿主实机完成宿主契约复核：宿主 Python 3.13.5 与 AstrBot 4.29.4 容器（Python 3.12.13）各自注入官方 4.29.4 runner/manager 与 v4.30.0-beta.2 runner/manager 源码，全量记录为 428 项（其中记载 11 项 Windows 专属跳过；原始计数未独立核对），`test_b06_side_effects` 4/4（含 #32 配对副作用用例）、`test_host_replay` + `test_routing` 20 项无跳过，会话/工具回填/诊断/故障守卫交叉回归 87 项通过。4.30 阶段适配证据与退役条件见 [兼容登记](compatibility.md)。

v0.9.6 发布前，PR #67 完成 Windows 本地全量回归（Python 3.11：413 通过、29 跳过；3.12 注入宿主源码：422 通过、20 跳过）、Node 55 项、字节编译/JS 语法/`git diff --check` 与全仓敏感扫描，CI Ubuntu/Windows × Python 3.11/3.12 四组全绿；注入 AstrBot 4.29.4（`6133541`）与 4.30.0-beta.2（`6ee16ac`）runner/manager 源码的 52 项路由、fallback 和工具回归通过。真实官方 CLI 静默更新失权、容器卷/ACL/noexec、真实 Google 刷新或代理断流、真实 iframe 与生产部署未验收。

#### v0.10.0 发布证据

发布提交为 `5a290e1`。

- **CI 与离线回归**。审计专项五个 PR 的 CI 全绿，回归矩阵为 Ubuntu / Windows × Python 3.11 / 3.12、Node 22，另有固定 4.29.4 runner 门禁 8/8。Windows 11（Python 3.11 / 3.12）与 Linux（Python 3.13.5）全量离线回归规模为 Python 413–465 项、Node 55–79 项。注入 4.29.4（`6133541`）、4.30.0-beta.2（`6ee16ac`）和 4.30.0 正式版（`b6dfe22`）runner/manager 的定向回归通过。[发行记录](../CHANGELOG.md#01002026-12-02)、[CI 工作流](../.github/workflows/test.yml)
- **4.30.0 staging 冒烟**。2026-12-02 在 Linux 容器使用官方 4.30.0 镜像（Python 3.12.16）与生产数据副本，插件加载和 `host_compat` 安装成功，默认 `agy_acp` Provider 完成 `initialize` 和 `session/new` 检测（`passed`，官方 CLI 1.5.22，缓存 5 个模型），WebUI 和消息发送通过。[发行记录](../CHANGELOG.md#01002026-12-02)
- **4.30.0 生产实机**。同日生产宿主升级至官方 4.30.0 镜像（Python 3.12.16），部署插件 0.10.0，旧插件目录整包备份。插件加载、`host_compat` 安装、CLI 1.5.22 检测 `passed`，获 5 个模型。WebUI 和消息发送由维护者实机验收通过。[状态索引](plan-status.md#近期已实现及证据范围)、[兼容登记](compatibility.md#仍需关注的验证边界)
- **未验证**。真实 iframe 完整交互矩阵、QQ 端到端工具链、Windows/macOS 实机、长期高并发与生产延迟。

## 全量离线回归

```sh
python -m unittest discover -s tests -v
node --check views/setup/app.js
node --test tests/setup.test.mjs
python -m compileall -q main.py agy_provider tests
python tools/check_sensitive.py
git diff --check
```

报告退出码、成功/失败和跳过数及原因。`unittest` 的 `Ran` 含跳过，Node 的 `tests` 含非 pass 项。导入报错或 0 项测试需要单独定位。

不以重跑直到偶然全绿掩盖不稳定，不把 Windows 上的跳过计为 Linux 已验。缺失 usage、退出码和未观测计数均填未知，不得填成 0 或成功。依赖宿主 logger 的运行模块即使通过替身测试，也不可宣称脱离 AstrBot 独立导入。

## 文档专项检查

- 用 `git status --short`、`git diff --name-only` 核对范围，确认没有 ACP、认证、Provider、WebUI 或配置行为修改，用 `git diff --check` 检查空白。
- 核对相对文件/目录、GitHub 标题锚点、代码围栏、README 分区和表格渲染。测试命令对应实际模块、脚本及可选依赖；远程未检查项单列。
- 对照源码入口核验描述、注册端点和安全边界。[metadata.yaml](../metadata.yaml) 是版本入口，[_version.py](../agy_provider/_version.py) 的运行标识由 [test_release_hygiene.py](../tests/test_release_hygiene.py) 核对。历史证据注明范围，更新验收状态时保留已有记录。

## 实机验收

| 层级 | 记录内容 |
| --- | --- |
| 离线与 CI | 分列本地环境/命令、CI run 与提交/矩阵，各自记录跳过 |
| 官方 CLI 无生成 | 同一服务用户、CLI 版本、阶段、握手/会话/目录。额度另记冷缓存、并发合并、过期/手动、登录切换及真实查询数 |
| 官方 CLI 工具调用 | 在隔离 ACP 会话使用无副作用的合成 MCP 工具，固定 CLI 版本、模型及工具清单。切换提前加载配置作对照，记录实际调用形式、授权结果、工具交接与终态 |
| 宿主实机 | AstrBot 版本、部署 SHA 和步骤。真实生成用短文本，工具用无副作用 echo，记录 prompt、工具执行及 fallback 次数，确认正常回填后继续原 prompt。覆盖拒绝、取消、超时、重复/过期/跨会话和已输出后失败不重放 |
| WebUI | 原生 iframe 核对 360px 窄屏、主题、键盘/读屏、长 URL/模型名、复制及失败降级、重复点击、迟到轮询及操作终态、nonce 过期、登录归属和保存部分成功。验证 `monitor/status` 拒绝匿名/非管理员/API Key 请求、管理员成功、`no-store`、隐私白名单及不启动模型请求 |
| 认证与跨平台 | 分平台核对 Windows 权限/链接、macOS 钥匙串和 Linux 文件/keyring，并验刷新、并发刷新与长期运行。`minimal`、真实压缩事件及 Windows 桥的实机结果分别记录，不可互相替代 |
| 生产 | 同样记录版本、部署、观察路径及结果，仅覆盖实际执行的场景。完整重启要核对持久统计连续、各轮只计一次、会话池如实重建 |

真实生成、工具和部署仅在授权范围内执行。无生成检查不得发送模型 prompt。使用 [计划状态](plan-status.md) 查既有证据范围。

### v0.10.3 工具续轮验收（#80）

- **离线**：Windows / Python 3.12 全量发现 532 项，499 通过、33 跳过。模拟 CLI 覆盖结果正常续接、已移除工具的排队与后续调用被拒，以及工具新增、重新加入和契约变化被拒。
- **CI**：[PR #81 回归](https://github.com/sl251/astrbot_plugin_antigravity_acp/actions/runs/47123197439) 的 Ubuntu、Windows × Python 3.11、3.12 和 AstrBot 4.29.4 runner 契约检查通过。
- **真实 CLI 与宿主环境**：2026-12-03，Linux AstrBot 4.29.4 容器、Python 3.12.13、官方 AGY CLI 1.5.23。以 `e53f3d3` 的 Provider 与真实 AstrBot `ToolSet` 做隔离测试：模型调用无副作用的 echo 工具；回填前从同一轮移除该工具；模型在续轮正确返回只存在于工具结果中的校验值。未替换生产插件，未测试 `meme_manager` 与 QQ 端到端流程；撤掉后不能再调用的负向用例由离线测试覆盖。

### v0.11.1 官方额度查询与自动刷新验收

- **官方 CLI 隔离实测（2026-12-05，Linux AstrBot 容器，官方 CLI `1.5.25`）**：串行低频实测 `agy usage --json`（5921 ms / 6159 ms）、`agy usage --output-format json`（5940 ms）与 `agy -p "/usage" --output-format json`（5922 ms / 6624 ms），5 次均退出码 `0`、`num_turns=0`、五项 token 全为 `0`、未观测到 429 提示；临时空白 `HOME` 下未登录退出码 `1`（stderr 提示 `Please sign in ...`），未知参数退出码 `2`（stderr 含 `flags provided but not defined:`），未修改生产配置或插件。
- **离线回归（Windows / Python 3.12.10 / Node 24.11.1）**：`tools/check_sensitive.py`、`compileall`、`node --check`、Node 前端测试、Python `unittest` 与 `git diff --check` 全绿；[tests/fixtures/issue38/quota_usage_v1522_sample.json](../tests/fixtures/issue38/quota_usage_v1522_sample.json) 为按实测结构脱敏投影的合成夹具。
- **浏览器预览验收**：通过本地静态预览台挂载真实 `views/setup/` 与可控 mock bridge，验证控制台零报错、50 个资源全部 200、`official_fresh`（浅/深色、中英文、60s/120s/300s 切换、开关启停、手动刷新保留卡片）、`stale_timeout`、`unauth`、`legacy`、`unknown_fields` 及 `360px` 窄屏无溢出/重叠（代表性截图见 [quota-auto-refresh.png](assets/quota-auto-refresh.png)）。
- **未验证边界**：CLI `1.5.17`～`1.5.21` 旧版本命令路径实机运行、真实 AstrBot iframe 宿主多标签长时运行、CI 矩阵与生产部署。

### v0.12.0 CLI 子进程环境隔离验收

- **审查与发布（2026-12-05）**。PR #87 经 Codex `gpt-6.2-sol/high` 独立审查并修复 5 项（1 中、4 低），审查修复提交为 `1fcb3b6`，合并提交为 `0d7d186`。发版提交 `9cfd907` 同步 `metadata.yaml`、`agy_provider/_version.py` 和 `CHANGELOG.md` 至 0.12.0，标签为 `v0.12.0`。[发行记录](../CHANGELOG.md#01202026-12-05)
- **CI**。PR #87 的 `1fcb3b6` 在 Ubuntu/Windows × Python 3.11/3.12 矩阵、macOS 合成测试与 `--network=none` Docker 专项均通过。macOS 与断网容器专项使用合成 CLI 与 relay 夹具。[CI 工作流](../.github/workflows/test.yml)
- **本地离线回归**。合并后 `python3 -W error::ResourceWarning -m unittest discover -s tests` 共 562 项，538 通过、24 跳过。`node --test tests/setup.test.mjs` 通过 96/96 项，`compileall`、`python tools/check_sensitive.py` 和 `git diff --check` 均通过。
- **宿主 staging（2026-12-05，Linux，AstrBot 4.30.0 / Python 3.12.16，`astrbot` 容器）**。容器内 staging 回归运行 562 项，结果为 OK，通过和跳过明细未记录。
- **生产实机（同日，同宿主）**。替换插件目录前将 0.11.1 备份到宿主备份目录。部署 0.12.0 后，插件加载、`host_compat` 安装和 `agy_acp` 注册均成功，`GET setup/status` 与 `GET monitor/quota` 均返回 200。webchat 验收客户端用自签 JWT 接入 `/api/v1/unified-chat/ws`，经 AstrBot 和官方 CLI 收到真实回复，单轮 TTFT 7.34 s、全程 8.52 s。
- **未验证边界**。Windows/macOS 实机（Windows Job Object 与 `taskkill`、macOS 钥匙串）、企业认证代理与自签 CA、`--network=none` Docker 生产方式、生产 QQ 端到端工具链及长期高并发。真实 iframe 完整交互矩阵和生产延迟分布仍待验证。

### v0.13.0 宿主工具与额度回归

- **官方 CLI 实测（2026-12-09）**。在 Linux AstrBot 容器内，以 AGY CLI 1.5.26 和两个合成工具做隔离 ACP 对照。标记后的工具走直接调用，未标记的工具走 `call_mcp_tool`。完整工具桥复验使用候选提交 `6bfd934`，同一轮完成两种调用与结果回填，授权拒绝为零。CLI 将 `Arguments: null` 转发为 `arguments: null`，桥交付的参数为 `{}`。本次实测范围为 CLI 和插件工具桥，宿主工具执行使用合成回填。[#91](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/91) · [#93](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/93)
- **离线与 CI**。已检查工具权限、中英文配置及 `reset_time` 缺省的额度样本。发布提交 `0bff229` 的主分支完整回归、标签发布工作流和下载包 SHA-256 校验均通过。[#94](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/94) · [main CI](https://github.com/sl251/astrbot_plugin_antigravity_acp/actions/runs/48249343968) · [发布 CI](https://github.com/sl251/astrbot_plugin_antigravity_acp/actions/runs/48249629615) · [v0.13.0 Release](https://github.com/sl251/astrbot_plugin_antigravity_acp/releases/tag/v0.13.0)

### v0.13.1 日志兼容验收

- 模型档位告警与额度诊断使用 AstrBot 日志接口。已用宿主替身验证日志来源，并检查独立预检与 MCP relay 的导入。发布提交 `b807668` 的主分支回归、发布工作流和下载包 SHA-256 校验均通过。[main CI](https://github.com/sl251/astrbot_plugin_antigravity_acp/actions/runs/48301560250) · [发布 CI](https://github.com/sl251/astrbot_plugin_antigravity_acp/actions/runs/48302511781)

### v0.14.0 历史图片回放验收

- **官方 CLI 实测（2026-12-09）**。在 Linux AstrBot 容器用官方 CLI 1.5.27 和候选提交 `ac2b86f` 验证历史图片重建回放。一次生成附带一张仅存在于宿主历史中的合成图片，无历史裁剪。Gemini 4 Hydrogen 正确读出了仅在图中的校验码。发布收尾沿用该历史图片实现。
- **权限边界**。以同版官方 CLI 在空白隔离目录核对 ACP v1 握手，无生成请求。已验证的协议能力与贡献者实测记录未提供可验证的 MCP 图片到落盘文件关联，本版维持默认拒绝。定向回归覆盖 MCP 单次授权、内嵌返图、文件读取拒绝、扫描错误隔离和关闭时清理。[PR #95](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/95)

### #98 核心架构与模块边界重构验收（PR #99）

- **范围与基线**：基于 `0e39afc`（v0.14.0），在不改变版本号、配置或对外契约的前提下分批拆分 `tool_schema.py`、`tool_snapshot.py`、`session_policy.py`、`host_registry.py`、`turn_runner.py`、`host_turn.py`，收敛 `ToolBroker` 权限账本并消除循环懒导入；新增架构边界、状态所有权与单轮关闭契约回归，后续含诊断字面量修复提交 `b6e6ff1`。[#98](https://github.com/sl251/astrbot_plugin_antigravity_acp/issues/98) · [PR #99](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/99)
- **离线与 CI**：Windows（Python 3.12.10）`1a5264a` 全量 610 项全绿（577 通过、33 跳过，`-W error::ResourceWarning` 零告警），Node `97/97` 通过；PR #99 最新代码提交 `b6e6ff1` 的 Ubuntu/Windows × Python 3.11/3.12、macOS 隔离、断网 Docker 专项及固定 4.29.4 runner 契约（14/14）全部通过。
- **Linux 容器与真实 CLI 实机（2026-12-10，Linux AstrBot 容器，提交 `1a5264a`）**：容器（Python 3.12.13）离线全量 610 项全绿（585 通过、25 跳过）；注入 AstrBot `4.30.0` `tool_loop_agent_runner.py` 运行 `tests.test_host_replay` 8 通过（2 项 4.29.4 用例跳过），`install_host_compat`/`uninstall_host_compat` 验证通过。使用官方原生 CLI（CLI `1.5.27`，模型 `gemini-4-hydrogen`）完成隔离实测：`probe` 通过（5 个模型）、两轮对话复用（第 1 轮 `reused=False`、第 2 轮 `reused=True`）及 MCP 工具桥单次授权交接回填闭环（`tool_calls=1`、`status=ok`）。
- **最终只读架构审核（`gpt-6.2-sol` `xhigh`，范围 `0e39afc..b6e6ff1`）**：结论为“可合并”，0 项阻断性回归或安全/并发缺陷；非阻断记录：`tests/test_architecture_boundaries.py` 中 `HOST_ADAPTER_MODULES` 暂未列入 `routing` 与 `session_admin`（目标范围内无对应反向导入，保留为后续维护守卫补充项）。
- **未验证边界**：`b6e6ff1` 与纯文档收尾提交未重复触发真实 CLI 实机；Windows/macOS 实机 CLI、真实 WebUI iframe 交互、高并发长工具生产流量与多轮图片/超时回填真机流量未实机覆盖。

### v0.15.0 长对话与会话诊断验收

2026-12-12 在 [PR #102](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/102) 的 `83e5865` 上验收。合并提交 `8ab41f9` 的文件树与验收提交一致。候选包仍显示 `0.14.0`，正式版单独更新版本标识与文档。

- **离线与 CI**　Windows 和 Linux 各运行 634 项 Python 回归，分别通过 612 项、跳过 22 项。跳过范围包括平台专属检查、未提供的宿主源码和依赖 Git 工作树的归档检查。Node 通过 101 项。模拟宿主桥检查了 360 和 1200 像素宽的中英文面板。[PR 检查](https://github.com/sl251/astrbot_plugin_antigravity_acp/actions/runs/48901561322) 的 8 项任务全部通过，含固定源码的 4.29.4 和 4.30.0 契约。
- **宿主升级**　在 Linux 容器将 v0.13.0 更换为候选包并重启 AstrBot 4.30.0。插件注册成功，原配置值保留，宿主补充 `keep_recent_image_turns=2`。重启前后调用明细与每日用量表的行数一致，两份数据库完整性检查通过。
- **官方 CLI**　使用已安装的候选代码和官方 CLI 1.5.29 运行无生成预检，获取 5 个模型。在隔离会话中使用合成图片测试首轮、追问和强制重建，累计完整校验次数依次为 1、1、2。追问复用同一客户端，回放 0 B。重建时本轮 48 B 加历史 445 B，发送文本共 493 B。
- **会话池与工具**　单并发测试中暂停目录握手，原聊天保留客户端，查询收到 `BUSY`。另一轮聊天握手在租约释放前唤醒了等待者。合成 MCP 工具一次交接、执行和回填的验证使用较早的 `335e9dc`。这两类测试均在隔离会话执行。
- **覆盖范围**　以上记录不涵盖原生 Windows 或 macOS 上的真实 CLI、真实 Dashboard 登录交互、外部聊天平台端到端消息和长期高并发运行。

### v0.15.1 至 v0.15.7 的新增证据

下表区分发布记录、离线回归与真实 CLI 探针，不将较晚合入同版本主线的补丁视为发布包已包含。未列出的线上场景不视为通过。

| 版本或变更 | 已有证据 | 仍待验证 |
| --- | --- | --- |
| v0.15.1 / [PR #103](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/103) | AstrBot 4.30 契约与工具链定向回归，覆盖合法预览标签、错误标签与历史消息。 | 真实模型能看到 CLI 落盘返图并非本次验收范围。 |
| v0.15.2 / [#104](https://github.com/sl251/astrbot_plugin_antigravity_acp/issues/104) | [发布记录](../CHANGELOG.md#01522026-12-13)和离线测试入口见[故障定位索引](troubleshooting.md#故障定位索引)。 | 不用实际账号触发地区或账号限制来验收；没有已核实的生产验收记录。 |
| v0.15.3 / [#105](https://github.com/sl251/astrbot_plugin_antigravity_acp/issues/105) | [发布记录](../CHANGELOG.md#01532026-12-16)与[额度回归](../tests/test_issue38_quota.py)覆盖 Windows 缺少凭据文件的缓存路径。 | 未核实对应版本原生 Windows 钥匙串换号实测。 |
| v0.15.4 / [PR #108](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/108) | PR 记录验证宿主重建后的临时块不污染历史并保持真实演变的重建边界。 | PR 未覆盖报告方的真实 Windows、AstrBot 4.30.5、CLI 1.5.32 组合。 |
| [PR #111](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/111) | 离线回归覆盖当轮取证材料及无参懒加载 MCP 工具的调用和回填。 | 未以该记录作为 #110 报告环境端到端通过的依据。 |
| [PR #112](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/112) | Linux、CLI 1.6.0 隔离探针读取合成文本：一次事前授权、一次工具调用、正常结束。宿主热重载后的策略仍为拒绝。 | 不代表原生 Windows/macOS、其他 CLI 版本或聊天链路已验证。 |
| v0.15.5 / [PR #115](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/115) | 宿主追加纯文本助手消息时的会话复用与超限重建见 [#114 回归](../tests/test_issue114_host_append.py)。 | 其他插件实际改写的历史仍需逐例核对。 |
| v0.15.6 / [PR #117](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/117) | `python -m unittest tests.test_issue38_permissions -k search` 覆盖域名、搜索类型、参数一致性和预算。 | 离线测试未发起真实搜索。 |
| v0.15.6 / [PR #118](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/118) | `python -m unittest tests.test_mcp_permissions tests.test_tool_pipeline -k bare` 覆盖裸名通知、显式直调权限、工具移除与 MCP relay 回填。 | 未在 #116 报告环境联测。仅凭裸名申请权限仍会被拒绝。 |
| v0.15.7 / [PR #121](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/121) | `tests/test_issue119_persisted_user.py`、`tests/test_tool_pipeline.py` 与 `tests/setup.test.mjs` 覆盖持久化副本对齐、隔离缓存与 `host_trim` 提示。 | 未在真实 AstrBot + PC 宿主扩展环境联调验证。 |
| v0.15.7 / [PR #122](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/122) | `tests/setup.test.mjs` 与无头 Chrome 沙箱 iframe 覆盖弹窗顶层挂载、禁滤镜契约与背景锁滚。 | 未在原生 Windows 高 DPI + 真实 AstrBot iframe 中复现与复测。 |

### #125 自绘下拉框验收（v0.16.0）

历史验收：PR #125 最终提交 `4fdf877` 的 [Windows / Python 3.12 CI 日志](https://github.com/sl251/astrbot_plugin_antigravity_acp/actions/runs/50627429804/job/156218404423) 确认前端 115/115 与 Python 回归（共 701 项，668 通过、33 跳过）；独立审查无阻断项。[CI](https://github.com/sl251/astrbot_plugin_antigravity_acp/actions/runs/50627429804) 8/8 jobs 成功。Windows Edge 159 实际浏览器、模拟 DPR 2.25 的沙箱 iframe 验证了全部 8 个下拉框、键盘、弹窗 Escape 分层、长列表和极小视口安全收起；宿主桥为模拟，原报告的 Edge Canary 162 + Windows 原生高 DPI + AstrBot 4.30.5 未复验，真实读屏和触屏也未验收。

### AGY 1.6.1 协议与跨重启恢复验收（#123）

**交付范围与部署前提**。交付 AGY `1.6.1` 协议核验与权限拒绝防重试修复（P0）、默认关闭的实验性跨重启 ACP 会话恢复（P1，`experimental_session_resume=false`）、登录失效同步撤销与发包前检查点严格撤销加固，以及陈旧目录清理的重解析点/符号链接防护。早期候选基线为 `856b2459`（v0.15.7），最终 PR #126 基线为 `77e780be`（含 #125），交付提交为 `3580046`。致谢开源参考项目 [median-dxz/astrbot_plugin_antigravity_acp](https://github.com/median-dxz/astrbot_plugin_antigravity_acp)（MIT）提供的协议调研线索；本实现为原生重构编写，未复制第三方源码。

- **受信任单用户、单账号边界**：插件内登录切换自动轮换 `auth-epoch-v1.json`、同步撤销存量会话并尝试清理 `resume/`；插件外部手动执行 `agy login` 换号属于不受支持的操作（换号前应停服并清理恢复目录）。不读取、复制或哈希 OAuth 凭据，不调用 `login --status` 识别账号。
- **检查点撤销失败 fail-closed 修复**：针对 `3f02f47` 复现的“锁超时、写入/替换失败、只读/满盘或旧槽位被占用时仍继续发包”问题，发包前 `discard_persisted(..., strict=True)` 须在索引事务内原子删除旧绑定并写入撤销水位；任一撤销失败均直接阻断发送（`CLOSED`，`no_retry=True`）并退役会话，旧运行时延迟保存亦被撤销水位拒绝并销毁。
- **隐私与磁盘预算边界**：`index-v1.json` 不存对话正文，但含 ACP 会话 ID、绑定元数据与哈希（同样应视作私密数据，受 `max_slots` 与 `16 MiB` 字节预算约束）；真实 1.6.1 实测两个合成会话关闭后单槽位普通文件分别约 `1.46 MB` 和 `1.66 MB`（含 32 条历史、1 张历史图片和约 32 KB 工具结果），目录累计约 `3.79 MiB`，可能包含数据库、图片、工具输出与日志。实际轨迹级磁盘预算列为后续优化，不阻断本次交付。关闭 `experimental_session_resume` 并重载将尝试清理 `resume/`；受权限、磁盘或占用等影响可能残留，须检查实际清理结果。该预算不是轨迹数据磁盘限额。

- **协议实测（2026-12-20，Linux 容器，官方原生 CLI `1.6.1`，`gemini-4-hydrogen` / `low`）**：
  - 握手声明 `agentInfo={"name":"Antigravity ACP Server","version":"1.6.1"}`、`sessionCapabilities` 含 `resume/close/load/list/additionalDirectories/fork`、`_meta.antigravity` 含 `tier/systemPrompt.append/autoReview/turnUsage: true`；`available_commands_update` 下发 14 条命令。MCP 建连首帧为 `server/discover`（`2026-07-28`），回 `-32601` 后自动回退 `initialize`（`2025-11-25`）。
  - 懒加载 MCP 显式携带 `name="call_mcp_tool"`、`kind="execute"`、`ServerName="astrbot"`（无 8 位十六进制后缀），无参 `ping_probe` 的 `Arguments` 与 `tools/call.arguments` 均为 `{}`。提前加载直调显式携带 `name="mcp_astrbot_<wire>"`、`kind="other"` 并附 `toolSummary`。
  - 权限拒绝后均返回 `stopReason="end_turn"` 且正文为空；纯聊天诱导 `run_command` 时，`AcpClient` 在 `tool_call` 通知阶段即抛 `BuiltinDenied("TOOLS_DISABLED")`（`no_retry=no_fallback=True`；若无既往交付或工具副作用，上层 `provider.py` 会改为交付本地终态提示而不重放）。
  - `session/close` 返回 `{}` 且不删除磁盘 `.db`/`brain/`/`annotations/`；跨隔离目录 `session/resume` 与不存在 `sessionId` 均返回 `-32603`；无认证目录返回 `-32000`；`session/resume` 重置 `configOptions` 为默认值且会重新加载 `workspace/AGENTS.md`。
  - 隔离目录内 `agy/antigravity-oauth-token` 符号链接在运行期被 CLI 原子替换为普通文件（不读取内容，仅观测 `lstat` 元数据）；`initialize`/`session/new`/`session/resume`/`usage --json` 均不提供账号/邮箱唯一 ID。
- **Token 缓存与资源基准对照（同环境）**：
  - 跨进程 `session/resume` 第 2 轮（含 1 次工具调用）：`inputTokens=4647`、`cachedReadTokens=21337`、`outputTokens=108`、`totalTokens=26092`（缓存命中率 82.1%）；冷重建回放历史对照第 2 轮：`inputTokens=15154`、`cachedReadTokens=10442`、`outputTokens=179`、`totalTokens=25775`。
  - 零生成资源基准（`initialize` + `session/new`）：单进程 2 会话 `init=312.3ms`、`s1=3134.5ms`、`s2=89.7ms`、`total=3536.5ms`，RSS 1 会话 `251.82 MB` / 2 会话 `260.17 MB`（+8.35 MB）；双独立进程各 1 会话 `init_parallel=624.2ms`、`sessions_parallel=2958.1ms`、`total=3582.2ms`，合计 RSS `510.19 MB`（`257.7 + 252.49 MB`）。
- **候选代码隔离端到端复验（同容器，提交 `081d67f`，未触碰生产插件与数据）**：
  - 懒加载 MCP（`echo_probe` + `ping_probe`）与提前加载直调 MCP 均闭环通过（`tool_calls=2`、`status="ok"`）。
  - 权限拒绝空 `end_turn` 返回 `TOOL_PERMISSION`、`no_retry=True`、`no_fallback=False`、`session_retired=True`。
  - `Runtime #1` 干净 `close()` 后 `index-v1.json` 存在且 `resume/` 下 `antigravity-oauth-token` 数量为 `0`；`Runtime #2` 成功 `session/resume`（`reused=True`、`history_relation="exact"`、`replay_bytes=0`），调用新 `ToolBroker` 的 `echo_probe` 准确回显口令（`inputTokens=4718`、`cachedReadTokens=22868`、缓存命中率 82.9%）。
  - 修改历史中间消息后 `Runtime #3` 失效并冷重建（`reused=False`、`primary_reason="runtime_restart"`、`replay_bytes=211`）；关闭 `experimental_session_resume` 并调用 `initialize_resume()` 后自动清空残留 `resume/`（`P1_disabled_purged=True`、`NO_LEFTOVER_TMP`）。
  - 较早候选提交 `b470577` 与 `9163a95` 亦完成同流程实机核验，`081d67f` 为该次实机复验对应的加固版本（后续收口提交不改 ACP 线协议，经 Windows 全量回归与 Linux POSIX 专项复跑验证）。
- **Linux 容器 POSIX 专项单测（同容器，提交 `63cdc8f`）**：
  - 在隔离目录运行 `tests.test_session_resume`、`tests.test_agy_161_protocol`、`tests.test_onboarding`、`tests.test_architecture_boundaries`、`tests.test_state_ownership`、`tests.test_turn_boundaries` 共 **124 项全通过、0 失败、0 错误、0 跳过**（含持续清理失败防重放保留、逆序保存不覆写新绑定与 `16 MiB` 索引字节预算 LRU 淘汰回归），实跑覆盖 Windows 上跳过的 POSIX 权限位、符号链接、硬链接、FIFO 与 `dir_fd` 安全检查。
  - 注：真实 CLI 1.6.1 隔离端到端复验对应 `081d67f`（其后 `63cdc8f` 仅加固异常保留、逆序保存保护、索引预算与文档契约，未变更 ACP 线协议）。

**v0.16.0 生产容器实机复验与 #127 修复验收（2026-12-21）**

- **缺陷定位与修复（[PR #127](https://github.com/sl251/astrbot_plugin_antigravity_acp/pull/127)）**：在真实宿主 AstrBot 4.30.x 的流式执行链路中，`ToolLoopAgentRunner._step()` 收到首个非 chunk 最终帧即 `break` 并经 `aclosing().aclose()` 关闭生成器；修复前 `text_chat_stream()` 停留在交付最终帧处收到 `GeneratorExit`，导致底层未确认 `done_delivered`、跳过 `checkpoint_resumable()` 并在停机时撤销检查点。修复后 `text_chat_stream()` 直接返回异步生成器以保留 `aclose()` 与 `athrow()` 区分，在最终帧交付遇 `GeneratorExit` 时仅当流式、可持久化、已启用恢复且未触发 `abort_signal` 时推进底层事件流一次完成结算，同时补齐 `continuation=False` 的 `host_signal` 传递、`checkpoint_resumable()` 前再次检查 `host_signal` 及 `done_seen` 防重放一致性。
- **CI 与本地离线全量回归**：PR #125、#126、#127 全部 GitHub Actions 任务通过（Ubuntu/Windows × Python 3.11/3.12、AstrBot v4.29.4 与 v4.30.0 源码契约、Docker/macOS CLI 环境隔离；PR #127 在同一 HEAD `d2a454d` 的 [pull_request](https://github.com/sl251/astrbot_plugin_antigravity_acp/actions/runs/50672670373) 与 [push](https://github.com/sl251/astrbot_plugin_antigravity_acp/actions/runs/50672665937) 两次运行各 8/8 jobs 全绿）。[PR CI Ubuntu / Python 3.12 日志](https://github.com/sl251/astrbot_plugin_antigravity_acp/actions/runs/50672670373/job/156360082793) 确认 `unittest` 共 **783 项，759 通过、24 跳过**，前端 **116/116 通过**（0 失败、0 跳过）。PR 正文另记本地 Python 3.13.5 使用 `-W error::ResourceWarning`、`compileall` 通过及 `tools/check_sensitive.py` 0 命中；本地原始输出未独立取得，不将 CI 数字当作本地原始记录。含新增 5 项流式早关跨重启测试。
- **真实宿主生产容器实机验收（Linux Docker / AstrBot v4.30.4 / Python 3.12.13 / 官方 AGY CLI 1.6.1，模型 `gemini-4-hydrogen` / `medium`）**：
  - 容器内定向回归 `tests.test_session_resume` + `tests.test_tool_pipeline` + `tests.test_astrbot_430_contract` 记录为 116 项、跳过 2 项、无失败（原始输出未独立取得，不将 116 全计为实际通过）。
  - 开启 `experimental_session_resume = true`，经真实 webchat（`/api/v1/unified-chat/ws`）在固定会话连聊 2 轮，第 2 轮同进程复用：`reused=true`、`input_cached=19711`、`replay_bytes=0`。
  - 执行 `docker restart astrbot` 后核验：`resume/index-v1.json` 成功保留该会话绑定记录，且 `resume/` 下 `antigravity-oauth-token` 数量为 **0**。
  - 重启后第 3 轮直接命中 `session/resume` 跨重启恢复：`reused=true`、`rebuild_reasons=[]`、`replay_bytes=0`、`input_cached=20682`、`input_other=2548`，准确复述重启前上下文内容。该单次样本中的 ACP 复用、零历史回放和上游 Token 缓存量是不同指标，不构成固定收益保证。
  - 关闭 `experimental_session_resume = false` 并重启后，自动清空 `resume/` 目录；默认模式 webchat 端到端正常，无 fallback。
- **未验证边界**：原生 Windows/macOS 实机（含高 DPI 真实宿主 iframe 自绘下拉真机确认与 Windows 实机跨重启恢复）、开启跨重启恢复下真实多步工具交接跨重启（离线已覆盖）、长期高并发与轨迹级磁盘预算限流、CLI 1.6.1 的 `#41` 内置 `read_file` 专项探针（`builtin_read_file` 已验证版本仍限 `1.5.17`/`1.5.18`/`1.6.0`）。

## 交付报告

按改动范围写基线/交付 SHA、源码和测试依据、命令/退出码及各环境结果，列出仍未知的事项和回滚路径。文档提交可直接 revert。行为回滚保留宿主配置、登录态及统计文件。

发布前确认维护者验收。版本更新和打 tag 由维护者按[发版流程](release.md)操作。[发布工作流](../.github/workflows/release.yml)会在 tag 提交上重跑完整矩阵，交付报告分别记录 `main` 提交的 CI 和 tag 上的发布运行结果。
