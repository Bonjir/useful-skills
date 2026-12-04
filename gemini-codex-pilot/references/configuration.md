# Pilot 配置与兼容性

需要 Linux（使用 `/proc`、`fcntl`、`readlink -f`）、Bash、Python 3.10+ 和已完成认证的 Codex 环境。Python 仅依赖标准库。

## 外部工具约定

`codex-my` 与 `codex-sync` 是自定义工具，不是标准 Codex CLI 保证提供的命令，本包不包含它们。

- 启动器需要接受 `-m`、`-c`、`-C`，以及 `exec --json` 和 `exec resume --all --json` 等参数，并输出 Codex JSONL 事件。
- 同步工具需接受 `push` / `pull`、会话 UUID、命名参数，兼容脚本读取的 `.codexsync` 会话包。
- 脚本会读取 `state_*.sqlite`、`session_index.jsonl` 和 rollout JSONL，并更新会话名称、来源等元数据。依赖这些格式与已安装工具版本兼容；升级后应先在测试会话上验证。
- 归档会话恢复分支还会调用 PATH 中的 `codex unarchive`。

本脚本不是任意版本 Codex 的通用适配层。仅需尝试标准 `codex` 时可以显式配置启动器并使用 `--no-push`，但会话管理功能仍需自行确认兼容性。不要为了绕过报错，把不兼容的同步命令随意替换成空操作。

## 环境变量

| 变量 | 默认值或含义 |
| --- | --- |
| `CODEX_PILOT_CODEX_COMMAND` | PATH 中的 `codex-my`，或指定启动器文件路径 |
| `CODEX_PILOT_SYNC_COMMAND` | PATH 中的 `codex-sync`，或指定同步脚本文件路径 |
| `CODEX_MY_HOME` | `CODEX_HOME`，未设置则 `~/.codex` |
| `CODEX_MY_SQLITE_HOME` | `CODEX_SQLITE_HOME`，未设置则使用上述 Codex home |
| `CODEX_MY_SYNC_ROOT` | `<Codex home>/session-sync` |
| `CODEX_PILOT_AUTH_FILE` | 可选；显式设置时复制到目标 home 的 `auth.json`，可能覆盖原认证。默认使用现有认证 |
| `CODEX_PILOT_WORKSPACE` | 当前工作目录，用于子进程的 `CODEX_BASE_DIR`；任务工作目录优先通过 `-C` 指定 |
| `CODEX_PILOT_RESULTS_DIR` | `${XDG_DATA_HOME:-~/.local/share}/gemini-codex-pilot/results` |
| `CODEX_PILOT_MODEL` | `gpt-6.1-sol`，应换成自己账号支持的模型 |
| `CODEX_PILOT_REASONING_EFFORT` | `high`，需模型与工具版本支持 |
| `CODEX_PILOT_PROXY` | `inherit` 继承现有代理；`none` 直连；或指定代理 URL |
| `CODEX_PILOT_DEFAULT_DOCS` | 空；可选的准则文件路径列表，Linux 使用冒号分隔，新会话时注入 |
| `CODEX_PILOT_NO_AUDIT` | `1` 禁止写本地 JSON / Markdown 报告；仍可输出执行结果 |

两个命令变量必须指向单个可执行文件，不支持将整段 shell 命令或参数串写进变量。自定义启动器必须尊重 `CODEX_HOME`、`CODEX_SQLITE_HOME`、`CODEX_SYNC_ROOT`，否则操作位置可能和本脚本读取的位置不一致。

子进程会移除继承的 `CODEX_*`、`EPT_*`、`OPENAI_*` 配置，重新设置上述目标 home、数据库、同步目录及工作区，避免混用父 Agent 的服务配置。需要自定义认证或服务端时，应由所选启动器或目标 home 配置提供，不能只依赖父进程的 `OPENAI_API_KEY`。

代理默认继承现有环境，不启动代理服务。显式设置代理时，脚本传递 HTTP(S) 代理变量；实际协议支持由外部工具决定。检查只探测代理端口，不验证端到端 API 可用性。

## 行为限制

- 新建运行文件使用限制访问的 umask；已有文件权限不会全面重置。认证复制后设为 `0600`。
- 默认注入文件列表为空，不读取任何作者的私有准则；启用后 `--no-default-docs` 可跳过某次新会话的注入。
- 自动 pull 失败会告警，某些情况下仍尝试使用本地历史；需要最新远端状态时，先核实导入成功再安排执行。
- `--timeout` 默认 1800 秒，但当前流式 stdout 读取会阻塞，不能保证严格截止；卡住时应检查进程并由调用方控制等待时间。
- `--allow-active` 会绕过本地占用保护，有并发写风险；跨节点占用不能靠本地进程列表排除。
- 报告、会话和同步包可能包含代码与凭证等私有文本，必须保存在发布目录之外。建议首次接入时使用专用测试会话验证，不直接操作重要历史。
