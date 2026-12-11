"""Resolve a history snapshot without writing inferred links to sessions or journals."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
import ntpath
import os
import re


TASK_KEY = re.compile(r"\b[A-Z]{2,10}-\d{1,6}\b")
MAX_DEPTH = 4
EXTRA_CHILDREN = 60
EMPTY_LINK = dict(parent_gateway_id="", parent_native_key="", parent_title="", link_kind="", link_confidence="")


def native_provider(provider):
    return "droid" if provider in ("factory", "glm-zai", "workmate") else provider


def native_key(provider, native_id):
    return f"{native_provider(provider)}:{native_id}" if provider and native_id else ""


def cwd_key(cwd):
    if not cwd:
        return ""
    paths = ntpath if ntpath.splitdrive(cwd)[0] or "\\" in cwd else os.path
    normalized = paths.normcase(paths.normpath(cwd))
    return normalized.replace("\\", "/") if paths.sep == "\\" else normalized


def epoch(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError, OSError, OverflowError):
        return None


def node_key(row):
    if row.get("source") == "peer_run":
        return "run:" + row["run_id"]
    return row.get("gateway_session_id") or native_key(row["provider"], row["native_id"])


def ancestry(key, parents):
    path = []
    while key and key not in path:
        path.append(key)
        key = parents.get(key)
    return path


@dataclass(frozen=True)
class Candidate:
    key: str
    provider: str
    cwd: str
    start: float
    end: float
    task: str
    root: bool

    @classmethod
    def from_row(cls, row):
        end = epoch(row["updated_at"])
        if end is None:
            return None
        start = epoch(row["started_at"])
        return cls(node_key(row), native_provider(row["provider"]), cwd_key(row["cwd"]),
                   start if start is not None else end, end, row["task_key"], not row["is_peer"])


def infer_peer_parent(child, candidates, parents):
    """Return the best eligible parent key. All times are compared as UTC instants."""
    timing = Candidate.from_row(child)
    if not timing or not child["peer_caller"]:
        return ""
    when = min(timing.start, timing.end)
    caller = native_provider(child["peer_caller"])
    best, winner = (), ""
    for cand in candidates:
        if (cand.key == timing.key or cand.provider != caller
                or cand.end < when - 7200 or cand.start > when + 120):
            continue
        location = 0
        if timing.cwd and cand.cwd:
            if timing.cwd == cand.cwd:
                location = 2
            elif timing.cwd.startswith(cand.cwd.rstrip("/") + "/") or cand.cwd.startswith(timing.cwd.rstrip("/") + "/"):
                location = 1
            else:
                continue
        score = (cand.start - 60 <= when <= cand.end + 120,
                 bool(timing.task and timing.task == cand.task), location, cand.root,
                 -abs(cand.end - when), cand.key)
        if score > best and timing.key not in ancestry(cand.key, parents):
            best, winner = score, cand.key
    return winner


class PeerTree:
    def __init__(self, entries, sessions, native_links, runs, live_status):
        self.gateway = {}
        for session in sessions:
            if session.get("deleted_at"):
                continue
            row = {**session, "source": "gateway", "gateway_session_id": session["id"],
                   "native_id": session["native_session_id"], "started_at": session["created_at"],
                   "is_peer": session["link_kind"] == "peer", "live_status": session["status"],
                   "peer_mode": "", "peer_caller": "", "peer_run_id": ""}
            self.gateway[row["id"]] = row
        self.aliases = {native_key(*pair): sid for pair, sid in native_links.items() if sid in self.gateway}
        self.nodes = dict(self.gateway)
        self.native = {}
        self.active = []
        self.parents = {}
        by_native = {native_key(r.get("child_provider"), r.get("child_native_id")): r for r in runs.values()}
        seen_runs = set()
        for item in entries:
            key = native_key(item["provider"], item["native_id"])
            row = {**item, "gateway_session_id": self.aliases.get(key, "")}
            self.native[key] = row
            self.nodes[node_key(row)] = row
            run = runs.get(row["peer_run_id"]) or by_native.get(key)
            if run:
                seen_runs.add(run["run_id"])
                self.apply_run(row, run, live_status(run))
            gateway = self.gateway.get(row["gateway_session_id"])
            if gateway:
                gateway["is_peer"] = row["is_peer"] = row["is_peer"] or gateway["is_peer"]
                if not run:
                    status = gateway["status"]
                    if status in ("starting", "working", "awaiting_permission"):
                        row["live_status"] = "working"
                    elif status == "error":
                        row["live_status"] = "error"
        for run in runs.values():
            key = native_key(run.get("child_provider"), run.get("child_native_id"))
            if run["run_id"] in seen_runs or key in self.native:
                continue
            provider = native_provider(run.get("child_provider"))
            if not provider or live_status(run) != "working":
                continue
            row = {"source": "peer_run", "run_id": run["run_id"], "provider": provider,
                   "profile": run.get("child_profile") or provider, "cwd": run.get("cwd", ""),
                   "title": run["run_id"], "started_at": run["started_at"], "updated_at": run["started_at"],
                   "task_key": "", "peer_mode": "", "peer_caller": "", "gateway_session_id": "",
                   "native_id": run.get("child_native_id", "")}
            if type(run.get("pid")) is int and run["pid"] > 0:
                row["pid"] = run["pid"]
            self.apply_run(row, run, "working")
            self.nodes[node_key(row)] = row
            self.active.append(row)

        # Resolve aliases only after every title (including a registry override) is known.
        for key, row in self.nodes.items():
            gateway = self.gateway.get(key)
            if (row.get("link_confidence") != "exact" and gateway
                    and (gateway["parent_session_id"] or gateway["parent_native_key"] or gateway["link_kind"])):
                self.set_link(row, gateway["parent_session_id"], gateway["parent_native_key"],
                              gateway["link_kind"], "exact")
            elif row.get("link_confidence") == "exact":
                self.set_link(row, row["parent_gateway_id"], row["parent_native_key"], "peer", "exact")
            else:
                row.update(EMPTY_LINK)
        self.trim_chains()

        unlinked = [row for row in self.native.values() if row["is_peer"] and row["peer_caller"]
                    and row["peer_run_id"] not in seen_runs and not row["link_confidence"]]
        if unlinked:
            candidates = defaultdict(list)
            for row in [*self.native.values(), *self.gateway.values()]:
                if not row.get("archived"):
                    cand = Candidate.from_row(row)
                    if cand:
                        candidates[cand.provider].append(cand)
            for row in unlinked:
                parent = infer_peer_parent(row, candidates[native_provider(row["peer_caller"])], self.parents)
                if parent:
                    target = self.nodes[parent]
                    self.set_link(row, target["gateway_session_id"], native_key(target["provider"], target["native_id"]),
                                  "peer", "inferred")
        self.trim_chains()

    @staticmethod
    def apply_run(row, run, status):
        title = (run.get("title") or "").strip()
        if title:
            row["title"] = title.splitlines()[0][:140]
            match = TASK_KEY.search(title)
            if match:
                row["task_key"] = match.group()
        row.update(is_peer=True, peer_run_id=run["run_id"], peer_mode=run.get("mode") or row["peer_mode"],
                   peer_caller=native_provider(run.get("parent_provider")) or row["peer_caller"],
                   live_status=status, link_kind="peer", link_confidence="exact",
                   parent_gateway_id=run.get("parent_gateway_id", ""),
                   parent_native_key=native_key(run.get("parent_provider"), run.get("parent_native_id")))

    def set_link(self, row, gateway_id, native, kind, confidence):
        if native:
            provider, _, ident = native.partition(":")
            native = native_key(provider, ident)
        if gateway_id not in self.gateway:
            gateway_id = self.aliases.get(native, "")
        parent = self.gateway.get(gateway_id) or self.native.get(native)
        if parent and not native:
            native = native_key(parent["provider"], parent["native_id"])
        if kind == "peer" and parent and not row.get("peer_caller"):
            row["peer_caller"] = native_provider(parent["provider"])
        row.update(parent_gateway_id=gateway_id, parent_native_key=native, parent_title=parent["title"] if parent else "",
                   link_kind=kind, link_confidence=confidence)
        if gateway_id or native:
            self.parents[node_key(row)] = gateway_id or native

    def trim_chains(self):
        for start in list(self.parents):
            path = []
            key = start
            while key in self.parents:
                if key in path:
                    path = path[path.index(key):]
                    break
                path.append(key)
                if len(path) > MAX_DEPTH:
                    break
                key = self.parents[key]
            else:
                continue
            # On equal confidence remove the last edge encountered.
            weakest = min(reversed(path), key=lambda k: self.nodes[k]["link_confidence"] != "inferred")
            self.nodes[weakest].update(EMPTY_LINK)
            del self.parents[weakest]

    def page(self, cwd, provider, q, limit, placed=()):
        cwd, q = cwd_key(cwd), q.casefold()

        def in_workspace(row):
            return not cwd or cwd_key(row.get("project_cwd") or row["cwd"]) == cwd

        def matches(row):
            return (not q or any(q in row[field].casefold() for field in ("title", "native_id", "task_key")))

        selected = {}
        for row in self.native.values():
            if in_workspace(row) and (not provider or provider == row["provider"]) and matches(row):
                selected[node_key(row)] = row
                if len(selected) >= limit:
                    break
        for key in placed:
            if key.startswith("native:"):
                row = self.native.get(key[7:])
                if row and in_workspace(row) and (not provider or provider == row["provider"]) and matches(row):
                    selected.setdefault(node_key(row), row)
        roots = set(selected)
        current = {key for key, row in self.gateway.items() if not row["archived"] and in_workspace(row)}
        roots.update(key for key in current if matches(self.gateway[key]))
        active = [row for row in self.active if (
            any(anc in roots for anc in ancestry(self.parents.get(node_key(row)), self.parents))
            or ((in_workspace(row) or any(anc in current for anc in ancestry(self.parents.get(node_key(row)), self.parents)))
                and (not provider or provider == row["provider"]) and matches(row))
        )]
        extra = 0
        for row in self.native.values():
            key = node_key(row)
            parent = self.parents.get(key)
            if (key not in selected and row["link_kind"] == "peer"
                    and (in_workspace(row) or cwd_key(row["cwd"]).startswith(cwd.rstrip("/") + "/"))
                    and (parent in roots or any(anc in roots for anc in ancestry(parent, self.parents))
                         or (parent in current and matches(row)))):
                selected[key] = row
                extra += 1
                if extra >= EXTRA_CHILDREN:
                    break
        if q:
            for key in [*selected, *(node_key(row) for row in active)]:
                for parent in ancestry(self.parents.get(key), self.parents):
                    if parent in self.nodes and parent not in selected:
                        selected[parent] = {**self.nodes[parent], "matched_via_child": True}
        return {"items": list(selected.values()), "active_peer_runs": active}
