"""Antigravity ACP over stdio with permission decisions."""
import json
import time

from .process import Cancelled, Child, ClientError
from .store import encode


CONFIG_TIMEOUT = 90
PERMISSION_TIMEOUT = 600
PERMISSION_TIMEOUT_ENV = "PULT_AGY_PERMISSION_TIMEOUT_SECONDS"
MIN_PERMISSION_TIMEOUT = 30
MAX_PERMISSION_TIMEOUT = 3600
CANCEL_TIMEOUT = 2
WRITE_FREE = {"read", "search"}
TOOL_STATUSES = {"pending", "in_progress", "completed", "failed"}
READ_ONLY_MCP = {
    "bsl-nav": {"bsl_search_code", "bsl_find_definition", "bsl_find_usages",
                "bsl_file_outline", "bsl_diagnostics", "bsl_support_status"},
    "brain": {"search_memory", "get_shard", "list_skills", "get_skill", "get_rules",
              "std_search", "std_get", "example_search", "example_get", "whats_new"},
    "xbsl-docs": {"search_docs", "get_document", "find_stdlib_symbol", "list_sources",
                  "reindex_status"},
}


def permission_timeout(env):
    try:
        seconds = int(env.get(PERMISSION_TIMEOUT_ENV, ""))
    except (TypeError, ValueError):
        return PERMISSION_TIMEOUT
    if seconds <= 0:
        return PERMISSION_TIMEOUT
    return min(MAX_PERMISSION_TIMEOUT, max(MIN_PERMISSION_TIMEOUT, seconds))


def read_only_mcp(tool):
    kind = tool.get("kind")
    if kind not in ("read", "search", "other", "execute"):
        return False
    detail = tool.get("rawInput")
    if not isinstance(detail, dict):
        return False
    for server_key, method_key, arguments_key in (
        ("ServerName", "ToolName", "Arguments"),  # call_mcp_tool from agy acp
        ("serverName", "toolName", "arguments"),
        ("mcpServerName", "toolName", "arguments"),
        ("server", "tool", "arguments"),
    ):
        if detail.keys() - {arguments_key} != {server_key, method_key}:
            continue
        server, method = detail[server_key], detail[method_key]
        if not isinstance(server, str) or not isinstance(method, str):
            return False
        # Shell calls also use execute. The MCP envelope and exact title must agree.
        return (isinstance(detail.get(arguments_key, {}), dict)
                and (kind != "execute" or tool.get("title") == f"MCP Tool {method}")
                and tool.get("name") in (None, method, f"mcp__{server}__{method}")
                and method in READ_ONLY_MCP.get(server, ()))
    return False


class AcpClient:
    label = "Antigravity"
    MODE_MAP = {
        "default": "auto",
        "bypass": "auto",
        "accept-edits": "accept-edits",
        "manual": "default",
        "deny": "default",
        "plan": "plan",
    }

    def __init__(self, command, env, cwd, *, skip_permissions=False):
        self.cwd = cwd
        self.permission_timeout = permission_timeout(env)
        self.skip_permissions = bool(skip_permissions)
        self.compact_override = env.get("AGY_CLI_AUTO_COMPACT_OVERRIDE")
        args = [*command, "acp"]
        if self.skip_permissions:
            args.append("--dangerously-skip-permissions")
        self.child = Child(args, cwd, env)
        self.native_id = ""
        self.request_id = 0
        self.config = None
        self.settings = None
        self.permissions = {}
        self.tools = {}
        self.plan = False
        self.deny_permissions = False

    def close(self):
        self.child.close()

    def send(self, **message):
        self.child.send((encode({"jsonrpc": "2.0", **message}) + "\n").encode("utf-8"))

    def rpc(self, method, turn, params, timeout=CONFIG_TIMEOUT):
        self.request_id += 1
        ident = self.request_id
        self.send(id=ident, method=method, params=params)
        deadline = None if timeout is None else time.monotonic() + timeout
        cancelling = False
        while True:
            if turn.cancelled.is_set() and not cancelling:
                if method != "session/prompt":
                    raise Cancelled
                cancelling = True
                deadline = time.monotonic() + CANCEL_TIMEOUT
                self.send(method="session/cancel", params={"sessionId": self.native_id})
            self.answer_permissions(turn, cancelling)
            if deadline is not None and time.monotonic() >= deadline:
                if cancelling:
                    raise Cancelled
                raise ClientError(f"Истёк срок ожидания ответа ACP на {method}.")
            line = self.child.read()
            if line is None:
                continue
            if not line:
                if cancelling:
                    raise Cancelled
                raise ClientError(f"Процесс {self.label} закрыл stdout.")
            try:
                message = json.loads(line)
            except ValueError:
                raise ClientError(f"{self.label} вернул некорректный JSON-RPC.") from None
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise ClientError(f"{self.label} вернул некорректное сообщение JSON-RPC.")
            operation = message.get("method")
            data = message.get("params") or {}
            if operation == "session/update":
                self.update(turn, data, prompting=method == "session/prompt" and not cancelling)
            elif operation == "session/request_permission" and "id" in message:
                self.ask(turn, message["id"], data, prompting=method == "session/prompt" and not cancelling)
            elif operation and "id" in message:
                self.send(id=message["id"], error={"code": -32601, "message": "Method not supported"})
            elif not operation and type(message.get("id")) is int and message["id"] == ident:
                if cancelling:
                    raise Cancelled
                if "error" in message:
                    err = message["error"]
                    detail = err.get("message") if isinstance(err, dict) else ""
                    suffix = " " + detail if isinstance(detail, str) and detail else ""
                    raise ClientError(f"{self.label} ACP отклонил {method}." + suffix)
                result = message.get("result")
                if result is None and method in ("session/set_model", "session/set_mode"):
                    return {}
                if not isinstance(result, dict):
                    raise ClientError(f"Некорректный ответ ACP на {method}.")
                return result

    def initialize(self, session, turn):
        init = self.rpc("initialize", turn, {"protocolVersion": 1, "clientCapabilities": {}})
        if init.get("protocolVersion") != 1:
            raise ClientError("Antigravity не подтвердил ACP v1.")
        params = {"cwd": self.cwd, "mcpServers": []}
        if session["native_session_id"]:
            self.native_id = session["native_session_id"]
            caps = init.get("agentCapabilities") or {}
            method = "session/load"
            if not caps.get("loadSession"):
                if (caps.get("sessionCapabilities") or {}).get("resume") is None:
                    raise ClientError("Эта версия Antigravity ACP не поддерживает восстановление сессии.")
                method = "session/resume"
            self.config = self.rpc(method, turn, {**params, "sessionId": self.native_id})
        else:
            self.config = self.rpc("session/new", turn, params)
            self.native_id = self.config.get("sessionId")
        turn.set_native(self.native_id)

    def select(self, turn, categories, target):
        for option in self.config.get("configOptions") or []:
            if option.get("type") != "select" or not categories.intersection((option.get("id"), option.get("category"))):
                continue
            for group in option.get("options") or []:
                for item in group.get("options", [group]):
                    if target not in (item.get("value"), item.get("name")):
                        continue
                    if option.get("currentValue") != item["value"]:
                        response = self.rpc("session/set_config_option", turn,
                                            {"sessionId": self.native_id, "configId": option["id"],
                                             "value": item["value"]})
                        updated = response.get("configOptions") or []
                        if not any(row.get("id") == option["id"] and row.get("currentValue") == item["value"]
                                   for row in updated):
                            raise ClientError(f"{self.label} не подтвердил настройку ACP.")
                        self.config["configOptions"] = updated
                    return True
        return False

    def configure(self, session, turn):
        mode, model, effort = (session[key] for key in ("mode", "model", "effort"))
        self.deny_permissions = mode == "deny"
        mode = self.MODE_MAP.get(mode, mode)
        if self.settings == (mode, model, effort):
            return
        if not self.select(turn, {"mode"}, mode):
            modes = self.config.get("modes") or {}
            if mode != modes.get("currentModeId"):
                if not any(row.get("id") == mode for row in modes.get("availableModes", [])):
                    raise ClientError(f"Antigravity не поддерживает режим {mode}.")
                self.rpc("session/set_mode", turn, {"sessionId": self.native_id, "modeId": mode})
                modes["currentModeId"] = mode
        target = f"{model}-{effort}" if model and effort else model
        combined = bool(model and effort and self.select(turn, {"model"}, target))
        if model and not combined and not self.select(turn, {"model"}, model):
            models = self.config.get("models") or {}
            available = {row.get("modelId") for row in models.get("availableModels", [])}
            current = models.get("currentModelId") or ""
            variants = {f"{model}-{level}" for level in ("low", "medium", "high", "xhigh")}
            if not effort and target not in available and current in variants:
                target = current
            if target not in available:
                raise ClientError("Antigravity не поддерживает выбранную модель или усилие.")
            if target != current:
                self.rpc("session/set_model", turn, {"sessionId": self.native_id, "modelId": target})
                models["currentModelId"] = target
        elif effort and not combined and not self.select(turn, {"thought_level", "thoughtLevel"}, effort):
            raise ClientError("Antigravity не поддерживает выбранное усилие.")
        self.plan = mode == "plan"
        self.settings = mode, model, effort

    def run(self, session, turn, prompt):
        if self.config is None:
            self.initialize(session, turn)
        self.configure(session, turn)
        self.tools.clear()
        result = self.rpc("session/prompt", turn,
                          {"sessionId": self.native_id, "prompt": [{"type": "text", "text": prompt}]},
                          timeout=None)
        reason = result.get("stopReason")
        turn.record_usage(result.get("usage", result), fallback=True)
        if reason == "cancelled":
            raise Cancelled
        if reason != "end_turn":
            raise ClientError(f"{self.label} завершил ход: " + str(reason or "unknown"))
        self.answer_permissions(turn, cancelling=True)

    def update(self, turn, params, prompting):
        if not self.native_id or params.get("sessionId") != self.native_id:
            return
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        if not prompting:
            return
        if self.plan:
            modes = [row.get("currentValue") for row in update.get("configOptions", [])
                     if "mode" in (row.get("id"), row.get("category"))]
            if (kind == "current_mode_update" and update.get("currentModeId") != "plan"
                    or kind == "config_option_update" and any(mode != "plan" for mode in modes)):
                raise ClientError(f"{self.label} изменил режим plan во время хода.")
        if kind == "usage_update":
            turn.record_usage(update.get("usage", update))
            turn.record_usage({"inputTokens": update.get("used")})
        elif kind in ("agent_message_chunk", "agent_thought_chunk"):
            content = update.get("content") or {}
            if content.get("type") == "text" and isinstance(content.get("text"), str):
                turn.emit_delta("text_delta" if kind == "agent_message_chunk" else "thinking_delta", content["text"])
        elif kind in ("tool_call", "tool_call_update"):
            call_id = str(update.get("toolCallId") or "")
            tool = self.tools.get(call_id, {})
            tool.update(update)
            self.tools[call_id] = tool
            status = tool.get("status", "pending")
            turn.emit_tool(call_id, str(tool.get("title") or tool.get("kind") or "tool"),
                           status if status in TOOL_STATUSES else "pending",
                           tool.get("rawInput"), tool.get("rawOutput", tool.get("content")))

    def ask(self, turn, rpc_id, params, prompting):
        if (self.deny_permissions or not prompting or turn.cancelled.is_set()
                or params.get("sessionId") != self.native_id):
            self.send(id=rpc_id, result={"outcome": {"outcome": "cancelled"}})
            return
        tool = params.get("toolCall")
        tool = tool if isinstance(tool, dict) else {}
        call_id = tool.get("toolCallId")
        if isinstance(call_id, str):
            tool = {**self.tools.get(call_id, {}), **tool}
        tool_kind = tool.get("kind")
        safe_read = isinstance(tool_kind, str) and tool_kind in WRITE_FREE
        options = {}
        labels = {}
        offered = params.get("options")
        native_options = ([option for option in offered if isinstance(option, dict)]
                          if isinstance(offered, list) else [])
        auto_options = []
        for option in native_options:
            native_option = option.get("optionId")
            kind = option.get("kind")
            if not isinstance(native_option, str) or not native_option:
                continue
            if not kind and native_option.replace("-", "_") in ("allow_once", "approve_once"):
                kind = "allow_once"
            elif not kind and native_option.replace("-", "_") in ("allow_always", "approve_always", "always"):
                kind = "allow_always"
            elif kind in (None, "reject") and native_option in ("reject", "deny", "reject_once"):
                kind = "reject_once"
            if (kind == "reject_once"
                    or kind == "allow_once" and (not self.plan or safe_read)
                    or kind == "allow_always" and self.skip_permissions and not self.plan):
                options.setdefault(kind, native_option)
                labels.setdefault(kind, str(option.get("name") or kind))
            if option.get("kind") == "allow_once":
                auto_options.append(native_option)
        if self.skip_permissions and not self.plan and not self.deny_permissions:
            auto_allow = options.get("allow_once") or options.get("allow_always")
            if auto_allow:
                self.send(id=rpc_id, result={"outcome": {"outcome": "selected", "optionId": auto_allow}})
                return
        if (len(auto_options) == 1 and read_only_mcp(tool)
                and sum(option.get("optionId") == auto_options[0] for option in native_options) == 1):
            auto_allow = auto_options[0]
            self.send(id=rpc_id, result={"outcome": {"outcome": "selected", "optionId": auto_allow}})
            return
        # A UI rejection remains meaningful when the agent only offers allow.
        options.setdefault("reject_once", None)
        labels.setdefault("reject_once", "Отклонить")
        title = str(tool.get("title") or f"Запрос {self.label}")
        request_id = turn.ask({"tool": str(tool.get("kind") or "tool"), "title": title,
                               "detail": turn.tool_text(tool.get("rawInput", tool.get("content"))),
                               "options": [{"id": kind, "label": labels[kind], "kind": kind}
                                           for kind in options]})
        deadline = time.monotonic() + self.permission_timeout
        self.permissions[request_id] = (rpc_id, options, deadline, title)

    def answer_permissions(self, turn, cancelling):
        for request_id, (rpc_id, options, deadline, title) in list(self.permissions.items()):
            if cancelling:
                turn.cancel_permission(request_id)
                decision = "cancelled"
            elif time.monotonic() >= deadline:
                decision = turn.cancel_permission(request_id)
            else:
                decision = turn.permission_decision(request_id)
            if decision is None:
                continue
            if not cancelling:
                if decision == "cancelled":
                    turn.permission_issue = (title, self.permission_timeout)
                elif decision.startswith("reject_"):
                    turn.permission_issue = (title, None)
            selected = options.get(decision)
            outcome = {"outcome": "selected", "optionId": selected} if selected else {"outcome": "cancelled"}
            self.send(id=rpc_id, result={"outcome": outcome})
            del self.permissions[request_id]
