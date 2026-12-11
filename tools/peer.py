#!/usr/bin/env python3
"""peer.py — единый инструмент совместной работы подключённых CLI-моделей на ПК пользователя.

Поддерживает 6 клиентов через общую таблицу драйверов (DRIVERS):
  claude, codex, antigravity, kimi, qwen, droid (агрегатор, в т. ч. алиас glm / --profile glm-zai).

Команды:
  peer.py drivers
      показать зарегистрированные драйверы, найденные CLI, кэш семейств моделей, ключи Пульта и занятость.
  peer.py handoff [--from claude|codex|antigravity|kimi|qwen|droid] [--list N] [--session ID] [--max-chars N]
      последняя (или названная) сессия другой модели: сообщения пользователя, ответы, команды, правленые файлы;
      у Codex сверху — рабочая сводка чата (~/.claude/state/codex-tasks/<id>.json), если есть.
  peer.py run --to claude|codex|antigravity|kimi|qwen|droid|glm --prompt-file F
              [--mode review|task|consult] [--dir D] [--effort E] [--model M] [--profile P]
              [--resume SESSION_ID] [--out F] [--timeout MIN] [--approval never|on-request]
              [--agy-transport acp|print] [--add-dir D]... [--user-request-file F]
              [--settings F] [--force-busy]
      запустить другую модель без окна; её ответ — в --out и на экран.

Добавление нового CLI = одна запись Driver в DRIVERS + парсеры файлов/событий и сборщик команды.
Пишется под Python 3.9 (им запускаются хуки и координатор).
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import glob
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple
import uuid

ROOT = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from gateway.standalone import Registry, cli_command


HOME = Path.home()
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
CODEX_SESSIONS = HOME / ".codex" / "sessions"
CODEX_MODELS_CACHE = HOME / ".codex" / "models_cache.json"
CODEX_TASKS = HOME / ".claude" / "state" / "codex-tasks"
PEER_LINKS_FILE = HOME / ".claude" / "state" / "peer-links.jsonl"
AGY_BRAIN = HOME / ".gemini" / "antigravity" / "brain"
AGY_SUMMARIES_DB = HOME / ".gemini" / "antigravity" / "conversation_summaries.db"
KIMI_HOME = HOME / ".kimi-code"
KIMI_SESSIONS = KIMI_HOME / "sessions"
KIMI_LOCKS = KIMI_HOME / "locks" / "sessions"
QWEN_PROJECTS = HOME / ".qwen" / "projects"
DROID_SESSIONS = HOME / ".factory" / "sessions"
CLINE_SECRETS = HOME / ".cline" / "data" / "secrets.json"
PULT_LOCAL = Path(os.environ.get("ORCH_PULT_DIR") or ROOT) / ".local"

NAMES = {
    "claude": "Claude",
    "codex": "Codex",
    "antigravity": "Antigravity",
    "kimi": "Kimi",
    "qwen": "Qwen",
    "droid": "Droid",
}
ALIASES = {
    "cc": "claude",
    "claude-code": "claude",
    "openai": "codex",
    "agy": "antigravity",
    "kimi-code": "kimi",
    "qwen-code": "qwen",
    "factory": "droid",
    "glm": "droid",
    "glm-zai": "droid",
    "workmate": "droid",
    "naparnik": "droid",
    "1c-workmate": "droid",
}
PROFILE_ALIASES = {
    "glm": "glm-zai",
    "glm-zai": "glm-zai",
    "workmate": "workmate",
    "naparnik": "workmate",
    "1c-workmate": "workmate",
}

ARGV_LIMIT = 20000  # длиннее — задание файлом: предел командной строки Windows 32 767 знаков
AGY_ARGV_LIMIT = ARGV_LIMIT
NEAR_SECONDS = 3600

_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_USER_REQ = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$", re.M)
_TEMP = re.compile(r"(?i)[\\/](AppData[\\/]Local[\\/]Temp|tmp)[\\/]")
_VERSION_RE = re.compile(r"\d+")

# Переменные, по которым клиенты и pult.py узнают родительскую сессию: чужие всегда очищаем.
CLAUDE_VARS = ("CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")
CODEX_VARS = ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "PULT_CONFIG")
FOREIGN_ENV_PREFIXES = ("ANTHROPIC_", "CLAUDE_", "CODEX_", "ANTIGRAVITY_", "KIMI_CODE_", "KIMI_SESSION", "QWEN_", "FACTORY_", "DROID_", "ORCH_GATEWAY_")
FOREIGN_ENV_EXACT = ("CLAUDECODE", "PULT_SESSION", "PULT_CONFIG", "PULT_TOKEN", "PULT_URL")

PEER_MARK = "Тебя позвала другая модель"  # начало задания от peer.py run: по нему handoff узнаёт такие сессии
PREAMBLE = {
    "review": (
        "Режим — проверка: только читай и проверяй. Ничего не правь, не коммить, карточки Пульта не двигай. "
        "Опирайся на исходную формулировку пользователя и фактический код/дифф, а не на пересказ автора. "
        "Ответ — список находок по важности: файл:строка, что не так, почему, как проверил, насколько уверен; "
        "находок нет — так и скажи, с тем, что смотрел."
    ),
    "task": (
        "Режим — подзадача: сделай её и только её; правь только названные файлы, коммиты и пуш — "
        "только если это прямо сказано в задаче; карточки Пульта не двигай — это делает позвавшая "
        "сессия. В конце — что сделано, какие файлы изменены, чем проверено, что осталось."
    ),
    "consult": (
        "Режим — короткое согласование (1 ход): только чтение, ничего не правь и не двигай Пульт. "
        "Ответ до 15 строк: стоит ли брать задачу тебе или лучше отдать другой модели (и почему), "
        "главные риски, рекомендуемая модель/усилие и первый шаг."
    ),
}

FILE_EDIT_TOOLS = {
    "Edit", "Write", "MultiEdit", "NotebookEdit", "Create", "ApplyPatch", "apply_patch",
    "WriteFile", "StrReplaceFile", "StrReplace", "write_file", "edit_file", "write_to_file",
    "replace_file_content", "multi_replace_file_content", "edit", "replace", "replace_in_file",
}

CODEX_FAMILY_FALLBACKS = {
    "terra": "gpt-6.1-terra",
    "sol": "gpt-6.2-sol",
    "astra": "gpt-6.2-astra",
    "luna": "gpt-6-luna",
}

GLM_ZAI_DEFAULTS = {
    "model": "glm-5.4",
    "display_name": "GLM-5.4 zai",
    "base_url": "https://api.z.ai/api/coding/paas/v4",
    "provider": "generic-chat-completion-api",
}


# --- общие утилиты -------------------------------------------------------------------------

def resolve_agent_name(raw: Optional[str]) -> str:
    if not raw:
        return ""
    key = raw.strip().lower()
    return ALIASES.get(key, key)


def me() -> str:
    if os.environ.get("CODEX_THREAD_ID"):
        return "codex"
    if os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return "claude"
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "antigravity"
    # Env the clients really export to their shell tool (checked in the installed CLIs 01.12.2026).
    if os.environ.get("QWEN_CODE_SESSION_ID"):
        return "qwen"
    if os.environ.get("FACTORY_SESSION_ID"):
        return "droid"
    # Kimi exports no session marker; peer.py run gives every worker its own PULT_CONFIG (config-<id>.json).
    m = re.fullmatch(r"config-([a-z0-9_-]+)\.json", Path(os.environ.get("PULT_CONFIG", "")).name.lower())
    if m and m.group(1) in DRIVERS:
        return m.group(1)
    return ""


def other(agent: str) -> str:
    return "codex" if agent == "claude" else "claude"


def caller_native_id(caller: str) -> str:
    env_key = {
        "claude": "CLAUDE_CODE_SESSION_ID",
        "codex": "CODEX_THREAD_ID",
        "antigravity": "ANTIGRAVITY_CONVERSATION_ID",
        "qwen": "QWEN_CODE_SESSION_ID",
        "droid": "FACTORY_SESSION_ID",
    }.get(caller, "")
    return (os.environ.get(env_key) or "").strip() if env_key else ""


def peer_links_path() -> Path:
    override = (os.environ.get("ORCH_PEER_LINKS_PATH") or "").strip()
    return Path(override) if override else PEER_LINKS_FILE


def extract_task_title(task_text: str) -> str:
    for raw in str(task_text or "").splitlines():
        line = re.sub(r"^[#>*`\-\s]+", "", raw.strip()).strip()
        if line and not set(line) <= set("-=_"):
            return cut(line, 140)
    return ""


def record_peer_link(entry: Dict[str, Any]) -> None:
    try:
        path = peer_links_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass


def local(ts: Any) -> str:
    """ISO-время или epoch ms/s → «01.12 16:20» по часам ПК."""
    if ts is None or ts == "":
        return "?"
    try:
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            sec = ts / 1000.0 if ts > 1e11 else float(ts)
            return datetime.fromtimestamp(sec, tz=timezone.utc).astimezone().strftime("%d.%m %H:%M")
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return t.astimezone().strftime("%d.%m %H:%M")
    except (ValueError, OSError, OverflowError, AttributeError):
        return "?"


def cut(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit].rstrip() + f" … [ещё {len(text) - limit} зн.]"


def records(path: Path):
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                yield r


def pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def agy_exe() -> str:
    return (cli_command("antigravity") or ["agy"])[0]


def kimi_cmd() -> Optional[List[str]]:
    return cli_command("kimi")


def qwen_cmd() -> Optional[List[str]]:
    return cli_command("qwen")


def droid_exe() -> Optional[str]:
    command = cli_command("droid")
    return command[0] if command else None


# --- авторазрешение свежих семейств моделей из локального кэша -----------------------------

_CODEX_AUTO_LATEST_RE = re.compile(r"^gpt-\d+(?:\.\d+)*-(sol|astra)$", re.I)


def _version_tuple(slug: str) -> Tuple[int, ...]:
    nums = [int(x) for x in _VERSION_RE.findall(slug)]
    return tuple(nums) if nums else (0,)


def _codex_family_from_model(requested: Optional[str]) -> Tuple[Optional[str], Optional[Tuple[int, ...]]]:
    if not requested:
        return None, None
    key = requested.strip().lower()
    if key in CODEX_FAMILY_FALLBACKS:
        return key, None
    m = _CODEX_AUTO_LATEST_RE.fullmatch(key)
    if m:
        return m.group(1).lower(), _version_tuple(key)
    return None, None


def resolve_codex_model(requested: Optional[str], cache_path: Optional[Path] = None) -> Optional[str]:
    if not requested:
        return None
    family, exact_ver = _codex_family_from_model(requested)
    if not family:
        return requested
    path = cache_path or CODEX_MODELS_CACHE
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        models = data.get("models") if isinstance(data, dict) else []
    except (OSError, ValueError):
        models = []
    suffix = "-" + family
    matches = []
    for item in models or []:
        if not isinstance(item, dict) or item.get("visibility") == "hide":
            continue
        slug = item.get("slug")
        if isinstance(slug, str) and slug.lower().endswith(suffix) and "preview" not in slug.lower():
            if family in ("sol", "astra") and not _CODEX_AUTO_LATEST_RE.fullmatch(slug):
                continue
            prio = item.get("priority")
            prio_val = prio if isinstance(prio, (int, float)) else 9999
            matches.append((_version_tuple(slug), -prio_val, slug))
    if matches:
        matches.sort(reverse=True)
        best = matches[0][2]
        if exact_ver is None or _version_tuple(best) >= exact_ver:
            return best
        return requested
    fallback = CODEX_FAMILY_FALLBACKS[family]
    if exact_ver is not None and _version_tuple(fallback) < exact_ver:
        return requested
    return fallback


def resolve_agy_family(requested: Optional[str], available: List[str]) -> Optional[str]:
    if not requested:
        return None
    low = requested.strip().lower()
    if low not in ("neon", "carbon", "hydrogen"):
        return requested
    pattern = re.compile(rf"^gemini-(\d+(?:\.\d+)*)-{re.escape(low)}(?:-[a-z]+)?$", re.I)
    candidates = []
    for mid in available:
        if pattern.match(mid):
            base = re.sub(r"-(?:low|medium|high|xhigh|max)$", "", mid, flags=re.I)
            candidates.append((_version_tuple(base), base))
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]
    return requested


# --- проверка занятости живых окон пользователя --------------------------------------------------

def kimi_busy(locks_dir: Optional[Path] = None) -> List[str]:
    """Живые сессии Kimi по lock-файлам: общее 5-часовое окно, живой сеанс пользователя важнее."""
    folder = locks_dir or KIMI_LOCKS
    if not folder.is_dir():
        return []
    busy = []
    for path in sorted(folder.glob("*.lock")):
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        pid = data.get("pid")
        if isinstance(pid, int) and pid_alive(pid):
            ident = data.get("clientIdentity") or "kimi"
            name = data.get("clientDisplayName") or ident
            busy.append(f"{name} (pid {pid}, {path.stem})")
    return busy


# --- список и разбор сессий всех 6 клиентов (handoff) --------------------------------------

def claude_files() -> List[Path]:
    return [Path(p) for p in glob.glob(str(CLAUDE_PROJECTS / "*" / "*.jsonl"))]


def codex_files() -> List[Path]:
    return [Path(p) for p in glob.glob(str(CODEX_SESSIONS / "**" / "rollout-*.jsonl"), recursive=True)]


def agy_files() -> List[Path]:
    return [Path(p) for p in glob.glob(str(AGY_BRAIN / "*" / ".system_generated" / "logs" / "transcript.jsonl"))]


def kimi_files() -> List[Path]:
    return [Path(p) for p in glob.glob(str(KIMI_SESSIONS / "*" / "*" / "agents" / "main" / "wire.jsonl"))]


def qwen_files() -> List[Path]:
    return [Path(p) for p in glob.glob(str(QWEN_PROJECTS / "*" / "chats" / "*.jsonl"))
            if not p.endswith(".ledger.jsonl")]


def droid_files() -> List[Path]:
    return [Path(p) for p in glob.glob(str(DROID_SESSIONS / "*" / "*.jsonl"))]


def codex_child(path: Path) -> bool:
    """Служебная сессия внутри чата Codex: вспомогательный агент или проверка риска команды."""
    for r in records(path):
        p = r.get("payload") or {}
        return bool(p.get("parent_thread_id")) or p.get("thread_source") in ("subagent", "guardian_review")
    return False


def _agy_summary_meta(conv_id: str) -> Tuple[str, str]:
    """Читает (title, workspace) из conversation_summaries.db в режиме только чтение."""
    if not AGY_SUMMARIES_DB.is_file():
        return "", ""
    try:
        con = sqlite3.connect(f"file:{AGY_SUMMARIES_DB}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT title, workspace_uris FROM conversation_summaries WHERE conversation_id = ?",
                (conv_id,),
            ).fetchone()
            if not row:
                return "", ""
            title = str(row[0] or "")
            raw_ws = str(row[1] or "")
            ws = raw_ws
            try:
                arr = json.loads(raw_ws)
                if isinstance(arr, list) and arr:
                    ws = str(arr[0])
            except ValueError:
                pass
            if ws.lower().startswith("file:///"):
                from urllib.parse import unquote
                ws = unquote(ws[8:])
            return title, ws
        finally:
            con.close()
    except sqlite3.Error:
        return "", ""


def _strip_agy_user_text(raw: str) -> str:
    m = _USER_REQ.search(raw)
    if m:
        return m.group(1).strip()
    return raw.strip()


def _parse_tool_args(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            v = json.loads(raw)
            return v if isinstance(v, dict) else {"raw": raw}
        except ValueError:
            return {"raw": raw}
    return {}


def tool_line(name: str, args: dict) -> Tuple[str, str]:
    """Универсальный вызов инструмента → ('file'|'tool', строка)."""
    args = args if isinstance(args, dict) else {}
    if name in FILE_EDIT_TOOLS:
        target = (args.get("file_path") or args.get("Path") or args.get("TargetFile")
                  or args.get("path") or args.get("absolute_path") or args.get("notebook_path") or "")
        return "file", f"{name}: {target}" if target else name
    for key in ("command", "CommandLine", "cmd", "file_path", "Path", "path", "pattern",
                "description", "url", "skill", "query"):
        if args.get(key):
            return "tool", f"{name}: {cut(str(args[key]).replace(chr(10), ' ⏎ '), 160)}"
    return "tool", name


def claude_events(path: Path) -> List[Tuple[str, str, str]]:
    out = []
    for r in records(path):
        t, ts = r.get("type"), r.get("timestamp", "")
        if t not in ("user", "assistant") or r.get("isSidechain") or r.get("isMeta"):
            continue
        content = (r.get("message") or {}).get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                text = _REMINDER.sub("", b.get("text", "")).strip()
                if not text:
                    continue
                kind = "summary" if r.get("isCompactSummary") else ("user" if t == "user" else "assistant")
                out.append((ts, kind, text))
            elif b.get("type") == "tool_use":
                kind, line = tool_line(b.get("name", "?"), b.get("input") or {})
                out.append((ts, kind, line))
    return out


def window_message(r: dict) -> Tuple[str, str, str]:
    p = r.get("payload") or {}
    if not isinstance(p, dict):
        return "", "", ""
    if r.get("type") == "event_msg" and p.get("type") in ("user_message", "agent_message"):
        text = str(p.get("message") or "").strip()
        return ("user" if p["type"] == "user_message" else "assistant", text, "ev") if text else ("", "", "")
    if r.get("type") == "response_item" and p.get("type") == "message" and p.get("role") in ("user", "assistant"):
        text = " ".join(c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict)).strip()
        if not text or (p["role"] == "user" and (text.startswith("<") or text.startswith("# AGENTS.md"))):
            return "", "", ""
        return p["role"], text, "ri"
    return "", "", ""


def codex_events(path: Path) -> List[Tuple[str, str, str]]:
    out, window, has_items, has_ev = [], [], False, False
    for r in records(path):
        p, ts = r.get("payload") or {}, r.get("timestamp", "")
        if not isinstance(p, dict):
            continue
        if r.get("type") == "compacted" or p.get("type") == "context_compacted":
            e = (ts, "summary", str(p["message"])) if p.get("message") else (ts, "tool", "— здесь Codex сжал контекст —")
            out.append(e)
            window.append(e)
            continue
        kind, text, src = window_message(r)
        if kind:
            has_ev = has_ev or src == "ev"
            window.append((ts, kind, text, src))
            continue
        if r.get("type") == "event_msg" and p.get("type") == "patch_apply_end":
            changes = p.get("changes") or {}
            window.extend((ts, "file", f"apply_patch: {f}") for f in (changes if isinstance(changes, dict) else []))
            continue
        if r.get("type") == "response_item" and p.get("type") in ("custom_tool_call", "function_call"):
            body = str(p.get("input") or p.get("arguments") or "")
            window.append((ts, "tool", f"{p.get('name', '?')}: " + cut(body.replace("\n", " ⏎ "), 160)))
            continue
        if p.get("type") != "item_completed":
            continue
        has_items = True
        item = p.get("item") or {}
        k = item.get("type", "")
        text = " ".join(c.get("text", "") for c in item.get("content") or [] if isinstance(c, dict)).strip()
        if k == "UserMessage" and text:
            out.append((ts, "user", text))
        elif k == "AgentMessage" and text:
            out.append((ts, "assistant", text))
        elif k == "CommandExecution":
            cmd = item.get("command")
            cmd = cmd[-1] if isinstance(cmd, list) and cmd else str(cmd or "")
            for f in _PATCH_FILE.findall(cmd):
                out.append((ts, "file", f"apply_patch: {f}"))
            out.append((ts, "tool", "exec: " + cut(cmd.replace("\n", " ⏎ "), 160)))
        elif k in ("FileChange", "PatchApply"):
            changes = item.get("changes") or {}
            paths = list(changes) if isinstance(changes, dict) else [
                c.get("path", "?") for c in changes if isinstance(c, dict)]
            out.extend((ts, "file", f"{k}: {f}") for f in paths)
        elif k and k not in ("Reasoning",):
            out.append((ts, "tool", k))
    if has_items:
        return out
    return [e[:3] for e in window if len(e) == 3 or e[3] == ("ev" if has_ev else "ri")]


def agy_events(path: Path) -> List[Tuple[str, str, str]]:
    out = []
    for r in records(path):
        t = r.get("type")
        ts = r.get("created_at", "")
        if t == "USER_INPUT":
            text = _strip_agy_user_text(str(r.get("content") or ""))
            if text:
                out.append((ts, "user", text))
        elif t == "PLANNER_RESPONSE":
            text = str(r.get("content") or "").strip()
            if text:
                out.append((ts, "assistant", text))
            for tc in r.get("tool_calls") or []:
                if isinstance(tc, dict):
                    kind, line = tool_line(str(tc.get("name") or "?"), _parse_tool_args(tc.get("args")))
                    out.append((ts, kind, line))
    return out


def kimi_new_event(r: dict) -> Optional[Tuple[str, str]]:
    """Kimi Code wire.jsonl since 01.12.2026: a typed prompt is context.append_message with origin.kind
    "user" (UserPromptSubmit hook blocks and injected reminders skipped), a reply is a content.part event
    with part.type "text" (thinking skipped), a tool call is a tool.call event with name + args."""
    t = r.get("type")
    if t == "context.append_message":
        m = r.get("message") or {}
        if not isinstance(m, dict) or m.get("role") != "user" or (m.get("origin") or {}).get("kind") != "user":
            return None
        parts = []
        for b in m.get("content") or []:
            if not isinstance(b, dict) or b.get("type") != "text":
                continue
            text = str(b.get("text") or "")
            meta = b.get("meta")
            if text.lstrip().startswith("<hook_result") or (isinstance(meta, dict) and "hook" in str(meta.get("source") or "")):
                continue
            parts.append(text.strip())
        text = _REMINDER.sub("", "\n".join(p for p in parts if p)).strip()
        return ("user", text) if text else None
    if t == "context.append_loop_event":
        ev = r.get("event") or {}
        if not isinstance(ev, dict):
            return None
        part = ev.get("part")
        if ev.get("type") == "content.part" and isinstance(part, dict) and part.get("type") == "text":
            text = str(part.get("text") or "").strip()
            return ("assistant", text) if text else None
        if ev.get("type") == "tool.call":
            return tool_line(str(ev.get("name") or "?"), _parse_tool_args(ev.get("args")))
    return None


def kimi_events(path: Path) -> List[Tuple[str, str, str]]:
    out = []
    for r in records(path):
        if r.get("type") != "agent.message.appended":
            found = kimi_new_event(r)
            if found:
                out.append((r.get("time", ""), found[0], found[1]))
            continue
        ts = r.get("time", "")
        wrapper = r.get("message") or {}
        m = wrapper.get("message") if isinstance(wrapper.get("message"), dict) else wrapper
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = m.get("content")
        if isinstance(content, str):
            text = content.strip()
        elif isinstance(content, list):
            text = "\n".join(
                str(b.get("text") or "").strip() for b in content
                if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()
            ).strip()
        else:
            text = ""
        text = _REMINDER.sub("", text).strip()
        if text:
            out.append((ts, "user" if role == "user" else "assistant", text))
        if role == "assistant":
            for tc in m.get("toolCalls") or m.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                name = str(fn.get("name") or tc.get("name") or "?")
                args = _parse_tool_args(fn.get("arguments") or tc.get("args") or tc.get("input"))
                kind, line = tool_line(name, args)
                out.append((ts, kind, line))
    return out


def qwen_events(path: Path) -> List[Tuple[str, str, str]]:
    out = []
    for r in records(path):
        t = r.get("type")
        if t not in ("user", "assistant"):
            continue
        ts = r.get("timestamp", "")
        parts = (r.get("message") or {}).get("parts") or []
        texts = []
        for p in parts:
            if not isinstance(p, dict):
                continue
            if "text" in p and not p.get("thought"):
                val = _REMINDER.sub("", str(p.get("text") or "")).strip()
                if val:
                    texts.append(val)
            elif "functionCall" in p and isinstance(p["functionCall"], dict):
                fc = p["functionCall"]
                kind, line = tool_line(str(fc.get("name") or "?"), _parse_tool_args(fc.get("args")))
                out.append((ts, kind, line))
        if texts:
            out.append((ts, t, "\n".join(texts)))
    return out


def droid_events(path: Path) -> List[Tuple[str, str, str]]:
    out = []
    for r in records(path):
        if r.get("type") != "message":
            continue
        ts = r.get("timestamp", "")
        m = r.get("message") or {}
        if m.get("hookEventName"):
            continue
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = m.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else (content or [])
        for b in blocks:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "text":
                text = _REMINDER.sub("", str(b.get("text") or "")).strip()
                if text and not text.startswith("<hook_"):
                    out.append((ts, role, text))
            elif bt == "tool_use":
                kind, line = tool_line(str(b.get("name") or "?"), _parse_tool_args(b.get("input")))
                out.append((ts, kind, line))
    return out


def session_info(agent: str, path: Path) -> Dict[str, Any]:
    agent = resolve_agent_name(agent)
    info: Dict[str, Any] = {
        "agent": agent, "path": str(path), "id": "", "cwd": "", "title": "", "kind": "", "first": "",
        "end": datetime.fromtimestamp(path.stat().st_mtime).strftime("%d.%m %H:%M"),
    }
    if agent == "claude":
        for r in records(path):
            info["id"] = info["id"] or r.get("sessionId", "")
            info["cwd"] = info["cwd"] or r.get("cwd", "")
            if r.get("type") == "ai-title":
                info["title"] = r.get("aiTitle", "")
            info["kind"] = info["kind"] or r.get("entrypoint", "")
            if not info["first"] and r.get("type") == "user" and not r.get("isMeta"):
                c = (r.get("message") or {}).get("content")
                info["first"] = c if isinstance(c, str) else " ".join(
                    b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")
    elif agent == "codex":
        for r in records(path):
            p = r.get("payload") or {}
            if r.get("type") == "session_meta":
                info.update(id=p.get("id", ""), cwd=p.get("cwd", ""), kind=p.get("originator", ""))
            elif not info["first"] and p.get("type") == "item_completed" and (p.get("item") or {}).get("type") == "UserMessage":
                info["first"] = " ".join(c.get("text", "") for c in p["item"].get("content") or [] if isinstance(c, dict))
                info["title"] = cut(info["first"], 80)
            elif not info["first"] and window_message(r)[0] == "user":
                info["first"] = window_message(r)[1]
                info["title"] = cut(info["first"].replace("\n", " "), 80)
    elif agent == "antigravity":
        conv_id = path.parents[2].name if len(path.parents) >= 3 else path.stem
        info["id"] = conv_id
        info["kind"] = "antigravity"
        title, ws = _agy_summary_meta(conv_id)
        info["title"] = title
        info["cwd"] = ws
        for _, kind, text in agy_events(path):
            if kind == "user":
                info["first"] = text
                if not info["title"]:
                    info["title"] = cut(text.replace("\n", " "), 80)
                break
    elif agent == "kimi":
        st_path = path.parents[2] / "state.json" if len(path.parents) >= 3 else None
        if st_path and st_path.is_file():
            try:
                st = json.loads(st_path.read_text(encoding="utf-8", errors="replace"))
                raw_id = str(st.get("id") or "")
                info["id"] = raw_id[8:] if raw_id.startswith("session_") else raw_id
                info["cwd"] = str(st.get("cwd") or "")
                info["title"] = str(st.get("title") or "")
                if not info["first"] and st.get("lastPrompt"):
                    info["first"] = str(st.get("lastPrompt") or "")
            except (OSError, ValueError):
                pass
        if not info["id"] and len(path.parents) >= 3:
            raw_dir = path.parents[2].name
            info["id"] = raw_dir[8:] if raw_dir.startswith("session_") else raw_dir
        info["kind"] = "kimi"
        for _, kind, text in kimi_events(path):
            if kind == "user":
                info["first"] = text
                if not info["title"]:
                    info["title"] = cut(text.replace("\n", " "), 80)
                break
        if not info["title"] and info["first"]:
            info["title"] = cut(info["first"].replace("\n", " "), 80)
    elif agent == "qwen":
        info["kind"] = "qwen"
        for r in records(path):
            info["id"] = info["id"] or str(r.get("sessionId") or "")
            info["cwd"] = info["cwd"] or str(r.get("cwd") or "")
            if not info["first"] and r.get("type") == "user":
                parts = (r.get("message") or {}).get("parts") or []
                info["first"] = " ".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
                info["title"] = cut(info["first"].replace("\n", " "), 80)
            if info["id"] and info["first"]:
                break
        if not info["id"]:
            info["id"] = path.stem
    elif agent == "droid":
        info["kind"] = "droid"
        for r in records(path):
            if r.get("type") == "session_start":
                info["id"] = str(r.get("id") or "")
                info["cwd"] = str(r.get("cwd") or "")
                info["title"] = str(r.get("title") or "")
            elif not info["first"] and r.get("type") == "message":
                m = r.get("message") or {}
                if m.get("role") == "user" and not m.get("hookEventName"):
                    c = m.get("content")
                    text = c if isinstance(c, str) else " ".join(
                        str(b.get("text") or "") for b in (c or []) if isinstance(b, dict) and b.get("type") == "text")
                    text = _REMINDER.sub("", text).strip()
                    if text:
                        info["first"] = text
                        if not info["title"]:
                            info["title"] = cut(text.replace("\n", " "), 80)
            if info["id"] and info["first"]:
                break
        if not info["id"]:
            info["id"] = path.stem
    info["peer"] = _REMINDER.sub("", str(info["first"])).lstrip().startswith(PEER_MARK)
    return info


def sessions(agent: str) -> List[Path]:
    agent = resolve_agent_name(agent)
    driver = DRIVERS[agent]
    files = driver.list_files()
    if agent == "codex":
        files = [p for p in files if not codex_child(p)]
    cur_env = {
        "claude": "CLAUDE_CODE_SESSION_ID",
        "codex": "CODEX_THREAD_ID",
        "antigravity": "ANTIGRAVITY_CONVERSATION_ID",
        "qwen": "QWEN_CODE_SESSION_ID",
        "droid": "FACTORY_SESSION_ID",
    }.get(agent, "")
    current = os.environ.get(cur_env, "") if cur_env else ""
    if current:
        files = [p for p in files if current not in str(p)]
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def codex_task(session_id: str, limit: int) -> str:
    """Рабочая сводка чата Codex — то, что он сам счёл нужным для продолжения; '' — записи нет."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", session_id or ""):
        return ""
    path = CODEX_TASKS / (session_id + ".json")
    head = "\n## Рабочая сводка Codex"
    try:
        record = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as e:
        return f"{head}\nНе прочитана ({type(e).__name__}): {path}"
    task = record.get("task") if isinstance(record, dict) else None
    if not isinstance(task, dict) or record.get("session_id") != session_id:
        return f"{head}\nЗапись другого чата или другого формата — не использовать: {path}"

    def val(x, key: str) -> str:
        return str(x.get(key, "")) if isinstance(x, dict) else str(x)

    def refs(x) -> str:
        ev = x.get("evidence") if isinstance(x, dict) else None
        return "; ".join(map(str, ev)) if isinstance(ev, list) else ""

    saved = record.get("updated_at")
    lines = [
        f"{head} (сохранена {local(saved) if saved else 'без даты'}; записал сам Codex, "
        "выводы не перепроверены — сверить с журналом ниже и файлами)",
        f"Полная запись: {path}",
    ]
    for field, label in (("expected_result", "Ожидаемый результат"), ("decisions", "Решения"),
                         ("constraints", "Ограничения")):
        items = task.get(field)
        if isinstance(items, list) and items:
            lines.append(label + ":")
            lines.extend("- " + str(x) for x in items)
    w = task.get("working_context")
    if isinstance(w, dict):
        if w.get("resume_action"):
            lines.append("Продолжить с действия: " + str(w["resume_action"]))
        for x in w.get("findings") or []:
            lines.append("- Подтверждено: " + val(x, "result") + " | доказательства: " + refs(x))
        for x in w.get("rejected_hypotheses") or []:
            lines.append("- Исключено: " + val(x, "hypothesis") + " | причина: " + val(x, "reason"))
        for x in w.get("artifacts") or []:
            lines.append("- Материал: " + val(x, "path") + " | " + val(x, "revision") + " | " + val(x, "purpose"))
        lines.extend("- Открытый вопрос: " + str(q) for q in w.get("open_questions") or [])
        if w.get("shared_context"):
            lines.append("Общая запись перехода: " + str(w["shared_context"]))
    else:
        lines.append("Сохранена только цель; ход работы — по журналу ниже.")
    return cut("\n".join(lines), limit)


def render(agent: str, path: Path, max_chars: int) -> str:
    agent = resolve_agent_name(agent)
    info = session_info(agent, path)
    events = DRIVERS[agent].parse_events(path)
    who = NAMES[agent]
    head = [
        f"# Сессия {who} {info['id'][:8]} · {info['cwd'] or '—'} · {info['kind']} · последняя запись {info['end']}",
        f"Название: {info['title'] or '—'}",
        f"Журнал: {path}",
    ]
    files = sorted({e[2].split(": ", 1)[1] for e in events if e[1] == "file" and ": " in e[2]})
    temp = [f for f in files if _TEMP.search(f)]
    files = [f for f in files if f not in temp]
    if files or temp:
        head.append(cut(
            f"Файлы, которые сессия правила ({len(files)}): " + "; ".join(files)
            + (f"; и временных — {len(temp)}" if temp else ""),
            2000,
        ))
    summary_at = max((i for i, e in enumerate(events) if e[1] == "summary"), default=-1)
    task = codex_task(info["id"], max(2000, max_chars // 3)) if agent == "codex" else ""
    body = [task] if task else []
    if summary_at >= 0:
        share = max_chars // 3 if body else max_chars // 2
        body.append(f"\n## Сводка последнего сжатия ({local(events[summary_at][0])})\n"
                    + cut(events[summary_at][2], max(2000, share)))
        events = events[summary_at + 1:]
    last_answer = max((i for i, e in enumerate(events) if e[1] == "assistant"), default=-1)
    lines: List[Tuple[bool, str]] = []
    for i, (ts, kind, text) in enumerate(events):
        if kind == "user":
            lines.append((True, f"\n[{local(ts)}] **Пользователь:** {cut(text, 2500)}"))
        elif kind == "assistant":
            lines.append((True, f"[{local(ts)}] **{who}:** {cut(text, 6000 if i == last_answer else 700)}"))
        elif kind != "summary":
            lines.append((False, f"    → {text}"))
    over = sum(len(x) + 1 for x in head + body) + sum(len(s) + 1 for _, s in lines) - max_chars
    dropped = set()
    for talk in (False, True):
        for n, (is_talk, s) in enumerate(lines):
            if over <= 0:
                break
            if is_talk == talk:
                dropped.add(n)
                over -= len(s) + 1
    kept: List[str] = []
    for n, (_, s) in enumerate(lines):
        if n not in dropped:
            kept.append(s)
        elif not kept or kept[-1] != "    …":
            kept.append("    …")
    tail = "\n## После сжатия" if summary_at >= 0 else "\n## Ход сессии"
    if dropped:
        tail += f" («…» — пропущено строк: {len(dropped)}; весь журнал — файл выше)"
    return "\n".join(head + body + [tail] + kept)


def list_line(i: Dict[str, Any]) -> str:
    mark = " [вызов peer]" if i["peer"] else ""
    return f"{i['end']}  {i['id'][:8]:<8}  {i['kind'] or '-':<14} {i['cwd'] or '—'}  «{i['title'] or '—'}»{mark}"


def find_session_by_id(prefix: str, source: Optional[str] = None) -> Optional[Tuple[str, Path]]:
    agents = [resolve_agent_name(source)] if source else list(DRIVERS.keys())
    for ag in agents:
        for path in DRIVERS[ag].list_files():
            if prefix in path.name or prefix in str(path):
                return ag, path
    return None


def cmd_handoff(a) -> int:
    if a.session:
        hit = find_session_by_id(a.session, a.source)
        if not hit:
            where = NAMES[resolve_agent_name(a.source)] if a.source else "ни у одного клиента"
            print(f"Сессия {a.session} не найдена ({where})")
            return 1
        ag, path = hit
        print(render(ag, path, a.max_chars))
        return 0
    agent = resolve_agent_name(a.source) if a.source else other(me() or "codex")
    files = sessions(agent)
    if not files:
        print(f"Сессий {NAMES[agent]} не найдено")
        return 1
    if a.list:
        for p in files[:a.list]:
            print(list_line(session_info(agent, p)))
        print("\nпросмотр: peer.py handoff --from " + agent + " --session <id>")
        return 0
    own = next((p for p in files if not session_info(agent, p)["peer"]), None)
    if own is None:
        print(f"У {NAMES[agent]} только сессии, запущенные peer.py run; список — --from {agent} --list 10")
        return 1
    near = [
        i for i in (
            session_info(agent, p) for p in files
            if p != own and own.stat().st_mtime - p.stat().st_mtime < NEAR_SECONDS
        )
        if not i["peer"]
    ]
    if near:
        print(
            f"ВНИМАНИЕ: взята самая свежая сессия; ещё сессий {NAMES[agent]} за час до неё: {len(near)}. "
            "Сверить её тему с просьбой пользователя (тема, карточка Пульта); не та — --session <id>, "
            "не ясно — спросить:"
        )
        for i in near:
            print("  " + list_line(i))
        print()
    print(render(agent, own, a.max_chars))
    return 0


# --- Antigravity ACP транспорт -------------------------------------------------------------

class AcpError(RuntimeError):
    pass


class AntigravityAcp:
    def __init__(self, proc, review: bool):
        self.proc = proc
        self.review = review
        self.session_id: Optional[str] = None
        self.mode: Optional[str] = None
        self.request_id = 0
        self.stop_reason: Optional[str] = None
        self.chunks: List[str] = []
        self.denials: List[str] = []
        self.errors: List[str] = []
        self.cancelling = False
        self.prompt_pending = False

    async def send(self, **message):
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def permission(self, message):
        params = message.get("params") or {}
        outcome: Dict[str, Any] = {"outcome": "cancelled"}
        granted = False
        if not self.cancelling and self.session_id and params.get("sessionId") == self.session_id:
            options = [opt for opt in params.get("options", []) if opt.get("optionId")]
            if not self.review:
                choice = next((opt for opt in options if opt.get("kind") == "allow_once"), None)
                if choice is None:
                    choice = next((opt for opt in options if not opt.get("kind") and
                                   opt["optionId"].replace("-", "_") in ("allow_once", "approve_once")), None)
                granted = choice is not None
            else:
                choice = None
            if choice is None:
                choice = next((opt for opt in options if opt.get("kind") == "reject_once"), None)
            if choice is None:
                choice = next((opt for opt in options if opt.get("kind") in (None, "reject") and
                               opt["optionId"] in ("reject", "deny", "reject_once")), None)
            if choice is not None:
                outcome = {"outcome": "selected", "optionId": choice["optionId"]}
        if not granted:
            tool = params.get("toolCall") or {}
            self.denials.append(f"{tool.get('toolCallId', '?')} ({tool.get('kind', '?')}): "
                                f"{outcome.get('optionId', 'cancelled')}")
        await self.send(id=message["id"], result={"outcome": outcome})

    async def response(self, request_id, method):
        while line := await self.proc.stdout.readline():
            try:
                message = json.loads(line)
            except ValueError as exc:
                raise AcpError(f"{method}: неверный JSON из транспорта ACP") from exc
            if not isinstance(message, dict):
                raise AcpError(f"{method}: ожидался объект JSON-RPC")
            inbound = message.get("method")
            if inbound == "session/update":
                params = message.get("params") or {}
                if params.get("sessionId") != self.session_id:
                    continue
                update = params.get("update") or {}
                kind = update.get("sessionUpdate")
                content = update.get("content")
                if kind == "agent_message_chunk" and isinstance(content, dict) and content.get("type") == "text":
                    self.chunks.append(content["text"])
                if (self.review and self.prompt_pending and kind == "current_mode_update"
                        and update.get("currentModeId") != "plan"):
                    raise AcpError("Antigravity вышел из режима plan во время review")
                if kind in ("tool_call", "tool_call_update") and update.get("status") == "failed":
                    self.errors.append(f"Вызов инструмента {update.get('toolCallId', '?')}: failed")
            elif inbound == "session/request_permission" and "id" in message:
                await self.permission(message)
            elif inbound and "id" in message:
                await self.send(id=message["id"], error={"code": -32601, "message": "Method not supported"})
            elif not inbound and message.get("id") == request_id:
                if "error" in message:
                    error = message["error"]
                    raise AcpError(f"{method}: {error.get('code')} {error.get('message', '')}".strip())
                result = message.get("result")
                if result is None:
                    return {}
                if not isinstance(result, dict):
                    raise AcpError(f"{method}: неверный result ACP")
                return result
        raise AcpError(f"{method}: ACP закрыл stdout (код процесса {self.proc.returncode})")

    async def request(self, method, **params):
        self.request_id += 1
        await self.send(id=self.request_id, method=method, params=params)
        return await self.response(self.request_id, method)

    async def select(self, session, category, requested):
        for config in session.get("configOptions") or []:
            if config.get("type") != "select" or category not in (config.get("category"), config["id"]):
                continue
            for item in config.get("options", []):
                for option in item.get("options", [item]):
                    value = option["value"]
                    if requested.casefold() not in (value.casefold(), option.get("name", "").casefold()):
                        continue
                    if config.get("currentValue") == value:
                        return value
                    result = await self.request("session/set_config_option", sessionId=self.session_id,
                                                configId=config["id"], value=value)
                    if "configOptions" in result:
                        session["configOptions"] = result["configOptions"]
                        updated = next((opt for opt in session["configOptions"] if opt["id"] == config["id"]), None)
                        if updated and updated.get("currentValue") != value:
                            raise AcpError(f"Antigravity не применил {config['id']}={value}")
                    return value
        return None

    async def run(self, a, prompt: str):
        init = await self.request("initialize", protocolVersion=1, clientCapabilities={})
        if init.get("protocolVersion") != 1:
            raise AcpError("Antigravity не подтвердил ACP v1")
        if getattr(a, "resume", None):
            caps = init.get("agentCapabilities") or {}
            if not caps.get("loadSession"):
                raise AcpError("Antigravity ACP не поддерживает session/load для --resume")
            session = await self.request("session/load", sessionId=a.resume, cwd=os.path.abspath(a.dir), mcpServers=[])
            self.session_id = session.get("sessionId") or a.resume
        else:
            session = await self.request("session/new", cwd=os.path.abspath(a.dir), mcpServers=[])
            self.session_id = session.get("sessionId")
        if not self.session_id:
            raise AcpError("session/new: нет sessionId")

        mode = "plan" if self.review else "default"
        self.mode = await self.select(session, "mode", mode)
        if not self.mode:
            modes = session.get("modes") or {}
            self.mode = modes.get("currentModeId")
            if self.mode != mode and any(m["id"] == mode for m in modes.get("availableModes", [])):
                await self.request("session/set_mode", sessionId=self.session_id, modeId=mode)
                self.mode = mode
            if self.review and self.mode != "plan":
                raise AcpError("Antigravity не предлагает режим plan")

        models = session.get("models") or {}
        current_model = models.get("currentModelId", "")
        legacy_ids = [m["modelId"] for m in models.get("availableModels", []) if isinstance(m, dict) and m.get("modelId")]
        legacy_set = set(legacy_ids)
        selected_model = None
        if a.model:
            resolved_model = resolve_agy_family(a.model, legacy_ids)
            selected_model = await self.select(session, "model", resolved_model)
            if not selected_model:
                target = resolved_model
                if target not in legacy_set and a.effort:
                    target = f"{resolved_model}-{a.effort}"
                if target not in legacy_set:
                    raise AcpError(f"Antigravity не предлагает модель {a.model}")
                if target != current_model:
                    await self.request("session/set_model", sessionId=self.session_id, modelId=target)
                current_model = target

        if a.effort and not await self.select(session, "thought_level", a.effort):
            base, _, level = current_model.rpartition("-")
            if selected_model or level != a.effort:
                target = f"{selected_model or base}-{a.effort}"
                if target not in legacy_set:
                    raise AcpError(f"Antigravity не предлагает усилие {a.effort}")
                await self.request("session/set_model", sessionId=self.session_id, modelId=target)

        self.prompt_pending = True
        result = await self.request("session/prompt", sessionId=self.session_id,
                                    prompt=[{"type": "text", "text": prompt}])
        self.stop_reason = result.get("stopReason")
        if not self.stop_reason:
            raise AcpError("session/prompt: нет stopReason")

    async def cancel(self):
        self.cancelling = True
        await self.send(method="session/cancel", params={"sessionId": self.session_id})
        if self.prompt_pending:
            result = await self.response(self.request_id, "session/prompt")
            self.stop_reason = result.get("stopReason")

    def answer(self) -> str:
        sections = [
            "".join(self.chunks).rstrip(),
            f"**Antigravity ACP** · sessionId: `{self.session_id or '—'}` · mode: `{self.mode or '—'}` · "
            f"stopReason: `{self.stop_reason or '—'}`",
        ]
        for title, items in (("Отказы разрешений", self.denials), ("Ошибки", self.errors)):
            if items:
                sections.append(f"**{title}**\n\n" + "\n".join(f"- {item}" for item in items))
        return "\n\n".join(filter(None, sections)) + "\n"


async def run_antigravity_acp(a, prompt: str, out: Path, env: Dict[str, str]) -> int:
    try:
        proc = await asyncio.create_subprocess_exec(
            agy_exe(), "acp", cwd=a.dir, env=env, limit=4 * 1024 * 1024,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except OSError as exc:
        out.write_text(f"**Antigravity ACP** · Ошибка запуска: {exc}\n", encoding="utf-8")
        return 1
    client = AntigravityAcp(proc, review=a.mode in ("review", "consult"))
    status = 1
    try:
        await asyncio.wait_for(client.run(a, prompt), a.timeout * 60)
        status = 0 if client.stop_reason == "end_turn" else 1
    except asyncio.TimeoutError:
        status = 2
        client.errors.append(f"Исчерпан --timeout ({a.timeout} мин)")
        if client.session_id:
            try:
                await asyncio.wait_for(client.cancel(), 2)
            except (asyncio.TimeoutError, AcpError, OSError, ValueError) as exc:
                client.errors.append(f"session/cancel: {str(exc) or 'подтверждение не получено'}")
    except (AcpError, OSError, ValueError) as exc:
        client.errors.append(str(exc) or type(exc).__name__)
    finally:
        proc.stdin.close()
        if status == 0:
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except asyncio.TimeoutError:
                pass
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()
        out.write_text(client.answer(), encoding="utf-8")
    return status


# --- сборка окружения, временных конфигов (GLM/Droid) и команд запуска ---------------------

def target_pult_config(agent: str) -> str:
    """Fail-closed: каждый не-Claude клиент получает свой config-<id>.json (никогда не config.json Claude)."""
    if agent == "claude":
        return str(PULT_LOCAL / "config.json")
    return str(PULT_LOCAL / f"config-{agent}.json")


def build_child_env(target: str, base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    src = dict(os.environ if base_env is None else base_env)
    env = {
        k: v for k, v in src.items()
        if not k.upper().startswith(FOREIGN_ENV_PREFIXES) and k.upper() not in FOREIGN_ENV_EXACT
    }
    config = Path(target_pult_config(target))
    if config.is_file() or src.get("ORCH_PULT_DIR"):
        env["PULT_CONFIG"] = str(config)
    return env


def spill_prompt_if_long(prompt: str, out: Path, limit: int = ARGV_LIMIT) -> str:
    if len(prompt) <= limit:
        return prompt
    spill = out.with_suffix(".prompt.md")
    spill.write_text(prompt, encoding="utf-8")
    return f"Прочитай задание целиком в файле {spill} и выполни его."


def build_glm_zai_settings(model_override: Optional[str] = None, secrets_path: Optional[Path] = None) -> Tuple[Path, str]:
    """Собирает временный settings JSON для Factory Droid + z.ai Coding (ключ в вывод никогда не попадает)."""
    spath = secrets_path or CLINE_SECRETS
    if not spath.is_file():
        raise RuntimeError(f"Нет файла секретов Cline для профиля glm-zai: {spath}")
    try:
        data = json.loads(spath.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Не удалось прочитать {spath}: {type(exc).__name__}") from None
    api_key = str(data.get("openAiApiKey") or "").strip()
    if not api_key:
        raise RuntimeError("В secrets.json Cline отсутствует openAiApiKey (zaiApiKey даёт 401)")
    model_id = (model_override or GLM_ZAI_DEFAULTS["model"]).strip()
    display = GLM_ZAI_DEFAULTS["display_name"] if model_id == GLM_ZAI_DEFAULTS["model"] else f"{model_id} zai"
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", display).strip("-")
    droid_model_id = f"custom:{slug}-0"
    payload = {
        "customModels": [{
            "model": model_id,
            "displayName": display,
            "baseUrl": GLM_ZAI_DEFAULTS["base_url"],
            "apiKey": api_key,
            "provider": GLM_ZAI_DEFAULTS["provider"],
        }]
    }
    fd, raw_path = tempfile.mkstemp(prefix="peer-glm-settings-", suffix=".json")
    try:
        os.chmod(raw_path, 0o600)
    except OSError:
        pass
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
    except Exception:
        Path(raw_path).unlink(missing_ok=True)
        raise
    return Path(raw_path), droid_model_id


@dataclass
class RunSpec:
    cmd: List[str]
    stdin_text: Optional[str] = None
    output_mode: str = "stdout"  # "file" (CLI пишет в out) | "stdout" | "agy_json" | "agy_acp"
    cleanup_files: Tuple[Path, ...] = ()
    resolved_model: Optional[str] = None
    cleanup_callbacks: Tuple[Callable[[], None], ...] = ()


def build_claude_run(a, prompt: str, out: Path) -> RunSpec:
    cmd = [*(cli_command("cc") or ["claude"]), "-p", "--permission-mode", "auto", "--output-format", "text"]
    if a.effort:
        cmd += ["--effort", a.effort]
    if a.model:
        cmd += ["--model", a.model]
    if a.resume:
        cmd += ["--resume", a.resume]
    return RunSpec(cmd=cmd, stdin_text=prompt, output_mode="stdout", resolved_model=a.model)


def build_codex_run(a, prompt: str, out: Path) -> RunSpec:
    model = resolve_codex_model(a.model if (a.model or a.resume) else "sol")
    if a.resume:
        cmd = [*(cli_command("codex") or ["codex"]), "exec", "resume", "--skip-git-repo-check", "-o", str(out),
               "-c", f'approval_policy="{a.approval}"']
        if a.effort:
            cmd += ["-c", f'model_reasoning_effort="{a.effort}"']
        if model:
            cmd += ["-m", model]
        cmd += [a.resume, "-"]
    else:
        cmd = [*(cli_command("codex") or ["codex"]), "exec", "--skip-git-repo-check", "-C", a.dir, "-o", str(out),
               "-c", f'approval_policy="{a.approval}"']
        if a.effort:
            cmd += ["-c", f'model_reasoning_effort="{a.effort}"']
        if model:
            cmd += ["-m", model]
        cmd.append("-")
    return RunSpec(cmd=cmd, stdin_text=prompt, output_mode="file", resolved_model=model)


def build_agy_run(a, prompt: str, out: Path) -> RunSpec:
    if a.model and a.model.lower().startswith(("claude", "gpt")):
        raise RuntimeError("Для Claude и Codex используйте CLI их подписок, а не Antigravity.")
    if a.model and a.model.startswith("gemini-pro-orchestrator") and a.effort:
        raise RuntimeError("У Orchestrator усилие не выбирается. Уберите --effort.")
    if a.agy_transport == "acp":
        return RunSpec(cmd=[agy_exe(), "acp"], stdin_text=None, output_mode="agy_acp", resolved_model=a.model)
    arg_prompt = spill_prompt_if_long(prompt, out)
    cmd = [agy_exe(), "-p", arg_prompt, "--output-format", "json", "--print-timeout", f"{a.timeout}m"]
    if a.mode in ("review", "consult"):
        cmd += ["--mode", "plan"]
    if a.effort:
        cmd += ["--effort", a.effort]
    if a.model:
        cmd += ["--model", a.model]
    if a.resume:
        cmd += ["--conversation", a.resume]
    return RunSpec(cmd=cmd, stdin_text=None, output_mode="agy_json", resolved_model=a.model)


def build_kimi_run(a, prompt: str, out: Path) -> RunSpec:
    base = kimi_cmd()
    if not base:
        raise RuntimeError("Kimi Code CLI не найден")
    model = a.model or "kimi-code/k3.1-pro"
    arg_prompt = spill_prompt_if_long(prompt, out)
    # Kimi запрещает сочетать --auto/--yolo с -p: в ~/.kimi-code/config.toml уже стоит default_permission_mode = "auto".
    cmd = [*base, "-m", model]
    if a.mode in ("review", "consult"):
        cmd.append("--plan")
    if a.resume:
        cmd += ["-S", a.resume]
    for extra_dir in a.add_dir or []:
        cmd += ["--add-dir", extra_dir]
    cmd += ["-p", arg_prompt]
    return RunSpec(cmd=cmd, stdin_text=None, output_mode="stdout", resolved_model=model)


QWEN_TASK_TOOLS = ("run_shell_command", "edit", "write_file")


def build_qwen_run(a, prompt: str, out: Path) -> RunSpec:
    base = qwen_cmd()
    if not base:
        raise RuntimeError("Qwen Code CLI не найден")
    arg_prompt = spill_prompt_if_long(prompt, out)
    approval = "plan" if a.mode in ("review", "consult") else "auto"
    cmd = [*base, "--approval-mode", approval, "--output-format", "text"]
    if a.mode == "task":
        # Qwen -p в режиме auto (и default/plan) снимает оболочку, edit и write_file, если они не
        # разрешены явно (проверено в бандле 01.12.2026, живая проба: «нет инструмента оболочки»).
        # Явное разрешение снимает только этот запрет; сторож guard.py (PreToolUse) остаётся.
        for tool in QWEN_TASK_TOOLS:
            cmd += ["--allowed-tools", tool]
    model = "qwen4-max" if a.model == "qwen4.0-max-preview" else a.model
    if model:
        cmd += ["-m", model]
    if a.resume:
        cmd += ["-r", a.resume]
    for extra_dir in a.add_dir or []:
        cmd += ["--add-dir", extra_dir]
    cmd += ["-p", arg_prompt]
    return RunSpec(cmd=cmd, stdin_text=None, output_mode="stdout", resolved_model=model)


def build_workmate_run_settings(model_override: Optional[str] = None) -> Tuple[Path, str, Callable[[], None]]:
    """Запускает локальный OpenAI-прокси для 1С:Напарника и собирает временный settings JSON для Droid."""
    from gateway import workmate_proxy

    workmate_proxy.load_api_key()
    proxy = workmate_proxy.WorkmateProxyServer().start()
    try:
        cfg_path, droid_model_id = workmate_proxy.build_workmate_droid_settings(
            proxy.base_url, proxy.local_token, model_override=model_override, prefix="peer-workmate-settings-"
        )
    except Exception:
        proxy.close()
        raise
    return cfg_path, droid_model_id, proxy.close


def build_droid_run(a, prompt: str, out: Path) -> RunSpec:
    exe = droid_exe()
    if not exe:
        raise RuntimeError("Factory Droid CLI (droid.exe) не найден")
    cleanup: List[Path] = []
    callbacks: List[Callable[[], None]] = []
    settings_file = a.settings
    model = a.model
    if a.profile == "glm-zai":
        tmp_cfg, glm_model = build_glm_zai_settings(model_override=a.model)
        cleanup.append(tmp_cfg)
        settings_file = str(tmp_cfg)
        model = glm_model
    elif a.profile == "workmate":
        tmp_cfg, wm_model, close_proxy = build_workmate_run_settings(model_override=a.model)
        cleanup.append(tmp_cfg)
        callbacks.append(close_proxy)
        settings_file = str(tmp_cfg)
        model = wm_model
    else:
        if not model:
            model = Registry().items["factory"]["defaults"]["model"]
        family = model.lower().removeprefix("custom:")
        if family.startswith(("claude", "anthropic-latest-", "gpt", "openai-latest-", "kimi", "qwen", "gemini", "glm", "1c-workmate", "workmate")) or family == "auto":
            raise RuntimeError("Для этой модели выберите её подписку. Для GLM используйте --to glm, для 1С:Напарника — --to workmate.")
    prompt_tmp = out.with_suffix(".droid.prompt.md")
    prompt_tmp.write_text(prompt, encoding="utf-8")
    cleanup.append(prompt_tmp)
    cmd = [exe, "exec", "--cwd", os.path.abspath(a.dir), "--output-format", "text"]
    if a.mode == "task":
        cmd += ["--auto", "medium"]
    if settings_file:
        cmd += ["--settings", settings_file]
    if model:
        cmd += ["-m", model]
    if a.effort:
        cmd += ["-r", a.effort]
    if a.resume:
        cmd += ["-s", a.resume]
    cmd += ["-f", str(prompt_tmp)]
    return RunSpec(cmd=cmd, stdin_text=None, output_mode="stdout",
                   cleanup_files=tuple(cleanup), resolved_model=model,
                   cleanup_callbacks=tuple(callbacks))


# --- реестр драйверов (единая точка расширения для новых CLI) ------------------------------

@dataclass(frozen=True)
class Driver:
    name: str
    display: str
    detect_cmd: Callable[[], Optional[List[str]]]
    list_files: Callable[[], List[Path]]
    parse_events: Callable[[Path], List[Tuple[str, str, str]]]
    build_run: Callable[[Any, str, Path], RunSpec]
    busy_check: Optional[Callable[[], List[str]]] = None


DRIVERS: Dict[str, Driver] = {
    "claude": Driver(
        name="claude", display="Claude",
        detect_cmd=lambda: cli_command("cc"),
        list_files=claude_files, parse_events=claude_events, build_run=build_claude_run,
    ),
    "codex": Driver(
        name="codex", display="Codex",
        detect_cmd=lambda: cli_command("codex"),
        list_files=codex_files, parse_events=codex_events, build_run=build_codex_run,
    ),
    "antigravity": Driver(
        name="antigravity", display="Antigravity",
        detect_cmd=lambda: cli_command("antigravity"),
        list_files=agy_files, parse_events=agy_events, build_run=build_agy_run,
    ),
    "kimi": Driver(
        name="kimi", display="Kimi",
        detect_cmd=kimi_cmd,
        list_files=kimi_files, parse_events=kimi_events, build_run=build_kimi_run,
        busy_check=kimi_busy,
    ),
    "qwen": Driver(
        name="qwen", display="Qwen",
        detect_cmd=qwen_cmd,
        list_files=qwen_files, parse_events=qwen_events, build_run=build_qwen_run,
    ),
    "droid": Driver(
        name="droid", display="Droid",
        detect_cmd=lambda: cli_command("droid"),
        list_files=droid_files, parse_events=droid_events, build_run=build_droid_run,
    ),
}


def assemble_prompt(
    caller: str,
    mode: str,
    task_text: str,
    user_request_text: str = "",
    run_id: str = "",
) -> str:
    run_tag = f" [peer-run:{run_id}]" if run_id else ""
    parts = [
        f"{PEER_MARK} — {NAMES.get(caller, caller)} — через навык peer (peer.py run){run_tag}. "
        f"Правила, память и Пульт у вас общие.\n{PREAMBLE[mode]}"
    ]
    if user_request_text.strip():
        parts.append("## Исходная формулировка пользователя (главный источник требований)\n" + user_request_text.strip())
    parts.append("## Задача\n" + task_text)
    return "\n\n".join(parts)


def cmd_drivers(_a) -> int:
    print("Зарегистрированные драйверы peer.py:")
    for name, drv in DRIVERS.items():
        cmd = drv.detect_cmd()
        pult_cfg = Path(target_pult_config(name))
        pult_state = "свой ключ есть" if pult_cfg.is_file() else "нет ключа (fail-closed)"
        busy = drv.busy_check() if drv.busy_check else []
        busy_txt = f" · ЗАНЯТ: {'; '.join(busy)}" if busy else ""
        extra = ""
        if name == "codex":
            fams = ", ".join(f"{k}={resolve_codex_model(k)}" for k in ("terra", "sol", "astra"))
            extra = f" · семейства: {fams}"
        elif name == "droid":
            from gateway import workmate_proxy
            glm_ok = "glm-zai готов" if CLINE_SECRETS.is_file() else "нет secrets.json для glm-zai"
            wm_ok = "workmate готов" if workmate_proxy.has_api_key() else "нет ключа для workmate"
            extra = f" · агрегатор ({glm_ok}; {wm_ok})"
        exe_txt = " ".join(cmd) if cmd else "НЕ НАЙДЕН"
        print(f"  - {name:<12} ({drv.display:<11}): {exe_txt} · Пульт: {pult_state}{extra}{busy_txt}")
    return 0


def cmd_run(a) -> int:
    raw_to = a.to.strip().lower()
    target = resolve_agent_name(raw_to)
    if not a.profile and raw_to in PROFILE_ALIASES:
        a.profile = PROFILE_ALIASES[raw_to]
    if target not in DRIVERS:
        print(f"peer: неизвестный драйвер {a.to!r}")
        return 2
    drv = DRIVERS[target]

    if drv.busy_check and not a.force_busy:
        busy = drv.busy_check()
        if busy:
            print(f"peer: {drv.display} сейчас занят живым сеансом: {'; '.join(busy)}. "
                  "Запуск отменён ради приоритета сеанса пользователя (при явном разрешении — --force-busy).")
            return 3

    caller = me() or "?"
    parent_gateway_id = (os.environ.get("ORCH_GATEWAY_SESSION_ID") or "").strip()
    parent_native_id = caller_native_id(caller)
    run_id = f"pr_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
    task = Path(a.prompt_file).read_text(encoding="utf-8-sig")
    user_req = Path(a.user_request_file).read_text(encoding="utf-8-sig") if a.user_request_file else ""
    prompt = assemble_prompt(caller, a.mode, task, user_req, run_id=run_id)

    label = raw_to if raw_to in PROFILE_ALIASES else target
    out = Path(os.path.abspath(a.out if a.out else Path(a.prompt_file).with_suffix(f".{label}.answer.md")))
    if out.exists():
        out.unlink()

    env = build_child_env(target)
    try:
        spec = drv.build_run(a, prompt, out)
    except RuntimeError as exc:
        print(f"peer: ошибка подготовки {drv.display}: {exc}")
        return 1

    started_iso = datetime.now(timezone.utc).isoformat()
    record_peer_link({
        "event": "start",
        "run_id": run_id,
        "parent_gateway_id": parent_gateway_id,
        "parent_provider": caller if caller in DRIVERS else "",
        "parent_native_id": parent_native_id,
        "child_provider": target,
        "child_profile": a.profile or PROFILE_ALIASES.get(raw_to, target),
        "child_native_id": (a.resume or "").strip(),
        "mode": a.mode,
        "title": extract_task_title(task),
        "cwd": os.path.abspath(a.dir),
        "pid": os.getpid(),
        "started_at": started_iso,
    })

    started = datetime.now().strftime("%H:%M:%S")
    model_note = f", модель {spec.resolved_model}" if spec.resolved_model else ""
    prof_note = f" [{a.profile}]" if a.profile else ""
    res_note = f", resume {a.resume[:12]}" if a.resume else ""
    print(f"peer: {drv.display}{prof_note} в {a.dir}, режим {a.mode}{model_note}, "
          f"усилие {a.effort or 'по умолчанию'}{res_note}; начало {started}; ответ → {out}", flush=True)

    exit_code: Optional[int] = None
    child_native_id = (a.resume or "").strip()
    try:
        if spec.output_mode == "agy_acp":
            status = asyncio.run(run_antigravity_acp(a, prompt, out, env))
            exit_code = status
            print(f"peer: код {status}, конец {datetime.now().strftime('%H:%M:%S')}")
            print(out.read_text(encoding="utf-8", errors="replace"))
            return status

        try:
            res = subprocess.run(
                spec.cmd,
                input=spec.stdin_text,
                cwd=a.dir,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=a.timeout * 60 + 60,
                stdin=subprocess.DEVNULL if spec.stdin_text is None else None,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except subprocess.TimeoutExpired:
            exit_code = 2
            print(f"peer: не уложился в {a.timeout} мин — остановлен")
            return 2

        if spec.output_mode == "stdout" and res.stdout.strip():
            out.write_text(res.stdout, encoding="utf-8")
        elif spec.output_mode == "agy_json" and res.stdout.strip():
            try:
                data = json.loads(res.stdout.strip().splitlines()[-1])
            except ValueError:
                data = {"response": res.stdout}
            text = str(data.get("response") or "")
            if data.get("error"):
                text += ("\n\n" if text else "") + "Ошибка Antigravity: " + str(data["error"])
            if data.get("conversation_id"):
                child_native_id = str(data["conversation_id"])
                text += f"\n\n(беседа Antigravity: {data['conversation_id']} — продолжить: peer.py run --to antigravity --agy-transport print --resume ID …)"
            out.write_text(text, encoding="utf-8")

        answer = out.read_text(encoding="utf-8", errors="replace") if out.is_file() else ""
        exit_code = res.returncode
        print(f"peer: код {res.returncode}, конец {datetime.now().strftime('%H:%M:%S')}")
        if res.returncode and res.stderr.strip():
            print("stderr (конец):\n" + res.stderr.strip()[-1500:])
        print(answer or "(ответа нет)")
        return res.returncode
    finally:
        record_peer_link({
            "event": "finish",
            "run_id": run_id,
            "child_native_id": child_native_id,
            "exit_code": exit_code,
            "finished_at": datetime.now(timezone.utc).isoformat(),
        })
        for tmp_path in spec.cleanup_files:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        for cb in spec.cleanup_callbacks:
            try:
                cb()
            except Exception:
                pass


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("drivers", help="показать драйверы, доступные CLI, кэш семейств и занятость")

    h = sub.add_parser("handoff", help="что делала другая модель")
    h.add_argument("--from", dest="source", choices=tuple(DRIVERS.keys()))
    h.add_argument("--list", type=int, metavar="N", help="последние N сессий списком")
    h.add_argument("--session", metavar="ID", help="сессия по началу id (любой из моделей)")
    h.add_argument("--max-chars", type=int, default=12000)

    r = sub.add_parser("run", help="запустить другую модель без окна")
    r.add_argument("--to", required=True, choices=tuple(list(DRIVERS.keys()) + ["glm", "glm-zai", "workmate", "naparnik", "1c-workmate", "factory", "agy"]))
    r.add_argument("--prompt-file", required=True)
    r.add_argument("--user-request-file", help="исходная формулировка пользователя для чистого review без искажения автором")
    r.add_argument("--mode", choices=("review", "task", "consult"), default="review")
    r.add_argument("--dir", default=os.getcwd())
    r.add_argument("--effort", help="claude/codex/antigravity/droid: low|medium|high|xhigh|max")
    r.add_argument("--model", help="точный ID или семейство (codex: terra|sol|astra; agy: neon|carbon|hydrogen)")
    r.add_argument("--profile", choices=("glm-zai", "workmate"), help="профиль агрегатора droid (например glm-zai, workmate)")
    r.add_argument("--settings", help="дополнительный файл настроек для droid exec")
    r.add_argument("--resume", metavar="ID", help="продолжить прошлую сессию/поток по ID")
    r.add_argument("--add-dir", action="append", default=[], help="дополнительная папка для kimi/qwen")
    r.add_argument("--out")
    r.add_argument("--timeout", type=int, default=40, metavar="MIN")
    r.add_argument("--agy-transport", choices=("acp", "print"), default="acp",
                   help="antigravity: ACP (по умолчанию) или прежний agy -p")
    r.add_argument("--approval", choices=("never", "on-request"), default="never",
                   help="codex: on-request — для задач с SSH/SCP (стенд, VDS)")
    r.add_argument("--force-busy", action="store_true",
                   help="игнорировать проверку живой сессии пользователя (только при явном разрешении)")

    a = ap.parse_args()
    if a.cmd == "drivers":
        return cmd_drivers(a)
    return cmd_handoff(a) if a.cmd == "handoff" else cmd_run(a)


if __name__ == "__main__":
    raise SystemExit(main())
