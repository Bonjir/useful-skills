#!/usr/bin/env python3
"""Gemini/Codex Pilot for controlling user's personal codex-my sessions.

Allows the lead Agent (or user) to:
1. List / search all codex-my sessions across local SQLite and shared session-sync bundles.
2. Inspect the recent turns, commands, and context of any existing codex-my session.
3. Resume a specified codex-my session (by name/alias, UUID, or --last) OR create a new
   named codex-my session to direct GPT (codex-my) to execute coding/system tasks.
4. Pull before resuming when needed and attempt `codex-sync push` after the turn
   unless --no-push is selected. Report synchronization failures separately.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zipfile


SHANGHAI_TZ = dt.timezone(dt.timedelta(hours=8))
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

PILOT_ROOT = Path(__file__).resolve().parent
DATA_HOME = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))).expanduser()
RESULTS_DIR = Path(os.environ.get("CODEX_PILOT_RESULTS_DIR", str(DATA_HOME / "gemini-codex-pilot/results"))).expanduser()
WORKSPACE_ROOT = Path(os.environ.get("CODEX_PILOT_WORKSPACE", str(Path.cwd()))).expanduser().resolve()


def configured_command(variable: str, default: str) -> Path:
    value = os.path.expanduser(os.environ.get(variable, default))
    return Path(shutil.which(value) or value)


CODEX_MY_SH = configured_command("CODEX_PILOT_CODEX_COMMAND", "codex-my")
CODEX_SYNC_SH = configured_command("CODEX_PILOT_SYNC_COMMAND", "codex-sync")
CODEX_HOME_DEFAULT = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
_auth_source = os.environ.get("CODEX_PILOT_AUTH_FILE", "")
CODEX_AUTH_SRC = Path(_auth_source).expanduser() if _auth_source else None
DEFAULT_MODEL = os.environ.get("CODEX_PILOT_MODEL", "gpt-6.1-sol")
DEFAULT_REASONING_EFFORT = os.environ.get("CODEX_PILOT_REASONING_EFFORT", "high")
DEFAULT_NEW_SESSION_DOCS: tuple[Path, ...] = tuple(
    Path(item).expanduser() for item in os.environ.get("CODEX_PILOT_DEFAULT_DOCS", "").split(os.pathsep) if item
)

INJECTED_DOCS_MARKER = "<!-- CODEX_PILOT_DEFAULT_DOCS_START -->"


def now_shanghai() -> dt.datetime:
    return dt.datetime.now(SHANGHAI_TZ)


def format_ts(when: dt.datetime | None = None) -> str:
    return (when or now_shanghai()).strftime("%Y-%m-%d %H:%M:%S")


def ts_from_epoch(epoch_sec: int | float | None) -> str:
    if not epoch_sec:
        return "-"
    try:
        return dt.datetime.fromtimestamp(float(epoch_sec), tz=SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(epoch_sec)


def get_codex_my_paths() -> tuple[Path, Path, Path]:
    codex_home = Path(os.environ.get("CODEX_MY_HOME", str(CODEX_HOME_DEFAULT))).expanduser().resolve()
    sqlite_home = Path(
        os.environ.get("CODEX_MY_SQLITE_HOME", os.environ.get("CODEX_SQLITE_HOME", str(codex_home)))
    ).expanduser().resolve()
    sync_root = Path(
        os.environ.get("CODEX_MY_SYNC_ROOT", str(codex_home / "session-sync"))
    ).expanduser().resolve()
    return codex_home, sqlite_home, sync_root


def build_codex_my_env(codex_home: Path, sqlite_home: Path, sync_root: Path) -> dict[str, str]:
    """Build a clean environment for codex-my / codex-sync, isolated from parent EPT Codex."""
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k.startswith(("CODEX_", "EPT_", "OPENAI_")):
            continue
        env[k] = v

    proxy = os.environ.get("CODEX_PILOT_PROXY", "inherit")
    if proxy != "inherit":
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            env.pop(key, None)
        if proxy.lower() not in {"", "none", "direct", "off"}:
            env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy, http_proxy=proxy, https_proxy=proxy)

    env.update({
        "CODEX_HOME": str(codex_home),
        "CODEX_SQLITE_HOME": str(sqlite_home),
        "CODEX_SYNC_ROOT": str(sync_root),
        "CODEX_BASE_DIR": str(WORKSPACE_ROOT),
    })
    return env


def ensure_codex_my_Runtime(codex_home: Path, sqlite_home: Path) -> None:
    codex_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    sqlite_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    if CODEX_AUTH_SRC is not None and CODEX_AUTH_SRC.is_file():
        dst_auth = codex_home / "auth.json"
        if CODEX_AUTH_SRC.resolve() != dst_auth.resolve():
            shutil.copy2(CODEX_AUTH_SRC, dst_auth)
        os.chmod(dst_auth, 0o600)


def is_port_listening(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def find_active_codex_my_processes(sqlite_home: Path) -> list[dict[str, object]]:
    """Detect currently running interactive codex-my processes in this container."""
    active: list[dict[str, object]] = []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return active
    my_pid = os.getpid()
    sqlite_marker = str(sqlite_home)
    for entry in proc_root.iterdir():
        if not entry.name.isdecimal():
            continue
        pid = int(entry.name)
        if pid == my_pid:
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        args = [p.decode("utf-8", errors="ignore") for p in raw.split(b"\x00") if p]
        if not args:
            continue
        exe_name = Path(args[0]).name
        if exe_name != "codex":
            continue
        cmdline_str = " ".join(args)
        if sqlite_marker not in cmdline_str:
            continue
        if "app-server" in args:
            continue
        resume_target = None
        if "resume" in args:
            idx = args.index("resume")
            for cand in args[idx + 1:]:
                if not cand.startswith("-"):
                    resume_target = cand
                    break
        active.append({
            "pid": pid,
            "args": args,
            "resume_target": resume_target,
        })
    return active


def check_proxy_status() -> tuple[bool, dict[str, object]]:
    from urllib.parse import urlsplit
    proxy = os.environ.get("CODEX_PILOT_PROXY", "inherit")
    if proxy == "inherit":
        proxy = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
                 or os.environ.get("ALL_PROXY") or os.environ.get("all_proxy") or "")
    if proxy.lower() in {"", "none", "direct", "off"}:
        return True, {"configured": False}
    parsed = urlsplit(proxy)
    if parsed.scheme not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname:
        raise ValueError("CODEX_PILOT_PROXY 必须为代理 URL、inherit 或 none")
    port = parsed.port or (443 if parsed.scheme == "https" else 1080 if parsed.scheme.startswith("socks") else 80)
    return is_port_listening(parsed.hostname, port), {"configured": True}


def print_proxy_error(info: dict[str, object]) -> None:
    print("[ERROR] 无法连接所配置代理；请检查 CODEX_PILOT_PROXY 或系统代理变量。", file=sys.stderr)


def latest_state_db(sqlite_home: Path) -> Path | None:
    candidates = []
    for p in sqlite_home.glob("state_*.sqlite"):
        m = re.fullmatch(r"state_(\d+)\.sqlite", p.name)
        if m:
            candidates.append((int(m.group(1)), p))
    if not candidates:
        return None
    return max(candidates, key=lambda x: x[0])[1]


def read_session_index_map(codex_home: Path) -> dict[str, str]:
    index_path = codex_home / "session_index.jsonl"
    mapping: dict[str, str] = {}
    if not index_path.is_file():
        return mapping
    with index_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                item = json.loads(line)
                if isinstance(item, dict) and item.get("id") and item.get("thread_name"):
                    mapping[str(item["id"]).lower()] = str(item["thread_name"])
            except Exception:
                continue
    return mapping


def append_session_alias(codex_home: Path, session_id: str, alias: str) -> None:
    if not alias or alias == session_id:
        return
    index_path = codex_home / "session_index.jsonl"
    record = {
        "id": session_id,
        "thread_name": alias,
        "updated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with index_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def normalize_and_validate_new_session_name(raw_name: str | None) -> str:
    """Enforce naming convention for new sessions:
    gemini-<项目大类：如demo>-<项目名：如app>-<任务名称：如bugfix>
    """
    if not raw_name or not raw_name.strip():
        raise ValueError(
            "创建新会话 (--new) 时必须通过 -n/--name 为会话起名（等效于 /rename）！\n"
            "起名规则：gemini-<项目大类：如demo>-<项目名：如app>-<任务名称：如bugfix>\n"
            "示例：-n gemini-demo-app-bugfix"
        )
    name = raw_name.strip()
    if name.lower().startswith("gemini-"):
        name = "gemini-" + name[7:]
    else:
        name = "gemini-" + name

    parts = [seg.strip() for seg in name.split("-")]
    if len(parts) < 4 or any(not seg for seg in parts[:4]):
        raise ValueError(
            f"新会话名称 {raw_name!r} (归一化后: {name!r}) 不符合起名规则！\n"
            "必须包含完整四段结构：gemini-<项目大类：如demo>-<项目名：如app>-<任务名称：如bugfix>\n"
            "示例：gemini-demo-app-bugfix"
        )
    return name


def load_local_sessions(codex_home: Path, sqlite_home: Path) -> dict[str, dict[str, object]]:
    state_db = latest_state_db(sqlite_home)
    index_map = read_session_index_map(codex_home)
    sessions: dict[str, dict[str, object]] = {}
    if state_db is None or not state_db.is_file():
        return sessions
    with contextlib.closing(sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM threads ORDER BY updated_at DESC").fetchall()
    for r in rows:
        d = dict(r)
        sid = str(d.get("id", "")).lower()
        if not UUID_RE.fullmatch(sid):
            continue
        rp = str(d.get("rollout_path", ""))
        if ".codex-sync-dependencies" in rp:
            continue
        name = d.get("name") or index_map.get(sid)
        sessions[sid] = {
            "session_id": sid,
            "name": name,
            "title": d.get("title") or d.get("preview") or "",
            "updated_at": int(d.get("updated_at") or 0),
            "model": d.get("model") or DEFAULT_MODEL,
            "reasoning_effort": d.get("reasoning_effort") or "high",
            "cwd": d.get("cwd") or str(WORKSPACE_ROOT),
            "rollout_path": rp,
            "archived": int(d.get("archived") or 0),
            "source": d.get("source") or "cli",
            "in_local": True,
            "in_bundle": False,
            "bundle_exported_at": None,
        }
    return sessions


def load_bundle_sessions(sync_root: Path) -> dict[str, dict[str, object]]:
    bundles_dir = sync_root / "bundles"
    bundles: dict[str, dict[str, object]] = {}
    if not bundles_dir.is_dir():
        return bundles
    for bp in bundles_dir.glob("*.codexsync"):
        try:
            with zipfile.ZipFile(bp, "r") as zf:
                manifest = json.loads(zf.read("manifest.json"))
            sid = str(manifest.get("session_id", bp.stem)).lower()
            if not UUID_RE.fullmatch(sid):
                continue
            alias = manifest.get("alias")
            if alias == sid:
                alias = None
            mtime = int(bp.stat().st_mtime)
            bundles[sid] = {
                "session_id": sid,
                "name": alias,
                "exported_at": manifest.get("exported_at"),
                "bundle_mtime": mtime,
                "bundle_path": str(bp),
                "projection": manifest.get("projection", {}),
                "rollout_rel": manifest.get("rollout", {}).get("relative_path", ""),
            }
        except Exception:
            continue
    return bundles


def merge_catalog(codex_home: Path, sqlite_home: Path, sync_root: Path) -> list[dict[str, object]]:
    local_map = load_local_sessions(codex_home, sqlite_home)
    bundle_map = load_bundle_sessions(sync_root)
    active_procs = find_active_codex_my_processes(sqlite_home)

    all_ids = set(local_map.keys()) | set(bundle_map.keys())
    merged: list[dict[str, object]] = []
    for sid in all_ids:
        loc = local_map.get(sid)
        bun = bundle_map.get(sid)
        if loc and bun:
            entry = dict(loc)
            if not entry.get("name") and bun.get("name"):
                entry["name"] = bun["name"]
            entry["in_bundle"] = True
            entry["bundle_exported_at"] = bun.get("exported_at")
            entry["bundle_mtime"] = bun.get("bundle_mtime", 0)
            entry["status"] = "local+synced"
        elif loc:
            entry = dict(loc)
            entry["bundle_mtime"] = 0
            entry["status"] = "local-only"
        else:
            assert bun is not None
            entry = {
                "session_id": sid,
                "name": bun.get("name"),
                "title": f"(未导入本地，同步包项目数: {bun.get('projection', {}).get('thread_items', '?')})",
                "updated_at": bun.get("bundle_mtime", 0),
                "model": "-",
                "reasoning_effort": "-",
                "cwd": str(WORKSPACE_ROOT),
                "rollout_path": str(codex_home / bun["rollout_rel"]) if bun.get("rollout_rel") else "",
                "archived": 0,
                "source": "bundle",
                "in_local": False,
                "in_bundle": True,
                "bundle_exported_at": bun.get("exported_at"),
                "bundle_mtime": bun.get("bundle_mtime", 0),
                "status": "bundle-only",
            }

        # Check if active in TUI
        active_pids = []
        for proc in active_procs:
            rt = proc.get("resume_target")
            if rt and (rt.lower() == sid or (entry.get("name") and rt == entry.get("name"))):
                active_pids.append(proc["pid"])
        entry["active_tui_pids"] = active_pids
        if active_pids:
            entry["status"] = f"ACTIVE-TUI(pid={','.join(map(str, active_pids))})"
        merged.append(entry)

    merged.sort(key=lambda x: int(x.get("updated_at") or 0), reverse=True)
    return merged


def resolve_session(
    query: str,
    codex_home: Path,
    sqlite_home: Path,
    sync_root: Path,
) -> dict[str, object]:
    catalog = merge_catalog(codex_home, sqlite_home, sync_root)
    if not catalog:
        raise RuntimeError("当前没有任何本地或已同步的 codex-my 会话。")

    if query == "latest" or query == "--last":
        return catalog[0]

    q_lower = query.strip().lower()
    if UUID_RE.fullmatch(q_lower):
        for item in catalog:
            if item["session_id"] == q_lower:
                return item
        raise RuntimeError(f"未找到 UUID 为 {query} 的会话（本地 SQLite 与 session-sync 均无此会话）。")

    # 1. Exact name match
    exact = [item for item in catalog if item.get("name") == query.strip()]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        # Pick most recently updated
        return exact[0]

    # 2. Case-insensitive exact name match
    ci_exact = [item for item in catalog if str(item.get("name") or "").lower() == q_lower]
    if ci_exact:
        return ci_exact[0]

    # 3. Substring match on name or UUID prefix
    sub = [
        item for item in catalog
        if q_lower in str(item.get("name") or "").lower() or item["session_id"].startswith(q_lower)
    ]
    if len(sub) == 1:
        return sub[0]
    if len(sub) > 1:
        choices = ", ".join(f"{x.get('name') or '未命名'}({x['session_id'][:8]})" for x in sub[:5])
        raise RuntimeError(f"会话标识 {query!r} 匹配到多个会话: {choices}，请提供更精确的名称或 UUID。")

    raise RuntimeError(f"未找到匹配 {query!r} 的会话。可用 --list 或 --search 查看现有会话。")


def parse_rollout_turns(rollout_path: Path, max_turns: int = 5) -> list[dict[str, object]]:
    if not rollout_path.is_file():
        return []
    turns: list[dict[str, object]] = []
    current_turn: dict[str, object] | None = None

    with rollout_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            rtype = rec.get("type")
            payload = rec.get("payload")
            if not isinstance(payload, dict):
                continue

            if rtype == "event_msg":
                ev_type = payload.get("type")
                if ev_type == "task_started":
                    current_turn = {
                        "timestamp": rec.get("timestamp", ""),
                        "user_messages": [],
                        "assistant_messages": [],
                        "commands": [],
                    }
                    turns.append(current_turn)
                elif ev_type == "user_message":
                    if current_turn is None:
                        current_turn = {
                            "timestamp": rec.get("timestamp", ""),
                            "user_messages": [],
                            "assistant_messages": [],
                            "commands": [],
                        }
                        turns.append(current_turn)
                    msg = payload.get("message", "")
                    if msg:
                        if INJECTED_DOCS_MARKER in msg:
                            msg = msg.split(INJECTED_DOCS_MARKER, 1)[0].rstrip() + "\n\n*[系统自动注入: 用户配置的准则文档]*"
                        current_turn["user_messages"].append(msg)
                elif ev_type == "agent_message":
                    if current_turn is not None:
                        msg = payload.get("message", "")
                        if msg:
                            current_turn["assistant_messages"].append(msg)
                elif ev_type == "exec_command_end":
                    if current_turn is not None:
                        cmd_list = payload.get("command") or []
                        cmd_str = " ".join(map(str, cmd_list)) if isinstance(cmd_list, list) else str(cmd_list)
                        exit_code = payload.get("exit_code")
                        current_turn["commands"].append(f"`{cmd_str[:120]}` (exit={exit_code})")

            elif rtype == "response_item":
                # Fallback for exec-mode or direct message items if event_msg wasn't emitted
                role = payload.get("role")
                p_type = payload.get("type")
                if p_type == "message" and role in ("user", "assistant"):
                    texts = []
                    for c in payload.get("content") or []:
                        if isinstance(c, dict) and c.get("type") in ("input_text", "output_text") and c.get("text"):
                            t = str(c["text"])
                            if not t.startswith(("<environment_context>", "# AGENTS.md instructions", "<permissions instructions>", "<collaboration_mode>", "<skills_instructions>")):
                                texts.append(t)
                    if texts:
                        joined = "\n".join(texts).strip()
                        if role == "user" and INJECTED_DOCS_MARKER in joined:
                            joined = joined.split(INJECTED_DOCS_MARKER, 1)[0].rstrip() + "\n\n*[系统自动注入: 用户配置的准则文档]*"
                        if current_turn is None:
                            current_turn = {
                                "timestamp": rec.get("timestamp", ""),
                                "user_messages": [],
                                "assistant_messages": [],
                                "commands": [],
                            }
                            turns.append(current_turn)
                        target_list = current_turn["user_messages"] if role == "user" else current_turn["assistant_messages"]
                        if not target_list or target_list[-1] != joined:
                            target_list.append(joined)

    return turns[-max_turns:] if max_turns > 0 else turns


def run_codex_sync(
    action: str,
    target: str,
    env: dict[str, str],
    alias: str | None = None,
) -> tuple[int, str]:
    if not CODEX_SYNC_SH.is_file():
        return 127, "未找到同步工具；请配置 CODEX_PILOT_SYNC_COMMAND"
    cmd = [str(CODEX_SYNC_SH), action, target]
    if action == "push" and alias:
        cmd.extend(["--alias", alias])
    res = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    out = (res.stdout + "\n" + res.stderr).strip()
    return res.returncode, out


def finalize_session_sqlite_metadata(
    sqlite_home: Path,
    codex_home: Path,
    session_id: str,
    alias: str | None = None,
    is_new_session: bool = False,
    clean_user_prompt: str | None = None,
) -> None:
    """Ensure the session is marked source='cli' and has its alias in state_*.sqlite & session_index.jsonl."""
    state_db = latest_state_db(sqlite_home)
    if state_db is None or not state_db.is_file():
        return
    with contextlib.closing(sqlite3.connect(state_db, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        row = conn.execute("SELECT id, name, rollout_path FROM threads WHERE id=?", (session_id,)).fetchone()
        if row is None:
            return
        effective_name = alias or row["name"]
        if effective_name:
            conn.execute(
                "UPDATE threads SET source='cli', originator='codex-tui', name=? WHERE id=?",
                (effective_name, session_id),
            )
        else:
            conn.execute(
                "UPDATE threads SET source='cli', originator='codex-tui' WHERE id=?",
                (session_id,),
            )
        if is_new_session and clean_user_prompt:
            short_title = " ".join(clean_user_prompt.strip().split())[:120]
            conn.execute(
                "UPDATE threads SET title=?, first_user_message=? WHERE id=?",
                (short_title, clean_user_prompt.strip(), session_id),
            )
        conn.commit()

        # If this is a brand-new session created by exec (not yet pushed to session-sync),
        # normalize line 0 session_meta in-place with identical byte length so native re-indexing
        # also treats it as a 'cli' session.
        if is_new_session and row["rollout_path"]:
            rp = Path(row["rollout_path"])
            if rp.is_file():
                try:
                    raw = rp.read_bytes()
                    nl = raw.find(b"\n")
                    if nl > 0:
                        line0 = raw[:nl]
                        line0_new = (
                            line0.replace(b'"source":"exec"', b'"source":"cli" ')
                            .replace(b'"originator":"codex_exec"', b'"originator":"codex-tui" ')
                        )
                        if len(line0_new) == len(line0) and line0_new != line0:
                            rp.write_bytes(line0_new + raw[nl:])
                except OSError:
                    pass

    if alias:
        append_session_alias(codex_home, session_id, alias)


def cmd_check(args: argparse.Namespace) -> int:
    codex_home, sqlite_home, sync_root = get_codex_my_paths()
    ensure_codex_my_Runtime(codex_home, sqlite_home)
    ready, info = check_proxy_status()
    state_db = latest_state_db(sqlite_home)
    bundles_dir = sync_root / "bundles"
    bundle_count = len(list(bundles_dir.glob("*.codexsync"))) if bundles_dir.is_dir() else 0
    local_sessions = load_local_sessions(codex_home, sqlite_home)
    active_procs = find_active_codex_my_processes(sqlite_home)

    print("==================== Gemini-Codex-Pilot 状态检查 ====================")
    print(f"时间 (Asia/Shanghai) : {format_ts()}")
    print(f"代理配置            : {'已配置' if info['configured'] else '直连'}")
    print(f"代理端口检查        : {'[OK]' if ready else '[FAIL]'}")
    print(f"codex-my 启动器      : {'[OK] ' + str(CODEX_MY_SH) if CODEX_MY_SH.is_file() else '[FAIL] 缺失'}")
    print(f"codex-sync 同步工具  : {'[OK] ' + str(CODEX_SYNC_SH) if CODEX_SYNC_SH.is_file() else '[FAIL] 缺失'}")
    print(f"默认操控模型         : {DEFAULT_MODEL} (reasoning_effort={DEFAULT_REASONING_EFFORT})")
    docs_ok = all(d.is_file() for d in DEFAULT_NEW_SESSION_DOCS)
    docs_names = ", ".join(d.name for d in DEFAULT_NEW_SESSION_DOCS)
    print(f"新会话默认准则文档   : {'[OK]' if docs_ok else '[WARN] 部分缺失'} ({docs_names})")
    print(f"CODEX_HOME           : {codex_home}")
    print(f"CODEX_SQLITE_HOME    : {sqlite_home} ({state_db.name if state_db else '未初始化'})")
    print(f"会话统计             : 本地 {len(local_sessions)} 个 | 共享同步包 {bundle_count} 个 | 终端活跃 TUI {len(active_procs)} 个")
    if active_procs:
        for p in active_procs:
            print(f"  - 活跃 TUI 进程 PID {p['pid']}: resume_target={p.get('resume_target')}")
    print("=====================================================================")
    if not ready:
        print_proxy_error(info)
        return 2
    return 0 if CODEX_MY_SH.is_file() and CODEX_SYNC_SH.is_file() else 1


def cmd_list(args: argparse.Namespace) -> int:
    codex_home, sqlite_home, sync_root = get_codex_my_paths()
    catalog = merge_catalog(codex_home, sqlite_home, sync_root)
    if args.search:
        kw = args.search.strip().lower()
        catalog = [
            x for x in catalog
            if kw in str(x.get("name") or "").lower()
            or kw in str(x.get("title") or "").lower()
            or kw in str(x.get("session_id") or "").lower()
        ]
    limit = args.limit or 25
    shown = catalog[:limit]
    print(f"共找到 {len(catalog)} 个 codex-my 会话（显示前 {len(shown)} 个）：")
    print(f"{'SESSION_ID':<38} {'NAME / ALIAS':<30} {'STATUS':<20} {'UPDATED (Shanghai)':<20}")
    print("-" * 112)
    for item in shown:
        sid = str(item["session_id"])
        name = str(item.get("name") or "(未命名)")
        if len(name) > 28:
            name = name[:27] + "…"
        status = str(item.get("status", ""))
        updated = ts_from_epoch(item.get("updated_at"))
        preview = str(item.get("title") or "").replace("\n", " ").strip()
        if len(preview) > 75:
            preview = preview[:74] + "…"
        print(f"{sid:<38} {name:<30} {status:<20} {updated:<20}")
        if preview:
            print(f"    └─ 预览: {preview}")
    return 0


def cmd_rename(args: argparse.Namespace) -> int:
    codex_home, sqlite_home, sync_root = get_codex_my_paths()
    ensure_codex_my_Runtime(codex_home, sqlite_home)
    env = build_codex_my_env(codex_home, sqlite_home, sync_root)
    if not args.session:
        print("[ERROR] 使用 --rename 时必须通过 -s <会话名或UUID> 指定目标会话。", file=sys.stderr)
        return 1
    try:
        new_alias = normalize_and_validate_new_session_name(args.rename)
        session = resolve_session(args.session, codex_home, sqlite_home, sync_root)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    sid = str(session["session_id"])
    if not session.get("in_local"):
        rc, out = run_codex_sync("pull", sid, env)
        if rc != 0:
            print(f"[ERROR] codex-sync pull 失败:\n{out}", file=sys.stderr)
            return rc

    finalize_session_sqlite_metadata(sqlite_home, codex_home, sid, alias=new_alias, is_new_session=False)
    rc, out = run_codex_sync("push", sid, env, alias=new_alias)
    if rc == 0:
        print(f"[✅ 会话已重命名 (/rename) 并同步]: {sid} -> {new_alias}\n{out}")
    else:
        print(f"[❌ 重命名后 codex-sync push 失败 (exit={rc})]:\n{out}", file=sys.stderr)
    return rc


def cmd_inspect(args: argparse.Namespace) -> int:
    codex_home, sqlite_home, sync_root = get_codex_my_paths()
    ensure_codex_my_Runtime(codex_home, sqlite_home)
    env = build_codex_my_env(codex_home, sqlite_home, sync_root)

    target_query = args.session or "latest"
    session = resolve_session(target_query, codex_home, sqlite_home, sync_root)
    sid = str(session["session_id"])

    if not session.get("in_local") or args.pull:
        print(f"[🔄 会话 {sid} 尚未导入本容器（或请求了 --pull），正在执行 codex-sync pull...]", file=sys.stderr)
        rc, out = run_codex_sync("pull", sid, env)
        if rc != 0:
            print(f"[WARN] codex-sync pull 返回码 {rc}:\n{out}", file=sys.stderr)
        session = resolve_session(sid, codex_home, sqlite_home, sync_root)

    rp = Path(str(session.get("rollout_path") or ""))
    turns = parse_rollout_turns(rp, max_turns=args.turns)

    print(f"# 会话详情: `{session.get('name') or '(未命名)'}` (`{sid}`)")
    print(f"- **状态**: `{session.get('status')}`")
    print(f"- **模型**: `{session.get('model')} (effort={session.get('reasoning_effort')})`")
    print(f"- **工作目录 (cwd)**: `{session.get('cwd')}`")
    print(f"- **最后更新**: `{ts_from_epoch(session.get('updated_at'))}`")
    print(f"- **Rollout 路径**: `{rp}`")
    print()
    if not turns:
        print("*(未能从 rollout 文件解析出最近回合记录)*")
        return 0

    print(f"## 最近 {len(turns)} 个回合记录")
    for idx, t in enumerate(turns, 1):
        print(f"\n### Turn -{len(turns) - idx + 1} ({t.get('timestamp', '')})")
        for u in t.get("user_messages", []):
            u_short = u if len(u) <= 1200 else (u[:1200] + "\n...[截断]...")
            print(f"**[User / Pilot]**:\n{u_short}\n")
        cmds = t.get("commands", [])
        if cmds:
            print(f"**[Executed Commands ({len(cmds)})]**:")
            for c in cmds[-10:]:
                print(f"- {c}")
            print()
        for a in t.get("assistant_messages", []):
            a_short = a if len(a) <= 2000 else (a[:2000] + "\n...[截断]...")
            print(f"**[Codex-My (GPT)]**:\n{a_short}\n")
    return 0


def build_prompt_text(args: argparse.Namespace) -> tuple[str, str, list[str]]:
    parts: list[str] = []
    if args.prompt_file:
        pf = Path(args.prompt_file)
        if not pf.is_file():
            raise FileNotFoundError(f"指令文件不存在: {pf}")
        parts.append(pf.read_text(encoding="utf-8", errors="replace").strip())
    if args.prompt:
        parts.append(" ".join(args.prompt).strip())
    if not parts and not sys.stdin.isatty():
        stdin_text = sys.stdin.read().strip()
        if stdin_text:
            parts.append(stdin_text)
    if args.attach:
        for a in args.attach:
            ap = Path(a)
            if not ap.is_file():
                raise FileNotFoundError(f"附加文件不存在: {ap}")
            parts.append(f"\n### 附加参考文件: `{ap}`\n```\n{ap.read_text(encoding='utf-8', errors='replace')}\n```")
    clean_user_text = "\n\n".join(p for p in parts if p).strip()
    if not clean_user_text:
        raise ValueError("未提供发送给 codex-my 的任务指令。请传入指令文本、-f <file> 或通过 stdin 传入。")

    injected_docs: list[str] = []
    full_text = clean_user_text
    if args.new and not getattr(args, "no_default_docs", False):
        doc_blocks: list[str] = [
            INJECTED_DOCS_MARKER,
            "---",
            "## 【系统默认注入：本会话必须严格遵守的全局准则文档】",
            "以下用户配置的准则文档已在创建新会话时默认提供给你，请在本会话的所有分析、代码修改、实验执行与目录管理中严格遵守：",
        ]
        for idx, doc_path in enumerate(DEFAULT_NEW_SESSION_DOCS, 1):
            if doc_path.is_file():
                injected_docs.append(str(doc_path))
                content = doc_path.read_text(encoding="utf-8", errors="replace").strip()
                doc_blocks.append(f"\n### 准则文档 {idx}: `{doc_path}`\n```markdown\n{content}\n```")
        if injected_docs:
            full_text = clean_user_text + "\n\n" + "\n".join(doc_blocks)

    return full_text, clean_user_text, injected_docs


def execute_codex_turn(args: argparse.Namespace) -> int:
    codex_home, sqlite_home, sync_root = get_codex_my_paths()
    ensure_codex_my_Runtime(codex_home, sqlite_home)

    ready, proxy_info = check_proxy_status()
    if not ready:
        print_proxy_error(proxy_info)
        return 2

    try:
        prompt_text, clean_user_prompt, injected_docs = build_prompt_text(args)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    env = build_codex_my_env(codex_home, sqlite_home, sync_root)
    is_new = bool(args.new)
    session_info: dict[str, object] | None = None
    target_sid: str | None = None
    target_alias: str | None = args.name

    if is_new:
        try:
            target_alias = normalize_and_validate_new_session_name(args.name)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

    if not is_new:
        if not args.session:
            print("[ERROR] 请通过 -s <会话名或UUID> 指定要继续的会话，或使用 --new 创建新会话。", file=sys.stderr)
            return 1
        try:
            session_info = resolve_session(args.session, codex_home, sqlite_home, sync_root)
        except Exception as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        target_sid = str(session_info["session_id"])
        if not target_alias and session_info.get("name"):
            target_alias = str(session_info["name"])

        active_pids = session_info.get("active_tui_pids") or []
        if active_pids and not args.allow_active:
            print(
                f"[ERROR] 目标会话 {target_alias or target_sid} 当前正在其他终端 TUI 中处于打开状态 (PID: {active_pids})！\n"
                f"为避免 SQLite 写入与 codex-sync 锁冲突，请先在对应终端退出该会话，或确认无冲突后加 --allow-active。",
                file=sys.stderr,
            )
            return 3

        # Auto-pull if session is only in bundle, or bundle is newer than local DB, or --pull requested
        need_pull = (
            not session_info.get("in_local")
            or args.pull
            or (
                session_info.get("in_bundle")
                and int(session_info.get("bundle_mtime") or 0) > int(session_info.get("updated_at") or 0) + 5
            )
        )
        if need_pull and session_info.get("in_bundle"):
            print(
                f"[🔄 正在从 session-sync 导入最新会话状态: {target_alias or target_sid} ({target_sid})...]",
                file=sys.stderr,
                flush=True,
            )
            rc, pull_out = run_codex_sync("pull", target_sid, env)
            if rc != 0:
                print(f"[WARN] codex-sync pull 返回码 {rc}:\n{pull_out}", file=sys.stderr, flush=True)
            session_info = resolve_session(target_sid, codex_home, sqlite_home, sync_root)

        # If session is archived, unarchive it first so codex exec resume can find it
        if session_info.get("archived"):
            subprocess.run(
                ["codex", "-c", f"sqlite_home={json.dumps(str(sqlite_home))}", "unarchive", target_sid],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
            )

    if not CODEX_MY_SH.is_file():
        print("[ERROR] 未找到 Codex 启动器；请配置 CODEX_PILOT_CODEX_COMMAND", file=sys.stderr)
        return 127

    # Invoke the configured launcher directly.
    cmd: list[str] = [str(CODEX_MY_SH)]
    if args.model:
        cmd.extend(["-m", args.model])
    if args.reasoning_effort:
        cmd.extend(["-c", f"model_reasoning_effort={json.dumps(args.reasoning_effort)}"])
    if args.workdir:
        cmd.extend(["-C", str(Path(args.workdir).resolve())])
    elif session_info and session_info.get("cwd"):
        cmd.extend(["-C", str(session_info["cwd"])])

    if is_new:
        cmd.extend(["exec", "--skip-git-repo-check", "--json"])
        for img in args.image or []:
            cmd.extend(["-i", img])
        cmd.append(prompt_text)
    else:
        assert target_sid is not None
        cmd.extend(["exec", "resume", "--all", "--skip-git-repo-check", "--json"])
        for img in args.image or []:
            cmd.extend(["-i", img])
        cmd.extend([target_sid, prompt_text])

    t_start = time.time()
    stop_hb = threading.Event()
    last_activity_desc = ["初始化连接中"]

    def heartbeat_worker() -> None:
        while not stop_hb.wait(20):
            elapsed = int(time.time() - t_start)
            print(
                f"[⏳ codex-my 正在执行任务 ({elapsed}s) | 当前阶段: {last_activity_desc[0]}]",
                file=sys.stderr,
                flush=True,
            )

    hb_thread = threading.Thread(target=heartbeat_worker, daemon=True)
    hb_thread.start()

    effective_model = args.model or DEFAULT_MODEL
    effective_effort = args.reasoning_effort or DEFAULT_REASONING_EFFORT
    mode_label = f"NEW ({target_alias or '未命名'})" if is_new else f"RESUME {target_alias or target_sid} ({target_sid})"
    print(
        f"[🚀 启动 codex-my 操控回合 | 模式: {mode_label} | 模型: {effective_model} ({effective_effort}) | Timeout: {args.timeout}s]",
        file=sys.stderr,
        flush=True,
    )
    if injected_docs:
        short_names = ", ".join(Path(d).name for d in injected_docs)
        print(f"[📚 新会话已默认注入全局准则文档 ({len(injected_docs)} 份): {short_names}]", file=sys.stderr, flush=True)

    proc = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    observed_thread_id: str | None = target_sid
    agent_messages: list[str] = []
    executed_commands: list[dict[str, object]] = []
    file_changes: list[dict[str, object]] = []
    usage_info: dict[str, object] = {}
    turn_errors: list[str] = []

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue

            etype = ev.get("type", "")
            if etype == "thread.started":
                tid = ev.get("thread_id")
                if tid:
                    observed_thread_id = str(tid).lower()
                    last_activity_desc[0] = f"会话已就绪 ({observed_thread_id[:8]})"
                    print(f"[🔗 会话 ID 确认: {observed_thread_id}]", file=sys.stderr, flush=True)
            elif etype == "turn.started":
                last_activity_desc[0] = "模型思考与规划中"
            elif etype == "item.started":
                item = ev.get("item") or {}
                itype = item.get("type")
                if itype == "command_execution":
                    c_str = str(item.get("command") or "")
                    last_activity_desc[0] = f"执行命令: {c_str[:60]}"
                    print(f"[💻 执行命令]: {c_str[:160]}", file=sys.stderr, flush=True)
            elif etype == "item.completed":
                item = ev.get("item") or {}
                itype = item.get("type")
                if itype == "command_execution":
                    c_str = str(item.get("command") or "")
                    ec = item.get("exit_code")
                    out_snip = str(item.get("aggregated_output") or "").strip()
                    executed_commands.append({
                        "command": c_str,
                        "exit_code": ec,
                        "output_preview": out_snip[:500],
                    })
                    last_activity_desc[0] = f"命令完成 (exit={ec})，继续思考"
                    print(f"[✓ 命令完成 (exit={ec})]: {c_str[:120]}", file=sys.stderr, flush=True)
                elif itype == "file_change":
                    changes = item.get("changes") or []
                    file_changes.append(item)
                    paths = [str(c.get("path", "")) for c in changes if isinstance(c, dict)]
                    last_activity_desc[0] = f"修改文件 ({len(paths)} 个)"
                    print(f"[📝 修改文件]: {', '.join(paths[:6])}", file=sys.stderr, flush=True)
                elif itype == "agent_message":
                    txt = str(item.get("text") or "").strip()
                    if txt:
                        agent_messages.append(txt)
                        last_activity_desc[0] = "收到模型消息输出"
                        preview_line = txt.replace("\n", " ")[:140]
                        print(f"[💬 GPT 消息]: {preview_line}", file=sys.stderr, flush=True)
                elif itype == "error":
                    err_msg = str(item.get("message") or item)
                    turn_errors.append(err_msg)
                    print(f"[⚠️ Turn Error]: {err_msg}", file=sys.stderr, flush=True)
            elif etype == "turn.completed":
                usage_info = ev.get("usage") or {}
                last_activity_desc[0] = "回合已完成"
            elif etype == "error":
                err_msg = str(ev.get("message") or ev)
                turn_errors.append(err_msg)
                print(f"[⚠️ Error]: {err_msg}", file=sys.stderr, flush=True)

        stderr_text = proc.stderr.read().strip() if proc.stderr else ""
        ret = proc.wait(timeout=max(10, args.timeout - int(time.time() - t_start)))
    except subprocess.TimeoutExpired:
        proc.kill()
        print(f"[ERROR] codex-my 执行超过最大超时限制 ({args.timeout}s)，已终止。", file=sys.stderr)
        return 124
    finally:
        stop_hb.set()
        if proc.poll() is None:
            proc.kill()

    elapsed = round(time.time() - t_start, 2)
    final_sid = observed_thread_id or target_sid

    # Always normalize SQLite metadata and run codex-sync push if we have a valid session ID
    sync_rc = -1
    sync_output = ""
    if final_sid and UUID_RE.fullmatch(final_sid):
        finalize_session_sqlite_metadata(
            sqlite_home,
            codex_home,
            final_sid,
            alias=target_alias,
            is_new_session=is_new,
            clean_user_prompt=clean_user_prompt,
        )
        if not args.no_push:
            print(
                f"[📤 正在自动执行 codex-sync push {final_sid}"
                f"{' --alias ' + repr(target_alias) if target_alias else ''}...]",
                file=sys.stderr,
                flush=True,
            )
            sync_rc, sync_output = run_codex_sync("push", final_sid, env, alias=target_alias)
            if sync_rc == 0:
                print(f"[✅ codex-sync push 成功]\n{sync_output}", file=sys.stderr, flush=True)
            else:
                print(f"[❌ codex-sync push 失败 (exit={sync_rc})]:\n{sync_output}", file=sys.stderr, flush=True)

    # Save structured audit log in RESULTS_DIR
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = now_shanghai().strftime("%Y%m%d_%H%M%S")
    safe_tag = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "_", str(target_alias or (final_sid[:8] if final_sid else "run")))
    report_base = RESULTS_DIR / f"{stamp}_{safe_tag}"
    report_json = report_base.with_suffix(".json")
    report_md = report_base.with_suffix(".md")

    final_reply = "\n\n---\n\n".join(agent_messages) if agent_messages else ""
    record = {
        "timestamp": format_ts(),
        "mode": "new" if is_new else "resume",
        "session_id": final_sid,
        "alias": target_alias,
        "model": effective_model,
        "reasoning_effort": effective_effort,
        "exit_code": ret,
        "elapsed_sec": elapsed,
        "sync_push_rc": sync_rc,
        "sync_push_output": sync_output,
        "usage": usage_info,
        "injected_default_docs": injected_docs,
        "prompt": clean_user_prompt,
        "executed_commands": executed_commands,
        "file_changes": file_changes,
        "agent_messages": agent_messages,
        "errors": turn_errors,
        "stderr": stderr_text,
    }
    write_audit = os.environ.get("CODEX_PILOT_NO_AUDIT", "0") != "1"
    if write_audit:
        report_json.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    md_lines = [
        f"# Codex-My Pilot 执行报告 (`{target_alias or final_sid}`)",
        "",
        f"- **时间 (上海时区)**: {record['timestamp']}",
        f"- **模式**: `{record['mode']}`",
        f"- **会话 UUID**: `{final_sid}`",
        f"- **会话名称**: `{target_alias or '(未命名)'}`",
        f"- **模型与推理强度**: `{effective_model} (effort={effective_effort})`",
        f"- **耗时**: `{elapsed}s` | **退出码**: `{ret}` | **codex-sync push**: `{'成功' if sync_rc == 0 else f'失败({sync_rc})'}`",
        f"- **Tokens**: `{json.dumps(usage_info, ensure_ascii=False)}`",
        "",
        f"- **默认注入准则文档**: `{', '.join(injected_docs) if injected_docs else '(无 / 续接会话)'}`",
        "",
        "## 1. 下达给 Codex-My 的指令",
        "",
        clean_user_prompt,
        "",
        f"## 2. Codex-My 执行的终端命令 ({len(executed_commands)})",
        "",
    ]
    if executed_commands:
        for idx, c in enumerate(executed_commands, 1):
            md_lines.append(f"{idx}. `{c['command']}` -> `exit={c['exit_code']}`")
    else:
        md_lines.append("*(本回合未执行终端命令)*")

    md_lines.extend([
        "",
        "## 3. Codex-My 最终回复",
        "",
        final_reply or "*(无文本回复)*",
        "",
    ])
    if write_audit:
        report_md.write_text("\n".join(md_lines), encoding="utf-8")

    if args.json:
        print(json.dumps(record, ensure_ascii=False, indent=2))
    else:
        print(
            f"[📊 汇总: Session={target_alias or final_sid} ({final_sid}) | "
            f"Cmds={len(executed_commands)} | Time={elapsed}s | SyncPush={'OK' if sync_rc == 0 else 'FAIL'}]",
            file=sys.stderr,
        )
        print(f"[📄 审计报告: {report_md}]", file=sys.stderr)
        if final_reply:
            print(final_reply)
        elif stderr_text:
            print(f"[ERROR] codex-my 未返回文本消息，stderr:\n{stderr_text}", file=sys.stderr)

    return ret if ret != 0 else (0 if sync_rc in (0, -1) else sync_rc)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="代替用户操控 codex-my 会话（支持继续已有会话、创建新会话、查看历史及自动 codex-sync pull/push）"
    )
    parser.add_argument("prompt", nargs="*", help="发送给 codex-my 的任务指令")
    parser.add_argument("-s", "--session", default=None, help="指定要继续或查看的会话名称/别名或 UUID（传 latest 表示最近会话）")
    parser.add_argument("--new", action="store_true", help="创建一个新的 codex-my 会话")
    parser.add_argument(
        "-n",
        "--name",
        default=None,
        help="会话名称（--new 时必填，等效 /rename，格式：gemini-<项目大类>-<项目名>-<任务名称>）",
    )
    parser.add_argument("-C", "--cd", dest="workdir", default=None, help="指定 codex-my 执行的工作目录")
    parser.add_argument("-m", "--model", default=DEFAULT_MODEL, help=f"指定模型名称（默认: {DEFAULT_MODEL}）")
    parser.add_argument(
        "-r",
        "--reasoning-effort",
        default=DEFAULT_REASONING_EFFORT,
        choices=["low", "medium", "high", "xhigh", "max", "ultra"],
        help=f"指定推理强度（默认: {DEFAULT_REASONING_EFFORT}）",
    )
    parser.add_argument("-f", "--file", dest="prompt_file", default=None, help="从文件读取任务指令")
    parser.add_argument("-a", "--attach", action="append", default=[], help="在指令末尾附带本地文本/代码文件内容（可多次指定）")
    parser.add_argument("-i", "--image", action="append", default=[], help="附带图片文件传给 codex-my（可多次指定）")
    parser.add_argument("--timeout", type=int, default=1800, help="单回合最大超时秒数（默认 1800s = 30min）")
    parser.add_argument("--no-default-docs", action="store_true", help="创建新会话 (--new) 时不自动注入默认准则文档")
    parser.add_argument("--pull", action="store_true", help="执行前强制从 session-sync pull 该会话")
    parser.add_argument("--no-push", action="store_true", help="执行后不自动执行 codex-sync push（默认自动 push）")
    parser.add_argument("--allow-active", action="store_true", help="允许操控当前正在其他终端打开的会话")
    parser.add_argument("--check", action="store_true", help="检查代理、认证、SQLite 与 codex-sync 状态")
    parser.add_argument("--list", action="store_true", help="列出所有本地与已同步的 codex-my 会话")
    parser.add_argument("--search", default=None, help="按关键词搜索会话（配合 --list 或单独使用）")
    parser.add_argument("--limit", type=int, default=25, help="--list 显示的最大会话数（默认 25）")
    parser.add_argument("--rename", default=None, help="直接重命名指定会话（配合 -s 使用，等效 /rename 并自动 codex-sync push）")
    parser.add_argument("--inspect", "--show", dest="inspect", action="store_true", help="查看指定会话的最近历史记录与执行进展")
    parser.add_argument("--turns", type=int, default=5, help="--inspect 显示的最近回合数（默认 5）")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出执行报告")

    args = parser.parse_args()
    os.umask(0o077)

    if args.check:
        return cmd_check(args)
    if args.list or (args.search and not args.prompt and not args.prompt_file and not args.inspect):
        return cmd_list(args)
    if args.rename:
        return cmd_rename(args)
    if args.inspect:
        return cmd_inspect(args)

    return execute_codex_turn(args)


if __name__ == "__main__":
    raise SystemExit(main())
