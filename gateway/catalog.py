"""Project the participant registry and native quota snapshots onto the HTTP API."""
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import sys
import threading

from . import standalone
from .environment import child_environment

from .locks import KIMI_PROVIDER, kimi_busy


SUPPORTED = {"antigravity", "codex", "claude", "kimi", "qwen", "factory", "glm-zai", "workmate"}
PROTOCOLS = {"antigravity": "acp", "codex": "app-server", "cc": "ndjson",
             "kimi": "acp", "qwen": "ndjson", "droid": "ndjson"}
LABELS = {"antigravity": "Antigravity", "codex": "Codex", "claude": "Claude",
          "kimi": "Kimi", "qwen": "Qwen", "factory": "Factory Droid",
          "glm-zai": "GLM (z.ai)", "workmate": "1С:Напарник", "copilot": "Copilot", "gemini": "Gemini", "alice": "Alice"}
CLAUDE_ALIASES = {family: f"claude-{family}-5-5" for family in ("opus", "sonnet", "haiku")}
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CODEX_VERSION_RE = re.compile(r"\d+")
CODEX_AUTO_LATEST_RE = re.compile(r"^gpt-\d+(?:\.\d+)*-(sol|astra)$", re.I)


def codex_version_tuple(slug):
    nums = [int(x) for x in CODEX_VERSION_RE.findall(str(slug or ""))]
    return tuple(nums) if nums else (0,)


def latest_codex_family_model(models, family):
    fam = (family or "").strip().lower()
    if fam not in ("sol", "astra"):
        return ""
    suffix = "-" + fam
    matches = []
    for idx, slug in enumerate(models or ()):
        if not isinstance(slug, str):
            continue
        low = slug.lower()
        if low.endswith(suffix) and "preview" not in low and CODEX_AUTO_LATEST_RE.fullmatch(slug):
            matches.append((codex_version_tuple(slug), -idx, slug))
    if not matches:
        return ""
    matches.sort(reverse=True)
    return matches[0][2]


def upgrade_codex_model(model_id, models):
    raw = (model_id or "").strip()
    if not raw:
        return latest_codex_family_model(models, "sol") or ""
    low = raw.lower()
    if low in ("sol", "astra"):
        return latest_codex_family_model(models, low) or raw
    match = CODEX_AUTO_LATEST_RE.fullmatch(raw)
    if not match:
        return raw
    best = latest_codex_family_model(models, match.group(1))
    if best and codex_version_tuple(best) >= codex_version_tuple(raw):
        return best
    return raw
ANTIGRAVITY_MODEL_LABELS = {
    "gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
    "gemini-pro-orchestrator": "Orchestrator (Carbon)",
    "gemini-pro-orchestrator-argon": "Orchestrator (Argon)",
}
ANTIGRAVITY_PERMISSION_MODES = {
    "default": ("Автопроверка", "Antigravity автоматически разрешает правки и безопасные команды, спрашивая перед выходом из песочницы."),
    "bypass": ("Без запросов", "Antigravity запускается с --dangerously-skip-permissions и не спрашивает подтверждения; локальные хуки-сторожа продолжают действовать."),
    "accept-edits": ("Разрешать правки", "Antigravity автоматически разрешает правки файлов в рабочей папке; команды запрашиваются в чате."),
    "manual": ("Запрос в чате", "Запросы Antigravity на правки и команды можно одобрить или отклонить в чате."),
    "deny": ("Отклонять запросы", "Шлюз отклоняет запросы CLI на дополнительные разрешения."),
}
KIMI_PERMISSION_MODES = {
    "default": ("Запрос в чате", "Запросы CLI можно одобрить или отклонить в чате."),
    "auto": ("Авто", "Kimi автоматически одобряет обычные действия. Для остальных действуют правила разрешений Kimi."),
    "deny": ("Отклонять запросы", "Шлюз отклоняет запросы CLI на дополнительные разрешения."),
}
DROID_PERMISSION_MODES = {
    "default": ("Автономность: средняя", "Уровень Droid medium для обычных задач разработки."),
    "low": ("Автономность: низкая", "Уровень Droid low для базовых операций с файлами."),
    "high": ("Автономность: высокая", "Уровень Droid high разрешает операции с серьёзными последствиями."),
}
PERMISSION_MODES = {
    "antigravity": ANTIGRAVITY_PERMISSION_MODES,
    "kimi": KIMI_PERMISSION_MODES,
    "codex": {
        "default": ("Автопроверка", "Запросы на расширение прав проверяет Codex."),
        "manual": ("Запрос в чате", "Запросы на расширение прав решаете вы в чате."),
        "workspace": ("В песочнице", "Codex работает в режиме workspace-write. Запросы на расширение прав отключены."),
    },
    "claude": {
        "default": ("Автопроверка", "Режим Claude auto. Запросы, требующие ответа пользователя, отклоняются."),
        "accept-edits": ("Разрешать правки", "Claude автоматически разрешает правки файлов. Остальные запросы отклоняются."),
        "manual": ("Только разрешённое", "Claude использует правила разрешений CLI и отклоняет запросы, требующие ответа."),
    },
    "qwen": {
        "default": ("Обычный", "Шлюз заранее разрешает команды и правки файлов, как в прежнем режиме Qwen."),
        "auto": ("Автопроверка", "Действия проверяет классификатор Qwen."),
        "auto-edit": ("Разрешать правки", "Qwen автоматически разрешает правки файлов."),
        "manual": ("По правилам CLI", "Шлюз не добавляет разрешений на команды и правки файлов."),
    },
    "factory": DROID_PERMISSION_MODES,
    "glm-zai": DROID_PERMISSION_MODES,
    "workmate": DROID_PERMISSION_MODES,
}
PLAN_PERMISSION_MODE = ("План (только чтение)", "Исполнитель анализирует и составляет план в режиме чтения.")
_PEER_IMPORT_LOCK = threading.Lock()


def permission_modes(provider):
    modes = PERMISSION_MODES.get(provider)
    return {**modes, "plan": PLAN_PERMISSION_MODE} if modes else {}


def client_name(provider):
    return {"claude": "cc", "factory": "droid", "glm-zai": "droid", "workmate": "droid"}.get(provider, provider)


def read_object(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def integration_local(local, environ=None):
    configured = (os.environ if environ is None else environ).get("ORCH_PULT_DIR")
    return Path(configured) / ".local" if configured and Path(configured).is_dir() else local


def integration_environment(data_dir, environ):
    if environ.get("ORCH_PULT_DIR"):
        return environ
    local = data_dir.parent
    if (data_dir.name == "orch-gateway" and local.name == ".local"
            and ((local.parent / "pult_usage.py").is_file() or (local / "orchestra/global-usage.json").is_file())):
        return {**environ, "ORCH_PULT_DIR": str(local.parent)}
    return environ


def load_peer():
    name = "_orch_gateway_peer"
    with _PEER_IMPORT_LOCK:
        override = os.environ.get("ORCH_PEER_PATH")
        candidates = ([Path(override)] if override else []) + [
            Path(__file__).resolve().parent.parent / "tools/peer.py",
            Path.home() / ".claude/tools/peer.py",
        ]
        path = next((p.resolve() for p in candidates if p.is_file()), None)
        if path is None:
            raise FileNotFoundError("Cannot locate tools/peer.py")
        if name not in sys.modules or Path(sys.modules[name].__file__) != path:
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                del sys.modules[name]
                raise
        return sys.modules[name]


class Catalog:
    def __init__(self, local, locks, *, home=None, registry=None, command=None, environ=None, participants=standalone):
        self.local, self.locks = integration_local(local, environ), locks
        self.home = home or Path.home()
        self.participants = participants
        self.registry = registry if registry is not None else participants.Registry()
        self.command_override = command
        self.environ = child_environment(environ)

    def command(self, provider):
        if self.command_override:
            return self.command_override(provider)
        return self.participants.cli_command(client_name(provider), home=self.home, env=self.environ)

    def available(self, provider):
        manifest = self.registry.items.get(provider)
        return (manifest is not None and manifest.get("availability") in ("enabled", "limited")
                and bool(self.command(provider if provider in SUPPORTED else manifest["client"])))

    def config(self, client):
        client = client_name(client)
        return self.local / ("config.json" if client in ("cc", "claude") else f"config-{client}.json")

    def has_config_key(self, client):
        config = self.config(client)
        token_file = read_object(config).get("token_file")
        if not isinstance(token_file, str) or not token_file:
            return False
        try:
            return bool((config.parent / token_file).read_text(encoding="utf-8-sig").strip())
        except (OSError, ValueError):
            return False

    def child_env(self, client, command, session_id=None):
        provider = client
        client = client_name(client)
        env = load_peer().build_child_env("claude" if client == "cc" else client,
                                         child_environment(self.environ, [command]))
        config = self.config(client)
        if config.is_file() or self.environ.get("ORCH_PULT_DIR"):
            env["PULT_CONFIG"] = str(config)
        else:
            env.pop("PULT_CONFIG", None)
        if session_id:
            env["ORCH_GATEWAY_SESSION_ID"] = session_id
            env["ORCH_GATEWAY_PROVIDER"] = provider
        # pult.py gives these priority over token_file/url in PULT_CONFIG.
        return {key: value for key, value in env.items()
                if key.upper() not in ("PULT_TOKEN", "PULT_URL")}

    def busy_reason(self, client):
        if client_name(client) != KIMI_PROVIDER:
            return ""
        if kimi_busy(self.home / ".kimi-code/locks/sessions"):
            return "Активна нативная сессия Kimi."
        if self.locks.busy(KIMI_PROVIDER):
            return "Провайдер занят активным ходом."
        return ""

    def codex_models(self):
        cache = read_object(self.home / ".codex/models_cache.json")
        rows = []
        for idx, row in enumerate(cache.get("models") or []):
            if not isinstance(row, dict) or row.get("visibility") not in ("list", None):
                continue
            slug = row.get("slug")
            if not isinstance(slug, str) or not slug:
                continue
            efforts = [entry["effort"] for entry in row.get("supported_reasoning_levels") or []
                       if isinstance(entry, dict) and isinstance(entry.get("effort"), str)]
            prio = row.get("priority")
            prio_val = prio if isinstance(prio, (int, float)) else 9999 + idx
            rows.append((prio_val, idx, slug, {"efforts": efforts}))
        rows.sort(key=lambda item: (item[0], item[1]))
        return {slug: info for _, _, slug, info in rows}

    def claude_models(self, manifest):
        settings = read_object(self.home / ".claude/settings.json")
        model_settings = settings.get("modelSettings")
        if not isinstance(model_settings, dict):
            model_settings = {}
        model = settings.get("model")
        if not isinstance(model, str) or not model.strip():
            model = manifest["defaults"]["model"] or CLAUDE_ALIASES["opus"]
        model = CLAUDE_ALIASES.get(model, model)
        configured = model_settings.get(model)
        effort = configured.get("effortLevel") if isinstance(configured, dict) else None
        ids = (*CLAUDE_ALIASES.values(), *manifest["models"], *model_settings, model)
        models = {CLAUDE_ALIASES.get(ident, ident): {"efforts": list(CLAUDE_EFFORTS)}
                  for ident in ids if ident}
        return models, {"model": model, "effort": effort if effort in CLAUDE_EFFORTS else "high"}

    def kimi_models(self, manifest):
        models = {k: dict(v) for k, v in manifest["models"].items()}
        defaults = dict(manifest["defaults"])
        config_path = self.home / ".kimi-code/config.toml"
        try:
            raw = config_path.read_text(encoding="utf-8-sig")
        except OSError:
            raw = ""
        section = ""
        for line in raw.splitlines():
            stripped = line.strip()
            m_sec = re.fullmatch(r'\[models\."([^"]+)"\]', stripped)
            if m_sec:
                section = m_sec.group(1)
                models.setdefault(section, {"efforts": []})
                continue
            if stripped.startswith("["):
                section = ""
                continue
            if section and stripped.startswith("support_efforts"):
                found = re.findall(r'"([a-z0-9_-]+)"', stripped.split("=", 1)[-1])
                if found:
                    models[section]["efforts"] = found
        top_model = "kimi-code/k3.1-pro"
        if top_model in models:
            if not models[top_model].get("efforts"):
                models[top_model]["efforts"] = ["low", "high", "max"]
            defaults["model"] = top_model
            if "max" in models[top_model].get("efforts", ()):
                defaults["effort"] = "max"
        return models, defaults

    def model_options(self, provider, manifest):
        if provider == "claude":
            return self.claude_models(manifest)
        if provider == "kimi":
            return self.kimi_models(manifest)
        models, defaults = dict(manifest["models"]), dict(manifest["defaults"])
        if manifest["client"] == "codex":
            cached = self.codex_models()
            merged = dict(cached)
            for key, value in models.items():
                merged.setdefault(key, value)
            models = merged
            upgraded = upgrade_codex_model(defaults.get("model") or "sol", models)
            if upgraded:
                defaults["model"] = upgraded
        elif provider == "antigravity":
            if defaults["effort"] == "low" and "high" in models.get(defaults["model"], {}).get("efforts", ()):
                defaults["effort"] = "high"
        return models, defaults

    def defaults(self, provider):
        manifest = self.registry.items.get(provider)
        if manifest is None:
            return {}
        defaults = (self.model_options(provider, manifest)[1] if provider in ("claude", "antigravity", "kimi", "codex")
                    else manifest["defaults"])
        return {key: value or "" for key, value in defaults.items()}

    def models(self):
        result = []
        for ident, manifest in self.registry.items.items():
            client = manifest["client"]
            models, defaults = self.model_options(ident, manifest)
            busy = self.busy_reason(client)
            result.append({
                "provider": ident,
                "label": LABELS.get(ident, ident),
                "protocol": PROTOCOLS.get(client_name(client), ""),
                "supported": ident in SUPPORTED,
                "available": self.available(ident),
                "pult_key": self.has_config_key(client),
                "busy": bool(busy),
                "busy_reason": busy,
                "default_model": defaults["model"],
                "default_effort": defaults["effort"],
                "default_mode": "default",
                "permission_modes": [{"id": key, "label": label, "description": description}
                                     for key, (label, description) in permission_modes(ident).items()],
                "models": [{"id": key, **value, **({"label": ANTIGRAVITY_MODEL_LABELS[key]}
                            if ident == "antigravity" and key in ANTIGRAVITY_MODEL_LABELS else {})}
                           for key, value in models.items()],
                "pool_ref": manifest["subscription_pool_ref"],
            })
        return result


def percent(metric, fallback):
    if isinstance(metric, dict):
        value = metric.get("value")
        if type(value) in (int, float):
            if metric.get("unit") == "ratio":
                return value * 100
            if metric.get("unit") == "percent":
                return value
    return fallback


SHORT = {"5h": "5ч", "day": "день", "week": "нед", "month": "мес"}


def window_kind(provider, item):
    """Kind (5h/week/month/other), short label and model group of one quota window for the UI."""
    ident, label = str(item.get("id") or ""), str(item.get("label") or "")
    minutes, text = item.get("window_minutes"), (ident + " " + label).lower()
    if minutes == 300 or re.search(r"5h|five[ _-]?hour|5 час", text):
        kind = "5h"
    elif minutes == 10080 or re.search(r"week|7d|seven|недел|7 дн", text):
        kind = "week"
    elif minutes == 43200 or re.search(r"month|месяц", text):
        kind = "month"
    elif minutes == 1440 or re.search(r"daily|1d|день", text):
        kind = "day"
    else:
        kind = "other"
    group = None
    if provider == "google":
        prefix = ident.split("-", 1)[0]
        group = {"gemini": "Gemini", "3p": "Claude+GPT"}.get(prefix) or label.split(" · ", 1)[0][:24] or None
    elif provider == "kimi" and ident == "monthCode":
        group = "код"
    elif provider == "codex" and ":" in ident and ident.split(":", 1)[0] != "codex":
        group = ident.split(":", 1)[0][:24]
    elif provider == "claude" and " · " in label:
        group = label.split(" · ", 1)[1][:24]
    return {"kind": kind, "short": SHORT.get(kind) or label[:24] or ident[:24], "group": group}


class Quotas:
    def __init__(self, local, factory=None, *, environ=None, usage=standalone):
        self.collector = (factory or usage.UsageCollector)()
        self.manual_seconds = usage.MANUAL_SECONDS
        self.refresh_legacy_snapshot = False
        self.lock = threading.Lock()
        saved = read_object(integration_local(local, environ) / "orchestra/global-usage.json")
        envelope = saved.get("envelope")
        if isinstance(envelope, dict):
            self.collector.restore(envelope.get("snapshot"))
            claude = self.collector.records.get("claude", {})
            self.refresh_legacy_snapshot = "claude" in self.collector.adapters and not claude.get("windows")

    def project(self, snapshot):
        providers = []
        for item in snapshot.get("providers", []):
            providers.append({"provider": item["provider"], "status": item["status"],
                              "stale": item.get("stale", False), "error": item.get("error"),
                              "windows": [{"id": w["id"], "label": w["label"],
                                           "used_pct": percent(w.get("used"), w.get("used_pct")),
                                           "remaining_pct": percent(w.get("remaining"), w.get("remaining_pct")),
                                           "reset_at": w.get("reset_at"), "reset_text": w.get("reset_text"),
                                           "window_minutes": w.get("window_minutes"),
                                           **window_kind(item["provider"], w)}
                                          for w in item.get("windows", [])]})
        return {"updated_at": snapshot.get("updated_at") or snapshot.get("attempted_at"),
                "auto_seconds": snapshot["auto_seconds"],
                "auto_after": (max(0, math.ceil(snapshot["auto_seconds"] - (
                    self.collector.clock() - self.collector.last_attempt)))
                    if self.collector.last_attempt is not None else snapshot["auto_seconds"]),
                "collecting": bool(snapshot.get("collecting")), "providers": providers}

    def read(self, manual=False):
        with self.lock:
            if self.refresh_legacy_snapshot:
                # Keep the cached timestamp available until the first collection actually starts.
                self.collector.last_attempt = None
                self.refresh_legacy_snapshot = False
            current = self.collector.snapshot()
            if manual and self.collector.last_attempt is not None:
                elapsed = self.collector.clock() - self.collector.last_attempt
                retry = math.ceil(self.manual_seconds - elapsed)
                if retry > 0:
                    message = (f"Обновление квот уже выполняется; повторно через {retry} с."
                               if current.get("collecting")
                               else f"Повторное обновление квот доступно через {retry} с.")
                    return 429, {**self.project(current), "retry_after": retry, "error": message}
            if not current.get("collecting"):
                self.collector.start(manual=manual)
                current = self.collector.snapshot()
            return 200, self.project(current)

    def close(self):
        with self.lock:
            self.collector.close()
