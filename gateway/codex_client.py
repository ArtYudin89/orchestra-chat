"""Codex app-server over stdio with per-turn permissions and native resume."""
import json
import time

from .process import Cancelled, Child, ClientError
from .refusal import codex_refusal
from .store import encode


START_TIMEOUT = 90
PERMISSION_TIMEOUT = 120
APPROVAL_TOOLS = {
    "item/commandExecution/requestApproval": ("command_execution", "Выполнение команды"),
    "item/fileChange/requestApproval": ("file_change", "Изменение файлов"),
    "item/permissions/requestApproval": ("permissions", "Дополнительные разрешения"),
}
TOOL_NAMES = {
    "commandExecution": "command_execution", "fileChange": "file_change",
    "mcpToolCall": "mcp_tool_call", "webSearch": "web_search",
    "collabAgentToolCall": "collab_tool_call",
}
TOOL_STATUSES = {"inProgress": "in_progress", "completed": "completed",
                 "failed": "failed", "declined": "failed", "pending": "pending"}
PERMISSION_SETTINGS = {
    "default": ("on-request", "workspace-write", "auto_review"),
    "manual": ("on-request", "workspace-write", "user"),
    "workspace": ("never", "workspace-write", None),
    "plan": ("never", "read-only", None),
}
SANDBOX_TYPES = {"workspace-write": "workspaceWrite", "read-only": "readOnly"}


def command_line(command, auto_compact_tokens=0):
    args = [*command, "app-server", "--stdio"]
    if auto_compact_tokens:
        args.extend(("-c", f"model_auto_compact_token_limit={auto_compact_tokens}"))
    return args


class CodexTurn:
    def __init__(self, child, session, turn):
        self.child, self.session, self.turn = child, session, turn
        self.approval_policy, self.sandbox, self.reviewer = PERMISSION_SETTINGS[session["mode"]]
        self.request_id = 0
        self.thread_id = None
        self.turn_id = None
        self.completed = None
        self.previous_text = ""
        self.tools = {}
        self.permissions = {}

    def send(self, **message):
        self.child.send((encode(message) + "\n").encode("utf-8"))

    def receive(self, *, interrupting=False):
        if self.turn.cancelled.is_set() and not interrupting:
            raise Cancelled
        self.answer_permissions(interrupting)
        line = self.child.read()
        if line is None:
            return {}
        if not line:
            status = self.child.proc.poll()
            raise ClientError(f"Codex app-server закрыл stdout (код {status}).")
        try:
            message = json.loads(line)
        except ValueError:
            raise ClientError("Codex вернул некорректный JSON-RPC.") from None
        if not isinstance(message, dict):
            raise ClientError("Codex вернул некорректное сообщение JSON-RPC.")
        method = message.get("method")
        params = message.get("params") or {}
        if method and "id" in message:
            self.request(message["id"], method, params)
            return {}
        if method:
            self.notify(method, params)
            return {}
        return message

    def rpc(self, method, params):
        self.request_id += 1
        ident = self.request_id
        self.send(id=ident, method=method, params=params)
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            response = self.receive()
            if response.get("id") != ident:
                continue
            if "error" in response:
                detail = (response["error"] or {}).get("message") or "неизвестная ошибка"
                raise ClientError(f"Codex отклонил {method}: {detail}")
            result = response.get("result")
            if not isinstance(result, dict):
                raise ClientError(f"Codex вернул некорректный ответ на {method}.")
            return result
        raise ClientError(f"Истёк срок ожидания ответа Codex на {method}.")

    def run(self, prompt):
        self.rpc("initialize", {"clientInfo": {"name": "orch_gateway", "version": "1.0"}})
        self.send(method="initialized", params={})
        params = {"cwd": self.session["cwd"], "approvalPolicy": self.approval_policy, "sandbox": self.sandbox}
        if self.reviewer:
            params["approvalsReviewer"] = self.reviewer
        if self.session["model"]:
            params["model"] = self.session["model"]
        if self.session["native_session_id"]:
            params.update(threadId=self.session["native_session_id"], excludeTurns=True)
            response = self.rpc("thread/resume", params)
        else:
            response = self.rpc("thread/start", params)
        reviewer = response.get("approvalsReviewer")
        if reviewer == "guardian_subagent":
            reviewer = "auto_review"
        if (response.get("approvalPolicy") != self.approval_policy
                or (response.get("sandbox") or {}).get("type") != SANDBOX_TYPES[self.sandbox]
                or self.reviewer and reviewer != self.reviewer):
            raise ClientError("Codex не подтвердил согласованные настройки разрешений.")
        self.thread_id = (response.get("thread") or {}).get("id")
        self.turn.set_native(self.thread_id)

        params = {"threadId": self.thread_id, "input": [{"type": "text", "text": prompt}]}
        if self.session["effort"]:
            params["effort"] = self.session["effort"]
        response = self.rpc("turn/start", params)
        turn_id = (response.get("turn") or {}).get("id")
        if not isinstance(turn_id, str) or not turn_id or (self.turn_id and self.turn_id != turn_id):
            raise ClientError("Codex вернул некорректный идентификатор хода.")
        self.turn_id = turn_id
        while self.completed is None:
            self.receive()
        if self.completed.get("status") == "interrupted":
            raise Cancelled
        if self.completed.get("status") != "completed":
            error = self.completed.get("error") or {}
            refusal = codex_refusal(error)
            if refusal:
                raise refusal
            detail = error.get("message")
            raise ClientError(detail or "Ход Codex завершился ошибкой.")

    def interrupt(self):
        if self.turn_id and self.completed is None:
            self.send(id=self.request_id + 1, method="turn/interrupt",
                      params={"threadId": self.thread_id, "turnId": self.turn_id})
            deadline = time.monotonic() + 2
            while self.completed is None and time.monotonic() < deadline:
                self.receive(interrupting=True)

    def notify(self, method, params):
        if not self.thread_id or params.get("threadId") != self.thread_id:
            return
        if method == "turn/started" and self.turn_id is None:
            self.turn_id = (params.get("turn") or {}).get("id")
        elif method == "turn/completed":
            result = params.get("turn") or {}
            if self.turn_id and result.get("id") == self.turn_id:
                self.turn.record_usage(result.get("usage", result), fallback=True)
                self.completed = result
        elif method == "serverRequest/resolved":
            pending = self.permissions.pop(params.get("requestId"), None)
            if pending:
                self.turn.cancel_permission(pending[0])
        elif self.turn_id and params.get("turnId") == self.turn_id:
            if method in ("item/started", "item/completed"):
                self.item(params.get("item") or {}, method == "item/completed")
            elif method == "thread/tokenUsage/updated":
                usage = params.get("tokenUsage")
                if isinstance(usage, dict):
                    self.turn.record_usage(usage.get("last"))
            elif method == "error":
                self.turn.emit("error", {"message": (params.get("error") or {}).get("message") or "Ошибка Codex."})

    def item(self, item, completed):
        kind = item.get("type")
        if kind == "agentMessage":
            text = item.get("text")
            if completed and isinstance(text, str) and text:
                separator = "\n\n" if self.previous_text and not self.previous_text.endswith("\n") else ""
                self.turn.emit_delta("text_delta", separator + text)
                self.previous_text = text
            return
        if kind == "reasoning":
            if completed:
                summary = "\n".join(item.get("summary") or [])
                if summary.strip():
                    self.turn.emit_delta("thinking_delta", summary)
            return
        if kind not in TOOL_NAMES:
            return
        call_id = str(item.get("id") or "")
        if completed:
            self.tools.pop(call_id, None)
        elif kind in ("commandExecution", "fileChange"):
            self.tools[call_id] = item
        name = ".".join(part for part in (item.get("server"), item.get("tool")) if isinstance(part, str))
        status = TOOL_STATUSES.get(item.get("status"), "completed" if completed else "in_progress")
        input_value = item.get("command", item.get("arguments", item.get("query", item.get("changes"))))
        output = item.get("aggregatedOutput") or item.get("result") or item.get("error")
        self.turn.emit_tool(call_id, name or TOOL_NAMES[kind], status, input_value, output)

    def request(self, rpc_id, method, params):
        if method not in APPROVAL_TOOLS:
            self.send(id=rpc_id, error={"code": -32601, "message": "Method not supported"})
            return
        tool, title = APPROVAL_TOOLS[method]
        deny = {"decision": "cancel"} if tool != "permissions" else {"permissions": {}, "scope": "turn"}
        if (self.approval_policy == "never" or self.turn.cancelled.is_set() or not self.turn_id
                or params.get("threadId") != self.thread_id or params.get("turnId") != self.turn_id):
            self.send(id=rpc_id, result=deny)
            return
        details = {key: params[key] for key in ("reason", "command", "cwd", "networkApprovalContext",
                                               "additionalPermissions", "grantRoot", "permissions") if params.get(key)}
        item = self.tools.get(params.get("itemId"), {})
        for key in ("command", "cwd", "changes"):
            if item.get(key):
                details.setdefault(key, item[key])
        decisions = params.get("availableDecisions")
        if tool == "permissions":
            requested = params.get("permissions") or {}
            grants = {key: requested[key] for key in ("network", "fileSystem") if isinstance(requested.get(key), dict)}
            accept = {"permissions": grants, "scope": "turn"} if grants else None
            decline = deny
        else:
            accept = {"decision": "accept"} if decisions is None or "accept" in decisions else None
            decline = {"decision": "decline"} if decisions is None or "decline" in decisions else deny
        # Show only one-time grants, with a preview of the action the user can approve.
        if not any(details.get(key) for key in ("command", "networkApprovalContext", "changes", "grantRoot", "permissions")):
            accept = None
        options = [{"id": "reject_once", "label": "Отклонить", "kind": "reject_once"}]
        if accept is not None:
            options.insert(0, {"id": "allow_once", "label": "Разрешить раз", "kind": "allow_once"})
        request_id = self.turn.ask({"tool": tool, "title": title, "detail": self.turn.tool_text(details),
                                    "options": options})
        self.permissions[rpc_id] = (request_id, accept, decline, deny, time.monotonic() + PERMISSION_TIMEOUT)

    def answer_permissions(self, cancelling):
        for rpc_id, (request_id, accept, decline, deny, deadline) in list(self.permissions.items()):
            if cancelling or time.monotonic() >= deadline:
                self.turn.cancel_permission(request_id)
                decision = "cancelled"
            else:
                decision = self.turn.permission_decision(request_id)
            if decision is None:
                continue
            result = (accept or deny) if decision == "allow_once" else decline if decision == "reject_once" else deny
            self.send(id=rpc_id, result=result)
            del self.permissions[rpc_id]


def run(command, env, session, turn, prompt):
    threshold = getattr(turn, "auto_compact_tokens", 0)
    child = Child(command_line(command, threshold), session["cwd"], env)
    client = CodexTurn(child, session, turn)
    try:
        client.run(prompt)
    except Cancelled:
        try:
            client.interrupt()
        except (OSError, ClientError):
            pass  # Closing the process tree still guarantees local cancellation.
        raise
    finally:
        child.close()
