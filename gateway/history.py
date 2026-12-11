"""Index native CLI journals via peer's provider-specific readers."""
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
import json
from itertools import islice
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import urlsplit
from urllib.request import url2pathname

from . import catalog
from .peer_tree import EMPTY_LINK, TASK_KEY, PeerTree, ancestry, cwd_key, epoch, native_key, native_provider, node_key
from .store import ApiError, project_id


PROVIDERS = ("claude", "codex", "antigravity", "kimi", "qwen", "droid")
NATIVE_ID = re.compile(r"[A-Za-z0-9._-]{4,128}\Z")
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,159}\Z")
EFFORTS = {"none", "off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
AGY_VARIANT = re.compile(r"(gemini-4-(?:neon|carbon|hydrogen)|claude-(?:opus|sonnet)-5-5)-(low|medium|high|xhigh)\Z")
ZAI_MODEL = re.compile(r"custom:(glm-[a-z0-9.]+)(?:-zai-\d+)?\Z", re.IGNORECASE)
WORKMATE_MODEL = re.compile(r"custom:(?:1c-workmate|([a-z0-9._-]+)-workmate)(?:-\d+)?\Z", re.IGNORECASE)
SETTINGS_SCAN_BYTES = 2 * 1024 * 1024
HISTORY_LIMIT = 300
IMPORT_LIMIT = 100
SUMMARY_LIMIT = 12000
LIST_WAIT = 0.1
LOOKUP_WAIT = 12
SEARCH_FILES_PER_PAGE = 32
SEARCH_PAGE_SECONDS = 0.5
JOURNAL_ERRORS = (OSError, ValueError, TypeError, AttributeError, IndexError, KeyError)
RUN_MARK = re.compile(r"\[peer-run:([A-Za-z0-9_-]{6,64})\]")
RUN_ID = re.compile(r"[A-Za-z0-9_-]{6,64}\Z")
CALLER = re.compile(r"Тебя позвала другая модель\s*[—–-]\s*(Factory Droid|Factory|Droid|Claude|Codex|"
                    r"Antigravity|Kimi|Qwen)\s*[—–-]", re.IGNORECASE)
MODE = re.compile(r"(?im)^[ \t]*Режим[ \t]*[—–-][ \t]*(?:(проверка|подзадача|короткое согласование)\b)?[^\r\n]*")
MODES = {"проверка": "review", "подзадача": "task", "короткое согласование": "consult"}
TASK_HEADING = re.compile(r"(?im)^\s*##\s+Задача[ \t]*:?[ \t]*\r?$")
PEER_CUT = re.compile(r" … \[ещё \d+ зн\.\]$")
RUN_FIELDS = ("parent_gateway_id", "parent_provider", "parent_native_id", "child_provider", "child_profile",
              "child_native_id", "mode", "title", "cwd", "started_at", "finished_at")


def first_title(text):
    for line in text.splitlines():
        if TASK_HEADING.fullmatch(line):
            continue
        line = line.strip().lstrip("#*- \t").strip()
        if line and any(ch.isalnum() for ch in line):
            return line[:140]
    return ""


def peer_prompt(first, peer_mark, is_peer):
    prompt = first[first.index(peer_mark):] if is_peer and peer_mark in first else first.lstrip()
    header, _, body = prompt.partition("\n")
    marker = RUN_MARK.search(header)
    caller = CALLER.search(header) if is_peer else None
    name = caller[1].casefold() if caller else ""
    heading = TASK_HEADING.search(body) if is_peer else None
    mode = MODE.search(body, 0, heading.start() if heading else len(body)) if is_peer else None
    mode_name = MODES.get((mode[1] or "").casefold(), "") if mode else ""
    fields = dict(is_peer=is_peer, peer_caller="droid" if name.startswith("factory") else name,
                  peer_mode=mode_name, peer_run_id=marker[1] if marker else "")
    if not is_peer:
        return fields, ""
    title = first_title(body[heading.end():]) if heading else ""
    if not title:
        if mode:
            # Older prompts can wrap the preamble across several lines.
            body = re.split(r"\r?\n[ \t]*\r?\n", body[mode.end():], maxsplit=1)[-1]
        title = first_title(body)
    return fields, title


def is_antigravity_ide(provider, path):
    parts = tuple(part.casefold() for part in path.parts)
    return provider == "antigravity" and ("antigravity", "brain") in zip(parts, parts[1:])


def recent_records(path):
    """Find the latest settings without reading the full transcript into the index."""
    with path.open("rb") as stream:
        end = stream.seek(0, os.SEEK_END)
        lower = max(0, end - SETTINGS_SCAN_BYTES)
        fragment = b""
        while end > lower:
            start = max(lower, end - 64 * 1024)
            stream.seek(start)
            lines = (stream.read(end - start) + fragment).split(b"\n")
            fragment = lines[0]
            if start == 0:
                yield from reversed(lines)
            else:
                yield from reversed(lines[1:])
            end = start


def recorded_settings(provider, row):
    kind = row.get("type") or row.get("kind")
    if provider == "claude":
        if kind == "assistant":
            return (row.get("message") or {}).get("model"), row.get("effort")
        if kind == "api-request":
            params = row.get("params") or {}
            return params.get("model"), (params.get("output_config") or {}).get("effort")
    elif provider == "codex":
        payload = row.get("payload") or {}
        if kind == "event_msg" and payload.get("type") == "thread_settings_applied":
            payload = payload.get("thread_settings") or {}
            return payload.get("model"), payload.get("reasoning_effort")
        if kind == "turn_context":
            return payload.get("model"), payload.get("effort") or payload.get("reasoning_effort")
    elif provider == "kimi" and kind == "usage.record":
        return row.get("model"), None
    elif provider == "qwen":
        if kind == "assistant":
            return row.get("model"), None
        if kind == "user":
            return (row.get("executionContext") or {}).get("modelId"), None
    elif provider == "droid" and kind == "message":
        message = row.get("message") or {}
        return message.get("modelId"), message.get("reasoningEffort")
    elif provider == "antigravity" and kind == "PLANNER_RESPONSE":
        return row.get("model"), row.get("effort")
    return None, None


def history_settings(provider, path):
    profile = "factory" if provider == "droid" else provider
    model, effort = None, None
    if provider == "droid":
        settings = catalog.read_object(path.with_suffix(".settings.json"))
        model, effort = settings.get("model"), settings.get("reasoningEffort")
    if not isinstance(model, str) or not MODEL_ID.fullmatch(model):
        model, effort = None, None
        for line in recent_records(path):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                candidate, level = recorded_settings(provider, row)
            except (ValueError, AttributeError, TypeError):
                continue
            if model and row.get("type") == "user":
                break
            if not isinstance(candidate, str) or not MODEL_ID.fullmatch(candidate):
                continue
            if model:
                if candidate != model:
                    break
                if row.get("type") == "api-request":
                    effort = level
                    break
                continue
            model, effort = candidate, level
            # Older Claude journals store effort on the request, not the reply.
            if provider != "claude" or row.get("type") != "assistant" or effort is not None:
                break
    if provider == "antigravity" and model:
        variant = AGY_VARIANT.fullmatch(model)
        if variant:
            model, effort = variant.groups()
        elif model in catalog.ANTIGRAVITY_MODEL_LABELS:
            effort = ""
    if provider == "droid" and model:
        zai = ZAI_MODEL.fullmatch(model)
        if zai:
            profile, model = "glm-zai", zai[1].lower()
        else:
            wm = WORKMATE_MODEL.fullmatch(model)
            if wm:
                profile, model = "workmate", (wm[1].lower() if wm[1] else "1c-workmate")
    return {"profile": profile, "model": model,
            "effort": effort if isinstance(effort, str) and (effort == "" or effort in EFFORTS) else None}


def timestamp(value, fallback):
    try:
        if isinstance(value, (float, int)):
            # Kimi wire stores epoch milliseconds.
            value = value / 1000 if value > 10**11 else value
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        if value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        pass
    return fallback


def agy_metadata(peer, native_id):
    # A read-only WAL database may be inaccessible when SQLite cannot open
    # its shared-memory file. Fall back to the last checkpoint in that case.
    dbs = peer.agy_summaries_dbs() if hasattr(peer, "agy_summaries_dbs") else [getattr(peer, "AGY_SUMMARIES_DB", None)]
    for db in dbs:
        if db is None or not db.is_file():
            continue
        for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
            try:
                with closing(sqlite3.connect(db.as_uri() + suffix, uri=True, timeout=0)) as con:
                    row = con.execute("SELECT title, workspace_uris FROM conversation_summaries"
                                      " WHERE conversation_id=?", (native_id,)).fetchone()
                if not row:
                    break
                title, workspace = row
                try:
                    urls = json.loads(workspace)
                    workspace = urls[0] if isinstance(urls, list) and urls else ""
                except (ValueError, TypeError):
                    pass
                uri = urlsplit(workspace or "")
                if uri.scheme == "file" and uri.netloc in ("", "localhost"):
                    return title, url2pathname(uri.path)
                return title, ""
            except (OSError, sqlite3.Error):
                continue
    return "", ""


class History:
    def __init__(self, store, *, ttl=15, clock=time.monotonic, peer_links_path=None, pid_alive=None):
        self.store, self.redactor = store, store.redactor
        self.ttl, self.clock = ttl, clock
        self.changed = threading.Condition()
        self.closed = threading.Event()
        self.worker = None
        self.ready = False
        self.failed = False
        self.expires = float("-inf")
        self.metadata = {}
        self.items = {}
        self.peer_links_path = Path(peer_links_path or os.environ.get("ORCH_PEER_LINKS_PATH")
                                    or Path.home() / ".claude/state/peer-links.jsonl")
        self.pid_alive = pid_alive
        self.links_lock = threading.Lock()
        self.links_signature = None
        self.runs = {}
        self.tree_cache = None

    def read_peer_links(self):
        with self.links_lock:
            try:
                stat = self.peer_links_path.stat()
                signature = stat.st_mtime_ns, stat.st_size
                if signature == self.links_signature:
                    return self.runs
                runs = {}
                with self.peer_links_path.open("rb") as stream:
                    for line in stream:
                        try:
                            event = json.loads(line)
                        except (ValueError, RecursionError):
                            continue
                        if not isinstance(event, dict):
                            continue
                        ident = event.get("run_id")
                        if not isinstance(ident, str) or not RUN_ID.fullmatch(ident):
                            continue
                        run = runs.setdefault(ident, {"run_id": ident})
                        run.update({k: self.redactor.redact_text(event[k]) for k in RUN_FIELDS
                                    if isinstance(event.get(k), str)})
                        title = event.get("title")
                        cut = PEER_CUT.search(title) if isinstance(title, str) else None
                        if cut:
                            # peer.cut may split a configured secret at the producer's title limit.
                            safe = self.redactor.stream()
                            run["title"] = safe.feed(title[:cut.start()]) + "…"
                        run.update({k: event[k] for k in ("pid", "exit_code") if type(event.get(k)) is int})
                self.links_signature, self.runs = signature, runs
            except OSError:
                if self.links_signature is not None:
                    self.links_signature, self.runs = None, {}
            return self.runs

    def live_status(self, run):
        pid = run.get("pid", 0)
        started = epoch(run.get("started_at"))
        if (not run.get("finished_at") and started is not None and 0 <= time.time() - started <= 6 * 3600
                and type(pid) is int and pid > 0 and (self.pid_alive or catalog.load_peer().pid_alive)(pid)):
            return "working"
        code = run.get("exit_code")
        return "error" if type(code) is int and code != 0 else "idle"

    def indexed(self, key=None):
        with self.changed:
            if self.closed.is_set():
                raise ApiError(503, "Шлюз останавливается.")
            if self.worker is None and self.clock() >= self.expires:
                self.worker = threading.Thread(target=self.refresh, name="gateway-history", daemon=True)
                self.worker.start()
            if key is not None:
                self.changed.wait_for(lambda: self.worker is None or key in self.items or self.closed.is_set(),
                                      timeout=LOOKUP_WAIT)
            elif not self.ready:
                self.changed.wait_for(lambda: self.worker is None or bool(self.items) or self.closed.is_set(),
                                      timeout=LIST_WAIT)
            if self.closed.is_set():
                raise ApiError(503, "Шлюз останавливается.")
            if self.failed and not self.ready:
                raise ApiError(503, "Не удалось прочитать индекс нативных сессий.")
            return self.items, self.worker is not None

    def refresh(self):
        metadata, items = {}, {}
        failed = True
        try:
            peer = catalog.load_peer()
            journals = []
            for provider in PROVIDERS:
                for path in peer.DRIVERS[provider].list_files():
                    try:
                        stat = path.stat()
                    except OSError:
                        continue
                    journals.append((provider, path, stat))
            journals.sort(key=lambda entry: -entry[2].st_mtime_ns)
            publish_at = time.monotonic()
            for provider, path, stat in journals:
                if self.closed.is_set():
                    return
                try:
                    entry = self.read_metadata(peer, provider, path, stat, metadata)
                except JOURNAL_ERRORS:
                    # A CLI may rotate or rewrite its journal while we scan.
                    continue
                if entry is None:
                    continue
                mtime, item = entry
                items.setdefault((provider, item["native_id"]), (mtime, path, item))
                if not self.ready and time.monotonic() >= publish_at:
                    with self.changed:
                        self.items = dict(items)
                        self.changed.notify_all()
                    publish_at = time.monotonic() + LIST_WAIT
            failed = False
        except Exception:
            # Never put journal contents or local paths on stderr or in the API error.
            pass
        finally:
            with self.changed:
                if not failed:
                    self.metadata, self.items = metadata, items
                    self.ready = True
                self.failed = failed
                self.expires = self.clock() + self.ttl
                self.worker = None
                self.changed.notify_all()

    def close(self):
        self.closed.set()
        with self.changed:
            self.changed.notify_all()

    def read_metadata(self, peer, provider, path, stat, metadata):
        signature = stat.st_mtime_ns, stat.st_size
        # Kimi can update the title or working directory without appending a turn.
        if provider in ("kimi", "droid"):
            sidecar = path.parents[2] / "state.json" if provider == "kimi" else path.with_suffix(".settings.json")
            if sidecar.is_file():
                signature += (sidecar.stat().st_mtime_ns,)
        elif provider == "antigravity" and path.name == "transcript.jsonl":
            try:
                full_stat = path.with_name("transcript_full.jsonl").stat()
            except OSError:
                full_stat = None
            if full_stat is not None:
                signature += (full_stat.st_mtime_ns, full_stat.st_size)
        key = provider, path
        cached = self.metadata.get(key)
        if cached and cached[0] == signature:
            metadata[key] = cached
            return cached[1]
        entry = None
        if provider != "codex" or not peer.codex_child(path):
            info = peer.session_info(provider, path)
            native_id = info["id"]
            if isinstance(native_id, str) and NATIVE_ID.fullmatch(native_id):
                cwd = str(info.get("cwd") or "")
                first = str(info.get("first") or "")
                title = info.get("title")
                if provider == "antigravity" and not cwd:
                    recovered_title, cwd = agy_metadata(peer, native_id)
                    title = recovered_title or title
                title = str(title or first or native_id)
                # peer truncates some generated titles. Redact the full prompt
                # first so a match that crosses the title boundary is covered.
                safe_first = self.redactor.redact_text(first)
                prefix = PEER_CUT.sub("", title).rstrip("…")
                title = safe_first if first.replace("\n", " ").startswith(prefix) else self.redactor.redact_text(title)
                peer_fields, peer_title = peer_prompt(safe_first, peer.PEER_MARK, bool(info.get("peer")))
                key_match = TASK_KEY.search(peer_title or title) or TASK_KEY.search(safe_first)
                title = peer_title or ("" if peer_fields["is_peer"] else title.partition("\n")[0].strip()[:160])
                updated = timestamp(stat.st_mtime, "")
                started = timestamp(info.get("started_at"), "")
                if not started:
                    for record in peer.records(path):
                        started = timestamp(record.get("timestamp") or record.get("created_at") or record.get("time"), "")
                        if started:
                            break
                safe_cwd = self.redactor.redact_text(cwd)
                item = {"source": "native", "provider": provider, "native_id": native_id,
                        **self.redactor.value(history_settings(provider, path)),
                        "short_id": self.redactor.redact_text(native_id)[:8],
                        "title": title or self.redactor.redact_text(native_id),
                        "cwd": safe_cwd, "updated_at": updated,
                        "started_at": started or timestamp(getattr(stat, "st_ctime", None), updated),
                        **peer_fields, **EMPTY_LINK, "live_status": "idle",
                        "task_key": key_match.group() if key_match else "",
                        "gateway_session_id": "",
                        "requires_context_transfer": is_antigravity_ide(provider, path),
                        "resumable": bool(cwd and cwd == safe_cwd
                                          and native_id == self.redactor.redact_text(native_id))}
                entry = stat.st_mtime_ns, item
        metadata[key] = signature, entry
        return entry

    def tree(self, index, runs, statuses=None):
        if statuses is None:
            statuses = {key: self.live_status(run) for key, run in runs.items()}
        with self.store.changed:
            version = self.store.db.total_changes
            cached = self.tree_cache
            if (cached and cached[0] is index and cached[1] is runs and cached[2] == version
                    and cached[3] == statuses):
                return cached[4]
            sessions = self.store.tree_sessions()
            links = self.store.native_links()
        tree = PeerTree((item for _, _, item in index.values()), sessions, links, runs, lambda run: statuses[run["run_id"]])
        with self.store.changed:
            self.tree_cache = index, runs, version, statuses, tree
        return tree

    def tree_index(self, allow_partial):
        try:
            return self.indexed()
        except ApiError:
            if self.closed.is_set() or not allow_partial:
                raise
            # A failed native reader still leaves stored sessions and live registry entries available.
            with self.changed:
                return self.items, False

    def page(self, cwd=None, provider="", q="", limit=80, *, full_text=False, excluded=(), offset=0):
        if provider and provider not in PROVIDERS:
            raise ApiError(400, "Неизвестный провайдер истории.")
        if full_text:
            index, indexing = self.tree_index(True)
            return self.search_page(index, cwd, q, limit, excluded, offset), indexing
        runs = self.read_peer_links()
        statuses = {key: self.live_status(run) for key, run in runs.items()}
        index, indexing = self.tree_index("working" in statuses.values())
        tree = self.tree(index, runs, statuses)
        with self.store.changed:
            placed = self.store.chat_layout()['placements']
        return self.redactor.value(tree.page(cwd, provider, q, limit, placed)), indexing

    def search_page(self, index, cwd, q, limit, excluded, offset):
        scope = {cwd_key(path) for path in (cwd or ())}
        needle = re.compile(re.escape(q), re.IGNORECASE)
        hits = []
        candidates = (entry for entry in index.values() if
                      (not scope or cwd_key(entry[2]["cwd"]) in scope) and
                      native_key(entry[2]["provider"], entry[2]["native_id"]) not in excluded)
        deadline = time.monotonic() + SEARCH_PAGE_SECONDS
        next_offset = None
        for position, (_, path, item) in enumerate(islice(candidates, offset, None), offset):
            if position > offset and (position - offset >= SEARCH_FILES_PER_PAGE or time.monotonic() >= deadline):
                next_offset = position
                break
            snippet = self.search_snippet(needle, path, item)
            if snippet is not None:
                hits.append({**item, "snippet": snippet})
                if len(hits) == limit:
                    break
        return {"items": self.redactor.value(hits), "next_offset": next_offset}

    def search_snippet(self, needle, path, item):
        match = needle.search(item["title"])
        if match:
            return item["title"]
        try:
            events = catalog.load_peer().DRIVERS[item["provider"]].parse_events(path)
            for _, kind, text in events:
                if kind not in ("user", "assistant", "summary") or not isinstance(text, str):
                    continue
                safe = self.redactor.redact_text(text)
                match = needle.search(safe)
                if match:
                    start = max(0, match.start() - 72)
                    end = min(len(safe), match.end() + 144)
                    return ("…" if start else "") + safe[start:end] + ("…" if end < len(safe) else "")
        except JOURNAL_ERRORS:
            pass  # A journal can be rotated during a search.
        return None

    def list(self, cwd=None, provider="", q="", limit=80):
        page, indexing = self.page(cwd, provider, q, limit)
        return page["items"], indexing

    def session_extras(self, sessions, cwd, project=None):
        runs = self.read_peer_links()
        statuses = {key: self.live_status(run) for key, run in runs.items()}
        needs_index = ("working" in statuses.values() or
                       any(row["parent_native_key"] and not row["parent_title"] for row in sessions))
        if needs_index:
            index, _ = self.tree_index(True)
        else:
            with self.changed:
                index = self.items
        if not needs_index and not index and not any(row["parent_session_id"] or row["parent_native_key"] for row in sessions):
            return []
        tree = self.tree(index, runs, statuses)
        for row in sessions:
            node = tree.nodes.get(row["id"])
            if node:
                # Imported native chats and gateway rows share one ancestry, including cycle cuts.
                row.update({key: node[key] for key in EMPTY_LINK}, parent_session_id=node["parent_gateway_id"])
        scope = {cwd_key(path) for path in ([cwd] if isinstance(cwd, str) else (cwd or ()))}
        def in_scope(row):
            folder = row.get("project_cwd") or row["cwd"]
            return (not scope or cwd_key(folder) in scope) and (project is None or project_id(folder) == project)

        selected = {row["id"] for row in sessions if in_scope(row)}
        def visible(row):
            return in_scope(row) or any(
                key in selected or (key in tree.nodes and in_scope(tree.nodes[key]))
                for key in ancestry(tree.parents.get(node_key(row)), tree.parents))

        return self.redactor.value([row for row in tree.active if visible(row)])

    def lookup(self, provider, native_id):
        if provider not in PROVIDERS or not isinstance(native_id, str) or not NATIVE_ID.fullmatch(native_id):
            raise ApiError(404, "Нативная сессия не найдена.")
        key = provider, native_id
        index, indexing = self.indexed(key)
        entry = index.get(key)
        if entry is None and indexing:
            raise ApiError(503, "Индекс нативных сессий обновляется.")
        if entry is None or not entry[1].is_file():
            raise ApiError(404, "Нативная сессия не найдена.")
        tree = self.tree(index, self.read_peer_links())
        return entry[1], dict(tree.native[f"{provider}:{native_id}"])

    def messages(self, path, item, limit):
        try:
            events = catalog.load_peer().DRIVERS[item["provider"]].parse_events(path)
        except JOURNAL_ERRORS:
            raise ApiError(404, "Журнал нативной сессии недоступен.") from None
        tail = deque(maxlen=limit)
        count = 0
        for ts, kind, text in events:
            role = {"summary": "system", "thinking": "assistant",
                    "file": "assistant", "tool": "assistant"}.get(kind, kind)
            if role not in ("user", "assistant", "system") or not isinstance(text, str):
                continue
            count += 1
            tail.append((count, ts, kind, text, role))
        messages = []
        for ident, ts, kind, text, role in tail:
            text = self.redactor.redact_text(text)
            tools = []
            if kind in ("file", "tool"):
                name, sep, args = text.partition(": ")
                tools.append({"call_id": f"history-{ident}", "name": name, "status": "completed",
                              "input": args if sep else "", "output": ""})
            if tools and messages and messages[-1]["role"] == "assistant" and messages[-1]["tools"] and not messages[-1]["text"] and not messages[-1]["thinking"]:
                messages[-1]["tools"].extend(tools)
                continue
            messages.append({"id": ident, "role": role, "text": "" if tools or kind == "thinking" else text,
                             "thinking": text if kind == "thinking" else "", "tools": tools, "attachments": [],
                             "created_at": timestamp(ts, item["updated_at"])})
        return messages, count > limit

    def detail(self, provider, native_id, limit):
        path, item = self.lookup(provider, native_id)
        messages, truncated = self.messages(path, item, limit)
        return self.redactor.value({"item": item, "messages": messages, "truncated": truncated})

    def summary(self, path, item):
        peer = catalog.load_peer()
        try:
            # The installed peer library calls its handoff text renderer render().
            return self.redactor.redact_text(peer.render(item["provider"], path, SUMMARY_LIMIT))[:SUMMARY_LIMIT]
        except JOURNAL_ERRORS:
            return ""

    def native_summary(self, provider, native_id):
        if not native_id:
            return ""
        try:
            path, item = self.lookup(native_provider(provider), native_id)
        except ApiError as exc:
            if exc.status == 404:
                return ""
            raise
        return self.summary(path, item)

    def handoff_text(self, messages, native):
        lines = []
        for message in messages:
            text = self.redactor.redact_text(message["text"])
            if text:
                lines.append(f"{message['role']}: {text[:2000]}")
        recent = "\n".join(lines)
        if native and recent:
            return "История нативной сессии:\n" + native[:8000] + "\n\nПоследние сообщения шлюза:\n" + recent[-3800:]
        return native or recent[-SUMMARY_LIMIT:] or "В исходной сессии пока нет сообщений."
