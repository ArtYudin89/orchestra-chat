"""Local participant manifests, CLI discovery and quota snapshots for Orchestra Chat."""
from copy import deepcopy
from datetime import datetime, timezone
import importlib
import json
import os
from pathlib import Path
import platform
import shutil
import sys
import time


ROOT = Path(__file__).resolve().parent.parent
MANUAL_SECONDS = 60
AUTO_SECONDS = 300


def native_model_id(provider, model):
    if provider == "qwen" and model == "qwen4.0-max-preview":
        return "qwen4-max"
    return model


def cli_command(client, home=None, env=None):
    """Return an argv prefix suitable for spawning without a shell."""
    env = os.environ if env is None else env
    home = Path(home) if home is not None else Path.home()
    client = {"cc": "claude", "agy": "antigravity", "factory": "droid", "glm-zai": "droid",
              "workmate": "droid"}.get(client, client)
    names = {"claude": ("claude", "cc"), "antigravity": ("agy", "antigravity"),
             "codex": ("codex",), "kimi": ("kimi",), "qwen": ("qwen",), "droid": ("droid",)}
    if client not in names:
        return None
    search_path = env.get("PATH", env.get("Path", os.defpath))
    suffix = ".exe" if os.name == "nt" else ""
    for name in names[client]:
        found = shutil.which(name + suffix, path=search_path)
        if found:
            # On Unix cc normally names the system C compiler.
            if name == "cc" and os.name != "nt" and any(compiler in Path(found).resolve().name
                                                      for compiler in ("gcc", "clang")):
                continue
            return [found]
    local = Path(env.get("LOCALAPPDATA") or home / "AppData/Local")
    npm = Path(env.get("APPDATA") or home / "AppData/Roaming") / "npm"
    candidates = []
    if client == "codex" and os.name == "nt":
        arm = platform.machine().lower() in ("arm64", "aarch64")
        arch, target = ("arm64", "aarch64") if arm else ("x64", "x86_64")
        modules = npm / "node_modules/@openai"
        package = f"codex-win32-{arch}/vendor/{target}-pc-windows-msvc"
        for parent in (modules / "codex/node_modules/@openai", modules):
            for folder in ("bin", "codex"):
                candidates.append(parent / package / folder / "codex.exe")
        candidates.extend(sorted((home / ".vscode/extensions").glob(
            f"openai.chatgpt-*/bin/windows-{target}/codex.exe"), reverse=True))
    if client == "antigravity":
        candidates.extend((local / "agy/bin" / ("agy" + suffix), home / ".gemini/bin" / ("agy" + suffix)))
    for directory in (home / ".local/bin", home / "bin", npm):
        candidates.extend(directory / (name + suffix) for name in names[client] if name != "cc")
    if os.name == "nt" and client == "claude":
        candidates.extend(sorted((home / ".vscode/extensions").glob(
            "anthropic.claude-code-*/resources/native-binary/claude.exe"), reverse=True))
    for path in candidates:
        if path.is_file() and (os.name == "nt" or os.access(path, os.X_OK)):
            return [str(path)]
    entries = {"kimi": "@moonshot-ai/kimi-code/dist/main.mjs", "qwen": "@qwen-code/qwen-code/cli-entry.js",
               "claude": "@anthropic-ai/claude-code/cli.js", "codex": "@openai/codex/bin/codex.js"}
    if client in entries:
        entry = npm / "node_modules" / entries[client]
        if entry.is_file():
            node = shutil.which("node" + suffix, path=search_path)
            program_files = env.get("PROGRAMFILES") or env.get("ProgramFiles")
            if not node and program_files:
                candidate = Path(program_files) / "nodejs/node.exe"
                node = str(candidate) if candidate.is_file() else None
            if node:
                return [node, str(entry)]
    return None


def _manifest(client, pool, model, effort, models):
    return {"client": client, "subscription_pool_ref": pool, "availability": "enabled",
            "defaults": {"model": model, "effort": effort},
            "models": {name: {"efforts": list(levels)} for name, levels in models.items()}}


def _builtins():
    high = ("low", "medium", "high")
    xhigh = high + ("xhigh",)
    full = xhigh + ("max",)
    claude = ("claude-opus-5-5", "claude-sonnet-5-5")
    agy = {"gemini-4-neon": xhigh, "gemini-4-carbon": high, "gemini-4-hydrogen": xhigh,
           **dict.fromkeys(claude, high), **dict.fromkeys(("gemini-pro-orchestrator-neon",
           "gemini-pro-orchestrator", "gemini-pro-orchestrator-argon"), ())}
    return {
        "antigravity": _manifest("antigravity", "google", "gemini-4-neon", "high", agy),
        "codex": _manifest("codex", "codex", "gpt-6.2-sol", "high",
                           dict.fromkeys(("gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-sol"), full)),
        "claude": _manifest("cc", "claude", claude[0], "high", dict.fromkeys(claude + ("claude-haiku-5-5",), full)),
        "kimi": _manifest("kimi", "kimi", "kimi-code/k3.1-pro", "", {"kimi-code/k3.1-pro": ()}),
        "qwen": _manifest("qwen", "qwen", "qwen4-max", "", {"qwen4-max": ()}),
        "factory": _manifest("droid", "factory", "deepseek-v4.1-flash", "high",
                             dict.fromkeys(("deepseek-v4.1-flash", "minimax-m3") + claude, full)),
        "glm-zai": _manifest("droid", "zai", "glm-5.4", "", {"glm-5.4": ()}),
        "workmate": _manifest("droid", "workmate", "1c-workmate", "", {"1c-workmate": ()}),
    }


class Registry:
    """Overlay built-ins with JSON participant manifests from a directory or a list of paths."""
    def __init__(self, manifests=None):
        self.items = _builtins()
        if manifests is None:
            manifests = ROOT / "participants"
        if isinstance(manifests, (str, os.PathLike)):
            path = Path(manifests)
            manifests = [path] if path.is_file() else sorted(path.glob("*.json"))
        elif isinstance(manifests, dict):
            manifests = [manifests]
        for source in manifests:
            if isinstance(source, dict):
                manifest, name = source, ""
            else:
                path = Path(source)
                manifest = json.loads(path.read_text(encoding="utf-8-sig"))
                name = path.name.split(".")[0]
            if not isinstance(manifest, dict):
                raise ValueError("Expected a participant manifest object")
            ident = manifest.get("id") or name
            item = {**self.items.get(ident, {}), **manifest}
            if not ident or not all(key in item for key in ("client", "availability", "models", "defaults",
                                                             "subscription_pool_ref")):
                raise ValueError(f"Incomplete participant manifest: {ident}")
            self.items[ident] = item


class UsageCollector:
    """Retain the last known quotas; local-only installations have no live adapters."""
    def __init__(self, adapters=None):
        self.adapters = dict(adapters or {})
        self.records = {}
        self.clock = time.time
        self.last_attempt = None
        self.updated_at = None

    def restore(self, snapshot):
        if not isinstance(snapshot, dict):
            return
        rows = snapshot.get("providers")
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("provider"), str):
                    continue
                windows = row.get("windows")
                self.records[row["provider"]] = {
                    **row, "status": row.get("status") or "unknown",
                    "windows": [w for w in windows if isinstance(w, dict) and isinstance(w.get("id"), str)
                                and isinstance(w.get("label"), str)]
                    if isinstance(windows, list) else [],
                }
        self.updated_at = snapshot.get("updated_at") or snapshot.get("attempted_at")
        if isinstance(self.updated_at, str):
            try:
                self.last_attempt = datetime.fromisoformat(self.updated_at.replace("Z", "+00:00")).timestamp()
            except (ValueError, OverflowError, OSError):
                pass

    def snapshot(self):
        return {"providers": deepcopy(list(self.records.values())), "updated_at": self.updated_at,
                "collecting": False, "auto_seconds": AUTO_SECONDS}

    def start(self, manual=False):
        now = self.clock()
        if self.last_attempt is not None and now - self.last_attempt < (MANUAL_SECONDS if manual else AUTO_SECONDS):
            return
        self.last_attempt = now
        for provider, fetch in self.adapters.items():
            self.records[provider] = fetch()
        if self.adapters:
            self.updated_at = datetime.fromtimestamp(now, timezone.utc).isoformat()

    def close(self):
        pass


def external_modules(configured):
    if not configured:
        return None
    directory = Path(configured).resolve()
    names = ("pult_participants", "pult_usage")
    if not all((directory / (name + ".py")).is_file() for name in names):
        return None
    sys.path.insert(0, str(directory))
    try:
        participants, usage = (importlib.import_module(name) for name in names)
        if any(Path(mod.__file__).resolve().parent != directory for mod in (participants, usage)):
            return None
        if (all(hasattr(participants, attr) for attr in ("Registry", "cli_command", "native_model_id"))
                and all(hasattr(usage, attr) for attr in ("UsageCollector", "MANUAL_SECONDS"))):
            return participants, usage
        return None
    except (ImportError, AttributeError, OSError, ValueError):
        return None
    finally:
        sys.path.remove(str(directory))


_external = external_modules(os.environ.get("ORCH_PULT_DIR"))
if _external:
    _participants, _usage = _external
    Registry, cli_command, native_model_id = _participants.Registry, _participants.cli_command, _participants.native_model_id
    UsageCollector, MANUAL_SECONDS = _usage.UsageCollector, _usage.MANUAL_SECONDS
