"""Background short Russian title generator for new orchestra chats."""
import json
import os
import re
import subprocess
import urllib.error
import urllib.request

from . import catalog

TITLE_PROMPT = (
    "Придумай короткое понятное название для рабочего чата на русском языке: 3–6 слов (до 60 символов). "
    "Если в запросе есть ключ задачи (например STLEXT-2944, INF-118, MC-123), начни название с него через двоеточие. "
    "Верни только само название одной строкой, без кавычек, без точки в конце и без пояснений."
)
REFUSAL_RE = re.compile(
    r"^(?:извините|к сожалению|я не могу|не могу|sorry|i cannot|i'm sorry|cannot)\b",
    re.IGNORECASE,
)
PREFIX_RE = re.compile(r"^(?:название(?:\s+чата)?|заголовок|title)\s*[:\-–—]\s*", re.IGNORECASE)
MAX_SOURCE_CHARS = 800
MAX_TITLE_CHARS = 72
HTTP_TIMEOUT = 12
CLI_TIMEOUT = 18


def parse_generated_title(raw, task_key=""):
    """Clean and validate a model-generated chat title."""
    if not isinstance(raw, str):
        return ""
    line = ""
    for candidate in raw.splitlines():
        candidate = candidate.strip()
        if candidate:
            line = candidate
            break
    if not line:
        return ""
    line = PREFIX_RE.sub("", line).strip()
    line = line.strip("«»\"'`*#—–- ").rstrip(".!").strip()
    line = " ".join(line.split())
    if len(line) < 3 or not any(ch.isalpha() for ch in line):
        return ""
    if REFUSAL_RE.search(line):
        return ""
    if task_key and task_key.lower() not in line.lower():
        line = f"{task_key}: {line}"
    if len(line) > MAX_TITLE_CHARS:
        cut = line[:MAX_TITLE_CHARS - 1]
        space = cut.rfind(" ")
        line = (cut[:space] if space >= int(MAX_TITLE_CHARS * 0.55) else cut).rstrip(" ,:;.-–—") + "…"
    return line


def build_prompt(text, task_key=""):
    snippet = " ".join(str(text or "").split())[:MAX_SOURCE_CHARS]
    if task_key:
        return f"{TITLE_PROMPT}\n\nКлюч задачи: {task_key}\nЗапрос пользователя:\n{snippet}"
    return f"{TITLE_PROMPT}\n\nЗапрос пользователя:\n{snippet}"


def _glm_config():
    peer = catalog.load_peer()
    spath = getattr(peer, "CLINE_SECRETS", None)
    defaults = getattr(peer, "GLM_ZAI_DEFAULTS", None)
    if not spath or not spath.is_file() or not isinstance(defaults, dict):
        return None
    data = json.loads(spath.read_text(encoding="utf-8-sig"))
    api_key = str(data.get("openAiApiKey") or "").strip()
    base_url = str(defaults.get("base_url") or "").rstrip("/")
    model = str(defaults.get("model") or "glm-5.4").strip()
    if not api_key or not base_url:
        return None
    return base_url, api_key, model


def call_glm(prompt, timeout=HTTP_TIMEOUT):
    cfg = _glm_config()
    if not cfg:
        return ""
    base_url, api_key, model = cfg
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 48,
        "temperature": 0.2,
        "thinking": {"type": "disabled"},
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    choices = payload.get("choices") or []
    if not choices:
        return ""
    msg = choices[0].get("message") or {}
    return str(msg.get("content") or "")


def call_claude_haiku(cat, prompt, timeout=CLI_TIMEOUT):
    command = cat.command("claude") if cat else None
    if not command:
        return ""
    args = [
        *command, "-p",
        "--model", "claude-haiku-5-5",
        "--no-session-persistence",
        "--output-format", "text",
        "--permission-mode", "plan",
        "--permission-prompts", "none",
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.run(
        args,
        input=prompt,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=flags,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else ""


def generate_title(text, task_key="", *, cat=None, redactor=None):
    """Generate a short Russian title using local GLM (z.ai) with Claude Haiku fallback."""
    if os.environ.get("ORCH_DISABLE_AUTO_TITLE") == "1":
        return ""
    safe_text = redactor.redact_text(text) if redactor else str(text or "")
    if not safe_text.strip():
        return ""
    prompt = build_prompt(safe_text, task_key)
    for caller in (lambda: call_glm(prompt), lambda: call_claude_haiku(cat, prompt)):
        try:
            raw = caller()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, urllib.error.URLError):
            continue
        title = parse_generated_title(raw, task_key)
        if title:
            return redactor.redact_text(title) if redactor else title
    return ""
