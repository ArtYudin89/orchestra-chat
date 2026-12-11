"""Own session transitions, active turns and CLI lifetimes."""
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import secrets
import threading
import time

from . import claude_client, codex_client, droid_client, qwen_client, titler, worktree
from .acp_client import AcpClient
from .catalog import ANTIGRAVITY_MODEL_LABELS, LABELS, SUPPORTED, permission_modes, upgrade_codex_model
from .history import IMPORT_LIMIT, History, history_settings, is_antigravity_ide, native_provider
from .kimi_client import KimiClient
from .locks import KIMI_PROVIDER, ProviderBusy
from .peer_tree import TASK_KEY, native_key
from .process import Cancelled, ClientError
from . import refusal as safety
from .store import ACTIVE, AUTO_COMPACT_MAX, AUTO_COMPACT_MIN, ApiError, encode, project_id, stamp


LOG = logging.getLogger("gateway")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,159}\Z")
EFFORT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}\Z")
NATIVE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,254}\Z")
# Pult also issues short alphanumeric prefixes, for example 1C and P.
EXPLICIT_TASK_KEY = re.compile(r"(?:[A-Z]{2,10}|[A-Z0-9]{1,6})-[0-9]{1,6}")
BUSY = "Сессия занята активным ходом."
# A rerouted request waits in the queue of its Kimi chat while Kimi is busy; queue ids carry this prefix.
REROUTE_QUEUE = "q_reroute_"
REROUTE_POLL = 20
REROUTE_WAIT = 4 * 3600
DEFAULT_AUTOSLEEP_SEC = 600
PRINT_CLIENTS = {"claude": claude_client.run, "codex": codex_client.run, "qwen": qwen_client.run,
                 "factory": droid_client.run, "glm-zai": droid_client.run, "workmate": droid_client.run}

COMPACT_PROVIDERS = {"antigravity", "claude", "kimi"}


def format_tokens_k(tokens):
    return f"{round(tokens / 1000)}k" if tokens >= 1000 else str(tokens)


def identifier(prefix):
    return prefix + secrets.token_hex(16)


def field(data, key, default="", limit=400):
    value = data.get(key, default)
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ApiError(400, f"Некорректное поле {key}.")
    return value


def normalize_title(text):
    return " ".join(str(text or "").split())


def settings(data, fallback, provider):
    values = {key: field(data, key, fallback.get(key, ""))
              for key in ("title", "model", "effort", "mode", "task_key")}
    values["title"] = normalize_title(values["title"])
    if values["mode"] not in permission_modes(provider):
        raise ApiError(400, f"Режим разрешений недоступен для {LABELS[provider]}.")
    for key, pattern in (("model", MODEL), ("effort", EFFORT)):
        if values[key] and not pattern.fullmatch(values[key]):
            raise ApiError(400, f"Некорректное поле {key}.")
    return values


def task_key(data, title=""):
    key = field(data, "task_key", limit=17)
    if key and not EXPLICIT_TASK_KEY.fullmatch(key):
        raise ApiError(400, "Некорректный ключ задачи.")
    match = TASK_KEY.search(title)
    return key or (match.group() if match else "")


def archive_flag(data):
    value = data.get("archived", 0)
    if type(value) not in (bool, int) or value not in (0, 1):
        raise ApiError(400, "Некорректное поле archived.")
    return int(value)


def workspace(value):
    try:
        return str(Path(value).resolve())
    except (OSError, TypeError, ValueError):
        raise ApiError(400, "Некорректная папка проекта.") from None


def partial_work(turn, label):
    """What a refused turn already did, for the next model: tool calls (inputs only) and the partial answer."""
    text = "".join(turn.chunks.get("text_delta", ())).strip()
    tools = list(turn.tools.values())[-20:]
    if not text and not tools:
        return ""
    lines = [f"{label} успел в этом ходе до остановки (ход не завершён, проверь состояние файлов сам):"]
    for tool in tools:
        status = "incomplete" if tool["status"] in ("pending", "in_progress") else tool["status"]
        detail = " ".join(str(tool.get("input") or "").split())[:300]
        lines.append(f"- {tool['name']} ({status})" + (f": {detail}" if detail else ""))
    if text:
        lines.append("Частичный ответ:\n" + text[:2000])
    return "\n".join(lines)


def prompt_with_attachments(text, attachments):
    lines = []
    for item in attachments:
        path = item.get("path")
        if isinstance(path, str) and path:
            start, end = item.get("start_line"), item.get("end_line")
            if type(start) is int and start > 0:
                path += f":{start}"
                if type(end) is int and end >= start:
                    path += f"-{end}"
            lines.append(("Изображение: " if item.get("type") == "image" else "") + path)
        selection = item.get("selection", item.get("text", item.get("content")))
        if isinstance(selection, str) and selection:
            lines.append(selection)
    return text + "\n\nПриложенный контекст:\n" + "\n".join(lines) if lines else text


class Turn:
    def __init__(self, manager, session, turn_id, *, for_user=False):
        self.store, self.session_id = manager.store, session["id"]
        self.id = turn_id
        self.for_user = for_user
        self.cancelled = threading.Event()
        self.thread = None
        self.native_id = session["native_session_id"]
        self.streams = {kind: self.store.redactor.stream() for kind in ("text_delta", "thinking_delta")}
        self.chunks = {kind: [] for kind in self.streams}
        self.tools = {}
        self.requests = set()
        self.permission_issue = None
        self.provider = session["provider"]
        self.context_tokens = 0
        self.auto_compact_tokens = 0
        self.request = {}
        self.sleep_retry_at = ""

    def record_usage(self, usage, *, fallback=False):
        if not isinstance(usage, dict) or fallback and self.context_tokens:
            return
        tokens = next((usage[k] for k in ("input_tokens", "inputTokens", "prompt_tokens", "promptTokens")
                       if type(usage.get(k)) is int and usage[k] >= 0), None)
        if tokens is None:
            return
        if self.provider == "claude":
            # Anthropic reports cached input separately from uncached input.
            tokens += sum(usage[k] for k in ("cache_read_input_tokens", "cache_creation_input_tokens")
                          if type(usage.get(k)) is int and usage[k] > 0)
        if 0 < tokens < 2**63:
            self.context_tokens = tokens

    def emit(self, kind, payload):
        with self.store.transaction():
            self.store.event(self.session_id, self.id, kind, payload)

    def set_native(self, native_id):
        if (not isinstance(native_id, str) or not NATIVE_ID.fullmatch(native_id)
                or self.store.redactor.redact_text(native_id) != native_id):
            raise ClientError("CLI вернул некорректный идентификатор сессии.")
        if self.native_id and self.native_id != native_id:
            raise ClientError("CLI сменил идентификатор сессии при продолжении.")
        self.native_id = native_id
        with self.store.transaction():
            self.store.native(self.session_id, native_id)

    def _delta(self, kind, safe):
        if safe:
            self.chunks[kind].append(safe)
            self.emit(kind, {"delta": safe})

    def emit_delta(self, kind, delta):
        self._delta(kind, self.streams[kind].feed(delta))

    def tool_text(self, value):
        safe = self.store.redactor.value(value)
        if isinstance(safe, str):
            return safe
        return "" if safe is None else encode(safe)

    def emit_tool(self, call_id, name, status, input_value, output):
        payload = {"call_id": self.store.redactor.redact_text(call_id),
                   "name": self.store.redactor.redact_text(name), "status": status,
                   "input": self.tool_text(input_value), "output": self.tool_text(output)}
        self.tools[call_id] = payload
        self.emit("tool_call", payload)

    def ask(self, request):
        request_id = identifier("p_")
        with self.store.transaction():
            self.store.ask(self.session_id, self.id, {"request_id": request_id, **request})
        self.requests.add(request_id)
        return request_id

    def permission_decision(self, request_id):
        with self.store.changed:
            row = self.store.permission(self.session_id, request_id)
            return row["decision"] if row else "cancelled"

    def cancel_permission(self, request_id):
        with self.store.transaction():
            row = self.store.permission(self.session_id, request_id)
            if row and row["decision"] is None:
                self.store.resolve(row, "cancelled")
                return "cancelled"
            return row["decision"] if row else "cancelled"

    def acp_interruption(self):
        if self.permission_issue:
            title, seconds = self.permission_issue
            if seconds is not None:
                return f"Ход прерван: истекло время ожидания разрешения ({seconds} с) на «{title}»."
        else:
            title = next((tool["name"] for tool in reversed(self.tools.values()) if tool["status"] == "failed"), "")
        if title:
            return f"Ход прерван: отказано в разрешении или ошибка инструмента «{title}»."
        return ""

    def finish(self, reason, detail):
        for kind, buffer in self.streams.items():
            self._delta(kind, buffer.finish())
        for request_id in self.requests:
            self.cancel_permission(request_id)
        text = "".join(self.chunks["text_delta"])
        thinking = "".join(self.chunks["thinking_delta"])
        has_text = bool(text.strip())
        interrupted = ""
        if (self.provider == "antigravity" and not self.cancelled.is_set()
                and (self.permission_issue or (reason in ("end_turn", "cancelled") and not has_text))):
            interrupted = self.store.redactor.redact_text(self.acp_interruption())
            if interrupted:
                reason, detail = "error", interrupted
        final_tools = [
            {**tool, "status": "incomplete"} if tool["status"] in ("pending", "in_progress") else tool
            for tool in self.tools.values()
        ]
        with self.store.transaction():
            result = {"stop_reason": reason, "native_session_id": self.native_id}
            if self.context_tokens:
                self.store.set_context_tokens(self.session_id, self.context_tokens)
            if reason == "error" and not has_text:
                message_id = self.store.message(self.session_id, "system", detail,
                                                thinking if interrupted else "", final_tools if interrupted else (),
                                                kind="error")
                if interrupted:
                    result["system_message"] = detail
            else:
                message_id = self.store.message(self.session_id, "assistant", text, thinking, final_tools)
                if interrupted:
                    self.store.message(self.session_id, "system", interrupted, kind="error")
            if reason == "error":
                self.store.event(self.session_id, self.id, "error", {"message": detail})
                if self.sleep_retry_at:
                    self.store.db.execute("UPDATE sessions SET sleeping=1,slept_at=? WHERE id=?",
                                          (self.sleep_retry_at, self.session_id))
            status = {"end_turn": "idle", "cancelled": "stopped", "error": "error"}[reason]
            self.store.status(self.session_id, self.id, status, detail, for_user=self.for_user)
            if interrupted and has_text:
                self.store.event(self.session_id, self.id, "notice", {"message": interrupted})
            self.store.event(self.session_id, self.id, "turn_done", {**result, "message_id": message_id,
                                                                   "reply": has_text or bool(final_tools and reason == "end_turn")},
                             for_user=self.for_user)
        return reason


class CompactTurn:
    """Internal turn proxy for pre-turn /compact without leaking output into the user reply."""
    def __init__(self, turn):
        self.turn = turn
        self.cancelled = turn.cancelled
        self.native_id = turn.native_id
        self.provider = turn.provider
        self.context_tokens = 0
        self.permission_issue = None

    def record_usage(self, usage, *, fallback=False):
        if not isinstance(usage, dict) or fallback and self.context_tokens:
            return
        tokens = next((usage[k] for k in ("input_tokens", "inputTokens", "prompt_tokens", "promptTokens")
                       if type(usage.get(k)) is int and usage[k] >= 0), None)
        if tokens is None:
            return
        if self.provider == "claude":
            tokens += sum(usage[k] for k in ("cache_read_input_tokens", "cache_creation_input_tokens")
                          if type(usage.get(k)) is int and usage[k] > 0)
        if 0 < tokens < 2**63:
            self.context_tokens = tokens

    def set_native(self, native_id):
        self.turn.set_native(native_id)
        self.native_id = self.turn.native_id

    def emit_delta(self, kind, delta):
        pass

    def emit_tool(self, call_id, name, status, input_value, output):
        pass

    def tool_text(self, value):
        return self.turn.tool_text(value)

    def ask(self, request):
        return self.turn.ask(request)

    def permission_decision(self, request_id):
        return self.turn.permission_decision(request_id)

    def cancel_permission(self, request_id):
        return self.turn.cancel_permission(request_id)


class Manager:
    def __init__(self, store, catalog, locks, *, peer_links_path=None, autosleep_sec=DEFAULT_AUTOSLEEP_SEC,
                 worktree_root=None):
        self.store, self.catalog, self.locks = store, catalog, locks
        self.history = History(store, peer_links_path=peer_links_path)
        self.turns = {}
        self.acp = {}
        self.deleting = set()
        self.immediate = set()
        self.closed = False
        self.waiters = set()
        self.reroute_wake = threading.Condition()
        self.reroute_epoch = 0
        self.autosleep_stop = threading.Event()
        self.autosleep_worker = None
        self.autosleep_sec = autosleep_sec
        self.worktree_root = worktree_root
        self.design = None
        self.titling = set()
        self.title_generator = titler.generate_title
        if autosleep_sec:
            self.autosleep_worker = threading.Thread(target=self.autosleep, name="gateway-autosleep", daemon=True)
            self.autosleep_worker.start()

    def session_fields(self, data, *, title="Новая сессия", allow_missing_cwd=False):
        provider = field(data, "provider")
        if provider not in SUPPORTED:
            raise ApiError(400, "Провайдер не поддерживается.")
        cwd = workspace(field(data, "cwd", str(Path.cwd()), limit=4096))
        if not allow_missing_cwd and not Path(cwd).is_dir():
            raise ApiError(400, "Папка проекта не существует.")
        if self.store.redactor.redact_text(cwd) != cwd:
            raise ApiError(400, "Недопустимая папка проекта.")
        fields = settings(data, {"title": title, "mode": "default", **self.catalog.defaults(provider)}, provider)
        if provider == "codex" and fields.get("model"):
            manifest = self.catalog.registry.items.get("codex")
            if manifest is not None:
                codex_models, _ = self.catalog.model_options("codex", manifest)
                fields["model"] = upgrade_codex_model(fields["model"], codex_models)
        fields["task_key"] = task_key(data, fields["title"])
        if provider == "antigravity" and fields["model"] in ANTIGRAVITY_MODEL_LABELS and "effort" not in data:
            fields["effort"] = ""
        self.validate_subscription_model(provider, fields["model"], fields["effort"])
        return {"provider": provider, "cwd": cwd, **fields}

    def validate_subscription_model(self, provider, model, effort):
        if provider in ("factory", "glm-zai", "workmate", "antigravity"):
            manifest = self.catalog.registry.items[provider]
            models, _ = self.catalog.model_options(provider, manifest)
            if model not in models:
                raise ApiError(400, "Выберите модель из списка для подписки этого провайдера.")
            if provider in ("antigravity", "factory") and effort and effort not in models[model]["efforts"]:
                levels = ", ".join(models[model]["efforts"])
                detail = f"Допустимые усилия: {levels}." if levels else "Эта модель работает без выбора усилия."
                raise ApiError(400, f"Для модели {model} в {LABELS[provider]} такое усилие недоступно. {detail}")

    def create(self, data):
        if "project_id" in data:
            key = field(data, "project_id", limit=34)
            if not re.fullmatch(r"p_[0-9a-f]{32}", key):
                raise ApiError(400, "Некорректный project_id.")
            if "cwd" in data:
                if project_id(workspace(data["cwd"])) != key:
                    raise ApiError(400, "Папка не соответствует project_id.")
            else:
                projects, indexing = self.projects()
                project = next((item for item in projects if item["project_id"] == key), None)
                if project is None:
                    if indexing:
                        raise ApiError(503, "Индекс проектов обновляется.")
                    raise ApiError(404, "Проект не найден.")
                data = {**data, "cwd": project["cwd"]}
        fields = self.session_fields(data)
        parent = field(data, "parent_session_id", limit=34)
        native = field(data, "parent_native_key", limit=280)
        kind = field(data, "link_kind")
        if kind not in ("", "peer", "handoff", "transfer"):
            raise ApiError(400, "Некорректный вид связи.")
        if native:
            provider, _, native_id = native.partition(":")
            if provider not in (SUPPORTED | {"droid"}) or not NATIVE_ID.fullmatch(native_id):
                raise ApiError(400, "Некорректный идентификатор исходного чата.")
        fields.update(parent_session_id=parent, parent_native_key=native, link_kind=kind, archived=archive_flag(data))
        choice = data.get("worktree", False)
        if type(choice) is bool:
            choice = {"enabled": choice}
        if not isinstance(choice, dict) or type(choice.get("enabled")) is not bool:
            raise ApiError(400, "Некорректное поле worktree.")
        session_id = identifier("s_")
        if choice["enabled"]:
            repo, base = worktree.repository(fields["cwd"])
            fields.update(self.create_worktree(repo, base, session_id, field(choice, "branch")))
        try:
            with self.store.transaction():
                self.available()
                if parent:
                    self.store.session(parent)
                return self.store.create(session_id, fields)
        except Exception:
            if choice["enabled"]:
                worktree.remove(fields, force=True)
            raise

    def create_worktree(self, repo, base, session_id, branch=""):
        return worktree.create(repo, base, session_id, self.worktree_root, branch, self.store.redactor)

    def race(self, data):
        prompt = field(data, "prompt", limit=1024 * 1024)
        candidates = data.get("candidates")
        if not prompt.strip() or not isinstance(candidates, list) or not 2 <= len(candidates) <= 3 or any(
                not isinstance(candidate, dict) for candidate in candidates):
            raise ApiError(400, "Для гонки нужны промпт и 2–3 кандидата.")
        cwd = workspace(field(data, "cwd", limit=4096))
        if not data.get("cwd") or not Path(cwd).is_dir():
            raise ApiError(400, "Папка проекта не существует.")
        repo, base = worktree.repository(cwd)
        group = identifier("r_")
        title = field(data, "title", prompt.strip()[:64])
        fields = [self.session_fields({**candidate, "cwd": cwd, "title": title,
                                       "task_key": data.get("task_key", "")}) for candidate in candidates]
        providers = [item["provider"] for item in fields]
        if providers.count(KIMI_PROVIDER) > 1:
            raise ApiError(409, "Kimi может выполнять только один ход одновременно.")
        if KIMI_PROVIDER in providers and self.catalog.busy_reason(KIMI_PROVIDER):
            raise ApiError(409, "Kimi занят активным ходом.")
        if any(not self.catalog.command(provider) for provider in providers):
            raise ApiError(503, "CLI одного из кандидатов недоступен.")
        prepared = []
        try:
            for item in fields:
                session_id = identifier("s_")
                item.update(self.create_worktree(repo, base, session_id), race_group_id=group)
                prepared.append((session_id, item))
            with self.store.transaction():
                self.available()
                sessions = [self.store.create(session_id, item) for session_id, item in prepared]
        except Exception:
            residue = []
            for _, item in reversed(prepared):
                try:
                    worktree.remove(item, force=True)
                except ApiError:
                    residue.append(item["worktree_path"])
            if residue:
                raise ApiError(409, "Не удалось откатить создание отдельных копий.", worktrees=residue) from None
            raise
        launch_errors = {}
        for session in sessions:
            session_id = session["id"]
            try:
                self.submit(session_id, {"text": prompt, "idempotency_key": group})
            except ApiError as exc:
                launch_errors[session_id] = str(exc)
            except Exception as exc:
                LOG.error("Сбой запуска кандидата гонки (%s).", type(exc).__name__)
                launch_errors[session_id] = "Внутренняя ошибка запуска. Промпт можно отправить в этот чат вручную."
        with self.store.changed:
            sessions = [self.store.session(session_id) for session_id, _ in prepared]
        return dict(race_group_id=group, base_sha=base, sessions=sessions, launch_errors=launch_errors)

    def has_work(self, session):
        session_id = session["id"]
        return (session["status"] in ACTIVE or session_id in self.turns or session_id in self.immediate
                or self.store.queue_row(session_id) or self.store.db.execute(
                    "SELECT 1 FROM pending_permissions WHERE session_id=? AND decision IS NULL LIMIT 1",
                    (session_id,)).fetchone())

    def remove_worktree(self, session_id, data):
        force = data.get("force", False)
        if type(force) is not bool:
            raise ApiError(400, "Некорректное поле force.")
        with self.store.changed:
            self.available(session_id)
            session = self.store.session(session_id)
            if not session["worktree_path"]:
                return session
            # A handoff can have a second chat using the same working directory.
            peers = self.store.db.execute("SELECT id,status FROM sessions WHERE cwd=? COLLATE NOCASE",
                                          (session["cwd"],)).fetchall()
            active = any(self.has_work(peer) for peer in peers)
            blocked, token = worktree.blockers(session, active)
            if active or (force and data.get("confirm_token") != token) or (not force and any(blocked.values())):
                raise ApiError(409, "Проверьте текущее состояние отдельной копии перед удалением.",
                               blockers=blocked, confirm_token=token)
            clients = [peer for peer in peers if peer["id"] in self.acp]
            for peer in clients:
                self.close_acp(peer["id"])
            if clients:
                # Closing a long-lived process can flush new changes to the checkout.
                current, current_token = worktree.blockers(session, active)
                if current_token != token:
                    raise ApiError(409, "При остановке процесса состояние отдельной копии изменилось.",
                                   blockers=current, confirm_token=current_token)
            worktree.remove(session, force=force)
            with self.store.transaction():
                return self.store.clear_worktree(session_id)

    def session_diff(self, session_id):
        with self.store.changed:
            session = self.store.session(session_id)
            self.check_worktree(session)
            return worktree.diff(session, self.store.redactor)

    def comment_diff(self, session_id, data):
        comments = data.get("comments")
        if not isinstance(comments, list) or not 1 <= len(comments) <= 50 or any(
                not isinstance(comment, dict) for comment in comments):
            raise ApiError(400, "Требуется от 1 до 50 замечаний.")
        key = field(data, "idempotency_key", limit=512) or identifier("diff_")
        with self.store.changed:
            self.available(session_id)
            self.writable_chat(session_id)
            if self.store.duplicate(session_id, key) or self.store.queue_row(session_id, key_hash=self.store.key(key)):
                return self.submit(session_id, {"text": "Замечания к изменениям", "idempotency_key": key})
            snapshot = self.session_diff(session_id)
            anchors = {(file["path"], row["side"], row["line"], row["context_hash"])
                       for file in snapshot["files"] for hunk in file["hunks"] for row in hunk["lines"]}
            notes = []
            for comment in comments:
                path = field(comment, "path", limit=4096)
                side = field(comment, "side")
                line = comment.get("line")
                body = field(comment, "text", limit=8000).strip()
                if side not in ("old", "new") or type(line) is not int or line < 1 or not body:
                    raise ApiError(400, "Некорректное замечание к строке.")
                anchor = path, side, line, field(comment, "context_hash", limit=64)
                if field(comment, "diff_rev", limit=64) != snapshot["diff_rev"] or anchor not in anchors:
                    raise ApiError(409, "Изменения обновились. Перепроверьте строки замечаний.",
                                   current_diff_rev=snapshot["diff_rev"], stale=True)
                version = "старая строка" if side == "old" else "новая строка"
                notes.append(f"{len(notes) + 1}. {encode(f'{path}:{line}')} ({version})\n"
                             + "\n".join("   " + row for row in body.splitlines()))
            return self.submit(session_id, {"text": "Доработай изменения по замечаниям:\n\n" + "\n\n".join(notes),
                                            "idempotency_key": key, "delivery": "queue"})

    @staticmethod
    def check_worktree(session):
        if session["worktree_base_sha"] and not session["worktree_path"]:
            raise ApiError(409, "Отдельная копия удалена. История чата доступна для просмотра.")
        if session["worktree_path"] and not Path(session["worktree_path"]).is_dir():
            raise ApiError(409, "Каталог отдельной копии недоступен.")

    def projects(self):
        with self.store.changed:
            sessions = self.store.project_sessions()
        index, indexing = self.history.tree_index(True)
        projects, aliases = {}, set()

        def count(cwd, attention=0):
            if not cwd:
                return
            key = project_id(cwd)
            if key not in projects:
                folder = Path(cwd)
                is_git = folder.is_absolute() and any((parent / ".git").exists()
                                                      for parent in (folder, *folder.parents))
                projects[key] = {"project_id": key, "cwd": cwd, "name": folder.name or cwd, "is_git": is_git,
                                 "session_count": 0, "attention_count": 0}
            projects[key]["session_count"] += 1
            projects[key]["attention_count"] += attention

        for row in sessions:
            alias = native_key(row["provider"], row["native_session_id"])
            if not row["deleted_at"]:
                count(row["cwd"], row["attention"])
            if alias:
                aliases.add(alias)
        for _, _, item in index.values():
            if native_key(item["provider"], item["native_id"]) not in aliases:
                count(item["cwd"])
        return sorted(projects.values(), key=lambda item: (item["name"].casefold(), item["cwd"])), indexing

    def search(self, text, cwd, limit, offset=0):
        if not text or self.store.redactor.redact_text(text) != text:
            return {"items": []}, False
        with self.store.changed:
            items, excluded = self.store.search(text, cwd, limit)
            if len(items) >= limit:
                return {"items": items}, False
            linked = {}
            for row in self.store.db.execute("SELECT id,provider,native_session_id,sleeping,deleted_at FROM sessions "
                                             "WHERE native_session_id<>'' ORDER BY deleted_at,updated_at DESC,id DESC"):
                alias = native_key(row["provider"], row["native_session_id"])
                if not row["deleted_at"]:
                    linked.setdefault(alias, row)
                elif alias not in linked:
                    excluded.add(alias)
        page, indexing = self.history.page(cwd=cwd, q=text, limit=limit - len(items),
                                           full_text=True, excluded=excluded, offset=offset)
        if offset:
            items = []
        for hit in page["items"]:
            session = linked.get(native_key(hit["provider"], hit["native_id"]))
            items.append({**hit, "session_id": session["id"] if session else "", "sleeping": session["sleeping"] if session else 0,
                          "native_session_id": hit["native_id"]})
        return {"items": items, "next_offset": page["next_offset"]}, indexing

    def open_history(self, source, native_id, data):
        path, item = self.history.lookup(source, native_id)
        target = field(data, "target_provider")
        ide_session = is_antigravity_ide(source, path)
        options = {key: data[key] for key in ("mode", "model", "effort", "task_key") if key in data}
        if item.get("task_key"):
            options.setdefault("task_key", item["task_key"])
        if ide_session and not target:
            target = next((provider for provider in ("codex", "claude") if self.catalog.available(provider)), "")
            if not target:
                raise ApiError(503, "Codex и Claude недоступны. Выберите провайдера для переноса вручную.")
            options.pop("model", None)
            options.pop("effort", None)
        source_profile = item.get("profile", source)
        if source == "droid":
            current = history_settings(source, path)
            item = {**item, **self.store.redactor.value(current)}
            with self.store.changed:
                known_glm = self.store.find_native("glm-zai", native_id)
                known_workmate = None if known_glm else self.store.find_native("workmate", native_id)
            source_profile = "glm-zai" if known_glm else ("workmate" if known_workmate else item["profile"])
        target = target or source_profile
        resume = target == source_profile and not ide_session
        if target not in SUPPORTED:
            raise ApiError(400, "Провайдер не поддерживается.")
        with self.store.transaction():
            self.available()
            existing = self.store.find_native(target, native_id) if resume else None
            if existing:
                return self.reused_history(existing, data, item)
        if not item["cwd"] or not item["resumable"]:
            raise ApiError(409, "В журнале нет данных для безопасного открытия сессии.")
        if target == source_profile and item.get("model"):
            options.setdefault("model", item["model"])
            if options["model"] == item["model"]:
                options.setdefault("effort", item.get("effort") or "")
        fields = self.session_fields({**options, "provider": target, "cwd": item["cwd"]},
                                     title=item["title"], allow_missing_cwd=True)
        messages, _ = self.history.messages(path, item, IMPORT_LIMIT)
        context = "" if resume else self.history.handoff_text(messages, self.history.summary(path, item))
        if ide_session:
            context = ("Сессия создана в расширении Antigravity IDE и не загружается напрямую в agy acp — "
                       f"контекст перенесён в {LABELS[target]}. "
                       "Провайдера можно сменить кнопкой «Передать ⇄».\n\n" + context)
        with self.store.transaction():
            self.available()
            # Concurrent opens may have selected the same journal before parsing it.
            existing = self.store.find_native(target, native_id) if resume else None
            if existing:
                return self.reused_history(existing, data, item)
            session_id = identifier("s_")
            if not resume:
                fields.update(link_kind="transfer", parent_native_key=f"{source}:{native_id}",
                              parent_session_id=self.store.native_links().get((source, native_id), ""))
            elif item.get("link_kind") == "peer" and item.get("link_confidence") == "exact":
                fields.update(link_kind="peer", parent_native_key=item["parent_native_key"],
                              parent_session_id=item["parent_gateway_id"])
            self.store.create(session_id, fields)
            if resume:
                self.store.native(session_id, native_id)
            for message in messages:
                self.store.message(session_id, message["role"], message["text"], message["thinking"],
                                   message["tools"], created_at=message["created_at"])
            if context:
                self.store.message(session_id, "system", context, kind="context")
            return 201, {"session": self.store.session(session_id), "reused": False}

    def reused_history(self, session, data, item):
        if data.get("task_key") or not session["task_key"]:
            key = task_key(data, session["title"]) or item.get("task_key", "")
            if key and key != session["task_key"]:
                session = self.store.patch(session["id"], {"task_key": key})
        return 200, {"session": session, "reused": True}

    def handoff(self, session_id, data):
        with self.store.changed:
            self.available(session_id)
            source = self.writable_chat(session_id)
            messages = self.store.recent_messages(session_id, 12)
        options = {key: data[key] for key in ("provider", "mode", "model", "effort") if key in data}
        provider = field(data, "provider")
        if "mode" not in options and source["mode"] in permission_modes(provider):
            if provider == source["provider"] or source["mode"] != "bypass":
                options["mode"] = source["mode"]
        fields = self.session_fields({**options, "cwd": source["cwd"], "task_key": data.get("task_key", source["task_key"])},
                                     title=source["title"], allow_missing_cwd=True)
        native = self.history.native_summary(source["provider"], source["native_session_id"])
        context = self.history.handoff_text(messages, native)
        with self.store.transaction():
            self.available(session_id)
            source = self.writable_chat(session_id)
            native_id = source["native_session_id"]
            fields.update(link_kind="handoff", parent_session_id=source["id"], title_source=source["title_source"],
                          parent_native_key=f"{native_provider(source['provider'])}:{native_id}" if native_id else "")
            target = self.store.create(identifier("s_"), fields)
            self.store.message(target["id"], "system", context, kind="context")
            return target

    def chat_key(self, value):
        if re.fullmatch(r"gw:s_[0-9a-f]{32}", value):
            self.writable_chat(value[3:])
            return value
        prefix, provider, native_id = value.split(":", 2) if value.count(":") >= 2 else ("", "", "")
        if prefix != "native" or provider not in SUPPORTED | {"droid"} or not NATIVE_ID.fullmatch(native_id):
            raise ApiError(400, "Некорректный идентификатор чата.")
        provider = native_provider(provider)
        known = self.store.native_links().get((provider, native_id))
        return f"gw:{known}" if known else f"native:{provider}:{native_id}"

    def place_chat(self, data):
        with self.store.transaction():
            self.available()
            key = self.chat_key(field(data, "chat_key"))
            layout = self.store.chat_layout()
            placement = layout["placements"].get(key, {})
            if "dismiss_peer_errors" in data:
                if data["dismiss_peer_errors"] is not True:
                    raise ApiError(400, "Некорректное поле dismiss_peer_errors.")
                placement["peer_errors_dismissed_at"] = stamp()
            if "pinned" in data:
                pinned = data["pinned"]
                if type(pinned) is not bool:
                    raise ApiError(400, "Некорректное поле pinned.")
                if pinned:
                    placement.setdefault("pinned_at", stamp())
                else:
                    placement.pop("pinned_at", None)
            if "group_id" in data:
                group_id = field(data, "group_id")
                if group_id and group_id not in layout["groups"]:
                    raise ApiError(404, "Группа не найдена.")
                if group_id:
                    placement["group_id"] = group_id
                else:
                    placement.pop("group_id", None)
            if placement:
                layout["placements"][key] = placement
            else:
                layout["placements"].pop(key, None)
            return self.store.save_chat_layout(layout)

    def change_chat_group(self, data, group_id="", *, delete=False):
        with self.store.transaction():
            self.available()
            layout = self.store.chat_layout()
            groups = layout["groups"]
            if group_id and group_id not in groups:
                raise ApiError(404, "Группа не найдена.")
            if delete:
                groups.pop(group_id)
                for key, placement in list(layout["placements"].items()):
                    if placement.get("group_id") == group_id:
                        del placement["group_id"]
                        if not placement:
                            del layout["placements"][key]
            else:
                title = self.store.redactor.redact_text(field(data, "title", limit=120).strip())
                if not title:
                    raise ApiError(400, "Введите название группы.")
                if any(name.casefold() == title.casefold() for key, name in groups.items() if key != group_id):
                    raise ApiError(409, "Группа с таким названием уже есть.")
                group_id = group_id or identifier("g_")
                groups[group_id] = title
                if "chat_key" in data:
                    key = self.chat_key(field(data, "chat_key"))
                    layout["placements"].setdefault(key, {})["group_id"] = group_id
            return self.store.save_chat_layout(layout)

    def update_settings(self, data):
        with self.store.transaction():
            self.available()
            updated = {}
            if "auto_compact_tokens" in data:
                value = data["auto_compact_tokens"]
                if type(value) is not int or (value != 0 and not (AUTO_COMPACT_MIN <= value <= AUTO_COMPACT_MAX)):
                    raise ApiError(
                        400,
                        f"Порог автосжатия должен быть 0 (выкл) или от {AUTO_COMPACT_MIN // 1000}k "
                        f"до {AUTO_COMPACT_MAX // 1000}k токенов.",
                    )
                updated["auto_compact_tokens"] = value
            return self.store.save_settings(updated)

    def patch(self, session_id, data):
        with self.store.transaction():
            self.available(session_id)
            session = self.writable_chat(session_id)
            changes_settings = bool({"model", "effort", "mode"}.intersection(data))
            if session["status"] in ACTIVE and data.keys() - {"title", "task_key", "archived", "attention_dismissed",
                                                               "read_reply_event_id"}:
                raise ApiError(409, BUSY)
            fields = settings(data, session, session["provider"]) if changes_settings else {}
            if "title" in data:
                fields["title"] = normalize_title(field(data, "title"))
                fields["title_source"] = "user"
            if "task_key" in data:
                fields["task_key"] = task_key(data)
            if "archived" in data:
                fields["archived"] = archive_flag(data)
            if "attention_dismissed" in data:
                dismissed = data["attention_dismissed"]
                if not isinstance(dismissed, bool):
                    raise ApiError(400, "Некорректное поле attention_dismissed.")
                fields.update(attention_dismissed_at=stamp() if dismissed else "",
                              attention_dismissed_event_id=session["last_event_id"] if dismissed else 0)
            if "read_reply_event_id" in data:
                seen = data["read_reply_event_id"]
                if type(seen) is not int or not 0 <= seen <= session["last_reply_event_id"]:
                    raise ApiError(400, "Некорректное поле read_reply_event_id.")
                fields["read_reply_event_id"] = max(seen, session["read_reply_event_id"])
            if "model" in data and session["provider"] == "antigravity" and fields["model"] in ANTIGRAVITY_MODEL_LABELS and "effort" not in data:
                fields["effort"] = ""
            if "model" in data or "effort" in data:
                self.validate_subscription_model(session["provider"], fields["model"], fields["effort"])
            return self.store.patch(session_id, fields)

    def available(self, session_id=None):
        if self.closed:
            raise ApiError(503, "Шлюз останавливается.")
        if session_id in self.deleting:
            raise ApiError(409, "Сессия удаляется.")

    def writable_chat(self, session_id):
        session = self.store.session(session_id)
        if session["deleted_at"]:
            raise ApiError(409, "Чат находится в «Удалённых». Сначала восстановите его.")
        return session

    def submit(self, session_id, data):
        with self.store.changed:
            self.available(session_id)
            session = self.writable_chat(session_id)
            self.check_worktree(session)
            delivery = field(data, "delivery", "default")
            if delivery not in ("default", "queue", "immediate"):
                raise ApiError(400, "Некорректное поле delivery.")
            for_user = data.get("for_user", False)
            if type(for_user) is not bool:
                raise ApiError(400, "Некорректное поле for_user.")
            key = field(data, "idempotency_key", limit=512)
            if not key:
                raise ApiError(400, "Требуется idempotency_key.")
            text = field(data, "text", limit=1024 * 1024)
            attachments = data.get("attachments", [])
            if (not isinstance(attachments, list) or len(attachments) > 100
                    or any(not isinstance(item, dict) for item in attachments)):
                raise ApiError(400, "Некорректное поле attachments.")
            if not text.strip() and not attachments:
                raise ApiError(400, "Требуется текст или вложение.")
            duplicate = self.store.duplicate(session_id, key)
            if duplicate:
                return 200, {"ok": True, **duplicate, "duplicate": True}
            queued = self.store.queue_row(session_id, key_hash=self.store.key(key))
            if queued:
                return 200, {"ok": True, "queued": True, "queue_id": queued["id"], "duplicate": True}
            if delivery == "queue" and (session["status"] in ACTIVE or session_id in self.turns
                                         or session_id in self.immediate or self.store.queue(session_id)):
                queue_id = identifier("q_")
                with self.store.transaction():
                    self.store.enqueue(session_id, queue_id, self.store.key(key), text, attachments, for_user=for_user)
                    queue = self.store.queue_event(session_id)
                return 202, {"ok": True, "queued": True, "queue_id": queue_id, "queue": queue, "duplicate": False}
            if delivery != "immediate":
                return self._start(session_id, data, extra={"queued": False} if delivery == "queue" else {})
        return self.send_immediate(session_id, data)

    def _start(self, session_id, data, *, hashed=False, queue_id=None, extra=None):
        key = data["idempotency_key"]
        with self.store.changed:
            self.available(session_id)
            session = self.writable_chat(session_id)
            self.check_worktree(session)
            if not hashed:
                duplicate = self.store.duplicate(session_id, key)
                if duplicate:
                    return 200, {"ok": True, **duplicate, "duplicate": True}
            if session_id in self.immediate and not (extra or {}).get("_reserved"):
                raise ApiError(409, BUSY)
            if session["status"] in ACTIVE or session_id in self.turns:
                raise ApiError(409, BUSY)
            queued = self.store.queue_row(session_id, queue_id=queue_id) if queue_id else None
            if queue_id and not queued:
                # Sent or deleted meanwhile (e.g. a reroute waiter racing the owner's «send now»).
                raise ApiError(409, "Сообщение очереди уже отправлено или удалено.")
            text = field(data, "text", limit=1024 * 1024)
            attachments = data.get("attachments", [])
            if (not isinstance(attachments, list) or len(attachments) > 100
                    or any(not isinstance(item, dict) for item in attachments)):
                raise ApiError(400, "Некорректное поле attachments.")
            if not text.strip() and not attachments:
                raise ApiError(400, "Требуется текст или вложение.")
            provider = session["provider"]
            self.validate_subscription_model(provider, session["model"], session["effort"])
            if provider == KIMI_PROVIDER:
                busy = self.catalog.busy_reason(provider)
                if busy:
                    raise ApiError(409, busy)
            command = self.catalog.command(provider)
            if not command:
                raise ApiError(503, "CLI провайдера недоступен.")
            for_user = bool(queued["for_user"]) if queued else data.get("for_user", False)
            turn = Turn(self, session, identifier("t_"), for_user=for_user)
            turn.request = {"text": text, "attachments": attachments}
            prompt = prompt_with_attachments(text, attachments)
            if not session["native_session_id"]:
                context = self.store.system_context(session_id)
                if context:
                    prompt = f"Контекст предыдущей сессии:\n{context}\n\nТекущий запрос:\n{prompt}"
            if provider == KIMI_PROVIDER:
                try:
                    self.locks.acquire(provider, turn.id)
                except ProviderBusy:
                    raise ApiError(409, "Провайдер занят активным ходом.") from None
            try:
                with self.store.transaction():
                    if queue_id:
                        self.store.db.execute("DELETE FROM queued_messages WHERE session_id=? AND id=?", (session_id, queue_id))
                        self.store.queue_event(session_id)
                    message_id = self.store.begin(session_id, turn.id, key, text, attachments, hashed=hashed)
                    turn.thread = threading.Thread(
                        target=self.run, args=(command, session, turn, prompt),
                        name="gateway-turn")
                    self.turns[session_id] = turn
                    turn.thread.start()
            except BaseException:
                self.turns.pop(session_id, None)
                if provider == KIMI_PROVIDER:
                    self.locks.release(provider, turn.id)
                raise
            if (session.get("title_source", "auto") == "auto" and not session.get("turn_count")
                    and not session.get("link_kind") and text.strip()):
                self.schedule_auto_title(session_id, text, session.get("task_key", ""))
            extra = {k: v for k, v in (extra or {}).items() if k != "_reserved"}
            return 202, {"ok": True, "turn_id": turn.id, "message_id": message_id, "duplicate": False, **extra}

    def schedule_auto_title(self, session_id, text, task_key=""):
        if self.closed or not self.title_generator or session_id in self.titling:
            return
        self.titling.add(session_id)
        threading.Thread(
            target=self._run_auto_title,
            args=(session_id, text, task_key),
            name="gateway-title",
            daemon=True,
        ).start()

    def _run_auto_title(self, session_id, text, task_key=""):
        try:
            generated = normalize_title(self.title_generator(
                text, task_key, cat=self.catalog, redactor=self.store.redactor,
            ))
            if not generated or self.closed:
                return
            with self.store.transaction():
                if self.closed:
                    return
                try:
                    current = self.store.session(session_id)
                except ApiError:
                    return
                if current.get("deleted_at") or current.get("title_source") != "auto":
                    return
                patch = {"title": generated, "title_source": "generated"}
                if not current.get("task_key"):
                    found = TASK_KEY.search(generated)
                    if found:
                        patch["task_key"] = found.group()
                self.store.patch(session_id, patch)
        except Exception:
            LOG.debug("auto-title failed for %s", session_id, exc_info=True)
        finally:
            with self.store.changed:
                self.titling.discard(session_id)

    def start_title_backfill(self, delay=0.25):
        if self.closed or not self.title_generator:
            return
        threading.Thread(
            target=self._run_title_backfill,
            args=(delay,),
            name="gateway-title-backfill",
            daemon=True,
        ).start()

    def _run_title_backfill(self, delay=0.25):
        with self.store.changed:
            if self.closed:
                return
            candidates = self.store.auto_title_candidates()
        for idx, (session_id, text, key) in enumerate(candidates):
            with self.store.changed:
                if self.closed:
                    return
                if session_id in self.titling:
                    continue
                self.titling.add(session_id)
            self._run_auto_title(session_id, text, key)
            if delay and idx + 1 < len(candidates) and self.autosleep_stop.wait(delay):
                return

    def send_immediate(self, session_id, data=None, queue_id=None):
        with self.store.changed:
            self.available(session_id)
            while session_id in self.immediate:
                self.store.changed.wait()
                self.available(session_id)
            self.writable_chat(session_id)
            if queue_id:
                if not self.store.queue_row(session_id, queue_id=queue_id):
                    raise ApiError(404, "Сообщение очереди не найдено.")
            else:
                duplicate = self.store.duplicate(session_id, data["idempotency_key"])
                queued = self.store.queue_row(session_id, key_hash=self.store.key(data["idempotency_key"]))
                if duplicate:
                    return 200, {"ok": True, **duplicate, "duplicate": True}
                if queued:
                    return 200, {"ok": True, "queued": True, "queue_id": queued["id"], "duplicate": True}
            self.immediate.add(session_id)
            turn = self.turns.get(session_id)
            if turn:
                turn.cancelled.set()
        try:
            self.wait_turn(turn)
            with self.store.changed:
                if queue_id:
                    row = self.store.queue_row(session_id, queue_id=queue_id)
                    if not row:
                        raise ApiError(404, "Сообщение очереди не найдено.")
                    data = {"idempotency_key": row["idempotency_key"], "text": row["text"],
                            "attachments": json.loads(row["attachments"])}
                return self._start(session_id, data, hashed=bool(queue_id), queue_id=queue_id,
                                   extra={"_reserved": True, "queued": False, "interrupted": bool(turn)})
        finally:
            with self.store.changed:
                self.immediate.discard(session_id)
                self.store.changed.notify_all()

    def delete_queued(self, session_id, queue_id):
        with self.store.transaction():
            self.available(session_id)
            self.store.session(session_id)
            if session_id in self.immediate:
                raise ApiError(409, BUSY)
            if not self.store.queue_row(session_id, queue_id=queue_id):
                raise ApiError(404, "Сообщение очереди не найдено.")
            self.store.db.execute("DELETE FROM queued_messages WHERE session_id=? AND id=?", (session_id, queue_id))
            return self.store.queue_event(session_id)

    def _antigravity_client(self, command, env, session, current=None):
        skip = session["mode"] == "bypass"
        if (current is None or not current.child.running or current.skip_permissions != skip
                or getattr(current, "compact_override", None) != env.get("AGY_CLI_AUTO_COMPACT_OVERRIDE")):
            self.close_acp(session["id"])
            current = AcpClient(command, env, session["cwd"], skip_permissions=skip)
            self.acp[session["id"]] = current
        return current

    def _maybe_auto_compact(self, command, env, session, turn, prompt, threshold, *, acp_client=None):
        provider, session_id = session["provider"], session["id"]
        before = session.get("context_tokens") or 0
        first_token = (prompt.strip().split(None, 1)[0].lower() if prompt.strip() else "")
        if (not threshold or provider not in COMPACT_PROVIDERS or not session["native_session_id"]
                or before < threshold or first_token == "/compact"):
            return acp_client
        with self.store.transaction():
            self.store.event(session_id, turn.id, "notice",
                             {"message": f"Автосжатие контекста ({format_tokens_k(before)} ≥ {format_tokens_k(threshold)})…"})
        compact_turn = CompactTurn(turn)
        try:
            if provider == "antigravity":
                acp_client = self._antigravity_client(command, env, session, acp_client)
                acp_client.run(session, compact_turn, "/compact")
            elif provider == KIMI_PROVIDER:
                client = KimiClient(command, env, session["cwd"])
                try:
                    client.run(session, compact_turn, "/compact")
                finally:
                    client.close()
            elif provider == "claude":
                claude_client.run(command, env, session, compact_turn, "/compact")
        except Cancelled:
            raise
        except ClientError as exc:
            if provider == "antigravity":
                self.close_acp(session_id)
                acp_client = None
            detail = self.store.redactor.redact_text(str(exc))
            notice = f"Автосжатие не удалось ({detail}), продолжаю ход без сжатия."
            with self.store.transaction():
                self.store.message(session_id, "system", notice, kind="notice")
                self.store.event(session_id, turn.id, "notice", {"message": notice})
            return acp_client
        if turn.cancelled.is_set():
            raise Cancelled
        with self.store.transaction():
            if compact_turn.context_tokens > 0:
                self.store.set_context_tokens(session_id, compact_turn.context_tokens)
                self.store.session_updated(session_id)
                notice = (f"Контекст автоматически сжат ({format_tokens_k(before)} → "
                          f"{format_tokens_k(compact_turn.context_tokens)}, порог {format_tokens_k(threshold)}).")
            else:
                notice = f"Автосжатие контекста выполнено (было {format_tokens_k(before)}, порог {format_tokens_k(threshold)})."
            self.store.message(session_id, "system", notice, kind="notice")
            self.store.event(session_id, turn.id, "notice", {"message": notice})
        return acp_client

    def run(self, command, session, turn, prompt):
        provider, session_id = session["provider"], session["id"]
        reason, detail = "end_turn", ""
        refused = None
        try:
            # Do not start the CLI until the message and idempotency key commit.
            with self.store.changed:
                if self.turns.get(session_id) is not turn or turn.cancelled.is_set():
                    raise Cancelled
                threshold = self.store.settings()["auto_compact_tokens"]
            turn.auto_compact_tokens = threshold
            env = self.catalog.child_env(provider, command, session_id)
            if provider == "antigravity" and threshold > 0:
                env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] = str(threshold)
            if provider in PRINT_CLIENTS:
                self._maybe_auto_compact(command, env, session, turn, prompt, threshold)
                PRINT_CLIENTS[provider](command, env, session, turn, prompt)
            elif provider == KIMI_PROVIDER:
                self._maybe_auto_compact(command, env, session, turn, prompt, threshold)
                client = KimiClient(command, env, session["cwd"])
                try:
                    client.run(session, turn, prompt)
                finally:
                    client.close()
            else:
                client = self.acp.get(session_id)
                client = self._maybe_auto_compact(command, env, session, turn, prompt, threshold, acp_client=client)
                client = self._antigravity_client(command, env, session, client)
                try:
                    client.run(session, turn, prompt)
                except ClientError as exc:
                    message = str(exc).lower()
                    restoring = any(method in message for method in ("session/load", "session/resume"))
                    if restoring and session["sleeping"]:
                        turn.sleep_retry_at = session["slept_at"]
                        raise
                    if not session["native_session_id"] or not restoring or not (
                        "belongs to another app" in message or "session not found" in message
                    ):
                        raise
                    self.close_acp(session_id)
                    with self.store.transaction():
                        previous = self.store.recent_messages(session_id, 13)[:-1]
                        context = self.history.handoff_text(previous, "")
                        notice = "Сессия недоступна для ACP — продолжено с переносом контекста."
                        self.store.native(session_id, "")
                        self.store.message(session_id, "system", notice, kind="notice")
                        self.store.event(session_id, turn.id, "notice", {"message": notice})
                    turn.native_id = ""
                    session = {**session, "native_session_id": ""}
                    client = self._antigravity_client(command, env, session)
                    client.run(session, turn, f"{notice}\n\nКонтекст предыдущей сессии:\n{context}\n\nТекущий запрос:\n{prompt}")
        except Cancelled:
            reason = "cancelled"
        except ClientError as exc:
            reason, detail = "error", self.store.redactor.redact_text(str(exc))
            refused = exc if isinstance(exc, safety.SafetyRefusal) else None
        except Exception as exc:
            reason = "error"
            detail = f"Сбой {provider} ({type(exc).__name__})."
        finally:
            if turn.cancelled.is_set():
                reason, detail = "cancelled", ""
            if reason != "end_turn":
                try:
                    self.close_acp(session_id)
                except Exception as exc:
                    reason, detail = "error", f"Сбой остановки CLI ({type(exc).__name__})."
            reroute = False
            with self.store.changed:
                try:
                    reason = turn.finish(reason, detail)
                except Exception as exc:
                    LOG.error("%s", self.store.redactor.redact_text(f"Сбой записи хода ({type(exc).__name__})."))
                finally:
                    try:
                        if provider == KIMI_PROVIDER:
                            self.locks.release(provider, turn.id)
                    finally:
                        # A refused turn stays registered until its reroute ends, so delete,
                        # immediate send and shutdown cancel it and wait instead of racing it.
                        reroute = refused is not None and reason == "error"
                        if not reroute:
                            self.turns.pop(session_id, None)
                if reason == "end_turn" and not self.closed and session_id not in self.deleting and session_id not in self.immediate:
                    row = self.store.queue_row(session_id)
                    if row:
                        data = {"idempotency_key": row["idempotency_key"], "text": row["text"],
                                "attachments": json.loads(row["attachments"])}
                        try:
                            self._start(session_id, data, hashed=True, queue_id=row["id"])
                        except ApiError as exc:
                            with self.store.transaction():
                                self.store.event(session_id, "", "error", {"message": str(exc)})
            if provider == KIMI_PROVIDER:
                self.wake_reroutes()
            if reroute:
                try:
                    self.reroute_refusal(session, turn, refused)
                finally:
                    with self.store.changed:
                        if self.turns.get(session_id) is turn:
                            self.turns.pop(session_id, None)

    def reroute_refusal(self, source, turn, refused):
        """Repeat a request blocked by a safety filter in a linked Kimi chat; report why if not possible.

        Runs on the refused turn's thread while the turn is still registered: a cancelled turn
        (deleted chat, immediate send, shutdown) is not rerouted.
        """
        session_id, target = source["id"], safety.TARGET
        if source["provider"] == target:
            return
        what = safety.describe(refused, LABELS[source["provider"]])

        def stale():
            return (self.closed or turn.cancelled.is_set() or session_id in self.deleting
                    or session_id in self.immediate)

        queued = 0
        try:
            with self.store.changed:
                if stale():
                    return
                source = self.writable_chat(session_id)
                row = self.store.db.execute("SELECT message_id FROM idempotency_keys WHERE session_id=? AND turn_id=?",
                                            (session_id, turn.id)).fetchone()
                first_user = self.store.db.execute("SELECT min(id) FROM messages WHERE session_id=? AND role='user'",
                                                   (session_id,)).fetchone()[0] or 0
                # System messages after the first request are notices and errors of earlier turns,
                # filter verdicts among them: they stay here. The opening handoff context goes on.
                previous = self.store.db.execute(
                    "SELECT role,text FROM messages WHERE session_id=? AND id<? AND (role IN ('user','assistant') OR id<?) "
                    "ORDER BY id DESC LIMIT 12", (session_id, row["message_id"] if row else 0, first_user)).fetchall()
                queued = len(self.store.queue(session_id))
            if not self.catalog.available(target):
                notice = f"{what} Автоповтор в {LABELS[target]} не выполнен: недоступен. Передайте чат вручную через «Передать ⇄»."
                started = None
            else:
                busy = self.catalog.busy_reason(target).rstrip(".")
                mode = source["mode"] if source["mode"] in permission_modes(target) else "default"
                fields = self.session_fields({"provider": target, "mode": mode, "cwd": source["cwd"],
                                              "task_key": source["task_key"]},
                                             title=source["title"], allow_missing_cwd=True)
                # The owner's rule asks for Kimi at max: take it, or the highest level the model has.
                models, _ = self.catalog.model_options(target, self.catalog.registry.items[target])
                efforts = models.get(fields["model"], {}).get("efforts") or []
                if efforts:
                    fields["effort"] = "max" if "max" in efforts else efforts[-1]
                native_id = source["native_session_id"]
                fields.update(link_kind="handoff", parent_session_id=session_id,
                              parent_native_key=f"{native_provider(source['provider'])}:{native_id}" if native_id else "")
                # This text goes to the next model too: name the origin, keep the filter verdict
                # in the source chat only.
                context = f"Запрос перенесён из чата {LABELS[source['provider']]}."
                if previous:
                    context += "\n\n" + self.history.handoff_text([dict(item) for item in reversed(previous)], "")
                done = partial_work(turn, LABELS[source["provider"]])
                if done:
                    context += "\n\n" + self.store.redactor.redact_text(done)
                target_id = "s_" + self.store.key(f"refusal-fallback:{session_id}:{turn.id}")[:32]
                key = f"refusal-fallback:{turn.id}"
                with self.store.changed:
                    if stale():
                        return
                    self.writable_chat(session_id)
                    if self.store.db.execute("SELECT 1 FROM sessions WHERE id=?", (target_id,)).fetchone():
                        return
                    if busy:
                        # Kimi is busy (its own terminal session or another chat): create the linked chat,
                        # its context and the queued request atomically, then wait until Kimi is free.
                        queue_id = REROUTE_QUEUE + turn.id
                        with self.store.transaction():
                            self.store.create(target_id, fields)
                            self.store.message(target_id, "system", context, kind="context")
                            self.store.enqueue(target_id, queue_id, self.store.key(key),
                                               turn.request["text"], turn.request["attachments"])
                            self.store.queue_event(target_id)
                        self.wait_for_target(target_id, queue_id)
                    else:
                        with self.store.transaction():
                            self.store.create(target_id, fields)
                            self.store.message(target_id, "system", context, kind="context")
                        try:
                            self._start(target_id, {"idempotency_key": key, **turn.request})
                        except ApiError as exc:
                            if exc.status != 409:
                                with self.store.transaction():
                                    self.store.delete(target_id)
                                raise
                            busy = str(exc).rstrip(".")
                            queue_id = REROUTE_QUEUE + turn.id
                            with self.store.transaction():
                                self.store.enqueue(target_id, queue_id, self.store.key(key),
                                                   turn.request["text"], turn.request["attachments"])
                                self.store.queue_event(target_id)
                            self.wait_for_target(target_id, queue_id)
                        except BaseException:
                            # Kimi failed to start: leave no empty chat.
                            with self.store.transaction():
                                self.store.delete(target_id)
                            raise
                started = {"session_id": target_id, "provider": target, "model": fields["model"],
                           "effort": fields["effort"], "queued": bool(busy)}
                level = " · ".join(value for value in (fields["model"], fields["effort"]) if value)
                level = f" ({level})" if level else ""
                if busy:
                    notice = (f"{what} {LABELS[target]} сейчас занят: {busy}. Запрос ждёт в очереди связанного чата{level} ⇄ "
                              f"и уйдёт, когда {LABELS[target]} освободится.")
                else:
                    notice = f"{what} Запрос автоматически повторён в {LABELS[target]}{level} — связанный чат ⇄."
        except Exception as exc:
            LOG.error("%s", self.store.redactor.redact_text(f"Сбой автоповтора после отказа ({type(exc).__name__})."))
            detail = str(exc) if isinstance(exc, ApiError) else type(exc).__name__
            notice, started = f"{what} Автоповтор в {LABELS[target]} не выполнен: {detail}.", None
        if queued:
            notice += f" Сообщения из очереди этого чата ({queued}) не перенесены."
        try:
            with self.store.transaction():
                row = self.store.db.execute("SELECT deleted_at FROM sessions WHERE id=?", (session_id,)).fetchone()
                if row is None or row["deleted_at"]:
                    return
                self.store.message(session_id, "system", notice, kind="notice")
                self.store.event(session_id, turn.id, "notice", {"message": notice})
                self.store.event(session_id, turn.id, "refusal_fallback",
                                 {"message": notice, "category": refused.category, **(started or {})})
                if started:
                    # The linked chat carries the request on; the source error needs no reaction.
                    self.store.patch(session_id, {"attention_dismissed_at": stamp(),
                                                  "attention_dismissed_event_id": self.store.session(session_id)["last_event_id"]})
        except Exception as exc:
            LOG.error("%s", self.store.redactor.redact_text(f"Сбой записи автоповтора ({type(exc).__name__})."))

    def wake_reroutes(self):
        with self.reroute_wake:
            self.reroute_epoch += 1
            self.reroute_wake.notify_all()

    def wait_for_target(self, session_id, queue_id, *, immediate=False):
        with self.reroute_wake:
            epoch = self.reroute_epoch
        thread = threading.Thread(target=self._wait_for_target, args=(session_id, queue_id, epoch, immediate),
                                  name="gateway-reroute-wait", daemon=True)
        with self.store.changed:
            if self.closed:
                return
            self.waiters.add(thread)
        thread.start()

    def resume_reroutes(self):
        """After a gateway restart keep waiting for Kimi for the reroutes still queued."""
        with self.store.changed:
            rows = self.store.db.execute("SELECT session_id,id FROM queued_messages WHERE substr(id,1,?)=?",
                                         (len(REROUTE_QUEUE), REROUTE_QUEUE)).fetchall()
        for row in rows:
            self.wait_for_target(row["session_id"], row["id"], immediate=True)

    def _release_reroute_queue(self, session_id, queue_id, notice):
        """Hand a queued reroute over to manual send so a gateway restart will not re-arm it."""
        with self.store.transaction():
            if self.closed:
                return
            row = self.store.queue_row(session_id, queue_id=queue_id)
            session = self.store.db.execute("SELECT deleted_at FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None or session is None or session["deleted_at"]:
                return
            self.store.db.execute("UPDATE queued_messages SET id=? WHERE session_id=? AND id=?",
                                  (identifier("q_"), session_id, queue_id))
            self.store.queue_event(session_id)
            self.store.message(session_id, "system", notice, kind="notice")
            self.store.event(session_id, "", "notice", {"message": notice})

    def _wait_for_target(self, session_id, queue_id, epoch, immediate=False):
        """Start a request queued by a reroute once Kimi is free. The wait ends when the owner sends or deletes
        the queued message, deletes the chat, or the gateway stops; Kimi gets the exact payload shown in the queue."""
        deadline = time.monotonic() + REROUTE_WAIT
        first = True
        try:
            while True:
                if first and immediate:
                    first = False
                else:
                    first = False
                    with self.reroute_wake:
                        if not self.closed and self.reroute_epoch == epoch:
                            self.reroute_wake.wait_for(
                                lambda: self.closed or self.reroute_epoch != epoch,
                                timeout=REROUTE_POLL,
                            )
                        epoch = self.reroute_epoch
                with self.store.changed:
                    if self.closed:
                        return
                    row = self.store.queue_row(session_id, queue_id=queue_id)
                    session = self.store.db.execute("SELECT status,deleted_at FROM sessions WHERE id=?",
                                                    (session_id,)).fetchone()
                    if row is None or session is None or session["deleted_at"]:
                        return
                    waiting = (session["status"] in ACTIVE or session_id in self.turns
                               or session_id in self.immediate or session_id in self.deleting)
                    data = {"idempotency_key": row["idempotency_key"], "text": row["text"],
                            "attachments": json.loads(row["attachments"])}
                if waiting or self.catalog.busy_reason(KIMI_PROVIDER):
                    if time.monotonic() > deadline:
                        notice = (f"{LABELS[KIMI_PROVIDER]} не освободился за {int(REROUTE_WAIT // 3600)} ч. "
                                  "Запрос остался в очереди этого чата: отправьте его сами.")
                        self._release_reroute_queue(session_id, queue_id, notice)
                        return
                    continue
                try:
                    self._start(session_id, data, hashed=True, queue_id=queue_id)
                    return
                except ApiError as exc:
                    if exc.status == 409:
                        if time.monotonic() > deadline:
                            notice = (f"{LABELS[KIMI_PROVIDER]} не освободился за {int(REROUTE_WAIT // 3600)} ч. "
                                      "Запрос остался в очереди этого чата: отправьте его сами.")
                            self._release_reroute_queue(session_id, queue_id, notice)
                            return
                        continue
                    if not self.closed:
                        detail = str(exc).rstrip(".")
                        notice = (f"Автозапуск в {LABELS[KIMI_PROVIDER]} остановлен: {detail}. "
                                  "Запрос остался в очереди этого чата: отправьте его сами.")
                        self._release_reroute_queue(session_id, queue_id, notice)
                    return
        except Exception as exc:
            if not self.closed:
                LOG.error("%s", self.store.redactor.redact_text(f"Сбой ожидания Kimi для автоповтора ({type(exc).__name__})."))
        finally:
            with self.store.changed:
                self.waiters.discard(threading.current_thread())

    def sleep(self, session_id, *, cutoff=None):
        with self.store.changed:
            self.available(session_id)
            session = self.writable_chat(session_id)
            if session["provider"] != "antigravity" and session_id not in self.acp:
                raise ApiError(409, "Этот провайдер не сохраняет ACP-процесс между ходами.")
            if self.has_work(session):
                raise ApiError(409, "Есть активный ход, сообщения в очереди или запрос разрешения.")
            if session["sleeping"] or (cutoff is not None and (session_id not in self.acp
                    or session["status"] != "idle" or session["updated_at"] > cutoff)):
                return session
            self.close_acp(session_id)
            with self.store.transaction():
                self.store.db.execute("UPDATE sessions SET sleeping=1,slept_at=? WHERE id=?", (stamp(), session_id))
                return self.store.session_updated(session_id)

    def autosleep(self):
        interval = min(60, max(1, self.autosleep_sec / 2))
        while not self.autosleep_stop.wait(interval):
            cutoff = (datetime.now(timezone.utc) - timedelta(seconds=self.autosleep_sec)).isoformat(timespec="microseconds")
            with self.store.changed:
                candidates = list(self.acp)
            for session_id in candidates:
                if self.autosleep_stop.is_set():
                    return
                try:
                    self.sleep(session_id, cutoff=cutoff)
                except ApiError:
                    continue  # The chat may have started a turn or been moved to trash.
                except Exception as exc:
                    LOG.error("Сбой автосна (%s).", type(exc).__name__)

    def close_acp(self, session_id):
        client = self.acp.pop(session_id, None)
        if client:
            client.close()

    def permission(self, session_id, data):
        request_id = field(data, "request_id")
        option = field(data, "option_id")
        with self.store.transaction():
            self.available(session_id)
            self.store.session(session_id)
            row = self.store.permission(session_id, request_id)
            if row is None:
                raise ApiError(404, "Запрос разрешения не найден.")
            turn = self.turns.get(session_id)
            if row["decision"] is not None or turn is None or turn.cancelled.is_set():
                raise ApiError(409, "Запрос разрешения уже закрыт.")
            if option not in {item["id"] for item in json.loads(row["payload"])["options"]}:
                raise ApiError(409, "Этот вариант разрешения недоступен.")
            self.store.resolve(row, option)

    @staticmethod
    def wait_turn(turn):
        if turn:
            turn.thread.join(timeout=8)
            if turn.thread.is_alive():
                raise ApiError(503, "CLI ещё завершает активный ход.")

    def interrupt(self, session_id):
        with self.store.changed:
            self.available(session_id)
            self.store.session(session_id)
            turn = self.turns.get(session_id)
            if turn:
                turn.cancelled.set()
        self.wait_turn(turn)

    def delete(self, session_id):
        self._remove(session_id, permanently=True)

    def trash(self, session_id):
        return self._remove(session_id, permanently=False)

    def restore(self, session_id):
        with self.store.transaction():
            self.available(session_id)
            session = self.store.session(session_id)
            if not session["deleted_at"]:
                return session
            return self.store.patch(session_id, {"deleted_at": "", "archived": 0})

    def _remove(self, session_id, permanently):
        with self.store.changed:
            self.available(session_id)
            session = self.store.session(session_id)
            if permanently and session["worktree_path"]:
                raise ApiError(409, "Сначала удалите отдельную копию в шапке чата.")
            self.deleting.add(session_id)
            turn = self.turns.get(session_id)
            if turn:
                turn.cancelled.set()
        try:
            self.wait_turn(turn)
            self.close_acp(session_id)
            with self.store.transaction():
                if permanently:
                    self.store.delete(session_id)
                else:
                    self.store.db.execute("DELETE FROM pending_permissions WHERE session_id=?", (session_id,))
                    self.store.db.execute("DELETE FROM queued_messages WHERE session_id=?", (session_id,))
                    fields = {"deleted_at": session["deleted_at"] or stamp()}
                    if session["status"] in ACTIVE:
                        fields["status"] = "stopped"
                    return self.store.patch(session_id, fields)
        finally:
            with self.store.changed:
                self.deleting.remove(session_id)

    def design_captured(self, element):
        with self.store.changed:
            if not self.closed:
                with self.store.transaction():
                    self.store.global_event("design_captured",
                                            {"element": element, "artifact_id": element["artifact_id"]})

    def stop(self):
        self.autosleep_stop.set()
        self.history.close()
        with self.store.changed:
            self.closed = True
            turns = list(self.turns.values())
            for turn in turns:
                turn.cancelled.set()
            self.store.changed.notify_all()
            waiters = list(self.waiters)
        self.wake_reroutes()
        if self.design:
            self.design.stop(close=True)
        if self.autosleep_worker:
            self.autosleep_worker.join()
        for turn in turns:
            turn.thread.join(timeout=10)
        for thread in waiters:
            thread.join(timeout=2)
