#!/usr/bin/env python3
"""Persistent Chat Completions discussion client with SSE and heartbeat output.

Credentials, proxy, model and history location are configured at runtime.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request


SHANGHAI_TZ = dt.timezone(dt.timedelta(hours=8))

BASE_DIR = Path(__file__).resolve().parent
DATA_HOME = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))).expanduser()
SESSIONS_DIR = Path(os.environ.get("GPT_CHAT_SESSIONS_DIR", str(DATA_HOME / "gemini-gpt-chat/sessions"))).expanduser()
DEFAULT_API_KEY_FILE = os.environ.get("GPT_CHAT_API_KEY_FILE", "")
DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = os.environ.get("GPT_CHAT_MODEL", "gpt-6.2-sol")
DEFAULT_REASONING_EFFORT = os.environ.get("GPT_CHAT_REASONING_EFFORT", "high")

DEFAULT_SYSTEM_PROMPT = (
    "You are acting as an advisory sub-agent and technical sounding board "
    "for the lead AI agent (Gemini / Codex), who is the primary creator and owner of the user's "
    "experiments, code, and reports. Provide sharp, concrete, and constructive technical feedback: "
    "catch real mathematical/code bugs and logic gaps, but avoid overly conservative or defensive "
    "advice that waters down the lead agent's ambition. Focus on how to make the full vision work "
    "rigorously rather than suggesting shrinking the scope."
)

MODEL_ALIASES = {
    "gpt-6.2sol": "gpt-6.2-sol",
    "gpt6.2sol": "gpt-6.2-sol",
    "gpt-6.2-sol": "gpt-6.2-sol",
    "gpt-6.1sol": "gpt-6.1-sol",
    "gpt-6sol": "gpt-6-sol",
}


def now_shanghai() -> dt.datetime:
    return dt.datetime.now(SHANGHAI_TZ)


def format_ts(when: dt.datetime | None = None) -> str:
    return (when or now_shanghai()).strftime("%Y-%m-%d %H:%M:%S %z")


def normalize_model(model: str) -> str:
    key = model.strip().lower()
    return MODEL_ALIASES.get(key, model.strip())


def load_api_key(key_file: Path | None) -> str:
    env_key = (os.environ.get("OPENAI_GPT_CHAT_API_KEY") or os.environ.get("OPENAI_API_KEY", "")).strip()
    if env_key:
        return env_key
    if key_file is None:
        raise ValueError("请设置 OPENAI_API_KEY 或 GPT_CHAT_API_KEY_FILE")
    if not key_file.is_file():
        raise FileNotFoundError(f"API key 文件不存在: {key_file}")
    content = key_file.read_text(encoding="utf-8", errors="replace")
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" in line:
            k, v = line.split("=", 1)
            if k.strip() in {"OPENAI_API_KEY", "API_KEY"}:
                return v.strip().strip("'").strip('"')
        elif line.startswith("sk-"):
            return line
    raise ValueError(f"无法从 {key_file} 解析出 OPENAI_API_KEY")


def is_port_listening(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def selected_proxy(proxy_url: str | None) -> str | None:
    if proxy_url == "auto":
        return (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
                or os.environ.get("ALL_PROXY") or os.environ.get("all_proxy"))
    return proxy_url


def check_proxy_ready(proxy_url: str | None) -> tuple[bool, dict[str, object]]:
    from urllib.parse import urlsplit
    proxy = selected_proxy(proxy_url)
    info: dict[str, object] = {"proxy_configured": bool(proxy), "proxy_reachable": True}
    if proxy:
        parsed = urlsplit(proxy)
        if parsed.scheme not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname:
            raise ValueError("代理必须为 http(s):// 或 socks5(h):// 地址")
        port = parsed.port or (443 if parsed.scheme == "https" else 1080 if parsed.scheme.startswith("socks") else 80)
        info["proxy_reachable"] = is_port_listening(parsed.hostname, port)
    return bool(info["proxy_reachable"]), info


def print_proxy_not_ready_error(info: dict[str, object]) -> None:
    print("[ERROR] 无法连接配置的代理。请检查 GPT_CHAT_PROXY 或系统代理环境变量；可用 --proxy none 直连。", file=sys.stderr)


def build_curl_proxy_args(proxy_url: str | None, info: dict[str, object]) -> list[str]:
    proxy = selected_proxy(proxy_url)
    return ["--proxy", proxy] if proxy else []


def call_openai_get(
    endpoint: str,
    api_key: str,
    *,
    base_url: str,
    proxy_url: str | None,
    info: dict[str, object],
    timeout: int = 30,
) -> dict:
    url = f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"
    curl_bin = shutil.which("curl")
    if curl_bin:
        proxy_args = build_curl_proxy_args(proxy_url, info)
        cmd = [
            curl_bin,
            "-sS",
            "--connect-timeout", "15",
            "-m", str(timeout),
            *proxy_args,
            "-H", f"Authorization: Bearer {api_key}",
            url,
        ]
        env = {
            k: v for k, v in os.environ.items()
            if k not in {"http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY"}
        }
        res = subprocess.run(cmd, capture_output=True, text=True, env=env)
        if res.returncode != 0:
            raise RuntimeError(f"curl 请求失败 (code {res.returncode}): {res.stderr.strip()}")
        return json.loads(res.stdout)

    http_proxy = selected_proxy(proxy_url)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": http_proxy, "https": http_proxy} if http_proxy else {})
    )
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}", "User-Agent": "curl/8.5.0"})
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def stream_chat_completion_curl(
    api_key: str,
    payload: dict[str, object],
    *,
    base_url: str,
    proxy_url: str | None,
    info: dict[str, object],
    timeout: int,
    stream_stdout: bool,
    heartbeat_interval: int = 20,
) -> tuple[str, str, dict[str, object]]:
    """Call /v1/chat/completions with SSE streaming via curl, printing heartbeats while waiting."""
    url = f"{base_url.rstrip('/')}/chat/completions"
    stream_payload = dict(payload)
    stream_payload["stream"] = True
    stream_payload["stream_options"] = {"include_usage": True}

    proxy_args = build_curl_proxy_args(proxy_url, info)
    curl_bin = shutil.which("curl") or "curl"
    cmd = [
        curl_bin,
        "-sS",
        "-N",
        "--connect-timeout", "20",
        "--keepalive-time", "30",
        "-m", str(timeout),
        *proxy_args,
        "-H", f"Authorization: Bearer {api_key}",
        "-H", "Content-Type: application/json",
        "-X", "POST",
        "--data-binary", "@-",
        url,
    ]
    env = {
        k: v for k, v in os.environ.items()
        if k not in {"http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY", "no_proxy", "NO_PROXY"}
    }

    t_start = time.time()
    first_token_event = threading.Event()
    stop_heartbeat_event = threading.Event()
    model_name = str(payload.get("model", DEFAULT_MODEL))
    effort = str(payload.get("reasoning_effort", "default"))

    def heartbeat_worker() -> None:
        while not stop_heartbeat_event.wait(heartbeat_interval):
            if first_token_event.is_set():
                break
            elapsed = int(time.time() - t_start)
            print(
                f"[⏳ GPT ({model_name}, effort={effort}) 正在深度思考中... 已等待 {elapsed}s (timeout={timeout}s)]",
                file=sys.stderr,
                flush=True,
            )

    hb_thread = threading.Thread(target=heartbeat_worker, daemon=True)
    hb_thread.start()

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )

    body_str = json.dumps(stream_payload, ensure_ascii=False)
    try:
        assert proc.stdin is not None
        proc.stdin.write(body_str)
        proc.stdin.close()
    except BrokenPipeError:
        pass

    content_parts: list[str] = []
    raw_non_sse_lines: list[str] = []
    resolved_model = model_name
    usage: dict[str, object] = {}

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            if line.startswith(":"):
                continue
            if not line.startswith("data:"):
                raw_non_sse_lines.append(line)
                continue
            data_str = line[len("data:"):].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue

            if "error" in chunk and chunk["error"]:
                err_obj = chunk["error"]
                err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                raise RuntimeError(f"OpenAI API Error: {err_msg}")

            if chunk.get("model"):
                resolved_model = str(chunk["model"])
            if chunk.get("usage"):
                usage = chunk["usage"]

            choices = chunk.get("choices") or []
            if choices:
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if piece:
                    if not first_token_event.is_set():
                        first_token_event.set()
                        think_time = time.time() - t_start
                        print(
                            f"[💡 GPT 思考完成 ({think_time:.1f}s)，开始流式输出回复...]",
                            file=sys.stderr,
                            flush=True,
                        )
                    content_parts.append(piece)
                    if stream_stdout:
                        sys.stdout.write(piece)
                        sys.stdout.flush()

        stderr_text = proc.stderr.read().strip() if proc.stderr else ""
        ret = proc.wait(timeout=10)
    finally:
        stop_heartbeat_event.set()
        first_token_event.set()
        if proc.poll() is None:
            proc.kill()

    if stream_stdout and content_parts and not content_parts[-1].endswith("\n"):
        sys.stdout.write("\n")
        sys.stdout.flush()

    if raw_non_sse_lines and not content_parts:
        joined = "\n".join(raw_non_sse_lines)
        try:
            err_json = json.loads(joined)
            err_msg = err_json.get("error", {}).get("message") or joined
        except Exception:
            err_msg = joined[:800]
        raise RuntimeError(f"OpenAI API 响应异常: {err_msg}")

    if ret != 0 and not content_parts:
        raise RuntimeError(f"curl 调用失败 (exit={ret}): {stderr_text or '未知网络错误'}")

    return "".join(content_parts), resolved_model, usage


def sanitize_session_id(name: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "_", name.strip())
    return cleaned.strip("_") or now_shanghai().strftime("%Y%m%d-%H%M%S")


def resolve_session_path(session_arg: str | None) -> tuple[str, Path, Path]:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    if session_arg == "latest":
        candidates = sorted(
            SESSIONS_DIR.glob("*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            sid = candidates[0].stem
            return sid, candidates[0], SESSIONS_DIR / f"{sid}.md"
        session_arg = None

    if not session_arg:
        sid = now_shanghai().strftime("%Y%m%d-%H%M%S")
    else:
        sid = sanitize_session_id(session_arg)
    return sid, SESSIONS_DIR / f"{sid}.json", SESSIONS_DIR / f"{sid}.md"


def load_session(json_path: Path, session_id: str, model: str, system_prompt: str) -> dict:
    if json_path.is_file():
        return json.loads(json_path.read_text(encoding="utf-8"))
    created = format_ts()
    session_data = {
        "session_id": session_id,
        "created_at": created,
        "updated_at": created,
        "model": model,
        "system_prompt": system_prompt,
        "turn_count": 0,
        "total_tokens": 0,
        "messages": [
            {"role": "system", "content": system_prompt}
        ] if system_prompt else [],
        "turns": [],
    }
    return session_data


def render_markdown(session_data: dict) -> str:
    lines = [
        f"# Gemini/Codex <-> GPT Discussion (`{session_data['session_id']}`)",
        "",
        f"- **Created**: {session_data.get('created_at', '')}",
        f"- **Updated**: {session_data.get('updated_at', '')}",
        f"- **Model**: `{session_data.get('model', DEFAULT_MODEL)}`",
        f"- **Turns**: {session_data.get('turn_count', 0)}",
        f"- **Total Tokens**: {session_data.get('total_tokens', 0)}",
        "",
    ]
    sys_prompt = session_data.get("system_prompt")
    if sys_prompt:
        lines.extend([
            "## System Prompt",
            "",
            f"> {sys_prompt}",
            "",
        ])

    for turn in session_data.get("turns", []):
        idx = turn.get("turn", "?")
        ts = turn.get("timestamp", "")
        model = turn.get("model", session_data.get("model", DEFAULT_MODEL))
        effort = turn.get("reasoning_effort", "")
        usage = turn.get("usage", {})
        tok_str = ""
        if usage:
            tok_str = (
                f" | tokens: prompt={usage.get('prompt_tokens', 0)}, "
                f"completion={usage.get('completion_tokens', 0)}, "
                f"total={usage.get('total_tokens', 0)}"
            )
        lines.extend([
            "---",
            "",
            f"## Turn {idx} ({ts})",
            "",
            "### Gemini / Codex",
            "",
            turn.get("user", ""),
            "",
            f"### GPT (`{model}`, effort=`{effort}`{tok_str})",
            "",
            turn.get("assistant", ""),
            "",
        ])
    return "\n".join(lines)


def save_session(session_data: dict, json_path: Path, md_path: Path) -> None:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(session_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(session_data), encoding="utf-8")


def cmd_list() -> int:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(SESSIONS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        print(f"当前没有任何会话记录（目录: {SESSIONS_DIR}）。")
        return 0
    print(f"会话目录: {SESSIONS_DIR}")
    print(f"{'SESSION_ID':<32} {'TURNS':<6} {'TOKENS':<9} {'MODEL':<14} {'UPDATED_AT'}")
    print("-" * 92)
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            sid = data.get("session_id", f.stem)
            turns = data.get("turn_count", len(data.get("turns", [])))
            tokens = data.get("total_tokens", 0)
            model = data.get("model", "")
            updated = data.get("updated_at", "")
            print(f"{sid:<32} {turns:<6} {tokens:<9} {model:<14} {updated}")
        except Exception as exc:
            print(f"{f.stem:<32} [读取失败: {exc}]")
    return 0


def cmd_show(session_arg: str) -> int:
    sid, json_path, md_path = resolve_session_path(session_arg)
    if not json_path.is_file():
        print(f"[ERROR] 会话不存在: {sid} ({json_path})", file=sys.stderr)
        return 1
    if md_path.is_file():
        print(md_path.read_text(encoding="utf-8"))
    else:
        data = json.loads(json_path.read_text(encoding="utf-8"))
        print(render_markdown(data))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    ready, info = check_proxy_ready(args.proxy)
    proxy_args = build_curl_proxy_args(args.proxy, info)
    print("==================== Gemini-GPT-Chat 状态检查 ====================")
    print(f"时间 (Asia/Shanghai): {format_ts()}")
    print(f"代理配置           : {'已配置' if info['proxy_configured'] else '直连'}")
    print(f"代理端口检查       : {'[OK]' if ready else '[FAIL]'}")
    if not ready:
        print()
        print_proxy_not_ready_error(info)
        return 2

    try:
        api_key = load_api_key(Path(args.api_key_file).expanduser() if args.api_key_file else None)
        print("API Key             : [OK] 已加载（不显示凭证）")
    except Exception as exc:
        print(f"API Key 文件        : [FAIL] {exc}", file=sys.stderr)
        return 1

    model = normalize_model(args.model)
    t0 = time.time()
    try:
        res = call_openai_get(
            "models",
            api_key,
            base_url=args.base_url,
            proxy_url=args.proxy,
            info=info,
            timeout=30,
        )
        elapsed = time.time() - t0
        model_ids = {m.get("id") for m in res.get("data", []) if isinstance(m, dict)}
        has_target = model in model_ids
        print(f"OpenAI API 连通性   : [OK] 耗时 {elapsed:.2f}s (可用模型数: {len(model_ids)})")
        print(f"目标模型 {model:<11}: {'[OK] 可用' if has_target else '[WARN] 未在 /v1/models 列表中找到，仍可直接调用尝试'}")
    except Exception as exc:
        print(f"OpenAI API 连通性   : [FAIL] {exc}", file=sys.stderr)
        return 1
    print("==================================================================")
    return 0


def build_user_prompt(args: argparse.Namespace) -> str:
    parts: list[str] = []
    if args.prompt_file:
        p = Path(args.prompt_file)
        if not p.is_file():
            raise FileNotFoundError(f"输入文件不存在: {p}")
        parts.append(p.read_text(encoding="utf-8", errors="replace").strip())

    if args.message:
        parts.append(" ".join(args.message).strip())

    if not parts and not sys.stdin.isatty():
        stdin_text = sys.stdin.read().strip()
        if stdin_text:
            parts.append(stdin_text)

    if args.attach:
        for attach_str in args.attach:
            ap = Path(attach_str)
            if not ap.is_file():
                raise FileNotFoundError(f"附加文件不存在: {ap}")
            content = ap.read_text(encoding="utf-8", errors="replace")
            parts.append(f"\n### Attached File: `{ap}`\n```\n{content}\n```")

    final_prompt = "\n\n".join(p for p in parts if p).strip()
    if not final_prompt:
        raise ValueError("未提供聊天内容。请传入消息文本、--file 或通过标准输入传入。")
    return final_prompt


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Gemini/Codex 与 OpenAI GPT (默认 gpt-6.2-sol) 多轮探讨工具"
    )
    parser.add_argument("message", nargs="*", help="发送给 GPT 的消息内容")
    parser.add_argument("-s", "--session", default=None, help="会话名称（传 latest 可续接最近一次会话；不传则新建时间戳会话）")
    parser.add_argument("-m", "--model", default=DEFAULT_MODEL, help=f"模型名称（默认: {DEFAULT_MODEL}）")
    parser.add_argument(
        "-r",
        "--reasoning-effort",
        default=DEFAULT_REASONING_EFFORT,
        choices=["low", "medium", "high", "xhigh", "none"],
        help=f"推理强度（默认: {DEFAULT_REASONING_EFFORT}）",
    )
    parser.add_argument("--system", default=DEFAULT_SYSTEM_PROMPT, help="新建会话时的 System Prompt")
    parser.add_argument("-f", "--file", dest="prompt_file", default=None, help="从文件读取发送内容")
    parser.add_argument("-a", "--attach", action="append", default=[], help="附带本地代码或文档文件（可多次指定）")
    parser.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL", DEFAULT_BASE_URL), help="OpenAI API Base URL")
    parser.add_argument("--api-key-file", default=str(DEFAULT_API_KEY_FILE), help="API Key 文件路径")
    parser.add_argument(
        "--proxy",
        default=os.environ.get("GPT_CHAT_PROXY", "auto"),
        help="代理地址；auto 使用系统 HTTPS_PROXY/ALL_PROXY，未配置则直连；none 强制直连",
    )
    parser.add_argument("--timeout", type=int, default=900, help="单次请求最大超时时间（秒，默认 900s = 15min）")
    parser.add_argument("--no-stream", action="store_true", help="关闭流式输出（默认开启实时流式输出）")
    parser.add_argument("--check", action="store_true", help="检查所配置代理与 OpenAI API 连通性")
    parser.add_argument("--list", action="store_true", help="列出所有历史探讨会话")
    parser.add_argument("--show", action="store_true", help="查看指定会话（配合 -s 使用，默认 latest）")
    parser.add_argument("--reset", action="store_true", help="重置指定会话后再发送")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")

    args = parser.parse_args()
    os.umask(0o077)
    if args.proxy and args.proxy.lower() in {"none", "direct", "off"}:
        args.proxy = None

    if args.check:
        return cmd_check(args)
    if args.list:
        return cmd_list()
    if args.show:
        return cmd_show(args.session or "latest")

    # 1. Check the configured proxy, if any
    ready, info = check_proxy_ready(args.proxy)
    if not ready:
        print_proxy_not_ready_error(info)
        return 2

    # 2. Load API key and build user prompt
    try:
        api_key = load_api_key(Path(args.api_key_file).expanduser() if args.api_key_file else None)
        user_prompt = build_user_prompt(args)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    model = normalize_model(args.model)
    sid, json_path, md_path = resolve_session_path(args.session)

    if args.reset and json_path.is_file():
        json_path.unlink(missing_ok=True)
        md_path.unlink(missing_ok=True)

    session_data = load_session(json_path, sid, model, args.system)
    session_data["model"] = model
    session_data["messages"].append({"role": "user", "content": user_prompt})

    payload: dict[str, object] = {
        "model": model,
        "messages": session_data["messages"],
    }
    if args.reasoning_effort and args.reasoning_effort != "none":
        payload["reasoning_effort"] = args.reasoning_effort

    prompt_chars = sum(len(str(m.get("content", ""))) for m in session_data["messages"])
    proxy_desc = "configured proxy" if selected_proxy(args.proxy) else "direct"
    print(
        f"[🚀 发送请求 -> Model: {model} (effort={args.reasoning_effort}) | "
        f"Session: {sid} | Context: {prompt_chars} chars | Proxy: {proxy_desc}]",
        file=sys.stderr,
        flush=True,
    )

    stream_stdout = (not args.json) and (not args.no_stream)
    max_attempts = 2
    assistant_msg = ""
    resolved_model = model
    usage: dict[str, object] = {}
    t0 = time.time()

    for attempt in range(1, max_attempts + 1):
        attempt_start = time.time()
        try:
            assistant_msg, resolved_model, usage = stream_chat_completion_curl(
                api_key,
                payload,
                base_url=args.base_url,
                proxy_url=args.proxy,
                info=info,
                timeout=args.timeout,
                stream_stdout=stream_stdout,
            )
            break
        except Exception as exc:
            attempt_elapsed = time.time() - attempt_start
            # Only retry if it failed quickly (<45s, e.g. transient tunnel reset)
            if attempt < max_attempts and attempt_elapsed < 45:
                print(
                    f"[WARN] 第 {attempt} 次连接快速失败 ({attempt_elapsed:.1f}s): {exc}，2s 后重试...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(2)
                continue
            print(f"[ERROR] 调用 GPT ({model}) 失败: {exc}", file=sys.stderr)
            return 1

    elapsed = time.time() - t0
    if not assistant_msg:
        print(f"[ERROR] GPT 返回内容为空。", file=sys.stderr)
        return 1

    turn_idx = int(session_data.get("turn_count", 0)) + 1
    ts = format_ts()
    session_data["turn_count"] = turn_idx
    session_data["updated_at"] = ts
    session_data["total_tokens"] = int(session_data.get("total_tokens", 0)) + int(usage.get("total_tokens", 0))
    session_data["messages"].append({"role": "assistant", "content": assistant_msg})
    session_data.setdefault("turns", []).append({
        "turn": turn_idx,
        "timestamp": ts,
        "model": resolved_model,
        "reasoning_effort": args.reasoning_effort,
        "elapsed_sec": round(elapsed, 2),
        "usage": usage,
        "user": user_prompt,
        "assistant": assistant_msg,
    })

    save_session(session_data, json_path, md_path)

    if args.json:
        out = {
            "session_id": sid,
            "turn": turn_idx,
            "model": resolved_model,
            "reasoning_effort": args.reasoning_effort,
            "elapsed_sec": round(elapsed, 2),
            "usage": usage,
            "session_json": str(json_path),
            "session_md": str(md_path),
            "reply": assistant_msg,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        if not stream_stdout:
            print(assistant_msg)
        print(
            f"[✅ Session: {sid} | Turn: {turn_idx} | Model: {resolved_model} "
            f"(effort={args.reasoning_effort}) | Time: {elapsed:.1f}s | "
            f"Tokens: {usage.get('total_tokens', '?')} (reasoning={usage.get('completion_tokens_details', {}).get('reasoning_tokens', '?')})]",
            file=sys.stderr,
        )
        print(f"[📄 Log: {md_path}]", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
