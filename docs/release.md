# 发版流程

## 准备版本并打 tag

1. 维护者按[测试与交付规范](testing.md#实机验收)确认本次验收范围和结果。将 [metadata.yaml](../metadata.yaml) 的 `version`、[agy_provider/_version.py](../agy_provider/_version.py) 的 `PLUGIN_VERSION` 与 [CHANGELOG.md](../CHANGELOG.md) 的版本段落统一为同一个版本号，三处都省略 `v` 前缀。变更记录用 `## X.Y.Z` 或 `## X.Y.Z（YYYY-MM-DD）` 作标题，写入非空正文。预发布的三处版本号都保留完整后缀。
2. 将发版提交合入并推送到默认分支 `main`，在 Actions 确认目标提交完整 CI 全绿：Ubuntu、Windows × Python 3.11、3.12 四组回归，Docker/macOS CLI 环境隔离与 AstrBot 4.29.4/4.30.0 固定源码契约（当前共 8 个 job）。[test.yml](../.github/workflows/test.yml) 已声明 `workflow_call`，供 [release.yml](../.github/workflows/release.yml) 复用。GitHub 对 `./.github/workflows/test.yml` 的本地引用从调用方的同一提交取文件，因此 tag 指向的提交也必须同时包含这两个工作流。见 [GitHub Actions 复用工作流文档](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows#calling-a-reusable-workflow)。
3. 确认本地和远端都没有同名 tag，且 GitHub 上没有同名 Release。下例的版本和 SHA 需替换为本次发布值，并使用 `main` 上已经通过 CI 的完整提交 SHA。两条查询应均无输出，且远端查询成功。

   ```sh
   tag=v1.2.3
   sha='替换为已通过 CI 的完整提交 SHA'
   git tag --list "$tag"
   git ls-remote --tags origin "refs/tags/$tag"
   ```

   核对后创建并单独推送该 tag。

   ```sh
   git tag -a "$tag" "$sha" -m "$tag"
   git push origin "refs/tags/$tag"
   ```

4. 检查 `Release plugin` 的运行结果。发布 job 等待完整测试矩阵通过，再校验版本与变更记录、检查同名 Release、打包并发布。普通 `push` 回归也会响应 tag push，发布以该工作流内调用的矩阵为准。

正式版使用 `vX.Y.Z`，并设为 GitHub Latest。预发布可使用 `vX.Y.Z-beta.1`、`vX.Y.Z-rc.1` 等 SemVer 后缀，标记为预发布并保留已有 Latest。发版 tag 支持 SemVer 核心版本及预发布后缀，`+` 构建元数据不在发版格式内。

## 更新日志写作规范

CHANGELOG 和 GitHub Release 面向插件用户，不作为开发交付或验收报告。

- 按用户可感知的新增功能、修复、体验改进、安全变化和必要的升级说明组织，短版本直接使用简短条目。
- 保留兼容版本、配置迁移、破坏性变更、回滚方法、实际已知限制及贡献者致谢；有未确认的兼容性或能力边界时不要写成已支持。
- 避免罗列内部任务编号、函数名、实现过程、测试条数、CI 矩阵、实机验收步骤、模型审查过程和部署日志；测试与交付证据留在 PR、Issue 或专门的开发文档。确需保留历史发布摘要中的关键数字时分清运行总数、实际通过与跳过，并链接原证据；不把多个 workflow 的任务数当成单一矩阵大小，不把一次生产样本推广为全面兼容。历史版本正文原则上保留，仅纠正可核实的事实错误或隐私暴露，不改已发布 tag/附件。
- 可保留 Issue/PR 链接供用户追溯。安装包 SHA-256 与工作流自动附加的 CI 链接保持不变。
- 保持唯一版本标题与非空正文；不改历史 tag、安装包或版本事实。中英文发布说明如同时提供，内容应一致。

## 校验发布结果

- 核对 Release 标题、tag 和目标提交，以及正式版的 Latest 或预发布标记。
- 自定义安装包名为 `astrbot_plugin_antigravity_acp_v<version>.zip`。工作流用 `git archive` 从 tag 对应的提交生成 ZIP，按 [.gitattributes](../.gitattributes) 排除开发文件。包内只有一层插件根目录 `astrbot_plugin_antigravity_acp/`，其中包含 `main.py`、`metadata.yaml` 和 `views/setup/index.html`、`app.js`、`style.css`。工作流执行 `unzip -t`，并拒绝包含 `views/setup/assets/`、`frontend/`、`tests/` 或 `docs/` 的包。
- 核对 Release 正文为该版本的 CHANGELOG 段落，末尾含本次 Actions run 链接与 ZIP 的 SHA-256。用 `sha256sum` 对下载的自定义安装包复核哈希。

## 常见失败

| 失败 | 处理 |
| --- | --- |
| tag 格式错误，或与元数据、运行版本不一致 | 核对目标提交上的版本字段。若版本正确且对应的规范 tag 可用，为已通过 CI 的提交创建该 tag。需要修改已打 tag 的版本内容时，在 `main` 上修正后使用新版本和新 tag。 |
| CHANGELOG 缺少版本段落、重复或正文为空 | 在 `main` 上增加唯一的准确版本标题和正文，用新的版本和 tag 发版。 |
| tag 已存在，或远端 tag 指向已变化 | 停止发布并核对现有 tag 与 Release。禁止删除、移动、重打或强推历史 tag（包括失败的发版）。工作流拒绝更新已有 tag 的事件，并在发布前核对远端 tag 的提交。若要在推送时强制执行此规则，由仓库管理员为 `v*` tag 启用限制更新和删除的 [GitHub tag ruleset](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#restrict-updates)。 |
| 同名 Release 已存在，或无法确认是否存在 | 保留现有 Release 和附件。核对是否已有草稿或已发布版本，以及 CLI 错误是否源于权限或网络。 |
| CI、下载依赖或上传因临时故障失败 | 在 tag 未移动且同名 Release 不存在时，从 Actions 重跑原运行。若必须修改发版树，使用新版本和新 tag。 |
| 预发布出现在 `main` 源码 ZIP 或市场 | GitHub 的预发布标记只控制 Release。`main` 源码 ZIP 会包含已合入的预发布版本，市场显示和下载依据其条目。市场发布时核对条目版本和下载源。 |

## AstrBot 插件市场兼容性

- 插件运行代码从 `astrbot.api` 导入 `logger`。模型档位告警和额度服务按需导入宿主日志接口，独立预检与 MCP relay 可在宿主外启动。发版 CI 检查运行源码中对标准库 `logging` 的导入。[发布检查](../tests/test_release_hygiene.py)

- AstrBot 4.29.4 从插件根目录的 `metadata.yaml` 读取已安装版本。市场条目有自己的 `version`，规范要求它与包内 `metadata.yaml` 的版本一致，并用两者判断更新。市场发布通过 AstrBot Cloud 提交。核对默认市场数据时，本插件条目带有指向 AstrBot Cloud ZIP 的 `download_url`，市场更新以该条目的目标包为准。见 [AstrBot 4.29.4 元数据读取](https://github.com/AstrBotDevs/AstrBot/blob/v4.29.4/astrbot/core/star/star_manager.py#L490-L540)、[市场规范](https://docs.astrbot.app/en/dev/plugin-market/2026-06-27.html#_12-installation-rules)、[默认市场数据](https://api.soulter.top/astrbot/plugins)和[市场发布文档](https://docs.astrbot.app/dev/star/plugin-publish.html)。
- 安装时优先使用条目指定的 `download_url`。仅提供 GitHub 仓库 URL 时，AstrBot 下载默认 HEAD 的源码 ZIP（本仓库为 `main`），若 URL 指定分支则下载该分支的 ZIP。市场没有要求 GitHub Release 的 tag 格式或附件命名，只有 `download_url` 显式指向某个附件时才通过该地址下载。见 [AstrBot 4.29.4 安装器](https://github.com/AstrBotDevs/AstrBot/blob/v4.29.4/astrbot/core/star/updater.py#L203-L248)及[仓库归档 URL 解析](https://github.com/AstrBotDevs/AstrBot/blob/v4.29.4/astrbot/core/repository.py#L94-L129)。
- AstrBot 可读取 ZIP 根目录的插件元数据，也会展开源码归档的一层顶层目录，再从插件根目录读取元数据。发布 ZIP 沿用附件命名和 `astrbot_plugin_antigravity_acp/` 前缀，保留前述运行文件，符合 4.29.4 的归档结构，可继续通过 WebUI 从文件安装。见 [AstrBot 4.29.4 归档元数据识别](https://github.com/AstrBotDevs/AstrBot/blob/v4.29.4/astrbot/core/star/updater.py#L324-L357)及[解包流程](https://github.com/AstrBotDevs/AstrBot/blob/v4.29.4/astrbot/core/star/updater.py#L481-L516)。
