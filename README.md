# Gemini GPT Skills

两个供主 Agent 调用 GPT 的技能。目录内只有技能说明、脚本和配置文档，不包含凭证、真实会话、执行报告、数据库或备份。

| Skill | 用途 | 依赖 |
| --- | --- | --- |
| [gemini-gpt-chat](gemini-gpt-chat/SKILL.md) | 与 GPT 多轮讨论、评审和诊断，保存讨论历史 | Python 3.10+、Bash、curl、支持流式 Chat Completions 的 API |
| [gemini-codex-pilot](gemini-codex-pilot/SKILL.md) | 指挥 Codex 执行任务，续接、检查和同步会话 | Linux、Python 3.10+、Bash、兼容的 `codex-my` / `codex-sync` |

## 安装与配置

将需要的整个 skill 文件夹复制到宿主应用的技能目录，并重新加载技能。脚本通过自身位置定位 Python 文件，不依赖固定安装路径。也可以在各自目录中执行 `./gpt-chat.sh --help` 或 `./codex-pilot.sh --help`。

- Chat 配置：[references/configuration.md](gemini-gpt-chat/references/configuration.md)。凭证通过环境变量或外部文件提供。
- Pilot 配置：[references/configuration.md](gemini-codex-pilot/references/configuration.md)。`codex-my` 和 `codex-sync` 是自定义外部工具，本仓库不附带；安装标准 Codex CLI 并不等于具备全部依赖。
- 模型默认值沿用原技能，但不保证所有 API 或账号支持。使用配置变量或 `--model` 指定自己可用的模型。
- 运行记录默认放在 `${XDG_DATA_HOME:-~/.local/share}` 下。容器环境可将对应存储变量指向自己的持久化目录。

## 发布前审查

本整理版移除了个人绝对路径、专用代理端口和主机检测逻辑、个人准则文件自动注入，以及历史运行产物。配置值由使用者自行提供；没有复制安装环境中的认证文件。

保留了主 Agent 的决策责任：GPT 的意见需独立判断，执行结果需验收；未达成用户目标时继续返工，而不是以 GPT 自报完成为准。

审查重点是两个 `SKILL.md` 的行为约定、配置文档中的外部依赖，以及 Python 脚本的会话读写与同步行为。Pilot 会修改所选 Codex 会话的名称等元数据，默认在回合结束后调用同步工具。Chat 的 `--check` 会访问所配置 API；Pilot 的 `--check` 会检查本地配置及代理端口。

`.gitignore` 是防止误提交的辅助措施。运行后生成的对话、附件和报告可能含私有信息，不应直接追加进发布包。尚未指定开源许可证，由发布者审查后选择。
