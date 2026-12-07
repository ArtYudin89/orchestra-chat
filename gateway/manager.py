"""Own session transitions, active turns and CLI lifetimes."""
import json
import logging
from pathlib import Path
import re
import secrets
import threading

from . import claude_client, codex_client, droid_client, qwen_client
from .acp_client import AcpClient
from .catalog import ANTIGRAVITY_MODEL_LABELS, LABELS, SUPPORTED, permission_modes
from .history import IMPORT_LIMIT, History, history_settings, is_antigravity_ide, native_provider
from .kimi_client import KimiClient
from .locks import KIMI_PROVIDER, ProviderBusy
from .peer_tree import TASK_KEY
from .process import Cancelled, ClientError
from .store import ACTIVE, ApiError, encode, stamp


LOG = logging.getLogger("gateway")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,159}\Z")
EFFORT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}\Z")
NATIVE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,254}\Z")
# Pult also issues short alphanumeric prefixes, for example 1C and P.
EXPLICIT_TASK_KEY = re.compile(r"(?:[A-Z]{2,10}|[A-Z0-9]{1,6})-[0-9]{1,6}")
BUSY = "Сессия занята активным ходом."
PRINT_CLIENTS = {"claude": claude_client.run, "codex": codex_client.run, "qwen": qwen_client.run,
                 "factory": droid_client.run, "glm-zai": droid_client.run}


def identifier(prefix):
    return prefix + secrets.token_hex(16)


def field(data, key, default="", limit=400):
    value = data.get(key, default)
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ApiError(400, f"Некорректное поле {key}.")
    return value


def settings(data, fallback, provider):
    values = {key: field(data, key, fallback.get(key, ""))
              for key in ("title", "model", "effort", "mode", "task_key")}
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
    def __init__(self, manager, session, turn_id):
        self.store, self.session_id = manager.store, session["id"]
        self.id = turn_id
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
        with self.store.transaction():
            result = {"stop_reason": reason, "native_session_id": self.native_id}
            if self.context_tokens:
                self.store.set_context_tokens(self.session_id, self.context_tokens)
            if reason == "error" and not has_text:
                message_id = self.store.message(self.session_id, "system", detail,
                                                thinking if interrupted else "", self.tools.values() if interrupted else ())
                if interrupted:
                    result["system_message"] = detail
            else:
                message_id = self.store.message(self.session_id, "assistant", text, thinking, self.tools.values())
                if interrupted:
                    self.store.message(self.session_id, "system", interrupted)
            if reason == "error":
                self.store.event(self.session_id, self.id, "error", {"message": detail})
            status = {"end_turn": "idle", "cancelled": "stopped", "error": "error"}[reason]
            self.store.status(self.session_id, self.id, status, detail)
            if interrupted and has_text:
                self.store.event(self.session_id, self.id, "notice", {"message": interrupted})
            self.store.event(self.session_id, self.id, "turn_done", {**result, "message_id": message_id})
        return reason


class Manager:
    def __init__(self, store, catalog, locks, *, peer_links_path=None):
        self.store, self.catalog, self.locks = store, catalog, locks
        self.history = History(store, peer_links_path=peer_links_path)
        self.turns = {}
        self.acp = {}
        self.deleting = set()
        self.immediate = set()
        self.closed = False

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
        fields["task_key"] = task_key(data, fields["title"])
        if provider == "antigravity" and fields["model"] in ANTIGRAVITY_MODEL_LABELS and "effort" not in data:
            fields["effort"] = ""
        self.validate_subscription_model(provider, fields["model"], fields["effort"])
        return {"provider": provider, "cwd": cwd, **fields}

    def validate_subscription_model(self, provider, model, effort):
        if provider in ("factory", "glm-zai", "antigravity"):
            manifest = self.catalog.registry.items[provider]
            models, _ = self.catalog.model_options(provider, manifest)
            if model not in models:
                raise ApiError(400, "Выберите модель из списка для подписки этого провайдера.")
            if provider in ("antigravity", "factory") and effort and effort not in models[model]["efforts"]:
                levels = ", ".join(models[model]["efforts"])
                detail = f"Допустимые усилия: {levels}." if levels else "Эта модель работает без выбора усилия."
                raise ApiError(400, f"Для модели {model} в {LABELS[provider]} такое усилие недоступно. {detail}")

    def create(self, data):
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
        with self.store.transaction():
            self.available()
            if parent:
                self.store.session(parent)
            return self.store.create(identifier("s_"), fields)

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
            source_profile = "glm-zai" if known_glm else item["profile"]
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
                self.store.message(session_id, "system", context)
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
        fields = self.session_fields({**options, "cwd": source["cwd"], "task_key": data.get("task_key", source["task_key"])},
                                     title=source["title"], allow_missing_cwd=True)
        native = self.history.native_summary(source["provider"], source["native_session_id"])
        context = self.history.handoff_text(messages, native)
        with self.store.transaction():
            self.available(session_id)
            source = self.writable_chat(session_id)
            native_id = source["native_session_id"]
            fields.update(link_kind="handoff", parent_session_id=source["id"],
                          parent_native_key=f"{native_provider(source['provider'])}:{native_id}" if native_id else "")
            target = self.store.create(identifier("s_"), fields)
            self.store.message(target["id"], "system", context)
            return target

    def patch(self, session_id, data):
        with self.store.transaction():
            self.available(session_id)
            session = self.writable_chat(session_id)
            changes_settings = bool({"model", "effort", "mode"}.intersection(data))
            if session["status"] in ACTIVE and data.keys() - {"title", "task_key", "archived", "attention_dismissed"}:
                raise ApiError(409, BUSY)
            fields = settings(data, session, session["provider"]) if changes_settings else {}
            if "title" in data:
                fields["title"] = field(data, "title")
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
            delivery = field(data, "delivery", "default")
            if delivery not in ("default", "queue", "immediate"):
                raise ApiError(400, "Некорректное поле delivery.")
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
                    self.store.enqueue(session_id, queue_id, self.store.key(key), text, attachments)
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
            if not hashed:
                duplicate = self.store.duplicate(session_id, key)
                if duplicate:
                    return 200, {"ok": True, **duplicate, "duplicate": True}
            if session_id in self.immediate and not (extra or {}).get("_reserved"):
                raise ApiError(409, BUSY)
            if session["status"] in ACTIVE or session_id in self.turns:
                raise ApiError(409, BUSY)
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
            turn = Turn(self, session, identifier("t_"))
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
            extra = {k: v for k, v in (extra or {}).items() if k != "_reserved"}
            return 202, {"ok": True, "turn_id": turn.id, "message_id": message_id, "duplicate": False, **extra}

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

    def run(self, command, session, turn, prompt):
        provider, session_id = session["provider"], session["id"]
        reason, detail = "end_turn", ""
        try:
            # Do not start the CLI until the message and idempotency key commit.
            with self.store.changed:
                if self.turns.get(session_id) is not turn or turn.cancelled.is_set():
                    raise Cancelled
            env = self.catalog.child_env(provider, command, session_id)
            if provider in PRINT_CLIENTS:
                PRINT_CLIENTS[provider](command, env, session, turn, prompt)
            elif provider == KIMI_PROVIDER:
                client = KimiClient(command, env, session["cwd"])
                try:
                    client.run(session, turn, prompt)
                finally:
                    client.close()
            else:
                client = self.acp.get(session_id)
                if client is None or not client.child.running:
                    self.close_acp(session_id)
                    client = AcpClient(command, env, session["cwd"])
                    self.acp[session_id] = client
                try:
                    client.run(session, turn, prompt)
                except ClientError as exc:
                    message = str(exc).lower()
                    if not session["native_session_id"] or not any(method in message for method in ("session/load", "session/resume")) or not (
                            "belongs to another app" in message or "session not found" in message):
                        raise
                    self.close_acp(session_id)
                    with self.store.transaction():
                        previous = self.store.recent_messages(session_id, 13)[:-1]
                        context = self.history.handoff_text(previous, "")
                        notice = "Сессия недоступна для ACP — продолжено с переносом контекста."
                        self.store.native(session_id, "")
                        self.store.message(session_id, "system", notice)
                        self.store.event(session_id, turn.id, "notice", {"message": notice})
                    turn.native_id = ""
                    session = {**session, "native_session_id": ""}
                    client = AcpClient(command, env, session["cwd"])
                    self.acp[session_id] = client
                    client.run(session, turn, f"{notice}\n\nКонтекст предыдущей сессии:\n{context}\n\nТекущий запрос:\n{prompt}")
        except Cancelled:
            reason = "cancelled"
        except ClientError as exc:
            reason, detail = "error", self.store.redactor.redact_text(str(exc))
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

    def stop(self):
        self.history.close()
        with self.store.changed:
            self.closed = True
            turns = list(self.turns.values())
            for turn in turns:
                turn.cancelled.set()
            self.store.changed.notify_all()
        for turn in turns:
            turn.thread.join(timeout=10)
