# Chat 配置

需要 Python 3.10+、Bash、curl；启动脚本使用 Linux 的 `readlink -f`。Python 仅依赖标准库。

| 环境变量 | 默认值或含义 |
| --- | --- |
| `OPENAI_GPT_CHAT_API_KEY` | 专用 API 密钥，优先级最高 |
| `OPENAI_API_KEY` | 未配置专用密钥时使用 |
| `GPT_CHAT_API_KEY_FILE` | 可选外部凭证文件；环境变量密钥优先 |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1`；需支持 `/chat/completions` SSE |
| `GPT_CHAT_MODEL` | `gpt-6.2-sol` |
| `GPT_CHAT_REASONING_EFFORT` | `high`；支持 `low`、`medium`、`high`、`xhigh`、`none` |
| `GPT_CHAT_PROXY` | `auto`；使用 `HTTPS_PROXY` / `https_proxy` / `ALL_PROXY` / `all_proxy` 中第一个非空值，或直连 |
| `GPT_CHAT_SESSIONS_DIR` | `${XDG_DATA_HOME:-~/.local/share}/gemini-gpt-chat/sessions` |

`--base-url`、`--model`、`--reasoning-effort`、`--api-key-file`、`--proxy` 可以覆盖对应默认值。`--proxy none` 强制直连；也可指定 HTTP、HTTPS、SOCKS5 或 SOCKS5H 代理 URL。本工具不启动代理服务，代理检查只确认所配置端口可连接。

例如，密钥已通过当前环境注入时：

```bash
./gpt-chat.sh --proxy none --check
./gpt-chat.sh --proxy none -s review --file ./question.txt
```

凭证文件支持 `OPENAI_API_KEY=...` / `export OPENAI_API_KEY=...` / `API_KEY=...` 行，或单独一行 `sk-` 开头的密钥；只是解析文本，不执行文件。将该文件保存在发布目录之外并限制读取权限。不要把真实密钥写进技能文档或 shell 示例。

`--check` 实际请求 API 的 `/models`；某些兼容服务不提供此端点，检查失败不必然意味着聊天接口不可用。

每个成功回合写入 JSON 和 Markdown 历史，时间使用 UTC+8。需要跨容器保存时配置 `GPT_CHAT_SESSIONS_DIR` 为自己的持久化目录。启动器禁用 Python 字节码缓存，脚本为新建运行文件设置仅当前用户访问的 umask；已有文件权限不会自动重置。
