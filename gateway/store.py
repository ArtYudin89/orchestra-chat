"""SQLite state and replay log. A lock makes each state transition a transaction."""
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
from time import monotonic as clock

from .peer_tree import cwd_key, native_key, native_provider

ACTIVE = ("starting", "working", "awaiting_permission")
DELETED_RETENTION_DAYS = 30
WORKTREE_COLUMNS = ("worktree_path", "worktree_branch", "worktree_base_sha", "worktree_repo_root", "race_group_id")
SESSION_COLUMNS = {
    "deleted_at": "TEXT NOT NULL DEFAULT ''",
    "attention_dismissed_at": "TEXT NOT NULL DEFAULT ''",
    "attention_dismissed_event_id": "INTEGER NOT NULL DEFAULT 0",
    "parent_session_id": "TEXT NOT NULL DEFAULT ''",
    "parent_native_key": "TEXT NOT NULL DEFAULT ''",
    "link_kind": "TEXT NOT NULL DEFAULT '' CHECK(link_kind IN ('','peer','handoff','transfer'))",
    "archived": "INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1))",
    "context_tokens": "INTEGER NOT NULL DEFAULT 0",
    "context_chars": "INTEGER NOT NULL DEFAULT 0",
    "message_count": "INTEGER NOT NULL DEFAULT 0",
    "turn_count": "INTEGER NOT NULL DEFAULT 0",
    "sleeping": "INTEGER NOT NULL DEFAULT 0 CHECK(sleeping IN (0,1))",
    "slept_at": "TEXT NOT NULL DEFAULT ''",
    "last_reply_event_id": "INTEGER NOT NULL DEFAULT 0",
    "read_reply_event_id": "INTEGER NOT NULL DEFAULT 0",
    **dict.fromkeys(WORKTREE_COLUMNS, "TEXT NOT NULL DEFAULT ''"),
}
PROJECT_CWD = "coalesce(nullif(worktree_repo_root,''),cwd)"
GLOBAL_SESSION_FIELDS = ("id", "title", "provider", "model", "effort", "mode", "cwd", "task_key", "status",
                         "native_session_id", "created_at", "updated_at", "last_event_id", *SESSION_COLUMNS,
                         "context_tokens_est")


class ApiError(Exception):
    def __init__(self, status, message, **details):
        super().__init__(message)
        self.status = status
        self.details = details


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def project_id(cwd):
    return "p_" + hashlib.sha256(cwd_key(cwd).encode("utf-8")).hexdigest()[:32]


def folder_filter(redactor, cwd=None, project=None, column="cwd"):
    filters, args = [], []
    if cwd is not None:
        paths = [cwd] if isinstance(cwd, str) else cwd
        filters.append(f" AND {column} COLLATE NOCASE IN ({','.join('?' for _ in paths)})")
        args.extend(redactor.redact_text(path) for path in paths)
    if project is not None:
        filters.append(f" AND orch_project_id({column})=?")
        args.append(project)
    return "".join(filters), args


# Count stored text and nonempty tool/attachment payloads. Use the same SQL on
# migration and append so old and new messages contribute identically.
MESSAGE_CHARS = ("length(coalesce(text,'')) + length(coalesce(thinking,'')) + "
                 "CASE WHEN tools <> '[]' THEN length(tools) ELSE 0 END + "
                 "CASE WHEN attachments <> '[]' THEN length(attachments) ELSE 0 END")


def session_row(row):
    session = dict(row)
    session["project_cwd"] = session["worktree_repo_root"] or session["cwd"]
    session["context_tokens_est"] = session["context_tokens"] or round(session["context_chars"] / 3.5)
    session["parent_gateway_id"] = session["parent_session_id"]
    session["link_confidence"] = "exact" if session["parent_session_id"] or session["parent_native_key"] else ""
    return session


SESSION_WITH_PARENT = ("SELECT s.*, coalesce(p.title,'') AS parent_title FROM sessions s "
                       "LEFT JOIN sessions p ON p.id=s.parent_session_id")


SCHEMA = f"""
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, provider TEXT NOT NULL,
    model TEXT NOT NULL, effort TEXT NOT NULL, mode TEXT NOT NULL,
    cwd TEXT NOT NULL, task_key TEXT NOT NULL, status TEXT NOT NULL,
    native_session_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, last_event_id INTEGER NOT NULL DEFAULT 0,
    {", ".join(f"{name} {definition}" for name, definition in SESSION_COLUMNS.items())}
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL, text TEXT NOT NULL, thinking TEXT NOT NULL,
    tools TEXT NOT NULL, attachments TEXT NOT NULL, created_at TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS sessions_native ON sessions(provider, native_session_id)
    WHERE native_session_id <> '';
CREATE INDEX IF NOT EXISTS messages_session ON messages(session_id, id);
CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id TEXT NOT NULL, type TEXT NOT NULL, ts TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_session ON events(session_id, event_id);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL, turn_id TEXT NOT NULL,
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    PRIMARY KEY (session_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS pending_permissions (
    request_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    turn_id TEXT NOT NULL, payload TEXT NOT NULL, decision TEXT
);
CREATE TABLE IF NOT EXISTS queued_messages (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL, text TEXT NOT NULL, attachments TEXT NOT NULL,
    created_at TEXT NOT NULL, UNIQUE(session_id,idempotency_key)
);
CREATE INDEX IF NOT EXISTS permissions_session ON pending_permissions(session_id, decision);
"""


class Store:
    def __init__(self, path, redactor, *, host_id="local", epoch=""):
        self.redactor = redactor
        self.host_id, self.epoch = host_id, epoch
        self.changed = threading.Condition()
        self.global_seq = 0
        self.global_events = deque(maxlen=256)
        self._outbox = []
        self.db = sqlite3.connect(str(Path(path)), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("orch_redact", 1, redactor.redact_text, deterministic=True)
        self.db.create_function("orch_project_id", 1, project_id, deterministic=True)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(sessions)")}
            for name, definition in SESSION_COLUMNS.items():
                if name not in columns:
                    self.db.execute(f"ALTER TABLE sessions ADD COLUMN {name} {definition}")
            if not {"context_chars", "message_count", "turn_count"} <= columns:
                self.db.execute("UPDATE sessions SET (context_chars, message_count, turn_count) = "
                                f"(SELECT coalesce(sum({MESSAGE_CHARS}),0), count(*), "
                                "count(CASE WHEN role='user' THEN 1 END) FROM messages WHERE session_id=sessions.id)")
            msg_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(messages)")}
            if "kind" not in msg_columns:
                self.db.execute("ALTER TABLE messages ADD COLUMN kind TEXT NOT NULL DEFAULT ''")
            self.db.execute("CREATE INDEX IF NOT EXISTS sessions_archived ON sessions(archived, cwd COLLATE NOCASE)")
            self.db.execute("CREATE INDEX IF NOT EXISTS sessions_deleted ON sessions(deleted_at, id) WHERE deleted_at<>''")
            self.migrate_search()
        self.purge_expired_deleted()
        self.next_purge = clock() + 3600

    def migrate_search(self):
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='messages_fts'").fetchone():
            return
        self.db.execute("CREATE VIRTUAL TABLE messages_fts USING fts5(text, session_id UNINDEXED, tokenize='unicode61')")
        # Message rowids are positive. Title rowids are allocated separately, so
        # vacuuming sessions cannot change the identity of a title in the index.
        insert_title = ("INSERT INTO messages_fts(rowid,text,session_id) "
                        "SELECT (SELECT coalesce(min(rowid),0)-1 FROM messages_fts WHERE rowid<0), "
                        "orch_redact(new.title),new.id WHERE new.deleted_at='';")
        insert_message = ("INSERT INTO messages_fts(rowid,text,session_id) "
                          "SELECT new.id,orch_redact(new.text),new.session_id FROM sessions "
                          "WHERE id=new.session_id AND deleted_at='';")
        delete_title = "DELETE FROM messages_fts WHERE rowid<0 AND session_id=old.id;"
        delete_message = "DELETE FROM messages_fts WHERE rowid=old.id;"
        self.db.execute("INSERT INTO messages_fts(rowid,text,session_id) "
                        "SELECT -rowid,orch_redact(title),id FROM sessions WHERE deleted_at=''")
        self.db.execute("INSERT INTO messages_fts(rowid,text,session_id) "
                        "SELECT m.id,orch_redact(m.text),m.session_id FROM messages m JOIN sessions s ON s.id=m.session_id "
                        "WHERE s.deleted_at=''")
        triggers = (
            ("fts_session_insert AFTER INSERT ON sessions", insert_title),
            ("fts_title_update AFTER UPDATE OF title ON sessions WHEN old.title<>new.title AND new.deleted_at='' "
             "AND old.deleted_at=new.deleted_at", delete_title + insert_title),
            ("fts_session_delete AFTER DELETE ON sessions", delete_title),
            ("fts_session_trash AFTER UPDATE OF deleted_at ON sessions WHEN old.deleted_at='' AND new.deleted_at<>''",
             delete_title + "DELETE FROM messages_fts WHERE rowid IN (SELECT id FROM messages WHERE session_id=old.id);"),
            ("fts_session_restore AFTER UPDATE OF deleted_at ON sessions WHEN old.deleted_at<>'' AND new.deleted_at=''",
             insert_title + "INSERT INTO messages_fts(rowid,text,session_id) "
                            "SELECT id,orch_redact(text),session_id FROM messages WHERE session_id=new.id;"),
            ("fts_message_insert AFTER INSERT ON messages", insert_message),
            ("fts_message_update AFTER UPDATE OF text, session_id ON messages", delete_message + insert_message),
            ("fts_message_delete AFTER DELETE ON messages", delete_message),
        )
        for header, body in triggers:
            self.db.execute(f"CREATE TRIGGER {header} BEGIN {body} END")

    def search(self, text, cwd, limit):
        match = '"' + text.replace('"', '""') + '"'
        scope, args = folder_filter(self.redactor, cwd, column=PROJECT_CWD)
        rows = self.db.execute(
            f"SELECT s.id AS session_id,s.title,{PROJECT_CWD} AS cwd,s.provider,s.native_session_id,s.updated_at,s.sleeping,"
            "snippet(messages_fts,0,'','',' … ',24) AS snippet "
            "FROM messages_fts JOIN sessions s ON s.id=messages_fts.session_id "
            f"WHERE messages_fts MATCH ? AND s.deleted_at='' {scope} ORDER BY rank", (match, *args))
        hits, sessions, natives = [], set(), set()
        for row in rows:
            alias = native_key(row["provider"], row["native_session_id"])
            if row["session_id"] in sessions or alias in natives:
                continue
            sessions.add(row["session_id"])
            if alias:
                natives.add(alias)
            hit = dict(row)
            hit["snippet"] = hit["snippet"][:400]
            hits.append({"source": "gateway", **hit})
            if len(hits) == limit:
                break
        rows.close()
        return hits, natives

    def purge_expired_deleted(self, retention_days=DELETED_RETENTION_DAYS, now=None):
        now = now or datetime.now(timezone.utc)
        utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
        cutoff = utc - timedelta(days=retention_days)
        with self.transaction():
            rows = self.db.execute("SELECT id FROM sessions WHERE deleted_at<>'' AND deleted_at<=? AND worktree_path=''",
                                   (cutoff.isoformat(timespec="microseconds"),)).fetchall()
            for row in rows:
                self.delete(row["id"])
        return len(rows)

    def maybe_purge(self):
        with self.changed:
            now = clock()
            if now >= self.next_purge:
                self.purge_expired_deleted()
                self.next_purge = now + 3600

    @contextmanager
    def transaction(self):
        with self.changed:
            try:
                with self.db:
                    yield
                for kind, payload in self._outbox:
                    self.global_seq += 1
                    self.global_events.append(self.global_frame(kind, payload, self.global_seq))
            finally:
                self._outbox.clear()
            self.changed.notify_all()

    def global_event(self, kind, payload):
        # Publish only after the SQLite transaction commits.
        self._outbox.append((kind, self.redactor.value(payload)))

    def global_frame(self, kind, payload, event_id):
        return {"event_id": event_id, "host_id": self.host_id, "epoch": self.epoch, "seq": self.global_seq,
                "type": kind, "payload": payload}

    def session_updated(self, session_id, archived_delta=0, deleted_delta=0):
        session = self.session(session_id)
        self.global_event("session_updated", {"session": self.session_metadata(session), "archived_delta": archived_delta,
                                              "deleted_delta": deleted_delta})
        return session

    @staticmethod
    def session_metadata(session):
        return {key: session[key] for key in (*GLOBAL_SESSION_FIELDS, "project_cwd")}

    def close(self):
        with self.changed:
            self.db.close()

    def session(self, session_id):
        row = self.db.execute(SESSION_WITH_PARENT + " WHERE s.id=?", (session_id,)).fetchone()
        if row is None:
            raise ApiError(404, "Сессия не найдена.")
        return session_row(row)

    def create(self, session_id, fields):
        fields = self.redactor.value(fields)
        now = stamp()
        self.db.execute(
            "INSERT INTO sessions(id,title,provider,model,effort,mode,cwd,task_key,status,created_at,updated_at,"
            "parent_session_id,parent_native_key,link_kind,archived,"
            f"{','.join(WORKTREE_COLUMNS)}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (session_id, fields["title"], fields["provider"], fields["model"], fields["effort"],
             fields["mode"], fields["cwd"], fields["task_key"], "idle", now, now, fields.get("parent_session_id", ""),
             fields.get("parent_native_key", ""), fields.get("link_kind", ""), fields.get("archived", 0),
             *(fields.get(key, "") for key in WORKTREE_COLUMNS)),
        )
        return self.session_updated(session_id, int(fields.get("archived", 0)))

    def clear_worktree(self, session_id):
        self.db.execute("UPDATE sessions SET worktree_path='', updated_at=? WHERE id=?", (stamp(), session_id))
        return self.session_updated(session_id)

    def patch(self, session_id, fields):
        previous = self.session(session_id)
        safe = {**previous, **self.redactor.value(fields)}
        attention_only = bool(fields) and fields.keys() <= {"attention_dismissed_at", "attention_dismissed_event_id",
                                                            "read_reply_event_id"}
        self.db.execute(
            "UPDATE sessions SET title=?,model=?,effort=?,mode=?,task_key=?,archived=?,deleted_at=?,status=?,"
            "attention_dismissed_at=?,attention_dismissed_event_id=?,read_reply_event_id=?,updated_at=? WHERE id=?",
            (safe["title"], safe["model"], safe["effort"], safe["mode"], safe["task_key"], safe["archived"],
             safe["deleted_at"], safe["status"], safe["attention_dismissed_at"], safe["attention_dismissed_event_id"],
             safe["read_reply_event_id"], previous["updated_at"] if attention_only else stamp(), session_id),
        )
        old_archive = previous["archived"] and not previous["deleted_at"]
        new_archive = safe["archived"] and not safe["deleted_at"]
        return self.session_updated(session_id, int(new_archive) - int(old_archive),
                                    bool(safe["deleted_at"]) - bool(previous["deleted_at"]))

    def list(self, cwd, limit, include_archived=False, before=None, only_deleted=False, project=None):
        self.maybe_purge()
        query = SESSION_WITH_PARENT + (" WHERE s.deleted_at<>''" if only_deleted else " WHERE s.deleted_at=''")
        order = "s.deleted_at" if only_deleted else "s.updated_at"
        if not only_deleted and not include_archived:
            query += " AND s.archived=0"
        scope, args = folder_filter(self.redactor, cwd, project, "coalesce(nullif(s.worktree_repo_root,''),s.cwd)")
        query += scope
        if before:
            query += f" AND ({order}, s.id) < (?, ?)"
            args.extend(before)
        rows = [session_row(row) for row in self.db.execute(query + f" ORDER BY {order} DESC, s.id DESC LIMIT ?",
                                                            (*args, limit))]
        self.resolve_native_parents(rows)
        return rows

    def resolve_native_parents(self, rows):
        missing = [row for row in rows if row["parent_native_key"] and not row["parent_title"]]
        if missing:
            parents = self.native_parents()
            for row in missing:
                provider, _, ident = row["parent_native_key"].partition(":")
                parent = parents.get((native_provider(provider), ident))
                if parent:
                    row.update(parent_gateway_id=parent[0], parent_title=parent[1])

    def tree_sessions(self):
        rows = self.db.execute("SELECT id,provider,title,native_session_id,created_at,updated_at,cwd,task_key,status,"
                               "parent_session_id,parent_native_key,link_kind,archived FROM sessions WHERE deleted_at=''")
        return [dict(row) for row in rows]

    def project_sessions(self):
        self.maybe_purge()
        return self.db.execute(
            f"SELECT {PROJECT_CWD} AS cwd,provider,native_session_id,deleted_at, NOT archived AND "
            "(attention_dismissed_at='' OR last_event_id>attention_dismissed_event_id) AND "
            "(status='error' OR last_reply_event_id>read_reply_event_id OR "
            " EXISTS(SELECT 1 FROM pending_permissions p WHERE p.session_id=s.id AND p.decision IS NULL)) AS attention "
            "FROM sessions s ORDER BY deleted_at,updated_at DESC,id DESC").fetchall()

    def archived_count(self, cwd, project=None):
        return self.folder_count("archived=1 AND deleted_at=''", cwd, project)

    def deleted_count(self, cwd, project=None):
        return self.folder_count("deleted_at<>''", cwd, project)

    def folder_count(self, predicate, cwd, project):
        query = "SELECT count(*) FROM sessions WHERE " + predicate
        scope, args = folder_filter(self.redactor, cwd, project, PROJECT_CWD)
        return self.db.execute(query + scope, args).fetchone()[0]

    def dismiss_errors(self, cwd):
        with self.transaction():
            query = ("SELECT id FROM sessions WHERE status='error' AND archived=0 AND deleted_at='' "
                     "AND (attention_dismissed_at='' OR last_event_id>attention_dismissed_event_id)")
            if cwd is not None:
                query += f" AND {PROJECT_CWD}=? COLLATE NOCASE"
            ids = [row[0] for row in self.db.execute(query, () if cwd is None else (self.redactor.redact_text(cwd),))]
            now = stamp()
            self.db.executemany("UPDATE sessions SET attention_dismissed_at=?,attention_dismissed_event_id=last_event_id "
                                "WHERE id=?", ((now, sid) for sid in ids))
            for sid in ids:
                self.session_updated(sid)
            return ids

    def permission_header(self, session_id, request):
        # Redact before shortening, including literals crossing the length limit.
        def short(key, limit):
            value = self.redactor.redact_text(str(request.get(key) or ""))
            return " ".join(value.split())[:limit]
        return {"session_id": session_id, "request_id": request["request_id"],
                "title": short("title", 160), "tool": short("tool", 80)}

    def global_snapshot(self, after=None):
        self.maybe_purge()
        by_cwd = dict(self.db.execute("SELECT cwd,count(*) FROM sessions WHERE archived=1 AND deleted_at='' GROUP BY cwd COLLATE NOCASE"))
        deleted = dict(self.db.execute("SELECT cwd,count(*) FROM sessions WHERE deleted_at<>'' GROUP BY cwd COLLATE NOCASE"))
        pending = self.db.execute("SELECT session_id,payload FROM pending_permissions WHERE decision IS NULL ORDER BY rowid")
        payload = {"sessions": [self.session_metadata(s) for s in self.list(None, -1)],
                   "archived_count": sum(by_cwd.values()), "archived_by_cwd": by_cwd,
                   "deleted_count": sum(deleted.values()), "deleted_by_cwd": deleted,
                   "pending_permissions": [self.permission_header(sid, json.loads(raw)) for sid, raw in pending],
                   "through_event_id": self.global_seq}
        cursor = after if after is not None and self.has_global_cursor(after) else self.global_seq
        return self.global_frame("snapshot", self.redactor.value(payload), cursor)

    def has_global_cursor(self, cursor):
        oldest_cursor = self.global_events[0]["event_id"] - 1 if self.global_events else self.global_seq
        return oldest_cursor <= cursor <= self.global_seq

    def find_native(self, provider, native_id):
        row = self.db.execute(
            SESSION_WITH_PARENT + " WHERE s.deleted_at='' AND s.provider=? AND s.native_session_id=? AND s.native_session_id <> ''"
            " ORDER BY s.updated_at DESC, s.id DESC LIMIT 1", (provider, native_id),
        ).fetchone()
        return session_row(row) if row else None

    def native_parents(self):
        rows = self.db.execute(
            "SELECT provider,native_session_id,id,title FROM sessions WHERE deleted_at='' AND native_session_id <> ''"
            " ORDER BY updated_at DESC, id DESC",
        )
        parents = {}
        for provider, native_id, session_id, title in rows:
            parents.setdefault((native_provider(provider), native_id), (session_id, title))
        return parents

    def native_links(self):
        return {key: parent[0] for key, parent in self.native_parents().items()}

    def recent_messages(self, session_id, limit):
        rows = self.db.execute(
            "SELECT role,text FROM messages WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        )
        return [dict(row) for row in reversed(rows.fetchall())]

    def system_context(self, session_id):
        row = self.db.execute(
            "SELECT text FROM messages WHERE session_id=? AND role='system' AND kind IN ('','context') "
            "ORDER BY CASE WHEN kind='context' THEN 0 ELSE 1 END, id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return row["text"] if row else ""

    def refusal_fallback(self, session):
        """Reroute notice of the last turn while the chat still ends with that safety refusal."""
        if session["status"] != "error":
            return None
        row = self.db.execute(
            "SELECT type,payload FROM events WHERE session_id=? AND type IN ('turn_done','refusal_fallback') "
            "ORDER BY event_id DESC LIMIT 1", (session["id"],),
        ).fetchone()
        if not row or row["type"] != "refusal_fallback":
            return None
        payload = json.loads(row["payload"])
        target = payload.pop("session_id", "")
        if target and self.db.execute("SELECT 1 FROM sessions WHERE id=?", (target,)).fetchone():
            payload["session_id"] = target
        elif target:
            payload["target_removed"] = True
        return payload

    def detail(self, session_id):
        session = self.session(session_id)
        self.resolve_native_parents([session])
        messages = []
        for row in self.db.execute("SELECT id,role,text,thinking,tools,attachments,created_at "
                                   "FROM messages WHERE session_id=? ORDER BY id", (session_id,)):
            message = dict(row)
            for key in ("tools", "attachments"):
                message[key] = json.loads(message[key])
            messages.append(message)
        pending = self.db.execute("SELECT payload FROM pending_permissions WHERE session_id=?"
                                  " AND decision IS NULL ORDER BY rowid", (session_id,))
        stream_after = session["last_event_id"]
        if session["status"] in ACTIVE:
            prev_done = self.db.execute(
                "SELECT event_id FROM events WHERE session_id=? AND type='turn_done' ORDER BY event_id DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            stream_after = prev_done[0] if prev_done else 0
        last_error = ""
        if session["status"] == "error":
            row = self.db.execute("SELECT payload FROM events WHERE session_id=? AND type='error' ORDER BY event_id DESC LIMIT 1", (session_id,)).fetchone()
            if row:
                last_error = json.loads(row[0]).get("message", "")
        stats = {"chars": session["context_chars"], "tokens_est": round(session["context_chars"] / 3.5),
                 "tokens_exact": session["context_tokens"] or None, "messages": session["message_count"],
                 "turns": session["turn_count"]}
        return {"session": session, "messages": messages, "last_error": last_error, "context_stats": stats,
                "refusal_fallback": self.refusal_fallback(session),
                "queued_messages": self.queue(session_id),
                "pending_permissions": [json.loads(row[0]) for row in pending],
                "stream_after_event_id": stream_after}

    @staticmethod
    def key(key):
        # Keep lookup identity even when two different keys redact identically.
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    def duplicate(self, session_id, key):
        row = self.db.execute(
            "SELECT turn_id,message_id FROM idempotency_keys WHERE session_id=? AND idempotency_key=?",
            (session_id, self.key(key)),
        ).fetchone()
        return dict(row) if row else None

    def queue(self, session_id):
        rows = self.db.execute("SELECT id,text,attachments,created_at FROM queued_messages WHERE session_id=? ORDER BY rowid", (session_id,))
        return [{**dict(row), "attachments": json.loads(row["attachments"])} for row in rows]

    def queue_row(self, session_id, queue_id=None, key_hash=None):
        if queue_id is not None:
            return self.db.execute("SELECT rowid,* FROM queued_messages WHERE session_id=? AND id=?", (session_id, queue_id)).fetchone()
        if key_hash is not None:
            return self.db.execute("SELECT rowid,* FROM queued_messages WHERE session_id=? AND idempotency_key=?", (session_id, key_hash)).fetchone()
        return self.db.execute("SELECT rowid,* FROM queued_messages WHERE session_id=? ORDER BY rowid LIMIT 1", (session_id,)).fetchone()

    def enqueue(self, session_id, queue_id, key_hash, text, attachments):
        self.db.execute("INSERT INTO queued_messages VALUES(?,?,?,?,?,?)", (queue_id, session_id, key_hash,
            self.redactor.redact_text(text), encode(self.redactor.value(attachments)), stamp()))

    def queue_event(self, session_id):
        queue = self.queue(session_id)
        self.event(session_id, "", "queue_updated", {"queue": queue})
        self.global_event("queue_updated", {"session_id": session_id, "count": len(queue)})
        return queue

    def message(self, session_id, role, text, thinking="", tools=(), attachments=(), created_at=None, kind=""):
        safe = self.redactor
        message_id = self.db.execute(
            "INSERT INTO messages(session_id,role,text,thinking,tools,attachments,created_at,kind) VALUES(?,?,?,?,?,?,?,?)",
            (session_id, role, safe.redact_text(text), safe.redact_text(thinking),
             encode(safe.value(list(tools))), encode(safe.value(list(attachments))), created_at or stamp(), kind),
        ).lastrowid
        self.db.execute("UPDATE sessions SET message_count=message_count+1, turn_count=turn_count+?, "
                        f"context_chars=context_chars+(SELECT {MESSAGE_CHARS} FROM messages WHERE id=?) WHERE id=?",
                        (int(role == "user"), message_id, session_id))
        return message_id

    def set_context_tokens(self, session_id, tokens):
        self.db.execute("UPDATE sessions SET context_tokens=? WHERE id=?", (tokens, session_id))

    def begin(self, session_id, turn_id, key, text, attachments, hashed=False):
        self.db.execute("UPDATE sessions SET attention_dismissed_at='',attention_dismissed_event_id=0,"
                        "sleeping=0,slept_at='' WHERE id=?",
                        (session_id,))
        message_id = self.message(session_id, "user", text, attachments=attachments)
        self.db.execute("INSERT INTO idempotency_keys VALUES(?,?,?,?)",
                        (session_id, key if hashed else self.key(key), turn_id, message_id))
        self.event(session_id, turn_id, "user_message", {"message_id": message_id, "text": text, "attachments": attachments})
        self.status(session_id, turn_id, "working")
        return message_id

    def status(self, session_id, turn_id, status, detail=""):
        self.db.execute("UPDATE sessions SET status=? WHERE id=?", (status, session_id))
        self.event(session_id, turn_id, "session_status", {"status": status, "detail": detail})
        self.session_updated(session_id)

    def native(self, session_id, native_id):
        self.db.execute("UPDATE sessions SET native_session_id=?,updated_at=? WHERE id=?",
                        (self.redactor.redact_text(native_id), stamp(), session_id))
        self.session_updated(session_id)

    def event(self, session_id, turn_id, kind, payload):
        now = stamp()
        event_id = self.db.execute("INSERT INTO events(session_id,turn_id,type,ts,payload) VALUES(?,?,?,?,?)",
                                   (session_id, turn_id, kind, now, encode(self.redactor.value(payload)))).lastrowid
        dismissed = self.db.execute("SELECT 1 FROM sessions WHERE id=? AND attention_dismissed_at<>'' "
                                    "AND last_event_id<=attention_dismissed_event_id", (session_id,)).fetchone()
        self.db.execute("UPDATE sessions SET last_event_id=?,updated_at=? WHERE id=?", (event_id, now, session_id))
        if dismissed:
            self.session_updated(session_id)
        if kind == "turn_done" and payload.get("reply"):
            self.db.execute("UPDATE sessions SET last_reply_event_id=? WHERE id=?", (event_id, session_id))
            self.session_updated(session_id)

    def events_after(self, session_id, after):
        cursor = self.db.execute(
            "SELECT * FROM events WHERE session_id=? AND event_id>? ORDER BY event_id LIMIT 128",
            (session_id, after),
        )
        return [{**dict(row), "payload": json.loads(row["payload"])} for row in cursor]

    def ask(self, session_id, turn_id, request):
        self.db.execute("INSERT INTO pending_permissions VALUES(?,?,?,?,NULL)",
                        (request["request_id"], session_id, turn_id, encode(self.redactor.value(request))))
        self.status(session_id, turn_id, "awaiting_permission")
        self.event(session_id, turn_id, "permission_request", request)
        self.global_event("permission_request", self.permission_header(session_id, request))

    def permission(self, session_id, request_id):
        return self.db.execute("SELECT * FROM pending_permissions WHERE session_id=? AND request_id=?",
                               (session_id, request_id)).fetchone()

    def resolve(self, row, decision):
        session_id, turn_id, request_id = (row[key] for key in ("session_id", "turn_id", "request_id"))
        self.db.execute("UPDATE pending_permissions SET decision=? WHERE request_id=?", (decision, request_id))
        self.event(session_id, turn_id, "permission_resolved", {"request_id": request_id, "decision": decision})
        self.global_event("permission_resolved", self.permission_header(session_id, json.loads(row["payload"])))
        pending = self.db.execute("SELECT 1 FROM pending_permissions WHERE session_id=? AND decision IS NULL",
                                  (session_id,)).fetchone()
        if not pending:
            self.status(session_id, turn_id, "working")

    def recover(self):
        with self.transaction():
            rows = self.db.execute("SELECT id FROM sessions WHERE status IN (?,?,?)", ACTIVE).fetchall()
            for row in rows:
                session_id = row["id"]
                pending = self.db.execute("SELECT * FROM pending_permissions WHERE session_id=? AND decision IS NULL",
                                          (session_id,)).fetchall()
                for permission in pending:
                    self.resolve(permission, "cancelled")
                turn = self.db.execute("SELECT turn_id FROM events WHERE session_id=? ORDER BY event_id DESC LIMIT 1",
                                       (session_id,)).fetchone()
                turn_id = turn[0] if turn else ""
                self.status(session_id, turn_id, "stopped", "Шлюз был остановлен.")
                self.event(session_id, turn_id, "turn_done",
                           {"stop_reason": "cancelled", "message_id": None,
                            "native_session_id": self.session(session_id)["native_session_id"]})

    def delete(self, session_id):
        session = self.session(session_id)
        children = self.db.execute("SELECT id FROM sessions WHERE parent_session_id=?", (session_id,)).fetchall()
        self.db.execute("UPDATE sessions SET parent_session_id='' WHERE parent_session_id=?", (session_id,))
        for child in children:
            self.session_updated(child["id"])
        self.db.execute("DELETE FROM sessions WHERE id=?", (session_id,))
        self.global_event("session_deleted", {"session_id": session_id, "cwd": session["project_cwd"],
                                              "archived_delta": -int(session["archived"] and not session["deleted_at"]),
                                              "deleted_delta": -int(bool(session["deleted_at"]))})
