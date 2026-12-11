"""Gateway contract tests over the real loopback HTTP server and fake CLIs."""
import base64
import concurrent.futures
from contextlib import closing
from datetime import datetime, timedelta, timezone
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from gateway import standalone, worktree

from gateway.acp_client import AcpClient, PERMISSION_TIMEOUT_ENV, permission_timeout, read_only_mcp
from gateway.catalog import Catalog, load_peer
from gateway.history import History, peer_prompt
from gateway.hosts import load_hosts, quotas_by_pool
from gateway.locks import ProviderBusy, ProviderLocks, clean_droid_settings, kimi_busy, pid_alive
from gateway.peer_tree import Candidate, PeerTree, infer_peer_parent
from gateway.redact import Redactor
from gateway.server import Gateway, GatewayServer, Tickets, read_or_create_token
from gateway.store import ApiError, Store


ROOT = Path(__file__).resolve().parent.parent
FILE_SECRET = "private-fake-pult-value"
ENV_SECRET = "private-fake-brain-value"
REGEX_SECRET = "sk-example_fake_secret_123456789"
NATIVE = "thread-fake-codex"
ACP_NATIVE = "session-fake-acp"
CLAUDE_NATIVE = "native-claude"
QWEN_NATIVE = "native-qwen"
KIMI_NATIVE = "native-kimi"
DROID_NATIVE = "native-droid"
DESIGN_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jWZkAAAAASUVORK5CYII=")


class MockChrome:
    """Serve real WebSocket frames and allow the test to select what CDP evaluates."""

    def __init__(self):
        self.messages = []
        self.clicks = threading.Event()
        self.ready = threading.Event()
        self.exited = threading.Event()
        self.payload = None
        self.profile = None
        self.args = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/json/list":
                    data = b'[{"type":"page","url":"about:blank","id":"fake"}]'
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.close_connection = True
                self.connection.settimeout(4)
                key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
                self.send_response(101)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(key.encode()).digest()).decode())
                self.end_headers()

                def frame(opcode, data, final=True):
                    n = len(data)
                    length = bytes([n]) if n < 126 else b"\x7e" + n.to_bytes(2, "big")
                    self.wfile.write(bytes([opcode | (128 if final else 0)]) + length + data)

                def event(method, **params):
                    frame(1, json.dumps({"method": method, "params": params}).encode())

                while True:
                    header = self.rfile.read(2)
                    if not header:
                        return
                    flags, size = header
                    assert size & 128, "Client frames must be masked"
                    size ^= 128
                    if size in (126, 127):
                        size = int.from_bytes(self.rfile.read(2 if size == 126 else 8), "big")
                    mask = self.rfile.read(4)
                    data = bytes(byte ^ mask[i % 4] for i, byte in enumerate(self.rfile.read(size)))
                    if flags & 15 == 10:
                        assert data == b"probe"
                        continue
                    message = json.loads(data)
                    owner.messages.append(message)
                    method, params = message["method"], message["params"]
                    result = {}
                    if method == "Browser.close":
                        owner.exited.set()
                        return
                    if method == "DOM.getDocument":
                        result = {"root": {"nodeName": "#document", "children": []}}
                    if method == "Page.getFrameTree":
                        result = {"frameTree": {"frame": {"id": "root"}}}
                    if method == "Page.navigate":
                        event("Page.frameNavigated", frame={"id": "root", "url": params["url"]})
                        event("Runtime.executionContextCreated",
                              context={"id": 10, "name": "OrchestraDesign", "uniqueId": "isolated",
                                       "auxData": {"frameId": "root"}})
                        result = {"frameId": "root"}
                    if method == "Runtime.evaluate" and "orchDesignRead" in params["expression"]:
                        result = {"result": {"value": owner.payload}}
                    if method == "Page.captureScreenshot":
                        result = {"data": base64.b64encode(DESIGN_PNG).decode("ascii")}
                    response = json.dumps({"id": message["id"], "result": result}).encode()
                    if method == "Page.captureScreenshot":
                        frame(1, response[:10], final=False)
                        frame(9, b"probe")
                        frame(0, response[10:])
                    else:
                        frame(1, response)
                    if method == "Page.navigate":
                        owner.ready.set()
                        assert owner.clicks.wait(4)
                        if owner.payload:
                            event("Runtime.bindingCalled", name="orchDesignClick", payload="1", executionContextId=10)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.clicks.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def spawn(self, args, **kwargs):
        self.args = args
        self.profile = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--user-data-dir=")))
        (self.profile / "DevToolsActivePort").write_text(
            str(self.server.server_port) + "\n/devtools/browser/mock\n", encoding="ascii")
        return Mock(poll=lambda: 0 if self.exited.is_set() else None,
                    wait=lambda timeout: self.exited.wait(timeout), kill=self.exited.set)
# Representative ACP permission payloads for structured and shell tools.
AGY_MCP_TITLE = "MCP Tool bsl_find_definition"
AGY_SHELL_COMMAND = (
    'python -X utf8 C:/workspace/app/tasks.py show PR2-9; Write-Host "=== DRIVERS ==="; '
    'python -X utf8 C:/workspace/app/tools/peer.py drivers; Write-Host "=== EXT FILES ==="; '
    r'Get-ChildItem C:\workspace\app\PROJ-101\modules\extension -ErrorAction SilentlyContinue'
    ' | Select-Object Name,Length,LastWriteTime; '
    r'Get-ChildItem C:\workspace\app\PROJ-101\components -ErrorAction SilentlyContinue'
    ' | Select-Object Name,Length,LastWriteTime; Write-Host "=== APP CLONE ==="; '
    r'git -C C:\workspace\app status -sb; '
    r'git -C C:\workspace\app log -n 5 --oneline'
)
AGY_PERMISSION_FIXTURES = {
    "MCP fixture": {"kind": "execute", "title": AGY_MCP_TITLE, "rawInput": {
        "Arguments": {"name": "ReadHeader"}, "ServerName": "bsl-nav", "ToolName": "bsl_find_definition"}},
    "MCP second fixture": {"kind": "execute", "title": AGY_MCP_TITLE, "rawInput": {
        "Arguments": {"name": "HasClient"}, "ServerName": "bsl-nav",
        "ToolName": "bsl_find_definition"}},
    "shell fixture": {"kind": "execute", "title": AGY_SHELL_COMMAND, "rawInput": {
        "CommandLine": AGY_SHELL_COMMAND, "WaitMsBeforeAsync": 10000,
        "toolSummary": "Check PR2-9, peer drivers, extension files, app git status"}},
}
FAKE_CLI = r'''
import json
import os
from pathlib import Path
import subprocess
import sys
import time

role, *args = sys.argv[1:]
root = Path(__file__).parent
def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)

def record(name, value):
    tmp = root / (name + ".tmp")
    tmp.write_text(json.dumps(value), encoding="utf-8")
    tmp.replace(root / name)

def blocked(child):
    if child:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        record("descendant.json", {"pid": proc.pid})
    while not (root / "unblock").exists():
        time.sleep(.02)

if role == "codex":
    assert args == ["app-server", "--stdio"]
    sid, tid = "thread-fake-codex", "turn-fake-codex"
    if Path.cwd().name == "parallel":
        sid += "-parallel"
    def event(method, **fields):
        emit({"method": method, "params": {"threadId": sid, **fields}})
    def item(method, kind, ident, **fields):
        event(method, turnId=tid, item={"type": kind, "id": ident, **fields})
    def finish(prompt):
        if prompt.startswith(("Cyber refusal", "Bio refusal")):
            if prompt.startswith("Cyber refusal after work"):
                item("item/completed", "commandExecution", "item_w", command="python patch.py",
                     status="completed", aggregatedOutput="patched")
                item("item/started", "commandExecution", "item_p", command="python check.py", status="inProgress")
                item("item/completed", "agentMessage", "item_t", text="Изменил patch.py")
            info = "cyberPolicy" if prompt.startswith("Cyber") else "bioPolicy"
            error = {"message": "Request blocked (" + info + ")", "codexErrorInfo": info}
            event("error", turnId=tid, willRetry=False, error=error)
            event("turn/completed", turn={"id": tid, "status": "failed", "error": error})
            return
        if prompt.startswith("Review solution"):
            item("item/completed", "agentMessage", "item_2", text="Готовое решение: 2 + 2 = 4.")
            turn = {"id": tid, "status": "completed"}
            if prompt == "Review solution failed":
                turn.update(status="failed", error={"message": "Контрольная ошибка Codex"})
            event("turn/completed", turn=turn)
            return
        item("item/completed", "agentMessage", "item_2",
             text="Ответ " + prompt + " private-fake-pult-value sk-example_fake_secret_123456789")
        if prompt == "Test paragraphs":
            item("item/completed", "agentMessage", "item_empty", text="")
            item("item/completed", "agentMessage", "item_3", text="Второй абзац\n")
            item("item/completed", "agentMessage", "item_4", text="Строка")
        if prompt == "Usage probe":
            event("thread/tokenUsage/updated", turnId=tid, tokenUsage={"total": {"inputTokens": 9999},
                                                                     "last": {"inputTokens": 402}})
            event("thread/tokenUsage/updated", turnId="other", tokenUsage={"last": {"inputTokens": 9999}})
        event("turn/completed", turn={"id": tid, "status": "completed"})
    for line in sys.stdin:
        req = json.loads(line)
        method, params = req.get("method"), req.get("params")
        ident = req.get("id")
        if method == "initialize":
            emit({"id": ident, "result": {"userAgent": "fake-codex"}})
        elif method == "initialized":
            continue
        elif method in ("thread/start", "thread/resume"):
            thread = params
            thread_method = method
            if method == "thread/resume":
                assert thread["threadId"] == sid and thread["excludeTurns"] is True
            sandbox = "readOnly" if thread["sandbox"] == "read-only" else "workspaceWrite"
            emit({"id": ident, "result": {"thread": {"id": sid}, "sandbox": {"type": sandbox},
                  "approvalPolicy": thread["approvalPolicy"], "approvalsReviewer": thread.get("approvalsReviewer", "user")}})
        elif method == "turn/start":
            assert params["threadId"] == sid
            prompt = params["input"][0]["text"]
            fixture = "codex-parallel.json" if sid.endswith("-parallel") else "codex-args.json"
            record(fixture, {"args": args, "cwd": os.getcwd(), "thread": thread, "method": thread_method,
                   "turn": params, "parent_marker": "CODEX_THREAD_ID" in os.environ or "FACTORY_SESSION_ID" in os.environ,
                   "foreign_pult_key": "PULT_TOKEN" in os.environ, "config": os.environ.get("PULT_CONFIG"),
                   "gateway_session": os.environ.get("ORCH_GATEWAY_SESSION_ID"),
                   "gateway_provider": os.environ.get("ORCH_GATEWAY_PROVIDER"),
                   "userprofile": os.environ.get("USERPROFILE"), "home": os.environ.get("HOME"),
                   "ssh_auth_sock": os.environ.get("SSH_AUTH_SOCK"), "pid": os.getpid()})
            event("turn/started", turn={"id": tid})
            emit({"id": ident, "result": {"turn": {"id": tid}}})
            if "block" in prompt:
                blocked("tree" in prompt)
            item("item/completed", "reasoning", "item_0", summary=["Проверяю"], content=["Not a published summary"])
            item("item/started", "commandExecution", "item_1", command="echo", status="inProgress")
            if prompt.startswith("Request approval"):
                decisions = ["acceptForSession", "decline", "cancel"]
                if prompt != "Request approval limited":
                    decisions.insert(0, "accept")
                emit({"id": "request-1", "method": "item/commandExecution/requestApproval", "params": {
                    "itemId": "item_1", "threadId": sid, "turnId": tid, "reason": "Read-only probe",
                    "availableDecisions": decisions}})
                continue
            if prompt == "Request scoped permission":
                emit({"id": "request-1", "method": "item/permissions/requestApproval", "params": {
                    "itemId": "item_1", "threadId": sid, "turnId": tid, "reason": "Access requested",
                    "permissions": {"network": {"enabled": True}, "fileSystem": None}}})
                continue
            item("item/completed", "commandExecution", "item_1", command="echo",
                 aggregatedOutput="private-fake-brain-value", status="completed")
            finish(prompt)
        elif method == "turn/interrupt":
            assert params == {"threadId": sid, "turnId": tid}
            emit({"id": ident, "result": {}})
            event("turn/completed", turn={"id": tid, "status": "interrupted"})
        elif ident == "request-1":
            assert method is None
            record("codex-decision.json", req["result"])
            emit({"method": "serverRequest/resolved", "params": {"threadId": sid, "requestId": ident}})
            finish(prompt)
        else:
            raise AssertionError(method)
elif role in ("claude", "qwen", "factory", "glm-zai"):
    prompt = sys.stdin.read()
    settings = args[args.index("--settings") + 1] if "--settings" in args else ""
    record(role + "-args.json", {"args": args, "prompt": prompt, "settings": settings,
           "settings_readable": bool(settings and Path(settings).is_file()),
           "config": os.environ.get("PULT_CONFIG")})
    if prompt == "block":
        blocked(False)
    if prompt == "fail":
        sys.exit(1)
    if role in ("factory", "glm-zai"):
        def event(kind, **fields):
            emit({"type": kind, "session_id": "native-droid", **fields})
        event("system", subtype="init")
        event("reasoning", text="reasoning")
        event("message", role="assistant", text="Droid answer")
        event("tool_call", id="d-tool", toolName="Read", parameters={"path": "main.py"})
        event("tool_result", id="d-tool", value="private-fake-brain-value", isError=False)
        event("completion", finalText="Droid answer", usage={"input_tokens": 403} if prompt == "Usage probe" else {})
    else:
        def event(kind, **fields):
            emit({"type": kind, "session_id": "native-" + role, **fields})
        def stream(kind, **fields):
            event("stream_event", event={"type": kind, **fields})
        event("system", subtype="init")
        if role == "claude" and prompt == "Report error":
            event("result", subtype="error_during_execution", is_error=True,
                  errors=["", "Claude rejected private-fake-brain-value"])
            sys.exit(1)
        stream("message_start", message={"id": "first"})
        stream("content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": "reasoning"})
        thinking = {"type": "thinking", "thinking": "reasoning"}
        text = {"type": "text", "text": "CLI answer"}
        tool = {"type": "tool_use", "id": "r-tool", "name": "Read", "input": {"path": "main.py"}}
        if role == "claude":
            event("assistant", uuid="a", message={"id": "first", "content": [thinking]})
            stream("content_block_stop", index=0)
        stream("content_block_start", index=1, content_block={"type": "text", "text": ""})
        stream("content_block_delta", index=1, delta={"type": "text_delta", "text": "CLI "})
        stream("content_block_delta", index=1, delta={"type": "text_delta", "text": "answer"})
        if role == "claude" and prompt == "Wait for Stop":
            blocked(False)
        if role == "claude":
            event("assistant", uuid="b", message={"id": "first", "content": [text]})
            stream("content_block_stop", index=1)
            stream("content_block_start", index=2, content_block={**tool, "input": {}})
            event("assistant", uuid="c", message={"id": "first", "content": [tool]})
            stream("content_block_stop", index=2)
            stream("message_stop")
        else:
            event("assistant", message={"id": "first", "content": [thinking, text, tool]})
        event("user", message={"content": [{"type": "tool_result", "tool_use_id": "r-tool",
                                          "content": "private-fake-brain-value"}]})
        if role == "claude":
            stream("message_start", message={"id": "second", "usage": {
                "input_tokens": 200, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 1
            } if prompt == "Usage probe" else {}})
            stream("content_block_start", index=0, content_block={"type": "text", "text": "Last"})
            stream("content_block_delta", index=0, delta={"type": "text_delta", "text": " answer\n"})
            event("assistant", uuid="d", message={"id": "second", "content": [
                {"type": "text", "text": "Last answer\n"}]})
            stream("content_block_stop", index=0)
            stream("content_block_start", index=1, content_block={"type": "text", "text": ""})
            event("assistant", uuid="e", message={"id": "second", "content": [
                {"type": "text", "text": "Full block"}]})
            stream("content_block_stop", index=1)
            stream("content_block_start", index=2, content_block={"type": "text", "text": ""})
            event("assistant", uuid="f", message={"id": "second", "content": [
                {"type": "text", "text": "Final block"}]})
            stream("content_block_stop", index=2)
            stream("message_stop")
        event("result", subtype="success", is_error=False, usage={"input_tokens": 9999} if prompt == "Usage probe" else {},
              result="Final block" if role == "claude" else "CLI answer")
elif role == "kimi":
    assert args == ["acp"]
    sid = "session_native-kimi"
    calls = []
    options = [
        {"type": "select", "id": "mode", "currentValue": "default",
         "options": [{"value": "default"}, {"value": "plan"}, {"value": "auto"}]},
        {"type": "select", "id": "model", "currentValue": "other",
         "options": [{"value": "other"}, {"value": "kimi-code/k3.1-pro"}]},
    ]
    options.append({"type": "select", "id": "thinking", "currentValue": "high",
                    "options": [{"value": "low"}, {"value": "high"}, {"value": "max"}]})
    for line in sys.stdin:
        req = json.loads(line)
        method, params = req["method"], req["params"]
        calls.append(method)
        if method == "initialize":
            result = {"protocolVersion": 1, "agentCapabilities": {
                "loadSession": True, "sessionCapabilities": {"resume": {}}}}
        elif method in ("session/new", "session/resume"):
            if method == "session/resume":
                assert params["sessionId"] == sid
            result = {"sessionId": sid, "configOptions": options}
        elif method == "session/set_config_option":
            option = next(o for o in options if o["id"] == params["configId"])
            option["currentValue"] = params["value"]
            result = {"configOptions": options}
        elif method == "session/prompt":
            assert params["sessionId"] == sid
            record("kimi-args.json", {"calls": calls, "options": options,
                   "prompt": params["prompt"][0]["text"], "config": os.environ.get("PULT_CONFIG")})
            if params["prompt"][0]["text"] == "block":
                blocked(False)
            for update in (
                {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Kimi answer"}},
                {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "reasoning"}},
                {"sessionUpdate": "tool_call", "toolCallId": "k-tool", "title": "Read",
                 "status": "completed", "rawOutput": "private-fake-brain-value"},
            ):
                emit({"jsonrpc": "2.0", "method": "session/update",
                      "params": {"sessionId": sid, "update": update}})
            if params["prompt"][0]["text"] == "Usage probe":
                emit({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid,
                      "update": {"sessionUpdate": "usage_update", "size": 100000, "used": 404}}})
            result = {"stopReason": "end_turn"}
        else:
            raise AssertionError(method)
        emit({"jsonrpc": "2.0", "id": req["id"], "result": result})
else:
    assert args in (["acp"], ["acp", "--dangerously-skip-permissions"])
    record("acp-pid.json", {"pid": os.getpid(), "argv": args})
    sid = "session-fake-acp"
    mode = "default"
    prompt_id = None
    scenario = ""
    permission_fixtures = json.loads((root / "agy-permissions.json").read_text(encoding="utf-8"))
    settings = {"sessionId": sid,
                "modes": {"currentModeId": "default", "availableModes": [{"id": v} for v in ("default", "auto", "accept-edits", "plan")]},
                "models": {"currentModelId": "gemini-4-neon-low",
                           "availableModels": [{"modelId": model} for model in (
                               "gemini-4-neon-low", "gemini-4-neon-high", "gemini-4-neon-xhigh",
                               "gemini-pro-orchestrator-neon", "gemini-pro-orchestrator",
                               "gemini-pro-orchestrator-argon", "claude-opus-5-5-high", "claude-sonnet-5-5-high")]}}
    def update(session_update, **fields):
        emit({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": session_update, **fields}}})
    def reply(ident, result):
        emit({"jsonrpc": "2.0", "id": ident, "result": result})
    def complete(reason):
        reply(prompt_id, {"stopReason": reason, "usage": {"inputTokens": 405} if prompt == "Usage probe" else {}})
    for line in sys.stdin:
        req = json.loads(line)
        ident, method = req.get("id"), req.get("method")
        if method == "initialize":
            reply(ident, {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}})
        elif method in ("session/new", "session/load"):
            if method == "session/load":
                assert req["params"]["sessionId"] == sid
                record("acp-load.json", {"id": sid})
                record("acp-load-cwd.json", {"cwd": req["params"]["cwd"]})
            reply(ident, settings)
        elif method == "session/set_mode":
            mode = req["params"]["modeId"]
            reply(ident, None)
        elif method == "session/set_model":
            model = req["params"]["modelId"]
            settings["models"]["currentModelId"] = model
            record("acp-model.json", {"model": model})
            reply(ident, None)
        elif method == "session/prompt":
            prompt_id = ident
            prompt = req["params"]["prompt"][0]["text"]
            record("acp-prompt.json", {"mode": mode, "prompt": prompt})
            scenario = prompt if prompt in permission_fixtures or prompt in (
                "empty timeout", "empty rejection", "empty rejection cancelled", "empty tool failure",
                "partial timeout", "partial rejection",
            ) else ""
            update("agent_thought_chunk", content={"type": "text", "text": "Думаю. "})
            if not scenario:
                update("agent_message_chunk", content={"type": "text", "text": "Часть ответа. private-fake-"})
                update("agent_message_chunk", content={"type": "text", "text": "pult-value sk-example_fake_"})
                update("agent_message_chunk", content={"type": "text", "text": "secret_123456789. Готово."})
            elif scenario.startswith("partial "):
                update("agent_message_chunk", content={"type": "text", "text": "Частичный ответ."})
            if (scenario in permission_fixtures or scenario in ("empty timeout", "empty rejection",
                    "partial timeout", "partial rejection") or "permission" in prompt or "cancel" in prompt):
                tool = {"toolCallId": "call-1", "kind": "edit", "title": "Edit",
                        "rawInput": {"path": "main.py", "credential": "private-fake-brain-value"}}
                options = [{"optionId": "yes", "kind": "allow_once", "name": "Разрешить раз"},
                           {"optionId": "no", "kind": "reject_once", "name": "Отклонить"},
                           {"optionId": "always", "kind": "allow_always", "name": "Always"}]
                if scenario in permission_fixtures:
                    tool.update(permission_fixtures[scenario])
                    options = [{"optionId": "allow_once", "kind": "allow_once", "name": "Allow"},
                               {"optionId": "reject_once", "kind": "reject_once", "name": "Deny"}]
                emit({"jsonrpc": "2.0", "id": "request-1", "method": "session/request_permission", "params": {
                    "sessionId": sid, "toolCall": tool, "options": options}})
            else:
                if scenario == "empty tool failure":
                    update("tool_call", toolCallId="broken", status="failed",
                           title="Broken private-fake-brain-value")
                complete("end_turn")
        elif method == "session/cancel":
            assert req["params"]["sessionId"] == sid
            record("acp-cancel.json", {"seen": True})
            complete("cancelled")
        elif ident == "request-1":
            outcome = req["result"]["outcome"]
            record("acp-decision.json", {"mode": mode, **outcome})
            update("tool_call", toolCallId="call-1", status="completed", title="Edit", rawOutput=outcome)
            if scenario.startswith("MCP "):
                update("agent_message_chunk", content={"type": "text", "text": "MCP answer"})
            complete("cancelled" if scenario == "empty rejection cancelled" else "end_turn")
'''


QUOTA_PROVIDERS = ("codex", "claude", "google", "factory", "kimi", "zai")


def quota_record(provider):
    return {"provider": provider, "status": "unknown", "windows": []}


def quota_window(ident, label, used, minutes=None):
    return {"id": ident, "label": label, "used_pct": used, "remaining_pct": 100 - used,
            "window_minutes": minutes}


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def wait_for(condition, timeout=7):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = condition()
        if value:
            return value
        time.sleep(.025)
    raise AssertionError("Condition was not reached before timeout")


class GatewayTests(unittest.TestCase):
    def test_data_directory_from_environment_and_health_contract(self):
        app = self.server.app
        health = self.api("GET", "/api/health", auth=False)[1]
        self.assertEqual(health["data_dir"], str(self.data_dir))
        self.assertEqual(set(health["capabilities"]), {"design_mode", "worktree", "settings", "chat_layout"})
        self.assertTrue({"ok", "service", "version", "pid", "active_sessions", "epoch", "host_id", "design_mode"} <= health.keys())
        separate = self.root / "separate"
        separate.mkdir()
        (separate / "hosts.json").write_text('{"peer":{"url":"http://127.0.0.1:12","token":"fake-remote"}}')
        env = {**self.env, "ORCH_DATA_DIR": str(separate), "ORCH_HOST_ID": "separate"}
        with patch("gateway.server.clean_droid_settings"), GatewayServer(
                0, locks_dir=self.lock_dir, local=self.local, environ=env, home=self.root,
                command=self.command, quota_factory=self.quota_factory) as other:
            self.assertEqual(other.app.health()["data_dir"], str(separate))
            self.assertEqual(other.app.health()["host_id"], "separate")
            self.assertEqual(set(other.app.remote_hosts), {"peer"})
            self.assertNotEqual(other.app.token, app.token)
            self.assertTrue(all((separate / name).exists() for name in
                                ("state.db", "gateway.lock", "orch-gateway.token", "uploads")))
            from gateway import __main__ as cli
            with patch.dict(os.environ, ORCH_DATA_DIR=str(separate)), patch.object(cli, "GatewayServer") as server:
                for args, want in (([], separate), (["--data-dir", str(self.data_dir)], self.data_dir)):
                    self.assertEqual(cli.main(["serve", "--port", "0", *args]), 0)
                    self.assertEqual(cli.data_directory(server.call_args.args[1]), want)

    def test_settings_and_layout_emit_global_events(self):
        conn, stream = self.conn("GET", "/api/events")
        with closing(conn), stream:
            snap = self.receive(stream)["payload"]
            self.assertEqual(snap["settings"], {"auto_compact_tokens": 0})
            self.assertEqual(snap["chat_layout"]["revision"], 0)
            settings = self.api("PATCH", "/api/settings", {"auto_compact_tokens": 100000})[1]
            event = self.receive(stream)
            self.assertEqual((event["type"], event["payload"]), ("settings_updated", settings))
            layout = self.api("POST", "/api/chat-groups", {"title": "Work"})[1]
            event = self.receive(stream)
            self.assertEqual((event["type"], event["payload"]), ("chat_layout", layout))
        self.stop_server()
        self.start_server()
        self.assertEqual(self.detail("/api/settings"), settings)

    def test_first_message_titles_backfill_and_manual_rename(self):
        manager = self.server.app.manager
        title = "Разбор настройки шлюза"
        manager.title_generator = Mock(return_value=title)
        route = self.create(title="Черновик первого запроса")
        self.send(route, "Проверить параметры в каталоге")
        wait_for(lambda: self.detail(route)["session"]["title_source"] == "generated")
        self.assertEqual(self.detail(route)["session"]["title"], title)
        self.assertEqual(manager.title_generator.call_count, 1)
        self.status(route, "idle")
        other = self.create()
        sid = other.rsplit("/", 1)[-1]
        with manager.store.transaction():
            manager.store.message(sid, "user", "Прежний запрос о заголовках")
        self.api("PATCH", route, {"title": "Выбранное название"})
        manager.start_title_backfill(delay=0)
        wait_for(lambda: self.detail(other)["session"]["title"] == title)
        self.assertEqual(self.detail(route)["session"]["title"], "Выбранное название")

    def test_sleep_rejects_per_turn_clients(self):
        for provider in ("codex", "kimi", "claude"):
            route = self.create(provider)
            result, body, _ = self.api("POST", route + "/sleep")
            self.assertEqual(result, 409, body)
            self.assertIn("ACP", body["error"])
            self.assertEqual(self.detail(route)["session"]["sleeping"], 0)

    def test_archive_trash_and_snapshot_group_worktrees_by_project_root(self):
        store = self.server.app.store
        sid = self.create().rsplit("/", 1)[-1]
        with store.transaction():
            store.db.execute("UPDATE sessions SET cwd=?,worktree_repo_root=? WHERE id=?",
                             (str(self.root / "checkout"), str(self.work), sid))
            store.patch(sid, {"archived": 1})
        suffix = "/api/sessions?" + urlencode({"cwd": str(self.work)})
        for name in ("archived", "deleted"):
            if name == "deleted":
                self.api("POST", "/api/sessions/" + sid + "/trash")
            with store.changed:
                snap = store.global_snapshot()["payload"]
            self.assertEqual(snap[name + "_by_cwd"], {str(self.work): 1})
            self.assertEqual(snap[name + "_count"], self.detail(suffix)[name + "_count"])

    def test_nested_handoff_and_live_peer_in_project_subfolder(self):
        sub = self.work / "sub"
        sub.mkdir()
        parent = self.create().rsplit("/", 1)[-1]
        child = self.create(parent_session_id=parent, link_kind="peer", cwd=str(sub)).rsplit("/", 1)[-1]
        code, handoff, _ = self.api("POST", "/api/sessions/" + child + "/handoff", {"provider": "claude"})
        self.assertEqual(code, 201)
        leaf = handoff["session"]["id"]
        self.peer_links.write_text(json.dumps({"event": "start", "run_id": "pr_subdir_live", "child_provider": "codex",
            "parent_gateway_id": leaf, "parent_provider": "claude", "mode": "task", "cwd": str(sub),
            "pid": os.getpid(), "started_at": iso(time.time())}) + "\n", encoding="utf-8")
        query = "?" + urlencode({"cwd": str(self.work)})
        page = self.detail("/api/sessions" + query)
        parents = {row["id"]: row["parent_gateway_id"] for row in page["sessions"]}
        self.assertEqual((parents[leaf], parents[child]), (child, parent))
        for page in (page, self.detail("/api/history" + query)):
            self.assertTrue(any(r["run_id"] == "pr_subdir_live" and r["pid"] == os.getpid()
                                for r in page["active_peer_runs"]))

    def test_design_origin_is_explicit_and_rejects_non_http_and_ambiguous_urls(self):
        for url in ("file:///C:/tmp/a.html", "chrome://settings", "javascript:alert(1)",
                    "http://localhost\\@example.test", "http://password@localhost"):
            self.assertEqual(self.api("POST", "/api/design/start", {"url": url})[0], 400, url)
        for url in ("http://localhost.example.test", "http://127.0.0.2", "https://localhost"):
            self.assertEqual(self.api("POST", "/api/design/start", {"url": url})[0], 403, url)
        self.assertEqual(self.api("POST", "/api/design/start", {"url": "http://[::1]",
                                                              "viewport": {"width": True}})[0], 400)
        self.assertEqual(self.api("GET", "/api/design/status", auth=False)[0], 401)
        self.assertEqual(self.api("GET", "/api/design/status", headers={"X-Pult": "1"})[0], 403)

    def test_design_cdp_capture_redaction_stream_png_and_profile_cleanup(self):
        url = f"http://localhost:3100/view?token={ENV_SECRET}#private"
        bbox = {"x": 12, "y": 24, "width": 40, "height": 20}
        with MockChrome() as chrome, patch("gateway.design_mode.browser_binary", return_value=sys.executable), \
                patch("gateway.design_mode.subprocess.Popen", side_effect=chrome.spawn):
            chrome.payload = {"url": url, "viewport": {"width": 800, "height": 600, "dpr": 1},
                              "selector": "#" + FILE_SECRET, "tag": "button", "classes": [FILE_SECRET],
                              "test_id": ENV_SECRET, "component": "CouponButton", "text_snippet": "Открыть",
                              "styles": {"font-family": REGEX_SECRET}, "bbox": bbox, "unsafe": False,
                              "pixels": "Открыть", "value": "never copy form data"}
            stream, response = self.conn("GET", "/api/events", headers={"Accept": "text/event-stream"})
            with closing(stream), response:
                snapshot = self.receive(response)
                code, status, _ = self.api("POST", "/api/design/start",
                                            {"url": url, "viewport": {"width": 800, "height": 600}})
                self.assertEqual(code, 200, status)
                self.assertTrue(status["running"])
                self.assertEqual(status["url"], "http://localhost:3100/view")
                self.assertEqual(status["origin"], "http://localhost:3100")
                self.assertTrue(chrome.profile.is_dir())
                self.assertIn("--remote-debugging-port=0", chrome.args)
                self.assertIn("--remote-debugging-address=127.0.0.1", chrome.args)
                chrome.clicks.set()
                event = self.receive(response)
                self.assertEqual(event["type"], "design_captured")
            element = event["payload"]["element"]
            self.assertEqual(element["schema"], "element/v1")
            self.assertEqual(element["bbox"], bbox)
            self.assertEqual(element["component"], "CouponButton")
            self.assertIn("[REDACTED]", element["styles"]["font-family"])
            self.assertIn("[REDACTED]", element["dom_snippet"])
            for secret in (FILE_SECRET, ENV_SECRET, REGEX_SECRET, "never copy form data"):
                self.assertNotIn(secret, json.dumps(element))
            self.assertEqual(self.detail("/api/design/status")["last_capture"], element)
            png_path = element["artifact_url"]
            self.assertEqual(self.api("GET", png_path, auth=False)[0], 401)
            conn, png = self.conn("GET", png_path)
            with closing(conn), png:
                self.assertEqual(png.getheader("Content-Type"), "image/png")
                self.assertEqual(png.read(), DESIGN_PNG)
            preview = self.api("GET", png_path, headers={"Accept": "application/json"})[1]
            self.assertEqual(base64.b64decode(preview["base64"]), DESIGN_PNG)
            read = next(msg for msg in chrome.messages if msg["method"] == "Runtime.evaluate")
            self.assertEqual(read["params"]["uniqueContextId"], "isolated")
            self.assertEqual(next(msg["params"]["executionContextName"] for msg in chrome.messages
                                  if msg["method"] == "Runtime.addBinding"), "OrchestraDesign")
            shot = next(msg for msg in chrome.messages if msg["method"] == "Page.captureScreenshot")
            self.assertEqual(shot["params"]["clip"], {**bbox, "scale": 1})
            # The remote relay uses the same authenticated stream without the local SSE Accept.
            self.create()
            relay, response = self.conn("GET", "/api/events",
                                        headers={"Last-Event-ID": str(snapshot["event_id"])})
            with closing(relay), response:
                self.assertEqual(self.receive(response)["type"], "snapshot")
                self.assertEqual(self.receive(response)["type"], "session_updated")
            self.assertFalse(self.api("POST", "/api/design/stop")[1]["running"])
            self.assertFalse(chrome.profile.exists())

    def test_design_shutdown_cleans_profile_and_private_capture_has_no_png(self):
        url = "https://design.example.test:444/page"
        self.env["ORCH_DESIGN_ALLOWED_ORIGINS"] = "https://design.example.test:444"
        with MockChrome() as chrome, patch("gateway.design_mode.browser_binary", return_value=sys.executable), \
                patch("gateway.design_mode.subprocess.Popen", side_effect=chrome.spawn):
            chrome.payload = {"url": url, "viewport": {"width": 800, "height": 600, "dpr": 1},
                              "selector": "#panel", "tag": "div", "classes": [], "test_id": "",
                              "text_snippet": f"Key {REGEX_SECRET}", "styles": {}, "unsafe": True,
                              "pixels": REGEX_SECRET, "bbox": {"x": 0, "y": 0, "width": 100, "height": 40}}
            app = self.server.app
            design = app.manager.design
            design.extra = {"https://design.example.test:444"}
            for tag in ("input", "textarea", "select", "iframe"):
                with self.assertRaises(ValueError):
                    design.element({**chrome.payload, "tag": tag})
            conn, response = self.conn("GET", "/api/events", headers={"Accept": "text/event-stream"})
            with closing(conn), response:
                self.receive(response)
                self.assertEqual(self.api("POST", "/api/design/start", {"url": url})[0], 200)
                chrome.clicks.set()
                element = self.receive(response)["payload"]["element"]
                self.assertIsNone(element["artifact_id"])
                self.assertEqual(element["text_snippet"], "Key [REDACTED]")
                self.assertFalse(any(msg["method"] == "Page.captureScreenshot" for msg in chrome.messages))
            self.stop_server()
            self.assertFalse(chrome.profile.exists())

    def test_final_messages_normalize_unconfirmed_tool_outcomes(self):
        from gateway.process import ClientError

        started = threading.Event()

        def fake(command, env, session, turn, prompt):
            turn.emit_delta("text_delta", "Fixture answer")
            turn.emit_tool("bg", "Background", "in_progress", {"run_in_background": True}, "started")
            turn.emit_tool("pending", "Waiting", "pending", None, None)
            turn.emit_tool("done", "Finished", "completed", None, "result")
            turn.emit_tool("failed", "Failed", "failed", None, "error detail")
            if "cancelled" in prompt:
                started.set()
                turn.cancelled.wait(5)
            if "failure" in prompt:
                raise ClientError("fixture failure")

        with patch.dict("gateway.manager.PRINT_CLIENTS", {"codex": fake}):
            for prompt, status, reason in (
                ("finish normally", "idle", "end_turn"),
                ("failure", "error", "error"),
                ("cancelled", "stopped", "cancelled"),
            ):
                with self.subTest(reason=reason):
                    route = self.create()
                    self.assertEqual(self.send(route, prompt, reason)[0], 202)
                    if reason == "cancelled":
                        self.assertTrue(started.wait(3))
                        self.assertEqual(self.api("POST", route + "/interrupt")[0], 200)
                    detail = self.status(route, status)
                    tools = detail["messages"][-1]["tools"]
                    self.assertEqual([tool["status"] for tool in tools],
                                     ["incomplete", "incomplete", "completed", "failed"])
                    self.assertEqual(json.loads(tools[0]["input"]), {"run_in_background": True})
                    self.assertEqual([tool["output"] for tool in tools],
                                     ["started", "", "result", "error detail"])
                    events = self.events(route)
                    issued = [event["payload"]["status"] for event in events if event["type"] == "tool_call"]
                    self.assertEqual(issued, ["in_progress", "pending", "completed", "failed"])
                    terminal = [event for event in events if event["type"] == "turn_done"]
                    self.assertEqual([event["payload"]["stop_reason"] for event in terminal], [reason])

    def test_codex_cyber_refusal_repeats_the_request_in_a_linked_kimi_chat(self):
        (self.root / "kimi-thinking").write_text("", encoding="utf-8")
        config = self.root / ".kimi-code/config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('[models."kimi-code/k3.1-pro"]\nsupport_efforts = ["low", "high", "max"]\n', encoding="utf-8")
        route = self.create(task_key="INF-118", title="Разбор Rangers.exe")
        self.assertEqual(self.send(route, "Earlier context")[0], 202)
        self.status(route, "idle")
        request = "Cyber refusal: разбери функцию " + REGEX_SECRET
        attachments = [{"type": "file", "path": "notes.txt", "selection": "фрагмент"}]
        self.assertEqual(self.send(route, request, "refused", attachments=attachments)[0], 202)
        fallback = wait_for(lambda: [e["payload"] for e in self.events(route) if e["type"] == "refusal_fallback"])
        kimi = wait_for(lambda: self.fixture("kimi-args.json"))
        source = self.status(route, "error")
        source_id = source["session"]["id"]
        self.assertEqual(len(fallback), 1)
        target_id = fallback[0]["session_id"]
        self.assertEqual((fallback[0]["provider"], fallback[0]["model"], fallback[0]["effort"], fallback[0]["category"]),
                         ("kimi", "kimi-code/k3.1-pro", "max", "cyberPolicy"))
        self.assertEqual([m["role"] for m in source["messages"][-3:]], ["user", "system", "system"])
        self.assertIn("Request blocked (cyberPolicy)", source["messages"][-2]["text"])
        self.assertEqual(source["messages"][-1]["text"], fallback[0]["message"])
        self.assertIn("повторён в Kimi", fallback[0]["message"])
        # Reopening the chat restores the notice; the request went on, so the error needs no attention.
        self.assertEqual(source["refusal_fallback"], fallback[0])
        self.assertTrue(source["session"]["attention_dismissed_at"])
        self.assertEqual(source["session"]["attention_dismissed_event_id"], source["session"]["last_event_id"])

        result = self.status("/api/sessions/" + target_id, "idle")
        target = result["session"]
        self.assertEqual((target["provider"], target["model"], target["effort"], target["mode"]),
                         ("kimi", "kimi-code/k3.1-pro", "max", "default"))
        self.assertEqual((target["parent_session_id"], target["link_kind"], target["task_key"], target["title"]),
                         (source_id, "handoff", "INF-118", "Разбор Rangers.exe"))
        self.assertEqual(target["parent_native_key"], "codex:" + NATIVE)
        self.assertEqual([m["role"] for m in result["messages"]], ["system", "user", "assistant"])
        self.assertNotIn("cyberPolicy", result["messages"][0]["text"])
        self.assertIn("Earlier context", result["messages"][0]["text"])
        self.assertEqual(result["messages"][2]["text"], "Kimi answer")
        prompt = kimi["prompt"]
        self.assertTrue(prompt.startswith("Контекст предыдущей сессии:\nЗапрос перенесён из чата Codex."))
        self.assertNotIn("cyberPolicy", prompt)
        self.assertNotIn("фильтр", prompt)
        self.assertIn("Earlier context", prompt)
        # The repeated request is the original one, not the redacted copy stored in the chat.
        self.assertTrue(prompt.endswith("Текущий запрос:\n" + request + "\n\nПриложенный контекст:\nnotes.txt\nфрагмент"))
        self.assertNotIn("Cyber refusal", prompt.split("Текущий запрос:")[0])
        self.assertIn("max", [option["currentValue"] for option in kimi["options"]])
        listed = {row["id"] for row in self.api("GET", "/api/sessions")[1]["sessions"]}
        self.assertEqual(listed, {source_id, target_id})

        # A second refusal in the same chat: verdicts of earlier turns stay out of Kimi's request.
        (self.root / "kimi-args.json").unlink()
        self.assertEqual(self.send(route, "Cyber refusal again", "refused-2")[0], 202)
        second = wait_for(lambda: [e["payload"] for e in self.events(route) if e["type"] == "refusal_fallback"][1:])
        again = wait_for(lambda: self.fixture("kimi-args.json"))["prompt"]
        self.assertIn("Earlier context", again)
        self.assertNotIn("cyberPolicy", again)
        self.assertNotIn("фильтр", again)
        self.assertNotIn("Request blocked", again)
        second_id = second[0]["session_id"]
        self.status("/api/sessions/" + second_id, "idle")
        # The notice survives a deleted Kimi chat, without a dead link.
        self.assertEqual(self.api("DELETE", "/api/sessions/" + second_id)[0], 200)
        restored = self.detail(route)["refusal_fallback"]
        self.assertNotIn("session_id", restored)
        self.assertTrue(restored["target_removed"])

    def test_codex_refusal_is_not_rerouted_for_other_filters(self):
        route = self.create()
        self.assertEqual(self.send(route, "Bio refusal")[0], 202)
        detail = self.status(route, "error")
        self.assertIn("Request blocked (bioPolicy)", detail["messages"][-1]["text"])
        self.assertFalse([e for e in self.events(route) if e["type"] == "refusal_fallback"])
        self.assertIsNone(detail["refusal_fallback"])
        self.assertEqual(len(self.api("GET", "/api/sessions")[1]["sessions"]), 1)

    def busy_kimi(self):
        locks = self.root / ".kimi-code/locks/sessions"
        locks.mkdir(parents=True, exist_ok=True)
        lock = locks / "native.lock"
        lock.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        return lock

    def test_codex_refusal_waits_in_the_kimi_queue_while_kimi_is_busy(self):
        lock = self.busy_kimi()
        route = self.create()
        request = "Cyber refusal: queued " + REGEX_SECRET
        with patch("gateway.manager.REROUTE_POLL", 0.05):
            self.assertEqual(self.send(route, request)[0], 202)
            fallback = wait_for(lambda: [e["payload"] for e in self.events(route) if e["type"] == "refusal_fallback"])
            target_route = "/api/sessions/" + fallback[0]["session_id"]
            self.assertTrue(fallback[0]["queued"])
            self.assertIn("сейчас занят: Активна нативная сессия Kimi", fallback[0]["message"])
            self.assertIn("ждёт в очереди связанного чата", fallback[0]["message"])
            source = self.status(route, "error")
            self.assertEqual(source["refusal_fallback"], fallback[0])
            self.assertTrue(source["session"]["attention_dismissed_at"])
            waiting = self.detail(target_route)
            self.assertEqual(waiting["session"]["status"], "idle")
            self.assertEqual(len(waiting["queued_messages"]), 1)
            self.assertNotIn(REGEX_SECRET, waiting["queued_messages"][0]["text"])
            time.sleep(.3)
            self.assertIsNone(self.fixture("kimi-args.json"))

            lock.unlink()
            kimi = wait_for(lambda: self.fixture("kimi-args.json"))
            result = self.status(target_route, "idle")
        self.assertEqual(result["queued_messages"], [])
        self.assertEqual([m["role"] for m in result["messages"]], ["system", "user", "assistant"])
        # Kimi receives the exact redacted payload visible in the queue (consistent with manual send and restart).
        self.assertNotIn(REGEX_SECRET, kimi["prompt"])
        self.assertTrue(kimi["prompt"].endswith("Текущий запрос:\n" + waiting["queued_messages"][0]["text"]))

    def test_queued_reroute_can_be_deleted_via_http_and_never_starts(self):
        lock = self.busy_kimi()
        route = self.create()
        with patch("gateway.manager.REROUTE_POLL", 0.05):
            self.assertEqual(self.send(route, "Cyber refusal: cancel me")[0], 202)
            fallback = wait_for(lambda: [e["payload"] for e in self.events(route) if e["type"] == "refusal_fallback"])
            target_route = "/api/sessions/" + fallback[0]["session_id"]
            queue_id = self.detail(target_route)["queued_messages"][0]["id"]
            self.assertTrue(queue_id.startswith("q_reroute_t_"))
            status, body, _ = self.api("DELETE", f"{target_route}/queue/{queue_id}")
            self.assertEqual(status, 200)
            self.assertEqual(body["queue"], [])
            lock.unlink()
            time.sleep(.25)
            self.assertIsNone(self.fixture("kimi-args.json"))
        self.assertEqual(self.detail(target_route)["queued_messages"], [])

    def test_queued_reroute_send_now_via_http_starts_once(self):
        lock = self.busy_kimi()
        route = self.create()
        starts = []
        orig_start = self.server.app.manager._start

        def count_start(session_id, *args, **kwargs):
            result = orig_start(session_id, *args, **kwargs)
            if session_id == target_id and result[0] == 202:
                starts.append(session_id)
            return result

        with patch("gateway.manager.REROUTE_POLL", 0.05):
            self.assertEqual(self.send(route, "Cyber refusal: send now")[0], 202)
            fallback = wait_for(lambda: [e["payload"] for e in self.events(route) if e["type"] == "refusal_fallback"])
            target_id = fallback[0]["session_id"]
            target_route = "/api/sessions/" + target_id
            queue_id = self.detail(target_route)["queued_messages"][0]["id"]
            with patch.object(self.server.app.manager, "_start", count_start):
                lock.unlink()
                status, _, _ = self.api("POST", f"{target_route}/queue/{queue_id}/send-now", {})
                self.assertIn(status, (202, 409))
                kimi = wait_for(lambda: self.fixture("kimi-args.json"))
                self.status(target_route, "idle")
                time.sleep(.2)
        self.assertEqual(len(starts), 1)
        self.assertTrue(kimi["prompt"].endswith("Текущий запрос:\nCyber refusal: send now"))

    def test_queued_reroute_timeout_hands_over_to_manual_and_preserves_context(self):
        lock = self.busy_kimi()
        route = self.create()
        with patch("gateway.manager.REROUTE_POLL", 0.02), patch("gateway.manager.REROUTE_WAIT", 0.05):
            self.assertEqual(self.send(route, "Cyber refusal after work")[0], 202)
            fallback = wait_for(lambda: [e["payload"] for e in self.events(route) if e["type"] == "refusal_fallback"])
            target_route = "/api/sessions/" + fallback[0]["session_id"]
            notice = wait_for(lambda: [e["payload"] for e in self.events(target_route) if e["type"] == "notice"])
        self.assertIn("не освободился", notice[0]["message"])
        queued = self.detail(target_route)["queued_messages"]
        self.assertEqual(len(queued), 1)
        manual_id = queued[0]["id"]
        self.assertFalse(manual_id.startswith("q_reroute_"))
        # Restarting after timeout must not re-arm automatic delivery.
        self.stop_server()
        lock.unlink()
        with patch("gateway.manager.REROUTE_POLL", 0.05):
            self.start_server()
            time.sleep(.2)
            self.assertIsNone(self.fixture("kimi-args.json"))
            # Manual send-now works and still receives Codex's handoff context (not the timeout notice).
            self.assertEqual(self.api("POST", f"{target_route}/queue/{manual_id}/send-now", {})[0], 202)
            prompt = wait_for(lambda: self.fixture("kimi-args.json"))["prompt"]
            self.status(target_route, "idle")
        self.assertIn("Запрос перенесён из чата Codex.", prompt)
        self.assertIn("python patch.py", prompt)
        self.assertIn("Изменил patch.py", prompt)
        self.assertNotIn("не освободился", prompt)

    def test_queued_reroute_non_409_error_notifies_and_hands_over_to_manual(self):
        lock = self.busy_kimi()
        route = self.create()
        manager = self.server.app.manager
        orig_command = manager.catalog.command

        def missing_kimi(provider):
            return None if provider == "kimi" else orig_command(provider)

        with patch("gateway.manager.REROUTE_POLL", 0.05):
            self.assertEqual(self.send(route, "Cyber refusal: cli gone")[0], 202)
            fallback = wait_for(lambda: [e["payload"] for e in self.events(route) if e["type"] == "refusal_fallback"])
            target_route = "/api/sessions/" + fallback[0]["session_id"]
            with patch.object(manager.catalog, "command", missing_kimi):
                lock.unlink()
                notice = wait_for(lambda: [e["payload"] for e in self.events(target_route) if e["type"] == "notice"])
        self.assertIn("Автозапуск в Kimi остановлен", notice[0]["message"])
        self.assertIn("CLI провайдера недоступен", notice[0]["message"])
        queued = self.detail(target_route)["queued_messages"]
        self.assertEqual(len(queued), 1)
        manual_id = queued[0]["id"]
        self.assertFalse(manual_id.startswith("q_reroute_"))
        self.assertEqual(self.api("POST", f"{target_route}/queue/{manual_id}/send-now", {})[0], 202)
        prompt = wait_for(lambda: self.fixture("kimi-args.json"))["prompt"]
        self.status(target_route, "idle")
        self.assertIn("Запрос перенесён из чата Codex.", prompt)
        self.assertNotIn("Автозапуск в Kimi остановлен", prompt)

    def test_kimi_busy_at_start_queues_the_request(self):
        route = self.create()
        manager = self.server.app.manager
        checks = []

        def busy(client):
            checks.append(client)
            return "" if len(checks) == 1 else "Провайдер занят активным ходом."

        with patch.object(manager.catalog, "busy_reason", busy):
            self.assertEqual(self.send(route, "Cyber refusal")[0], 202)
            fallback = wait_for(lambda: [e["payload"] for e in self.events(route) if e["type"] == "refusal_fallback"])
        self.assertEqual(checks[:2], ["kimi", "kimi"])
        self.assertTrue(fallback[0]["queued"])
        self.assertIn("сейчас занят: Провайдер занят активным ходом", fallback[0]["message"])
        target = self.detail("/api/sessions/" + fallback[0]["session_id"])
        self.assertEqual(len(target["queued_messages"]), 1)
        self.assertIsNone(self.fixture("kimi-args.json"))

    def test_queued_reroute_survives_a_gateway_restart(self):
        lock = self.busy_kimi()
        route = self.create()
        with patch("gateway.manager.REROUTE_POLL", 0.05):
            self.assertEqual(self.send(route, "Cyber refusal: after restart")[0], 202)
            fallback = wait_for(lambda: [e["payload"] for e in self.events(route) if e["type"] == "refusal_fallback"])
            self.stop_server()
            lock.unlink()
            self.start_server()
            kimi = wait_for(lambda: self.fixture("kimi-args.json"))
            result = self.status("/api/sessions/" + fallback[0]["session_id"], "idle")
        self.assertEqual(result["queued_messages"], [])
        self.assertTrue(kimi["prompt"].endswith("Текущий запрос:\nCyber refusal: after restart"))

    def test_codex_refusal_leaves_no_empty_kimi_chat_when_kimi_fails_to_start(self):
        route = self.create()
        manager = self.server.app.manager
        command, calls, registered = manager.catalog.command, [], []
        reroute = manager.reroute_refusal

        def flaky(provider):
            if provider == "kimi":
                calls.append(provider)
                if len(calls) > 1:
                    return None
            return command(provider)

        def spy(source, turn, refused):
            registered.append(manager.turns.get(source["id"]) is turn)
            return reroute(source, turn, refused)

        with patch.object(manager.catalog, "command", flaky), patch.object(manager, "reroute_refusal", spy):
            self.assertEqual(self.send(route, "Cyber refusal")[0], 202)
            fallback = wait_for(lambda: [e["payload"] for e in self.events(route) if e["type"] == "refusal_fallback"])
        detail = self.status(route, "error")
        # Delete, immediate send and shutdown see the refused turn until its reroute ends.
        self.assertEqual(registered, [True])
        self.assertNotIn(detail["session"]["id"], manager.turns)
        self.assertNotIn("session_id", fallback[0])
        self.assertIn("не выполнен: CLI провайдера недоступен", fallback[0]["message"])
        self.assertEqual(detail["session"]["attention_dismissed_at"], "")
        self.assertEqual([row["id"] for row in self.api("GET", "/api/sessions")[1]["sessions"]], [detail["session"]["id"]])
        self.assertIsNone(self.fixture("kimi-args.json"))

    def test_reroute_passes_on_what_codex_did_before_the_refusal(self):
        route = self.create()
        self.assertEqual(self.send(route, "Cyber refusal after work")[0], 202)
        wait_for(lambda: [e for e in self.events(route) if e["type"] == "refusal_fallback"])
        prompt = wait_for(lambda: self.fixture("kimi-args.json"))["prompt"]
        self.assertIn("Codex успел в этом ходе до остановки", prompt)
        self.assertRegex(prompt, r"\n- command_execution \(completed\): python patch\.py\n")
        self.assertRegex(prompt, r"\n- command_execution \(incomplete\): python check\.py\n")
        self.assertIn("Частичный ответ:\nИзменил patch.py", prompt)
        self.assertNotIn("cyberPolicy", prompt)
        self.assertNotIn("patched", prompt)

    def test_refused_turn_cancelled_during_reroute_is_not_rerouted(self):
        route = self.create()
        sid = route.split("/")[-1]
        manager = self.server.app.manager

        def busy(client):
            # Delete, immediate send or shutdown arrives between the two checks of the reroute.
            manager.turns[sid].cancelled.set()
            return ""

        with patch.object(manager.catalog, "busy_reason", busy):
            self.assertEqual(self.send(route, "Cyber refusal")[0], 202)
            wait_for(lambda: self.detail(route)["session"]["status"] == "error" and sid not in manager.turns)
        self.assertFalse([e for e in self.events(route) if e["type"] == "refusal_fallback"])
        self.assertEqual(len(self.api("GET", "/api/sessions")[1]["sessions"]), 1)
        self.assertIsNone(self.fixture("kimi-args.json"))

    def test_cancelled_refused_turn_is_not_rerouted(self):
        from gateway.refusal import SafetyRefusal
        route = self.create()
        manager = self.server.app.manager
        source = self.detail(route)["session"]
        turn = Mock(id="t_cancelled", cancelled=threading.Event(), request={"text": "x", "attachments": []})
        turn.cancelled.set()
        before = self.detail(route)["session"]["last_event_id"]
        manager.reroute_refusal(source, turn, SafetyRefusal("codex", "cyberPolicy", "blocked"))
        self.assertEqual(self.detail(route)["session"]["last_event_id"], before)
        self.assertEqual(len(self.api("GET", "/api/sessions")[1]["sessions"]), 1)

    def test_codex_refusal_categories(self):
        from gateway.refusal import SafetyRefusal, codex_refusal
        refusal = codex_refusal({"message": "blocked", "codexErrorInfo": "cyberPolicy"})
        self.assertIsInstance(refusal, SafetyRefusal)
        self.assertEqual((refusal.provider, refusal.category, str(refusal)), ("codex", "cyberPolicy", "blocked"))
        self.assertTrue(str(codex_refusal({"codexErrorInfo": "cyberPolicy"})))
        for error in ({"codexErrorInfo": "bioPolicy"}, {"codexErrorInfo": "misalignmentPolicyViolation"},
                      {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 403}}},
                      {"message": "cyberPolicy"}, None, "cyberPolicy"):
            with self.subTest(error=error):
                self.assertIsNone(codex_refusal(error))

    def test_chat_layout_moves_native_placement_and_persists_through_restart(self):
        route = self.create()
        sid = route.split('/')[-1]
        layout_path, group_path = "/api/chat-layout", "/api/chat-groups"
        status, layout, _ = self.api("POST", group_path, {"title": "Работа", "chat_key": "native:codex:thread-organized"})
        self.assertEqual(status, 201)
        group_id = next(iter(layout["groups"]))
        status, layout, _ = self.api("PATCH", layout_path, {"chat_key": "native:codex:thread-organized", "pinned": True})
        self.assertEqual(status, 200)
        original = layout["placements"]["native:codex:thread-organized"]
        self.assertEqual(original["group_id"], group_id)
        with self.server.app.store.transaction():
            self.server.app.store.native(sid, "thread-organized")
        status, layout, _ = self.api("PATCH", group_path + "/" + group_id, {"title": "Проект"})
        self.assertEqual(status, 200)
        self.assertEqual(layout["placements"], {"gw:" + sid: original})
        self.assertEqual(self.api("POST", group_path, {"title": "проект"})[0], 409)
        self.stop_server()
        self.start_server()
        self.assertEqual(self.api("GET", layout_path)[1], layout)
        status, after, _ = self.api("DELETE", group_path + "/" + group_id)
        self.assertEqual(status, 200)
        self.assertEqual(after["groups"], {})
        self.assertEqual(after["placements"], {"gw:" + sid: {"pinned_at": original["pinned_at"]}})
        self.assertTrue(self.detail(route)["session"])
        status, after, _ = self.api("PATCH", layout_path, {"chat_key": "native:codex:thread-organized", "pinned": False})
        self.assertEqual((status, after["placements"]), (200, {}))

    def test_chat_layout_persists_dismissal_of_native_peer_errors(self):
        path = "/api/chat-layout"
        key = "native:codex:external-thread"
        status, _, _ = self.api("PATCH", path, {"chat_key": key, "dismiss_peer_errors": "true"})
        self.assertEqual(status, 400)
        status, layout, _ = self.api("PATCH", path, {"chat_key": key, "dismiss_peer_errors": True, "pinned": True})
        self.assertEqual(status, 200)
        placement = layout["placements"][key]
        self.assertTrue(placement["pinned_at"])
        self.assertTrue(placement["peer_errors_dismissed_at"])
        self.stop_server()
        self.start_server()
        self.assertEqual(self.api("GET", path)[1], layout)

    def test_antigravity_modes_switch_on_existing_chat_and_handoff(self):
        self.native_journals()
        source = self.create("codex", "default", model="gpt-6.2-sol", effort="max")
        self.assertEqual(self.send(source, "hello")[0], 202)
        self.status(source, "idle")
        status, handed, _ = self.api("POST", source + "/handoff", {
            "provider": "antigravity",
            "model": "gemini-4-neon",
            "effort": "xhigh",
            "mode": "accept-edits",
        })
        self.assertEqual(status, 201)
        session = handed["session"]
        self.assertEqual((session["provider"], session["model"], session["effort"], session["mode"]),
                         ("antigravity", "gemini-4-neon", "xhigh", "accept-edits"))
        route = "/api/sessions/" + session["id"]
        previous_pid = None
        for mode, acp_mode, expect_skip in (
            ("accept-edits", "accept-edits", False),
            ("default", "auto", False),
            ("bypass", "auto", True),
            ("manual", "default", False),
            ("plan", "plan", False),
        ):
            if mode != "accept-edits":
                self.assertEqual(self.api("PATCH", route, {"mode": mode})[0], 200)
            self.assertEqual(self.send(route, f"turn-{mode}", key=f"k-{mode}")[0], 202)
            self.status(route, "idle")
            self.assertEqual(self.fixture("acp-prompt.json")["mode"], acp_mode)
            self.assertEqual(self.fixture("acp-model.json")["model"], "gemini-4-neon-xhigh")
            pid_info = self.fixture("acp-pid.json")
            self.assertEqual("--dangerously-skip-permissions" in pid_info["argv"], expect_skip)
            if mode in ("bypass", "manual"):
                self.assertNotEqual(pid_info["pid"], previous_pid)
            previous_pid = pid_info["pid"]
        status, handed, _ = self.api("POST", route + "/handoff", {"provider": "claude"})
        self.assertEqual((status, handed["session"]["mode"]), (201, "plan"))

    def test_user_attention_survives_model_replies_in_a_peer_chat(self):
        from gateway.process import ClientError

        started, release = threading.Event(), threading.Event()

        def fake(command, env, session, turn, prompt):
            if prompt == "Model work":
                started.set()
                release.wait(5)
            if prompt == "Failed work":
                raise ClientError("fixture error")
            turn.emit_delta("text_delta", "Fixture reply")

        parent = self.create()
        child = self.create(link_kind="peer", parent_session_id=parent.rsplit("/", 1)[-1])
        with patch.dict("gateway.manager.PRINT_CLIENTS", {"codex": fake}):
            self.assertEqual(self.send(child, "Model work", "model-work")[0], 202)
            self.assertTrue(started.wait(3))
            code, response, _ = self.api("POST", child + "/messages", {
                "text": "User work", "idempotency_key": "user-work", "delivery": "queue", "for_user": True,
            })
            self.assertEqual((code, response["queued"]), (202, True))
            self.assertFalse(self.detail(child)["session"]["reply_for_user"])
            release.set()
            reply = wait_for(lambda: self.detail(child)["session"]["user_reply_event_id"])
            self.assertTrue(self.detail(child)["session"]["reply_for_user"])
            self.assertEqual(self.send(child, "More model work", "more-model-work")[0], 202)
            session = self.status(child, "idle")["session"]
            self.assertGreater(session["unread_reply_event_id"], reply)
            self.assertTrue(session["reply_for_user"])
            self.assertEqual(self.detail("/api/health")["attention_count"], 1)
            code, response, _ = self.api("PATCH", child, {"read_reply_event_id": reply})
            self.assertEqual(code, 200)
            self.assertFalse(response["session"]["reply_for_user"])
            self.assertEqual(response["session"]["unread_reply_event_id"], session["unread_reply_event_id"])
            self.assertEqual(self.detail("/api/health")["attention_count"], 0)

            for audience in (False, True):
                code, _, _ = self.api("POST", child + "/messages", {
                    "text": "Failed work", "idempotency_key": str(audience), "for_user": audience,
                })
                self.assertEqual(code, 202)
                self.assertIs(self.status(child, "error")["session"]["error_for_user"], audience)
                self.assertEqual(self.detail("/api/health")["attention_count"], int(audience))

    def test_queue_fifo_and_redaction(self):
        started, release = threading.Event(), threading.Event()
        prompts = []
        def fake(command, env, session, turn, prompt):
            prompts.append(prompt)
            if len(prompts) == 1:
                started.set()
                release.wait(5)
        route = self.create()
        with patch.dict("gateway.manager.PRINT_CLIENTS", {"codex": fake}):
            self.assertEqual(self.send(route, "first", "one")[0], 202)
            self.assertTrue(started.wait(3))
            self.assertEqual(self.send(route, "old busy", "old")[0], 409)
            for key, text in (("two", "second " + ENV_SECRET), ("three", "third")):
                code, result, _ = self.api("POST", route + "/messages", {"text": text, "attachments": [{"text": ENV_SECRET}], "idempotency_key": key, "delivery": "queue"})
                self.assertEqual((code, result["queued"]), (202, True))
            self.assertEqual(self.api("POST", route + "/messages", {"text": "again", "idempotency_key": "two", "delivery": "queue"})[0], 200)
            self.assertNotIn(ENV_SECRET, json.dumps(self.detail(route)))
            release.set()
            def complete():
                detail = self.detail(route)
                return detail if len([m for m in detail["messages"] if m["role"] == "user"]) == 3 and detail["session"]["status"] == "idle" else None
            result = wait_for(complete)
            self.assertEqual([m["text"] for m in result["messages"] if m["role"] == "user"], ["first", "second [REDACTED]", "third"])
            events = self.events(route)
            self.assertEqual(sum(e["type"] == "user_message" for e in events), 3)
            self.assertGreaterEqual(sum(e["type"] == "queue_updated" for e in events), 4)
            self.assertNotIn(ENV_SECRET, json.dumps(events))

    def test_queue_interrupt_delete_and_send_now(self):
        started = threading.Event()
        def fake(command, env, session, turn, prompt):
            if "block" in prompt:
                started.set()
                turn.cancelled.wait(5)
        route = self.create()
        with patch.dict("gateway.manager.PRINT_CLIENTS", {"codex": fake}):
            self.send(route, "block", "one")
            self.assertTrue(started.wait(3))
            def enqueue(key):
                return self.api("POST", route + "/messages", {"text": key, "idempotency_key": key, "delivery": "queue"})[1]["queue_id"]
            first, second = enqueue("two"), enqueue("three")
            self.assertEqual(self.api("DELETE", route + "/queue/" + first)[0], 200)
            self.assertEqual(self.api("DELETE", route + "/queue/" + first)[0], 404)
            self.assertEqual(self.api("POST", route + "/queue/" + second + "/send-now", {})[0], 202)
            result = self.status(route, "idle")
            self.assertEqual(result["queued_messages"], [])
            self.assertIn("cancelled", [e["payload"].get("stop_reason") for e in self.events(route) if e["type"] == "turn_done"])
            started.clear()
            self.send(route, "block", "four")
            self.assertTrue(started.wait(3))
            remaining = enqueue("five")
            self.assertEqual(self.api("POST", route + "/interrupt")[0], 200)
            self.assertEqual(self.detail(route)["queued_messages"][0]["id"], remaining)

    def test_immediate_and_error_keep_queue(self):
        from gateway.process import ClientError
        started = threading.Event()
        def fake(command, env, session, turn, prompt):
            if "block" in prompt:
                started.set()
                turn.cancelled.wait(5)
            if "fail" in prompt:
                raise ClientError("fixture error")
        route = self.create()
        with patch.dict("gateway.manager.PRINT_CLIENTS", {"codex": fake}):
            self.send(route, "block", "one")
            self.assertTrue(started.wait(3))
            _, queued, _ = self.api("POST", route + "/messages", {"text": "queued", "idempotency_key": "two", "delivery": "queue"})
            code, sent, _ = self.api("POST", route + "/messages", {"text": "fail", "idempotency_key": "three", "delivery": "immediate"})
            self.assertEqual((code, sent["interrupted"]), (202, True))
            result = self.status(route, "error")
            self.assertEqual([q["id"] for q in result["queued_messages"]], [queued["queue_id"]])
            self.assertEqual([m["text"] for m in result["messages"] if m["role"] == "user"], ["block", "fail"])
            self.assertEqual(self.api("POST", route + "/messages", {"text": "fail", "idempotency_key": "three", "delivery": "immediate"})[0], 200)
            self.stop_server()
            self.start_server()
            self.assertEqual(self.detail(route)["queued_messages"][0]["id"], queued["queue_id"])

    def test_queue_retained_when_provider_becomes_busy(self):
        manager = self.server.app.manager
        route = self.create("kimi")
        self.assertEqual(self.send(route, "block", "one")[0], 202)
        wait_for(lambda: self.fixture("kimi-args.json"))
        _, queued, _ = self.api("POST", route + "/messages", {"text": "queued", "idempotency_key": "two", "delivery": "queue"})
        with patch.object(manager.locks, "acquire", side_effect=ProviderBusy()):
            (self.root / "unblock").touch()
            result = self.status(route, "idle")
            self.assertEqual(result["queued_messages"][0]["id"], queued["queue_id"])
            self.assertTrue(any(e["type"] == "error" for e in self.events(route)))

    def test_concurrent_immediate_duplicate_does_not_cancel_new_turn(self):
        started, new_started, release = threading.Event(), threading.Event(), threading.Event()
        cancelled_new = []
        def fake(command, env, session, turn, prompt):
            if "first" in prompt:
                started.set()
                turn.cancelled.wait(5)
            else:
                new_started.set()
                release.wait(5)
                cancelled_new.append(turn.cancelled.is_set())
        route = self.create()
        body = {"text": "next", "idempotency_key": "next", "delivery": "immediate"}
        with patch.dict("gateway.manager.PRINT_CLIENTS", {"codex": fake}):
            self.send(route, "first", "first")
            self.assertTrue(started.wait(3))
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(self.api, "POST", route + "/messages", body) for _ in range(2)]
                results = [f.result() for f in futures]
            self.assertEqual(sorted(result[0] for result in results), [200, 202])
            self.assertTrue(new_started.wait(3))
            release.set()
            self.status(route, "idle")
            self.assertEqual(cancelled_new, [False])

    def test_ide_open_error_and_tool_grouping(self):
        from types import SimpleNamespace
        from gateway.manager import prompt_with_attachments
        manager = self.server.app.manager
        history = manager.history
        path = self.root / ".gemini" / "antigravity" / "brain" / "id" / "transcript.jsonl"
        item = {"provider": "antigravity", "cwd": str(self.work), "resumable": True,
                "title": "IDE", "updated_at": ""}
        events = [(None, "user", "question"), (None, "tool", "read_file: a"),
                  (None, "tool", "run_command: b"), (None, "assistant", "answer")]
        peer = SimpleNamespace(DRIVERS={"antigravity": SimpleNamespace(parse_events=lambda _: events)})
        with patch("gateway.history.catalog.load_peer", return_value=peer), patch.object(history, "lookup", return_value=(path, item)), patch.object(history, "summary", return_value=""):
            messages, _ = history.messages(path, item, 100)
            self.assertEqual(len(messages[1]["tools"]), 2)
            code, result = manager.open_history("antigravity", "ide-id", {})
        self.assertEqual(code, 201)
        self.assertEqual(result["session"]["native_session_id"], "")
        self.assertEqual(result["session"]["provider"], "codex")
        detail = self.detail("/api/sessions/" + result["session"]["id"])
        self.assertIn("расширении Antigravity IDE", detail["messages"][-1]["text"])
        self.assertIn("Изображение: a.png", prompt_with_attachments("q", [{"type": "image", "path": "a.png"}]))

        route = self.create("claude")
        self.assertEqual(self.send(route, "fail")[0], 202)
        failed = self.status(route, "error")
        self.assertTrue(failed["last_error"])
        self.assertEqual(failed["messages"][-1]["role"], "system")
        self.assertTrue(failed["messages"][-1]["text"])

    def test_ide_history_transfer_keeps_explicit_target_and_uses_configured_fallback(self):
        self.native_journals(agy_ide=True)
        manager = self.server.app.manager
        history_route = "/api/history/antigravity/" + ACP_NATIVE

        def indexed():
            status, result, _ = self.api("GET", history_route)
            return result["item"] if status == 200 else None

        self.assertTrue(wait_for(indexed)["requires_context_transfer"])
        status, history, _ = self.api("GET", "/api/history?provider=antigravity")
        self.assertEqual(status, 200, history)
        self.assertTrue(history["items"][0]["requires_context_transfer"])

        api = history_route + "/open"
        status, result, _ = self.api("POST", api, {"model": "gemini-4-neon", "effort": "xhigh"})
        self.assertEqual(status, 201, result)
        codex = result["session"]
        self.assertEqual(codex["provider"], "codex")
        self.assertEqual({key: codex[key] for key in ("model", "effort")}, manager.catalog.defaults("codex"))
        route = "/api/sessions/" + codex["id"]
        self.assertEqual(self.send(route, "Continue on Codex")[0], 202)
        self.status(route, "idle")
        self.assertIn("Antigravity journal", self.fixture("codex-args.json")["turn"]["input"][0]["text"])

        with patch.object(manager.catalog, "command",
                          side_effect=lambda provider: None if provider == "codex" else self.command(provider)):
            status, result, _ = self.api("POST", api, {"mode": "plan"})
        self.assertEqual(status, 201, result)
        claude = result["session"]
        self.assertEqual((claude["provider"], claude["mode"]), ("claude", "plan"))
        notice = self.detail("/api/sessions/" + claude["id"])["messages"][-1]["text"]
        self.assertIn("контекст перенесён в Claude", notice)
        self.assertIn("Передать ⇄", notice)

        with patch.object(manager.catalog, "command", return_value=None):
            self.assertEqual(self.api("POST", api, {})[0], 503)
        status, result, _ = self.api("POST", api, {"target_provider": "antigravity",
                                                   "model": "gemini-4-neon", "effort": "xhigh"})
        self.assertEqual(status, 201, result)
        agy = result["session"]
        self.assertEqual((agy["provider"], agy["model"], agy["effort"], agy["native_session_id"]),
                         ("antigravity", "gemini-4-neon", "xhigh", ""))
        notice = self.detail("/api/sessions/" + agy["id"])["messages"][-1]["text"]
        self.assertIn("контекст перенесён в Antigravity", notice)

    def test_acp_load_failure_retries_with_context(self):
        from gateway.process import ClientError
        manager = self.server.app.manager
        route = self.create("antigravity")
        sid = route.rsplit("/", 1)[-1]
        with manager.store.transaction():
            manager.store.native(sid, "old-native")
            manager.store.message(sid, "user", "previous question")
        prompts = []
        class FakeAcp:
            def __init__(self, *args, skip_permissions=False):
                self.skip_permissions = skip_permissions
                self.child = type("Child", (), {"running": True})()
            def close(self):
                pass
            def run(self, session, turn, prompt):
                if session["native_session_id"]:
                    raise ClientError("Antigravity ACP отклонил session/load. Session not found: belongs to another app")
                prompts.append(prompt)
                turn.set_native("new-native")
                turn.emit_delta("text_delta", "ok")
        with patch("gateway.manager.AcpClient", FakeAcp):
            self.assertEqual(self.send(route, "current")[0], 202)
            result = self.status(route, "idle")
        self.assertEqual(result["session"]["native_session_id"], "new-native")
        self.assertIn("previous question", prompts[0])
        self.assertIn("current", prompts[0])

    def setUp(self):
        stub_title = patch("gateway.titler.generate_title", return_value="")
        stub_title.start()
        self.addCleanup(stub_title.stop)
        self.temp = tempfile.TemporaryDirectory(prefix="gateway-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.work = self.root / "workspace"
        self.work.mkdir()
        self.local = self.root / "local"
        self.local.mkdir()
        for name in ("config.json", "config-qwen.json", "config-kimi.json", "config-droid.json"):
            (self.local / name).write_text("{}", encoding="utf-8")
        (self.local / "codex.token").write_text(FILE_SECRET, encoding="utf-8")
        (self.local / "config-codex.json").write_text('{"token_file":"codex.token"}', encoding="utf-8")
        self.script = self.root / "fake_cli.py"
        self.peer_links = self.root / "peer-links.jsonl"
        self.script.write_text(FAKE_CLI, encoding="utf-8")
        (self.root / "agy-permissions.json").write_text(json.dumps(AGY_PERMISSION_FIXTURES), encoding="utf-8")
        self.env = {**os.environ, "BRAIN_MCP_TOKEN": ENV_SECRET,
                    "ORCH_PEER_LINKS_PATH": str(self.peer_links),
                    "ORCH_WORKTREE_ROOT": str(self.root / "wt"),
                    "CODEX_THREAD_ID": "fake-parent-marker", "FACTORY_SESSION_ID": "fake-parent-marker",
                    "PULT_TOKEN": "fake-foreign-pult-key"}
        self.data_dir = self.root / "state"
        self.lock_dir = self.root / "locks"
        self.quota_reads = []
        self.start_server()
        self.addCleanup(self.stop_server)

    def command(self, provider):
        if provider in ("codex", "antigravity", "claude", "kimi", "qwen", "factory", "glm-zai"):
            return [sys.executable, "-B", "-X", "utf8", str(self.script), provider]
        return None

    def quota_factory(self):
        def get(provider):
            self.quota_reads.append(provider)
            item = quota_record(provider)
            if provider == "codex":
                item.update(status="ok", fetched_at=iso(time.time()))
                item["windows"] = [quota_window("codex:primary", "Неделя", 30)]
            return item
        return standalone.UsageCollector(adapters={provider: lambda p=provider: get(p)
                                                  for provider in QUOTA_PROVIDERS})

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.work), *args], check=True,
                              capture_output=True, encoding="utf-8").stdout.strip()

    def git_workspace(self):
        self.git("init", "-q")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "Fixture")
        (self.work / "readme.txt").write_text("before\nkeep\n", encoding="utf-8")
        (self.work / ".gitignore").write_text(".env\n.local/\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "Initial")
        return self.git("rev-parse", "HEAD")

    def test_worktree_git_required_and_windows_default_is_ascii(self):
        payload = {"cwd": str(self.work), "provider": "codex", "worktree": True}
        code, response, _ = self.api("POST", "/api/sessions", payload)
        self.assertEqual((code, response["error"]), (400, worktree.NOT_GIT))
        self.assertFalse(self.api("GET", "/api/projects/git?" + urlencode({"cwd": str(self.work)}))[1]["is_git"])
        self.assertEqual(self.api("POST", "/api/races", {**payload, "prompt": "Review",
                         "candidates": [{"provider": "codex"}, {"provider": "claude"}]})[0], 400)
        if os.name == "nt":
            repo = Path(self.work.anchor) / "Кириллица" / "репозиторий"
            with patch.dict(os.environ, LOCALAPPDATA=str(repo)):
                default = worktree.worktree_root(repo)
            self.assertTrue(str(default).isascii())
            self.assertEqual(default, Path(repo.anchor) / "orch-wt")

    def test_worktree_git_hides_console_window_on_windows(self):
        seen = {}

        def fake_run(cmd, **kwargs):
            seen.update(kwargs)
            kwargs["stdout"].write(b"ok\n")
            return type("Completed", (), {"returncode": 0})()

        with patch.object(worktree.subprocess, "run", side_effect=fake_run):
            out = worktree.git(self.work, "rev-parse", "--show-toplevel")
        self.assertEqual(out, b"ok\n")
        if os.name == "nt":
            self.assertEqual(seen.get("creationflags"), subprocess.CREATE_NO_WINDOW)
        else:
            self.assertNotIn("creationflags", seen)

    def test_worktree_create_project_scope_opt_in_and_safe_removal(self):
        base = self.git_workspace()
        (self.work / ".env").write_text("fixture only", encoding="utf-8")
        sub = self.work / "sub"
        sub.mkdir()
        route = self.create(cwd=str(sub), worktree=True)
        session = self.detail(route)["session"]
        checkout = Path(session["worktree_path"])
        self.assertEqual(Path(session["cwd"]), checkout)
        self.assertEqual(Path(session["worktree_repo_root"]), self.work)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=checkout), base)
        self.assertFalse((checkout / ".env").exists())
        self.assertEqual([row["id"] for row in self.api("GET", "/api/sessions?" + urlencode(
            {"cwd": str(self.work)}))[1]["sessions"]], [session["id"]])
        self.assertEqual(self.api("POST", route + "/worktree/remove")[0], 200)
        self.assertFalse(checkout.exists())

        config = self.work / ".orchestra-worktree.json"
        config.write_text('{"copy":["../outside"]}', encoding="utf-8")
        request = {"cwd": str(self.work), "provider": "codex", "worktree": {"enabled": True, "branch": "trial"}}
        self.assertEqual(self.api("POST", "/api/sessions", request)[0], 400)
        self.assertNotIn("trial", self.git("branch", "--list"))
        config.write_text('{"copy":[".env"]}', encoding="utf-8")
        route = self.create(worktree=request["worktree"])
        session = self.detail(route)["session"]
        self.assertEqual(session["worktree_branch"], "trial")
        checkout = Path(session["worktree_path"])
        self.assertEqual((checkout / ".env").read_text(encoding="utf-8"), "fixture only")
        (checkout / "readme.txt").write_text("committed\n", encoding="utf-8")
        self.git("commit", "-qam", "Candidate", cwd=checkout)
        unmerged = self.git("rev-parse", "HEAD", cwd=checkout)
        (checkout / "readme.txt").write_text("dirty\n", encoding="utf-8")
        (checkout / "new.txt").touch()
        self.assertEqual(self.api("POST", route + "/trash")[0], 200)
        self.assertTrue(checkout.exists())
        self.assertEqual(self.api("DELETE", route)[0], 409)
        code, response, _ = self.api("POST", route + "/worktree/remove")
        self.assertEqual(code, 409, response)
        self.assertEqual(response["blockers"], {"active": False, "dirty_files": ["readme.txt"],
                         "untracked_files": ["new.txt", ".env"], "unmerged_commits": [unmerged]})
        token = response["confirm_token"]
        self.assertRegex(token, r"^[a-f0-9]{64}$")
        self.assertEqual(self.api("POST", route + "/worktree/remove", {"force": True})[:2], (409, response))
        (checkout / "readme.txt").write_text("edited after the dialog opened", encoding="utf-8")
        code, changed, _ = self.api("POST", route + "/worktree/remove", {"force": True, "confirm_token": token})
        self.assertEqual(code, 409)
        self.assertNotEqual(changed["confirm_token"], token)
        self.assertTrue(checkout.exists())
        process = Mock()
        process.close.side_effect = (checkout / "last-save.txt").touch
        self.server.app.manager.acp[session["id"]] = process
        code, flushed, _ = self.api("POST", route + "/worktree/remove",
                                    {"force": True, "confirm_token": changed["confirm_token"]})
        self.assertEqual(code, 409)
        self.assertIn("last-save.txt", flushed["blockers"]["untracked_files"])
        self.assertNotEqual(flushed["confirm_token"], changed["confirm_token"])
        code, response, _ = self.api("POST", route + "/worktree/remove",
                                     {"force": True, "confirm_token": flushed["confirm_token"]})
        self.assertEqual(code, 200, response)
        self.assertEqual(response["session"]["worktree_path"], "")
        self.assertFalse(checkout.exists())
        self.assertNotIn("trial", self.git("branch", "--list"))
        self.assertEqual(self.api("POST", route + "/restore")[0], 200)
        self.assertEqual(self.send(route, "Do not fall back to the shared folder")[0], 409)

    def test_worktree_force_cannot_remove_an_active_checkout(self):
        self.git_workspace()
        route = self.create(worktree=True)
        started = threading.Event()

        def fake(command, env, session, turn, prompt):
            started.set()
            turn.cancelled.wait(5)

        with patch.dict("gateway.manager.PRINT_CLIENTS", {"codex": fake}):
            self.assertEqual(self.send(route, "hold")[0], 202)
            self.assertTrue(started.wait(3))
            code, response, _ = self.api("POST", route + "/worktree/remove", {"force": True})
            self.assertEqual(code, 409, response)
            self.assertTrue(response["blockers"]["active"])
            self.assertEqual(self.api("POST", route + "/interrupt")[0], 200)
            self.status(route, "stopped")
        self.assertEqual(self.api("POST", route + "/worktree/remove")[0], 200)

    def test_race_launches_isolated_candidates_from_one_sha_and_rolls_back(self):
        base = self.git_workspace()
        payload = {"cwd": str(self.work), "prompt": "Compare results", "task_key": "INF-118",
                   "candidates": [{"provider": "codex"}, {"provider": "claude"}, {"provider": "qwen"}]}
        seen = []

        def fake(command, env, session, turn, prompt):
            seen.append((session["id"], prompt))

        with patch.dict("gateway.manager.PRINT_CLIENTS", dict.fromkeys(("codex", "claude", "qwen"), fake)):
            code, result, _ = self.api("POST", "/api/races", payload)
            self.assertEqual(code, 201, result)
            self.assertEqual(result["base_sha"], base)
            self.assertEqual(len({item["worktree_branch"] for item in result["sessions"]}), 3)
            for session in result["sessions"]:
                self.assertEqual(session["race_group_id"], result["race_group_id"])
                self.assertEqual(session["worktree_base_sha"], base)
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=session["cwd"]), base)
                self.assertEqual(session["task_key"], "INF-118")
                route = "/api/sessions/" + session["id"]
                self.status(route, "idle")
                self.assertEqual(self.api("POST", route + "/worktree/remove")[0], 200)
            self.assertCountEqual(seen, [(s["id"], payload["prompt"]) for s in result["sessions"]])
        manager = self.server.app.manager
        git_before = self.git("worktree", "list", "--porcelain"), self.git("branch", "--list")
        create = manager.create_worktree
        outcomes = iter([True, False])

        def fail_second(*args):
            if next(outcomes):
                return create(*args)
            raise ApiError(409, "fixture")

        with patch.object(manager, "create_worktree", side_effect=fail_second):
            self.assertEqual(self.api("POST", "/api/races", payload)[0], 409)
        self.assertEqual((self.git("worktree", "list", "--porcelain"), self.git("branch", "--list")), git_before)
        self.assertEqual(len(self.api("GET", "/api/sessions")[1]["sessions"]), 3)

    def test_diff_masks_paths_and_text_and_checks_comment_revision(self):
        base = self.git_workspace()
        route = self.create(worktree=True)
        checkout = Path(self.detail(route)["session"]["cwd"])
        (checkout / "readme.txt").write_text(f"{REGEX_SECRET}\nkeep\n", encoding="utf-8")
        self.git("commit", "-qam", "Candidate", cwd=checkout)
        (checkout / "readme.txt").write_text(f"{REGEX_SECRET}\nkeep\nwork in progress\n", encoding="utf-8")
        new = checkout / (FILE_SECRET + ".txt")
        new.write_text("one", encoding="utf-8")
        code, response, _ = self.api("GET", route + "/diff")
        self.assertEqual(code, 200, response)
        self.assertEqual(response["base_sha"], base)
        self.assertEqual(response["untracked_files"], ["[REDACTED].txt"])
        self.assertNotIn(REGEX_SECRET, json.dumps(response))
        diff_file, = response["files"]
        self.assertEqual((diff_file["path"], diff_file["additions"], diff_file["deletions"]), ("readme.txt", 2, 1))
        lines = diff_file["hunks"][0]["lines"]
        self.assertEqual((lines[0]["old_line"], lines[0]["new_line"], lines[0]["side"]), (1, None, "old"))
        line = lines[-1]
        self.assertEqual((line["old_line"], line["new_line"], line["side"]), (None, 3, "new"))
        comment = {"path": "readme.txt", "diff_rev": response["diff_rev"], "side": line["side"], "line": line["line"],
                   "context_hash": line["context_hash"], "text": "Use a clearer message."}
        body = {"comments": [comment], "idempotency_key": "diff-fixture"}
        new.write_text("two", encoding="utf-8")
        code, stale, _ = self.api("POST", route + "/diff/comment", body)
        self.assertEqual(code, 409, stale)
        self.assertTrue(stale["stale"])
        self.assertNotEqual(stale["current_diff_rev"], comment["diff_rev"])
        self.assertEqual(self.detail(route)["messages"], [])
        comment["diff_rev"] = stale["current_diff_rev"]
        self.assertEqual(self.api("POST", route + "/diff/comment", {"comments": [{**comment, "context_hash": "wrong"}]})[0], 409)
        self.assertEqual(self.api("POST", route + "/diff/comment", body)[0], 202)
        self.assertTrue(self.api("POST", route + "/diff/comment", body)[1]["duplicate"])
        result = self.status(route, "idle")
        self.assertIn('"readme.txt:3" (новая строка)\n   Use a clearer message.', result["messages"][0]["text"])
        token = self.api("POST", route + "/worktree/remove")[1]["confirm_token"]
        self.assertEqual(self.api("POST", route + "/worktree/remove", {"force": True, "confirm_token": token})[0], 200)
        plain_route = self.create()
        (self.work / "readme.txt").write_text("ordinary edit\nkeep\n", encoding="utf-8")
        code, diff, _ = self.api("GET", plain_route + "/diff")
        self.assertEqual(code, 200, diff)
        self.assertEqual(diff["files"][0]["path"], "readme.txt")

    def start_server(self):
        with patch("gateway.server.clean_droid_settings"):
            self.server = GatewayServer(0, self.data_dir, self.lock_dir,
                                        allow_origins=["https://local-ui.example"], local=self.local,
                                        home=self.root, environ=self.env, command=self.command,
                                        quota_factory=self.quota_factory)
        self.port = self.server.server_address[1]
        self.token = (self.data_dir / "orch-gateway.token").read_text(encoding="ascii")
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .05})
        self.thread.start()

    def stop_server(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(3)
            self.assertFalse(self.thread.is_alive())
            self.server = None

    def conn(self, method, route, data=None, headers=None, auth=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        merged = {"Authorization": "Bearer " + self.token} if auth else {}
        if headers:
            merged.update(headers)
        if data is not None:
            merged["Content-Type"] = "application/json"
            data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            conn.request(method, route, body=data, headers=merged)
            return conn, conn.getresponse()
        except BaseException:
            conn.close()
            raise

    def api(self, method, route, data=None, headers=None, auth=True):
        conn, response = self.conn(method, route, data, headers, auth)
        with closing(conn), response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}, dict(response.getheaders())

    def create(self, provider="codex", mode="default", **kwargs):
        status, data, _ = self.api("POST", "/api/sessions",
                                   {"provider": provider, "mode": mode, "cwd": str(self.work), **kwargs})
        self.assertEqual(status, 201, data)
        self.assertEqual(data["session"]["status"], "idle")
        return "/api/sessions/" + data["session"]["id"]

    def send(self, route, text, key="idempotency-1", attachments=None):
        return self.api("POST", route + "/messages",
                        {"text": text, "idempotency_key": key, "attachments": attachments or []})

    def detail(self, route):
        status, data, _ = self.api("GET", route)
        self.assertEqual(status, 200, data)
        return data

    def status(self, route, expected):
        def reached():
            data = self.detail(route)
            if data["session"]["status"] == "error" and expected != "error":
                self.fail(data)
            return data if data["session"]["status"] == expected else None
        return wait_for(reached)

    def fixture(self, name):
        path = self.root / name
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def receive(self, response):
        line = response.readline()
        if not line:
            self.fail("SSE ended")
        if line.startswith(b":"):
            self.assertEqual(response.readline(), b"\n")
            return None
        self.assertTrue(line.startswith(b"id: "))
        kind = response.readline().decode("utf-8").strip().split(": ", 1)[1]
        body = json.loads(response.readline().decode("utf-8").strip().split(": ", 1)[1])
        self.assertEqual(response.readline(), b"\n")
        self.assertEqual(kind, body["type"])
        self.assertEqual(int(line[4:]), body["event_id"])
        return body

    def events(self, route, after=0, through=None, header=False):
        through = through or self.detail(route)["session"]["last_event_id"]
        path = route + "/stream" + ("?after=0" if header else "?after=" + str(after))
        conn, response = self.conn("GET", path, headers={"Last-Event-ID": str(after)} if header else None)
        with closing(conn), response:
            self.assertEqual(response.status, 200)
            received = []
            while through > after:
                event = self.receive(response)
                if event:
                    self.assertGreater(event["event_id"], after)
                    after = event["event_id"]
                    received.append(event)
            return received

    def test_http_boundaries_and_tickets(self):
        health = "/api/health"
        origin = "vscode-webview://webview-123"
        status, value, headers = self.api("GET", health, headers={"Origin": origin}, auth=False)
        self.assertEqual((status, value["service"], value["version"]), (200, "orch-gateway", "0.2.0"))
        self.assertEqual(headers["Access-Control-Allow-Origin"], origin)
        self.assertEqual(len(self.token), 64)
        self.assertEqual(self.api("GET", health, headers={"Host": "attacker.example"}, auth=False)[0], 403)
        self.assertEqual(self.api("GET", health, headers={"Host": f"localhost:{self.port}"}, auth=False)[0], 200)
        self.assertEqual(self.api("GET", health, headers={"Host": "localhost"}, auth=False)[0], 403)
        for bad in ("null", "https://bad.example", origin + "/path", origin + "@example.org"):
            self.assertEqual(self.api("GET", health, headers={"Origin": bad}, auth=False)[0], 403)
        for good in (origin, f"http://localhost:{self.port}", f"http://127.0.0.1:{self.port}",
                     "https://local-ui.example"):
            self.assertEqual(self.api("OPTIONS", "/api/sessions", headers={
                "Origin": good, "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type, Authorization"}, auth=False)[0], 204)
        self.assertEqual(self.api("OPTIONS", "/api/sessions", auth=False)[0], 403)
        self.assertEqual(self.api("OPTIONS", "/api/sessions", headers={"Origin": "https://bad.example"},
                                  auth=False)[0], 403)
        self.assertEqual(self.api("GET", "/api/models", auth=False)[0], 401)
        self.assertEqual(self.api("GET", "/api/models", headers={"Authorization": "Bearer incorrect"})[0], 401)
        self.assertEqual(self.api("PUT", "/nonexistent", auth=False)[0], 401)
        self.assertEqual(self.api("GET", health + "?auth=" + self.token, auth=False)[0], 403)
        route, other = self.create(), self.create()
        stream = route + "/stream"
        self.assertEqual(self.api("GET", stream + "?token=" + self.token, auth=False)[0], 403)
        self.assertEqual(self.api("GET", stream, auth=False)[0], 401)
        status, ticket, _ = self.api("POST", route + "/stream-ticket")
        self.assertEqual((status, ticket["expires_in"]), (200, 30))
        query = "?ticket=" + ticket["ticket"]
        self.assertEqual(self.api("GET", other + "/stream" + query, auth=False)[0], 401)
        conn, response = self.conn("GET", stream + query, auth=False)
        with closing(conn), response:
            self.assertEqual(response.status, 200)
            self.assertEqual(self.api("GET", stream + query, auth=False)[0], 401)
        self.assertEqual(self.api("GET", route + query, auth=False)[0], 401)
        with patch.object(self.server.app, "tickets", Tickets(clock=lambda: self.now)):
            self.now = 10
            ticket = self.api("POST", route + "/stream-ticket")[1]["ticket"]
            self.now = 40
            self.assertEqual(self.api("GET", stream + "?ticket=" + ticket, auth=False)[0], 401)

    def test_codex_resume_and_sanitization(self):
        route = self.create(mode="plan", title=f"Test {FILE_SECRET}", model="gpt-6.2-sol", effort="low")
        text = f"Первый ход {FILE_SECRET} {ENV_SECRET} {self.token}"
        with patch("gateway.server.KEEPALIVE", .08):
            connection, response = self.conn("GET", route + "/stream")
            with closing(connection), response:
                self.assertEqual(response.status, 200)
                self.assertIsNone(self.receive(response))
                self.assertEqual(self.send(route, text, key=FILE_SECRET, attachments=[
                    {"type": "file", "path": "source.py", "start_line": 1, "end_line": 2,
                     "selection": REGEX_SECRET}])[0], 202)
                data = []
                while not data or data[-1]["type"] != "turn_done":
                    item = self.receive(response)
                    if item:
                        data.append(item)
        self.assertEqual(self.status(route, "idle")["session"]["native_session_id"], NATIVE)
        self.assertEqual(data[-1]["payload"]["stop_reason"], "end_turn")
        self.assertTrue(any(item["type"] == "thinking_delta" for item in data))
        self.assertTrue(any(item["type"] == "tool_call" for item in data))
        args = self.fixture("codex-args.json")
        self.assertEqual(args["args"], ["app-server", "--stdio"])
        self.assertEqual(args["method"], "thread/start")
        self.assertEqual(args["thread"]["sandbox"], "read-only")
        self.assertEqual(args["thread"]["approvalPolicy"], "never")
        self.assertEqual(args["thread"]["model"], "gpt-6.2-sol")
        self.assertEqual(args["turn"]["effort"], "low")
        self.assertFalse(args["parent_marker"])
        self.assertFalse(args["foreign_pult_key"])
        self.assertEqual((args["gateway_session"], args["gateway_provider"]), (route.rsplit("/", 1)[1], "codex"))
        self.assertEqual(Path(args["config"]), self.local / "config-codex.json")
        self.assertEqual(Path(args["cwd"]), self.work)
        self.assertEqual(self.api("PATCH", route, {"mode": "default", "task_key": "PROJ-118"})[0], 200)
        self.assertEqual(self.send(route, "Второй ход", "second")[0], 202)
        self.status(route, "idle")
        args = self.fixture("codex-args.json")
        self.assertEqual(args["method"], "thread/resume")
        self.assertEqual(args["thread"]["threadId"], NATIVE)
        self.assertEqual(args["thread"]["sandbox"], "workspace-write")
        self.assertEqual(args["thread"]["approvalPolicy"], "on-request")
        self.assertEqual(args["thread"]["approvalsReviewer"], "auto_review")
        for arg_key, env_key in (("userprofile", "USERPROFILE"), ("home", "HOME"), ("ssh_auth_sock", "SSH_AUTH_SOCK")):
            self.assertEqual(args[arg_key], self.env.get(env_key))
        messages = self.detail(route)["messages"]
        self.assertEqual([msg["role"] for msg in messages], ["user", "assistant", "user", "assistant"])
        self.assertIn("source.py:1-2", messages[1]["text"])
        self.assertEqual(messages[-1]["thinking"], "Проверяю")
        self.assertEqual(messages[-1]["tools"][0]["status"], "completed")
        with sqlite3.connect(str(self.data_dir / "state.db")) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            sql = "\n".join(db.iterdump())
        for secret in (FILE_SECRET, ENV_SECRET, REGEX_SECRET, self.token):
            self.assertNotIn(secret, sql)
            self.assertNotIn(secret, json.dumps(self.events(route)))
        self.assertIn("[REDACTED]", sql)
        self.assertIn("[REDACTED]", json.dumps(data))

    def test_codex_review_starts_one_linked_read_only_chat_with_the_selected_answer(self):
        route = self.create(task_key="INF-118")
        self.assertEqual(self.send(route, "Earlier context")[0], 202)
        earlier = self.status(route, "idle")["review_message_id"]
        self.assertEqual(self.send(route, "Review solution with an attachment", "review-source", attachments=[
            {"type": "file", "path": "private-notes.txt"}])[0], 202)
        source = self.status(route, "idle")
        assistant = source["messages"][-1]
        self.assertEqual(source["review_message_id"], assistant["id"])
        self.assertEqual(self.events(route)[-1]["payload"]["review_message_id"], assistant["id"])
        self.assertEqual(self.api("POST", route + "/review", {"message_id": earlier})[0], 409)
        self.assertIsNone(self.fixture("acp-prompt.json"))

        params = {"message_id": assistant["id"]}
        status, body, _ = self.api("POST", route + "/review", params)
        review = body["session"]
        self.assertEqual(status, 201)
        self.assertEqual((review["provider"], review["model"], review["mode"]),
                         ("antigravity", "gemini-4-neon", "plan"))
        self.assertEqual((review["parent_session_id"], review["link_kind"], review["task_key"]),
                         (source["session"]["id"], "peer", "INF-118"))
        status, duplicate, _ = self.api("POST", route + "/review", params)
        self.assertEqual((status, duplicate["session"]["id"]), (200, review["id"]))
        result = self.status("/api/sessions/" + review["id"], "idle")
        acp = self.fixture("acp-prompt.json")
        self.assertEqual(acp["mode"], "plan")
        self.assertEqual(self.fixture("acp-model.json")["model"], "gemini-4-neon-high")
        self.assertEqual(json.loads(acp["prompt"].split("\n\n", 1)[1]), {"answer": assistant["text"]})
        for text in ("Earlier context", "Review solution with an attachment", "private-notes.txt", "Проверяю"):
            self.assertNotIn(text, acp["prompt"])
        self.assertEqual(result["session"]["turn_count"], 1)
        self.assertTrue(result["session"]["reply_for_user"])
        self.assertIsNone(result["review_message_id"])
        self.assertEqual(self.detail(route), source)

    def test_codex_review_cannot_forward_a_failed_turn_with_partial_text(self):
        route = self.create()
        self.assertEqual(self.send(route, "Review solution failed")[0], 202)
        detail = self.status(route, "error")
        partial = detail["messages"][-1]
        self.assertEqual(partial["role"], "assistant")
        self.assertTrue(partial["text"])
        self.assertIsNone(detail["review_message_id"])
        self.assertNotIn("review_message_id", self.events(route)[-1]["payload"])
        self.assertEqual(self.api("POST", route + "/review", {"message_id": partial["id"]})[0], 409)
        self.assertIsNone(self.fixture("acp-prompt.json"))

    def test_codex_review_failure_leaves_no_chat_and_concurrent_retries_start_once(self):
        route = self.create()
        self.assertEqual(self.send(route, "Review solution")[0], 202)
        params = {"message_id": self.status(route, "idle")["review_message_id"]}
        with patch.object(self.server.app.catalog, "command", return_value=None):
            self.assertEqual(self.api("POST", route + "/review", params)[0], 503)
        self.assertEqual(len(self.api("GET", "/api/sessions")[1]["sessions"]), 1)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(self.api, "POST", route + "/review", params) for _ in range(2)]
            replies = [request.result(timeout=10) for request in requests]
        self.assertCountEqual([status for status, _, _ in replies], [200, 201])
        self.assertEqual(replies[0][1]["session"]["id"], replies[1][1]["session"]["id"])
        self.assertEqual(self.status("/api/sessions/" + replies[0][1]["session"]["id"], "idle")["session"]["turn_count"], 1)

    def test_codex_message_paragraphs(self):
        route = self.create()
        self.assertEqual(self.send(route, "Test paragraphs")[0], 202)
        result = self.status(route, "idle")["messages"][-1]
        expected = "Ответ Test paragraphs [REDACTED] [REDACTED]\n\nВторой абзац\nСтрока"
        self.assertEqual(result["text"], expected)
        self.assertEqual(result["thinking"], "Проверяю")
        events = self.events(route)
        self.assertEqual("".join(e["payload"]["delta"] for e in events if e["type"] == "text_delta"), expected)

    def test_idempotency_parallel_codex_sessions_and_interrupt(self):
        parallel = self.root / "parallel"
        parallel.mkdir()
        route, other = self.create(), self.create(cwd=str(parallel))
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result() for future in (pool.submit(self.send, route, "block tree"),
                                                       pool.submit(self.send, route, "block tree"))]
        self.assertEqual(sorted(item[0] for item in results), [200, 202])
        self.assertEqual({item[1]["message_id"] for item in results}, {1})
        self.assertEqual(len({item[1]["turn_id"] for item in results}), 1)
        self.assertEqual(sorted(item[1]["duplicate"] for item in results), [False, True])
        info = wait_for(lambda: self.fixture("descendant.json"))
        parent = self.fixture("codex-args.json")["pid"]
        self.assertTrue(pid_alive(info["pid"]))
        self.assertEqual(self.send(route, "parallel", "different")[0], 409)
        self.assertEqual(self.send(other, "block", "different")[0], 202)
        second = wait_for(lambda: self.fixture("codex-parallel.json"))["pid"]
        self.assertTrue(pid_alive(second))
        self.assertTrue(pid_alive(parent))
        self.assertFalse(self.server.app.catalog.busy_reason("codex"))
        self.assertEqual(self.api("PATCH", route, {"title": "Renamed while working"})[0], 200)
        self.assertEqual(self.api("PATCH", route, {"model": "busy"})[0], 409)
        self.assertEqual(self.api("POST", route + "/interrupt")[0], 200)
        self.assertEqual(self.status(route, "stopped")["session"]["native_session_id"], NATIVE)
        wait_for(lambda: not pid_alive(parent) and not pid_alive(info["pid"]))
        self.assertEqual(self.events(route)[-1]["payload"]["stop_reason"], "cancelled")
        self.assertEqual(self.send(route, "block tree")[0], 200)
        self.assertTrue(pid_alive(second))
        (self.root / "unblock").touch()
        self.status(other, "idle")

    def test_kimi_gateway_lease_blocks_other_sessions(self):
        route, other = self.create("kimi"), self.create("kimi")
        self.assertEqual(self.send(route, "block")[0], 202)
        self.assertEqual(wait_for(lambda: self.fixture("kimi-args.json"))["prompt"], "block")
        busy = self.server.app.catalog.busy_reason("kimi")
        self.assertTrue(busy)
        self.assertEqual(self.send(other, "parallel")[0], 409)
        self.assertEqual(self.detail(other)["messages"], [])
        (self.root / "unblock").touch()
        self.status(route, "idle")
        self.assertFalse(self.server.app.catalog.busy_reason("kimi"))
        self.assertEqual(self.send(other, "parallel")[0], 202)
        self.status(other, "idle")

    def test_codex_app_server_permission_decisions(self):
        route = self.create(mode="manual")
        for prompt, option, native in (
                ("Request approval", "allow_once", "accept"),
                ("Request approval", "reject_once", "decline"),
                ("Request approval limited", "reject_once", "decline")):
            self.assertEqual(self.send(route, prompt, key=prompt + option)[0], 202)
            permission, = self.status(route, "awaiting_permission")["pending_permissions"]
            self.assertIn("echo", permission["detail"])
            self.assertEqual(self.fixture("codex-args.json")["thread"]["approvalsReviewer"], "user")
            self.assertEqual(self.api("PATCH", route, {"mode": "workspace"})[0], 409)
            expected = ["reject_once"] if prompt.endswith("limited") else ["allow_once", "reject_once"]
            self.assertEqual([row["id"] for row in permission["options"]], expected)
            body = {"request_id": permission["request_id"], "option_id": option}
            self.assertEqual(self.api("POST", route + "/permission", body)[0], 200)
            self.status(route, "idle")
            self.assertEqual(self.fixture("codex-decision.json"), {"decision": native})

        self.assertEqual(self.send(route, "Request scoped permission", key="scoped")[0], 202)
        permission, = self.status(route, "awaiting_permission")["pending_permissions"]
        self.assertIn("network", permission["detail"])
        self.assertEqual(self.api("POST", route + "/permission", {
            "request_id": permission["request_id"], "option_id": "allow_once"})[0], 200)
        self.status(route, "idle")
        self.assertEqual(self.fixture("codex-decision.json"), {
            "permissions": {"network": {"enabled": True}}, "scope": "turn"})

        for mode, sandbox in (("plan", "read-only"), ("workspace", "workspace-write")):
            self.assertEqual(self.api("PATCH", route, {"mode": mode})[0], 200)
            self.assertEqual(self.send(route, "Request approval", key=mode)[0], 202)
            self.status(route, "idle")
            params = self.fixture("codex-args.json")["thread"]
            self.assertEqual((params["approvalPolicy"], params["sandbox"]), ("never", sandbox))
            self.assertEqual(self.fixture("codex-decision.json"), {"decision": "cancel"})
        self.assertEqual(sum(event["type"] == "permission_request" for event in self.events(route)), 4)

    def test_codex_app_server_permissions_expire(self):
        route = self.create()
        with patch("gateway.codex_client.PERMISSION_TIMEOUT", 0):
            self.assertEqual(self.send(route, "Request approval")[0], 202)
            self.assertEqual(self.status(route, "idle")["pending_permissions"], [])
        self.assertEqual(self.fixture("codex-decision.json"), {"decision": "cancel"})

    def test_acp_interactive_allow_reject_plan_and_replay(self):
        route = self.create("antigravity", effort="low")
        for i, (mode, option, native) in enumerate((
                ("default", "allow_once", "yes"), ("default", "reject_once", "no"),
                ("plan", "reject_once", "no"))):
            if mode == "plan":
                self.assertEqual(self.api("PATCH", route, {"mode": mode})[0], 200)
            self.assertEqual(self.send(route, "permission", str(i))[0], 202)
            detail = self.status(route, "awaiting_permission")
            permission, = detail["pending_permissions"]
            request = permission["request_id"]
            self.assertNotIn(ENV_SECRET, permission["detail"])
            self.assertEqual(self.send(route, "permission", str(i))[0], 200)
            if mode == "plan":
                self.assertEqual([opt["id"] for opt in permission["options"]], ["reject_once"])
                self.assertEqual(self.api("POST", route + "/permission",
                                          {"request_id": request, "option_id": "allow_once"})[0], 409)
            body = {"request_id": request, "option_id": option}
            self.assertEqual(self.api("POST", route + "/permission", body)[0], 200)
            self.assertEqual(self.api("POST", route + "/permission", body)[0], 409)
            self.status(route, "idle" if option == "allow_once" else "error")
            self.assertEqual(self.fixture("acp-decision.json"),
                             {"mode": "auto" if mode == "default" else mode, "optionId": native, "outcome": "selected"})
        all_events = self.events(route)
        self.assertEqual(self.events(route, after=all_events[3]["event_id"], header=True), all_events[4:])
        self.assertEqual(self.events(route, after=all_events[3]["event_id"]), all_events[4:])
        self.assertEqual(sum(event["type"] == "permission_request" for event in all_events), 3)
        delta = "".join(event["payload"]["delta"] for event in all_events if event["type"] == "text_delta")
        self.assertIn("Часть ответа. [REDACTED] [REDACTED]. Готово.", delta)
        for secret in (FILE_SECRET, ENV_SECRET, REGEX_SECRET):
            self.assertNotIn(secret, json.dumps(self.detail(route)))
            self.assertNotIn(secret, json.dumps(all_events))
        pid = self.fixture("acp-pid.json")["pid"]
        self.assertEqual(self.api("DELETE", route)[0], 200)
        wait_for(lambda: not pid_alive(pid))
        self.assertEqual(self.api("GET", route)[0], 404)

    @patch("gateway.acp_client.permission_timeout", new=lambda env: 1)
    def test_acp_empty_timeout_persists_the_configured_timeout_and_streams_the_reason(self):
        route = self.create("antigravity", effort="low")
        self.assertEqual(self.send(route, "empty timeout")[0], 202)
        self.status(route, "awaiting_permission")
        detail = self.status(route, "error")
        expected = "Ход прерван: истекло время ожидания разрешения (1 с) на «Edit»."
        self.assertEqual(detail["last_error"], expected)
        self.assertEqual(detail["pending_permissions"], [])
        self.assertEqual(self.fixture("acp-decision.json")["outcome"], "cancelled")
        events = self.events(route)
        self.assertEqual([event["payload"]["decision"] for event in events
                          if event["type"] == "permission_resolved"], ["cancelled"])
        self.assertEqual(events[-1]["payload"]["system_message"], expected)
        self.assertEqual(events[-1]["payload"]["message_id"], detail["messages"][-1]["id"])
        self.assertEqual([message["role"] for message in detail["messages"]], ["user", "system"])

    def test_acp_empty_rejection_and_failed_tool_are_visible_without_a_blank_assistant(self):
        for scenario, title in (("empty rejection", "Edit"), ("empty rejection cancelled", "Edit"),
                                ("empty tool failure", "Broken [REDACTED]")):
            with self.subTest(scenario=scenario):
                route = self.create("antigravity", effort="low")
                self.assertEqual(self.send(route, scenario)[0], 202)
                if scenario.startswith("empty rejection"):
                    request, = self.status(route, "awaiting_permission")["pending_permissions"]
                    self.assertEqual(self.api("POST", route + "/permission",
                                              {"request_id": request["request_id"], "option_id": "reject_once"})[0], 200)
                detail = self.status(route, "error")
                message = detail["messages"][-1]
                expected = f"Ход прерван: отказано в разрешении или ошибка инструмента «{title}»."
                self.assertEqual((message["role"], message["text"]), ("system", expected))
                self.assertTrue(message["thinking"])
                self.assertTrue(message["tools"])
                events = self.events(route)
                self.assertEqual(events[-1]["payload"]["system_message"], expected)
                self.assertNotIn(ENV_SECRET, json.dumps(events))
                self.assertFalse(any(event["type"] == "text_delta" for event in events))

    @patch("gateway.acp_client.permission_timeout", new=lambda env: 1)
    def test_acp_partial_response_is_preserved_with_a_system_warning(self):
        for scenario, warning in (
            ("partial timeout", "Ход прерван: истекло время ожидания разрешения (1 с) на «Edit»."),
            ("partial rejection", "Ход прерван: отказано в разрешении или ошибка инструмента «Edit»."),
        ):
            with self.subTest(scenario=scenario):
                route = self.create("antigravity", effort="low")
                self.assertEqual(self.send(route, scenario)[0], 202)
                request, = self.status(route, "awaiting_permission")["pending_permissions"]
                if scenario == "partial rejection":
                    self.assertEqual(self.api("POST", route + "/permission", {
                        "request_id": request["request_id"], "option_id": "reject_once",
                    })[0], 200)
                detail = self.status(route, "error")
                assistant, system = detail["messages"][-2:]
                self.assertEqual((assistant["role"], assistant["text"]), ("assistant", "Частичный ответ."))
                self.assertEqual((system["role"], system["text"]), ("system", warning))
                self.assertEqual(detail["last_error"], warning)
                notice, done = self.events(route)[-2:]
                self.assertEqual((done["type"], done["payload"]["stop_reason"], done["payload"]["message_id"]),
                                 ("turn_done", "error", assistant["id"]))
                self.assertNotIn("system_message", done["payload"])
                self.assertEqual((notice["type"], notice["payload"]["message"]), ("notice", warning))

    def test_acp_auto_approves_only_the_offered_single_use_option_for_read_only_mcp(self):
        route = self.create("antigravity", effort="low", mode="plan")
        for scenario in ("MCP fixture", "MCP second fixture"):
            self.assertTrue(read_only_mcp(AGY_PERMISSION_FIXTURES[scenario]))
            self.assertEqual(self.send(route, scenario, scenario)[0], 202)
            detail = self.status(route, "idle")
            self.assertEqual(detail["messages"][-1]["text"], "MCP answer")
            self.assertEqual(self.fixture("acp-decision.json"), {
                "mode": "plan", "outcome": "selected", "optionId": "allow_once",
            })
        self.assertFalse(any(ev["type"] == "permission_request" for ev in self.events(route)))

    def test_acp_real_shell_request_requires_explicit_permission(self):
        self.assertFalse(read_only_mcp(AGY_PERMISSION_FIXTURES["shell fixture"]))
        route = self.create("antigravity", effort="low")
        self.assertEqual(self.send(route, "shell fixture")[0], 202)
        request, = self.status(route, "awaiting_permission")["pending_permissions"]
        self.assertEqual(request["tool"], "execute")
        self.assertEqual(json.loads(request["detail"]), AGY_PERMISSION_FIXTURES["shell fixture"]["rawInput"])
        self.assertFalse((self.root / "acp-decision.json").exists())
        self.assertEqual(self.api("POST", route + "/permission", {
            "request_id": request["request_id"], "option_id": "reject_once",
        })[0], 200)
        self.status(route, "error")
        self.assertEqual(self.fixture("acp-decision.json")["optionId"], "reject_once")

    def test_acp_deny_does_not_grant_permissions_or_wait_for_user(self):
        route = self.create("antigravity", "deny", effort="low")
        self.assertEqual(self.send(route, "MCP fixture")[0], 202)
        self.status(route, "idle")
        self.assertEqual(self.fixture("acp-decision.json"), {"mode": "default", "outcome": "cancelled"})
        self.assertFalse(any(event["type"] == "permission_request" for event in self.events(route)))
        self.assertEqual(self.api("PATCH", route, {"mode": "default"})[0], 200)
        self.assertEqual(self.send(route, "permission", "confirm")[0], 202)
        request, = self.status(route, "awaiting_permission")["pending_permissions"]
        self.assertEqual(self.api("POST", route + "/permission", {
            "request_id": request["request_id"], "option_id": "allow_once",
        })[0], 200)
        self.status(route, "idle")
        self.assertEqual(self.fixture("acp-decision.json")["optionId"], "yes")

    def test_acp_mcp_allowlist_fails_closed(self):
        for server, method in (("bsl-nav", "bsl_find_definition"), ("brain", "get_rules"),
                               ("xbsl-docs", "get_document")):
            self.assertTrue(read_only_mcp({"kind": "other", "rawInput": {"server": server, "tool": method}}))
        execute = AGY_PERMISSION_FIXTURES["MCP fixture"]
        native_raw = execute["rawInput"]
        for raw_input in ({"ServerName": "bsl-nav", "ToolName": "bsl_find_definition"},
                          {"serverName": "bsl-nav", "toolName": "bsl_find_definition", "arguments": {}},
                          {"server": "bsl-nav", "tool": "bsl_find_definition", "arguments": {}}):
            self.assertTrue(read_only_mcp({**execute, "rawInput": raw_input}))
        raw = {"serverName": "bsl-nav", "toolName": "bsl_search_code"}
        tool = {"kind": "other", "title": "bsl-nav bsl_search_code", "rawInput": raw}
        cases = [
            {**execute, "kind": kind} for kind in ("edit", "write", "delete", "move", "fetch", "", None)
        ] + [
            {**execute, "rawInput": {**native_raw, key: value}} for key, value in (
                ("CommandLine", "echo x"), ("Path", "sample.txt"), ("Content", "sample"), ("Script", "sample"),
                ("ServerName", "untrusted"), ("ToolName", "untrusted"), ("Arguments", "invalid"), ("arguments", {}),
            )
        ] + [
            {**execute, "title": "MCP Tool bsl_find_usages"},
            {**execute, "title": "MCP Tool untrusted", "rawInput": {**native_raw, "ToolName": "untrusted"}},
            {**tool, "kind": "execute"},
        ] + [
            {**tool, "rawInput": value} for value in (json.dumps(raw), {"CommandLine": tool["title"]},
                {**raw, "toolName": "bsl_search_code_more"}, {**raw, "serverName": "brain"},
                {**raw, "serverName": ["bsl-nav"]}, {**raw, "toolName": {"method": "bsl_search_code"}},
                {**raw, "server": "untrusted"}, {**raw, "CommandLine": "echo x"},
                {**raw, "arguments": "command"}, None)
        ] + [{**tool, "name": "run_command"}]
        always = {"optionId": "always", "kind": "allow_always"}
        approve = {"optionId": "yes", "kind": "allow_once"}
        turn = Mock()
        turn.cancelled.is_set.return_value = False
        with patch("gateway.acp_client.Child"), patch.object(AcpClient, "send") as send:
            client = AcpClient([], {}, str(self.work))
            client.native_id = "fixture"
            for candidate in cases:
                with self.subTest(candidate=candidate):
                    self.assertFalse(read_only_mcp(candidate))
            for candidate, options in ([(case, [approve, always]) for case in cases]
                                       + [(execute, [always]), (execute, [approve, {**always, "optionId": "yes"}]),
                                          (execute, [approve, {**approve, "optionId": "other-yes"}])]):
                with self.subTest(candidate=candidate, options=options):
                    turn.ask.reset_mock()
                    client.ask(turn, "rpc", {"sessionId": "fixture", "toolCall": candidate, "options": options}, True)
                    turn.ask.assert_called_once()
                    send.assert_not_called()
                    self.assertNotIn("allow_always", {option["id"] for option in turn.ask.call_args[0][0]["options"]})

    def test_acp_permission_timeout_is_bounded(self):
        self.assertEqual(permission_timeout({}), 600)
        for value, seconds in (("", 600), ("bad", 600), ("-1", 600), ("0", 600),
                               ("1", 30), ("30", 30), ("42", 42), ("3600", 3600), ("99999999999999999999", 3600)):
            with self.subTest(value=value):
                self.assertEqual(permission_timeout({PERMISSION_TIMEOUT_ENV: value}), seconds)

    def test_acp_cancel_restart_and_shutdown(self):
        route = self.create("antigravity", effort="low")
        self.send(route, "cancel")
        self.status(route, "awaiting_permission")
        pid = self.fixture("acp-pid.json")["pid"]
        self.assertEqual(self.api("POST", route + "/interrupt")[0], 200)
        self.assertEqual(self.status(route, "stopped")["pending_permissions"], [])
        self.assertTrue(self.fixture("acp-cancel.json")["seen"])
        wait_for(lambda: not pid_alive(pid))
        self.send(route, "restored", key="second")
        self.assertEqual(self.status(route, "idle")["session"]["native_session_id"], ACP_NATIVE)
        self.assertEqual(self.fixture("acp-load.json"), {"id": ACP_NATIVE})
        pid = self.fixture("acp-pid.json")["pid"]
        previous = self.detail(route)
        token, port = self.token, self.port
        self.stop_server()
        self.assertFalse(pid_alive(pid))
        with self.assertRaises(OSError):
            http.client.HTTPConnection("127.0.0.1", port, timeout=.5).connect()
        self.start_server()
        self.assertEqual(self.token, token)
        current = self.detail(route)
        self.assertNotEqual(current.pop("epoch"), previous.pop("epoch"))
        self.assertEqual(current, previous)

    def test_multihost_sessions_sse_epoch_and_offline(self):
        remote_dir, locks = self.root / "remote-state", self.root / "remote-locks"
        env = {**self.env, "ORCH_HOST_ID": "remote", "ORCH_REMOTE_HOSTS": "{}"}
        env.pop("ORCH_REMOTE_HOSTS_FILE", None)
        options = {"local": self.local, "home": self.root, "environ": env,
                   "command": self.command, "quota_factory": self.quota_factory}
        with patch("gateway.server.clean_droid_settings"):
            remote = GatewayServer(0, remote_dir, locks, **options)
        remote_thread = threading.Thread(target=remote.serve_forever, kwargs={"poll_interval": .05})
        remote_thread.start()

        def stop_remote():
            if remote_thread.is_alive():
                remote.shutdown()
                remote.server_close()
                remote_thread.join(3)
                self.assertFalse(remote_thread.is_alive())

        self.addCleanup(stop_remote)
        port = remote.server_address[1]
        secret = remote.app.token
        # The transport port may differ from the Host expected behind the SSH forward.
        forwarded_port = 47452 if port != 47452 else 47453
        remote.hosts = {f"127.0.0.1:{forwarded_port}"}
        entries = {"remote": {"url": f"http://127.0.0.1:{port}", "token_file": "../remote-state/orch-gateway.token",
                              "label": "Remote " + secret, "ssh_target": "runner@example.test",
                              "remote_port": forwarded_port}}
        self.stop_server()
        self.env.pop("ORCH_REMOTE_HOSTS", None)
        self.env.pop("ORCH_REMOTE_HOSTS_FILE", None)
        (self.data_dir / "hosts.json").write_text(json.dumps(entries), encoding="utf-8")
        self.start_server()

        status, data, _ = self.api("GET", "/api/hosts")
        self.assertEqual(status, 200, data)
        local, upstream = data["hosts"]
        self.assertTrue(local["local"])
        self.assertFalse(upstream["local"])
        self.assertEqual([row["host_id"] for row in (local, upstream)], ["local", "remote"])
        self.assertTrue(local["online"] and upstream["online"])
        self.assertNotEqual(local["epoch"], upstream["epoch"])
        self.assertNotIn(secret, json.dumps(data))
        expected_cmd = (f"ssh -N -L 127.0.0.1:{port}:127.0.0.1:{forwarded_port} "
                        "-o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 runner@example.test")
        self.assertEqual(upstream["ssh_command"], expected_cmd)
        self.assertEqual(self.api("GET", "/api/hosts", auth=False)[0], 401)

        cli_args = [sys.executable, "-X", "utf8", "-m", "gateway", "hosts"]
        command = subprocess.check_output(cli_args + ["tunnel-cmd", "remote", "--data-dir", str(self.data_dir)],
                                          cwd=ROOT, env=self.env, encoding="utf-8").strip()
        self.assertEqual(command, expected_cmd)
        rows = subprocess.check_output(cli_args + ["status", "--data-dir", str(self.data_dir), "--port", str(self.port)],
                                       cwd=ROOT, env=self.env, encoding="utf-8")
        self.assertNotIn(secret, rows)
        self.assertEqual(json.loads(rows)["hosts"], [{**row, "status": "online"} for row in data["hosts"]])

        prefix = "/api/hosts/remote"
        for route in ("/api/hosts", "/api/hosts/local/api/health", "/api/design/status",
                      "/api/%2e%2e/health", "/api/history/codex/.."):
            with self.subTest(route=route):
                self.assertEqual(self.api("GET", prefix + route)[0], 404)
        self.assertEqual(self.api("GET", prefix + "/api/health?token=x")[0], 403)
        self.assertEqual(self.api("GET", prefix + "/api/health", auth=False)[0], 401)

        code, created, _ = self.api("POST", prefix + "/api/sessions",
                                    {"provider": "codex", "mode": "default", "cwd": str(self.work)})
        self.assertEqual(code, 201, created)
        sid = created["session"]["id"]
        route = prefix + "/api/sessions/" + sid
        stream = prefix + "/api/events"
        self.assertEqual(self.detail("/api/sessions")["sessions"], [])
        conn, response = self.conn("GET", stream)
        with closing(conn), response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("X-Accel-Buffering"), "no")
            old = self.receive(response)
            self.assertEqual((old["type"], old["host_id"], old["epoch"]), ("snapshot", "remote", upstream["epoch"]))
            self.assertEqual([s["id"] for s in old["payload"]["sessions"]], [sid])
            self.assertEqual(self.detail("/api/hosts")["hosts"][1]["attention_count"], 0)
            self.assertEqual(self.send(route, "hello remote " + secret)[0], 202)
            self.assertEqual(self.receive(response)["event_id"], old["event_id"] + 1)

        detail = self.status(route, "idle")
        events = self.events(route)
        self.assertEqual(self.events(route, after=events[0]["event_id"], header=True), events[1:])
        self.assertTrue(any(event["type"] == "turn_done" for event in events))
        self.assertTrue(all((ev["host_id"], ev["epoch"]) == ("remote", upstream["epoch"]) for ev in events))
        self.assertNotIn(secret, json.dumps([detail, events]))
        self.assertEqual(self.detail("/api/hosts")["hosts"][1]["attention_count"], 1)
        quotas = self.detail("/api/hosts/quotas")
        self.assertTrue(all(row["online"] for row in quotas["hosts"]))
        codex = next(pool for pool in quotas["pools"] if pool["subscription_pool_ref"] == "codex")
        self.assertEqual([row["host_id"] for row in codex["readings"]], ["local", "remote"])

        # Restart the gateway behind the same TCP endpoint, retaining its SQLite data and token.
        remote.app.stop()
        remote.app.close()
        with patch("gateway.server.clean_droid_settings"):
            remote.app = Gateway(remote_dir, locks, **options)
        self.assertNotEqual(remote.app.epoch, upstream["epoch"])
        route_headers = {"Last-Event-ID": str(events[-1]["event_id"]), "X-Expected-Epoch": upstream["epoch"]}
        conn, response = self.conn("GET", route + "/stream", headers=route_headers)
        with closing(conn), response:
            snapshot = self.receive(response)
            self.assertEqual(snapshot["type"], "snapshot")
            self.assertEqual(snapshot["epoch"], remote.app.epoch)
            self.assertEqual(snapshot["payload"]["session"]["id"], sid)
            self.assertEqual(self.send(route, "after restart", "remote-restart")[0], 202)
            self.assertGreater(self.receive(response)["event_id"], snapshot["event_id"])

        conn, response = self.conn("GET", stream, headers={
            "Last-Event-ID": str(old["event_id"]), "X-Expected-Epoch": upstream["epoch"]})
        with closing(conn), response:
            snapshot = self.receive(response)
            self.assertEqual((snapshot["type"], snapshot["epoch"]), ("snapshot", remote.app.epoch))
            self.assertEqual(snapshot["event_id"], snapshot["payload"]["through_event_id"])
            self.assertEqual([s["id"] for s in snapshot["payload"]["sessions"]], [sid])
        self.status(route, "idle")
        stop_remote()
        for path in (route, stream):
            status, data, _ = self.api("GET", path)
            self.assertEqual((status, data), (503, {"error": "Удалённый хост недоступен."}))
        self.assertFalse(self.detail("/api/hosts")["hosts"][1]["online"])
        self.assertEqual(self.detail("/api/hosts/quotas")["hosts"][1],
                         {"host_id": "remote", "online": False, "stale": True, "updated_at": None})
        self.assertEqual(self.detail("/api/health")["epoch"], local["epoch"])
        self.assertTrue(self.create().startswith("/api/sessions/"))

    def test_remote_config_rejects_unsafe_hosts_and_shell_arguments(self):
        good = {"url": "http://[::1]:47452", "token": "fixture-remote-secret", "label": "Remote",
                "ssh_target": "runner@example.test", "remote_port": 47452}
        for ident, options in [
            *[("r", {"url": url}) for url in ("http://example.test", "http://127.0.0.2", "http://127.1",
                                              "http://localhost", "http://127.0.0.1@other.test",
                                              "http://127.0.0.1:1234/a", "http://127.0.0.1:0")],
            ("local", {}), ("this_gateway", {}), ("../remote", {}),
            ("r", {"ssh_target": "-oProxyCommand=bad"}), ("r", {"ssh_target": "host&bad"}),
            ("r", {"token": "private\r\nInjected: header"}),
        ]:
            with self.subTest(host=ident, fields=list(options)):
                with self.assertRaisesRegex(RuntimeError, "ORCH_REMOTE_HOSTS"):
                    load_hosts(self.data_dir, {"ORCH_REMOTE_HOSTS": json.dumps({ident: {**good, **options}})},
                               "this_gateway")
        host = load_hosts(self.data_dir, {"ORCH_REMOTE_HOSTS": json.dumps({"r": good})}, "local")["r"]
        self.assertNotIn(good["token"], repr(host))
        self.assertIn("-L [::1]:47452:127.0.0.1:47452 ", host.tunnel_command())

    def test_quota_pool_grouping_and_freshness(self):
        recent = datetime.now(timezone.utc)
        codex = {"provider": "codex", "windows": [{"id": "weekly", "subscription_pool_ref": "shared",
                                                   "remaining_pct": 30}]}
        result = quotas_by_pool([
            ("local", {"updated_at": recent.isoformat(), "providers": [codex]}),
            ("remote", {"updated_at": (recent - timedelta(hours=2)).isoformat(),
                        "providers": [{**codex, "provider": "codex-other"}]}),
            ("offline", None),
        ])
        pool, = result["pools"]
        self.assertEqual(pool["subscription_pool_ref"], "shared")
        self.assertEqual([reading["stale"] for reading in pool["readings"]], [False, True])
        self.assertEqual([row["stale"] for row in result["hosts"]], [False, True, True])

    def test_sleep_conflicts_close_and_resume_acp(self):
        route = self.create("antigravity", effort="low")
        sid = route.rsplit("/", 1)[-1]
        store, manager = self.server.app.store, self.server.app.manager
        self.assertEqual(self.send(route, "permission")[0], 202)
        data = self.status(route, "awaiting_permission")
        pid = self.fixture("acp-pid.json")["pid"]
        # Isolate each guard from the others after checking a real pending request.
        self.assertEqual(self.api("POST", route + "/sleep")[0], 409)
        self.assertEqual(self.api("POST", route + "/permission", {
            "request_id": data["pending_permissions"][0]["request_id"], "option_id": "allow_once"})[0], 200)
        self.status(route, "idle")
        with store.transaction():
            store.status(sid, "t_guard", "working")
        self.assertEqual(self.api("POST", route + "/sleep")[0], 409)
        with store.transaction():
            store.status(sid, "t_guard", "idle")
            store.enqueue(sid, "q_" + "0" * 32, "key", "queued", [])
        self.assertEqual(self.api("POST", route + "/sleep")[0], 409)
        with store.transaction():
            store.db.execute("DELETE FROM queued_messages WHERE session_id=?", (sid,))
            store.db.execute("INSERT INTO pending_permissions VALUES('guard',?,'t_guard','{}',NULL)", (sid,))
        self.assertEqual(self.api("POST", route + "/sleep")[0], 409)
        with store.transaction():
            store.db.execute("DELETE FROM pending_permissions WHERE request_id='guard'")
        self.assertTrue(pid_alive(pid))
        conn, response = self.conn("GET", "/api/events")
        with closing(conn), response:
            self.receive(response)
            status, body, _ = self.api("POST", route + "/sleep")
            self.assertEqual(status, 200, body)
            session = body["session"]
            self.assertEqual(session["sleeping"], 1)
            self.assertTrue(session["slept_at"])
            event = self.receive(response)
            self.assertEqual(event["payload"]["session"]["slept_at"], session["slept_at"])
        self.assertNotIn(sid, manager.acp)
        self.assertFalse(pid_alive(pid))
        self.assertEqual(self.api("POST", route + "/sleep")[1]["session"]["slept_at"], session["slept_at"])
        self.assertEqual(self.send(route, "a new turn", key="wake")[0], 202)
        awake = self.status(route, "idle")["session"]
        self.assertEqual((awake["sleeping"], awake["slept_at"], awake["native_session_id"]), (0, "", ACP_NATIVE))
        self.assertEqual(self.fixture("acp-load.json"), {"id": ACP_NATIVE})
        self.assertEqual(self.fixture("acp-load-cwd.json"), {"cwd": str(self.work)})

    def test_sleep_restore_failure_preserves_native_session(self):
        from gateway.process import ClientError

        route = self.create("antigravity", effort="low")
        self.send(route, "done")
        self.status(route, "idle")
        asleep = self.api("POST", route + "/sleep")[1]["session"]
        with patch("gateway.manager.AcpClient.run", side_effect=ClientError("session/load: Session not found")) as run:
            for attempt in range(2):
                self.assertEqual(self.send(route, "resume", key="wake-" + str(attempt))[0], 202)
                failed = self.status(route, "error")
                self.assertIn("session/load", failed["last_error"])
                row = failed["session"]
                self.assertEqual((row["sleeping"], row["slept_at"], row["native_session_id"]),
                                 (1, asleep["slept_at"], asleep["native_session_id"]))
            self.assertEqual(run.call_count, 2)

    def test_autosleep_config_and_idle_threshold(self):
        self.stop_server()
        self.env["ORCH_AUTOSLEEP_SEC"] = "0"
        self.start_server()
        self.assertIsNone(self.server.app.manager.autosleep_worker)
        self.stop_server()
        self.env["ORCH_AUTOSLEEP_SEC"] = "1"
        self.start_server()
        active = self.create("antigravity", effort="low")
        idle = self.create("antigravity", effort="low")
        self.send(active, "permission")
        self.status(active, "awaiting_permission")
        self.send(idle, "done")
        self.assertEqual(self.status(idle, "idle")["session"]["sleeping"], 0)
        wait_for(lambda: self.detail(idle)["session"]["sleeping"] == 1)
        self.assertEqual(self.detail(active)["session"]["sleeping"], 0)
        self.assertNotIn(idle.rsplit("/", 1)[-1], self.server.app.manager.acp)

    def test_host_id_epoch_and_global_sequence(self):
        self.env.pop("ORCH_HOST_ID", None)
        self.stop_server()
        (self.data_dir / "host_id").unlink(missing_ok=True)
        self.start_server()
        first = self.detail("/api/health")
        self.assertEqual(first["host_id"], "local")
        self.assertEqual((self.data_dir / "host_id").read_text().strip(), "local")
        self.stop_server()
        (self.data_dir / "host_id").write_text("windows-pc\n", encoding="ascii")
        self.start_server()
        second = self.detail("/api/health")
        self.assertEqual(second["host_id"], "windows-pc")
        self.assertNotEqual(first["epoch"], second["epoch"])
        self.stop_server()
        self.env["ORCH_HOST_ID"] = "from-env"
        self.start_server()
        third = self.detail("/api/health")
        self.assertEqual(third["host_id"], "from-env")
        self.assertNotEqual(second["epoch"], third["epoch"])
        conn, response = self.conn("GET", "/api/events")
        with closing(conn), response:
            snapshot = self.receive(response)
            self.create()
            update = self.receive(response)
        for event in (snapshot, update):
            self.assertEqual((event["host_id"], event["epoch"]), (third["host_id"], third["epoch"]))
        self.assertEqual(snapshot["seq"], snapshot["payload"]["through_event_id"])
        self.assertEqual(update["seq"], snapshot["seq"] + 1)

    def test_search_redacted_title_messages_and_native_aliases(self):
        _, journal = self.native_journals()
        with journal.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "user", "message": {"role": "user", "content": "Журнальный маяк " + REGEX_SECRET}}) + "\n")
        history = self.server.app.manager.history
        wait_for(lambda: not history.indexed()[1])
        one = self.create("claude", title="Заголовочный маяк " + FILE_SECRET)
        other = self.root / "other"
        other.mkdir()
        two = self.create(cwd=str(other))
        one_id, two_id = (route.rsplit("/", 1)[-1] for route in (one, two))
        store = self.server.app.store
        with store.transaction():
            store.native(one_id, CLAUDE_NATIVE)
            store.message(one_id, "assistant", "Текстовый маяк " + REGEX_SECRET)
            store.message(two_id, "user", "Текстовый маяк " + FILE_SECRET)

        def search(q, **params):
            return self.detail("/api/search?" + urlencode({"q": q, **params}))["items"]

        hits = search("МАЯК")
        self.assertEqual({h["session_id"] for h in hits}, {one_id, two_id})
        self.assertEqual(len(hits), 2)
        self.assertNotIn(FILE_SECRET, json.dumps(hits))
        self.assertNotIn(REGEX_SECRET, json.dumps(hits))
        external, = search("Журнальный маяк")
        self.assertEqual((external["source"], external["session_id"]), ("native", one_id))
        self.assertIn("[REDACTED]", external["snippet"])
        hit, = search('"Текстовый маяк"', cwd=str(other), limit=1)
        self.assertEqual(hit["session_id"], two_id)
        self.assertEqual(search(REGEX_SECRET), [])
        self.assertEqual(search("example_fake_secret_123456789"), [])
        self.assertEqual(self.api("PATCH", one, {"title": "Renamed"})[0], 200)
        self.assertEqual(search("Заголовочный"), [])
        self.assertEqual(self.api("POST", one + "/trash")[0], 200)
        self.assertEqual(search("Журнальный маяк"), [])
        self.assertEqual([r["session_id"] for r in search("Текстовый")], [two_id])
        with store.changed:
            self.assertFalse(store.db.execute("SELECT 1 FROM messages_fts WHERE session_id=?", (one_id,)).fetchone())
        self.assertEqual(self.api("POST", one + "/restore")[0], 200)
        self.assertTrue(search("Текстовый", cwd=str(self.work)))
        self.assertEqual(self.api("DELETE", two)[0], 200)
        self.assertEqual(search("Текстовый", cwd=str(other)), [])
        self.assertEqual(self.api("GET", "/api/search?q=needle", auth=False)[0], 401)
        self.assertEqual(self.api("GET", "/api/search?q=needle&limit=0")[0], 400)
        with patch("gateway.history.SEARCH_FILES_PER_PAGE", 1):
            page = self.detail("/api/search?q=missingsearchterm")
            self.assertEqual((page["items"], page["next_offset"]), ([], 1))
            page = self.detail("/api/search?q=missingsearchterm&offset=1")
            self.assertEqual((page["items"], page["next_offset"]), ([], 2))

    def test_projects_scope_task_key_and_unread_replies(self):
        self.native_journals()
        wait_for(lambda: not self.server.app.manager.history.indexed()[1])
        (self.work / ".git").mkdir()
        elsewhere = self.root / "plain"
        elsewhere.mkdir()
        main = self.create("antigravity")
        extra = self.create(cwd=str(elsewhere))

        def projects():
            return {p["cwd"]: p for p in self.detail("/api/projects")["projects"]}

        before = projects()
        scoped = before[str(self.work)]
        self.assertTrue(scoped["is_git"])
        self.assertGreater(scoped["session_count"], 1)
        self.assertFalse(before[str(elsewhere)]["is_git"])
        self.assertEqual(before[str(elsewhere)]["session_count"], 1)
        self.assertEqual(scoped["attention_count"], 0)
        query = "/api/sessions?" + urlencode({"project_id": scoped["project_id"]})
        self.assertEqual([s["id"] for s in self.detail(query)["sessions"]], [main.split("/")[-1]])
        both = "/api/sessions?" + urlencode([("cwd", str(self.work)), ("cwd", str(elsewhere))])
        self.assertEqual({s["id"] for s in self.detail(both)["sessions"]}, {r.split("/")[-1] for r in (main, extra)})
        status, body, _ = self.api("POST", "/api/sessions", {"provider": "codex", "project_id": scoped["project_id"],
                                                             "task_key": "INF-118"})
        self.assertEqual(status, 201, body)
        self.assertEqual((body["session"]["cwd"], body["session"]["task_key"]), (str(self.work), "INF-118"))
        self.send(main, "completed")
        completed = self.status(main, "idle")["session"]
        self.assertGreater(completed["last_reply_event_id"], 0)
        self.assertEqual(projects()[str(self.work)]["attention_count"], 1)
        self.assertEqual(self.api("PATCH", main, {"read_reply_event_id": completed["last_reply_event_id"]})[0], 200)
        self.assertEqual(projects()[str(self.work)]["attention_count"], 0)
        self.assertEqual(self.api("POST", extra + "/trash")[0], 200)
        self.assertNotIn(str(elsewhere), projects())

    def test_delete_active_tree_and_shutdown_active_acp(self):
        codex = self.create()
        acp = self.create("antigravity", effort="low")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            codex_turn = pool.submit(self.send, codex, "block tree")
            acp_turn = pool.submit(self.send, acp, "cancel")
            self.assertEqual(codex_turn.result()[0], 202)
            self.assertEqual(acp_turn.result()[0], 202)
        self.status(acp, "awaiting_permission")
        child = wait_for(lambda: self.fixture("descendant.json"))["pid"]
        acp_pid = self.fixture("acp-pid.json")["pid"]
        self.assertEqual(self.api("GET", "/api/health", auth=False)[1]["active_sessions"], 2)
        self.assertEqual(self.api("DELETE", codex)[0], 200)
        wait_for(lambda: not pid_alive(child))
        self.stop_server()
        self.assertFalse(pid_alive(acp_pid))
        self.assertTrue(self.fixture("acp-cancel.json")["seen"])
        self.start_server()
        self.assertEqual(self.status(acp, "stopped")["pending_permissions"], [])
        self.assertEqual(self.api("GET", codex)[0], 404)

    def test_models_quota_cache_and_session_list(self):
        (self.root / ".codex").mkdir()
        cache = self.root / ".codex/models_cache.json"
        cache.write_text(json.dumps({"models": [{"slug": "gpt-test-sol", "visibility": "list",
                                                "supported_reasoning_levels": [{"effort": "ultra"}]}]}),
                         encoding="utf-8")
        kimi = self.root / ".kimi-code/locks/sessions"
        kimi.mkdir(parents=True)
        (kimi / "native.lock").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        models = {item["provider"]: item for item in self.api("GET", "/api/models")[1]["models"]}
        self.assertEqual({name for name, item in models.items() if item["supported"]},
                         {"antigravity", "codex", "claude", "kimi", "qwen", "factory", "glm-zai", "workmate"})
        self.assertTrue(models["codex"]["pult_key"])
        self.assertIn({"id": "gpt-test-sol", "efforts": ["ultra"]}, models["codex"]["models"])
        self.assertTrue(models["kimi"]["busy"])
        status, _, _ = self.api("POST", "/api/quotas/refresh")
        self.assertEqual(status, 200)
        status, quota, headers = self.api("POST", "/api/quotas/refresh")
        self.assertEqual(status, 429)
        self.assertGreater(int(headers["Retry-After"]), 0)
        self.assertIsInstance(quota.get("error"), str)
        self.assertIn(f"{quota['retry_after']} с.", quota["error"])
        expected_prefix = "Обновление квот уже выполняется" if quota["collecting"] else "Повторное обновление квот доступно"
        self.assertTrue(quota["error"].startswith(expected_prefix))
        self.assertEqual({item["provider"] for item in quota["providers"]}, set(QUOTA_PROVIDERS))
        quota = wait_for(lambda: (lambda v: v if not v["collecting"] else None)(
            self.api("GET", "/api/quotas")[1]))
        codex = next(item for item in quota["providers"] if item["provider"] == "codex")
        self.assertEqual(codex["windows"][0]["remaining_pct"], 70.0)
        self.assertCountEqual(self.quota_reads, QUOTA_PROVIDERS)
        first, second = self.create(title="First"), self.create(title="Second")
        query = urlencode({"cwd": self.work.as_posix(), "limit": 2})
        listed = self.api("GET", "/api/sessions?" + query)[1]["sessions"]
        self.assertEqual([item["id"] for item in listed], [second.split("/")[-1], first.split("/")[-1]])

    def test_standalone_catalog_quotas_and_task_key(self):
        from gateway.catalog import Quotas
        self.assertFalse(os.environ.get("ORCH_PULT_DIR"))
        self.assertFalse(any(name in sys.modules for name in ("pult_participants", "pult_usage", "pult_environment")))
        self.assertEqual(Path(load_peer().__file__).resolve(), ROOT / "tools/peer.py")
        catalog = Catalog(self.local, self.server.app.manager.locks, home=self.root, command=self.command)
        self.assertEqual({p["provider"] for p in catalog.models()}, set(standalone.Registry().items))
        quotas = Quotas(self.local)
        self.addCleanup(quotas.close)
        status, snapshot = quotas.read()
        self.assertEqual((status, snapshot["providers"], snapshot["collecting"]), (200, [], False))
        self.assertEqual(self.detail(self.create(title="Review PROJ-101"))["session"]["task_key"], "PROJ-101")
        self.assertEqual(self.detail(self.create(title="Unlinked"))["session"]["task_key"], "")

    def test_standalone_peer_config_and_cli_environment(self):
        from gateway.environment import child_environment
        peer = load_peer()
        foreign = {"PATH": str(self.work), "HOME": str(self.root), "FOREIGN_API_KEY": "fake",
                   "PULT_TOKEN": "fake", "CODEX_THREAD_ID": "parent", "PULT_CONFIG": "parent.json"}
        env = child_environment(foreign, [[sys.executable, "-X", "utf8"], sys.executable])
        self.assertEqual(env["PATH"].split(os.pathsep), [str(Path(sys.executable).parent), str(self.work)])
        self.assertEqual(set(env), {"PATH", "HOME"})
        with patch.object(peer, "PULT_LOCAL", self.local):
            self.assertNotIn("PULT_CONFIG", peer.build_child_env("antigravity", foreign))
            self.assertEqual(peer.build_child_env("codex", foreign)["PULT_CONFIG"], str(self.local / "config-codex.json"))
        override = self.root / "alternate-peer.py"
        override.write_text('PEER_MARK = "alternate"', encoding="utf-8")
        with patch.dict(os.environ, ORCH_PEER_PATH=str(override)):
            self.assertEqual(load_peer().PEER_MARK, "alternate")
        self.assertEqual(load_peer().PEER_MARK, "Тебя позвала другая модель")

    def test_optional_backend_loads_only_from_explicit_directory(self):
        backend = self.root / "optional"
        backend.mkdir()
        (backend / "pult_participants.py").write_text(
            "Registry = dict\ncli_command = list\nnative_model_id = str\n", encoding="utf-8")
        (backend / "pult_usage.py").write_text("UsageCollector = dict\nMANUAL_SECONDS = 60\n", encoding="utf-8")
        command = [sys.executable, "-B", "-c", "from gateway.standalone import Registry; print(Registry is dict)"]
        for configured, expected in (("", "False"), (str(self.work), "False"), (str(backend), "True")):
            env = {**os.environ, "ORCH_PULT_DIR": configured, "PYTHONPATH": str(backend)}
            result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), expected)

    def test_gateway_data_dir_discovers_seven_quota_adapters_and_cache_offline(self):
        pult = self.root / "pult"
        data = pult / ".local/orch-gateway"
        snapshot = pult / ".local/orchestra/global-usage.json"
        snapshot.parent.mkdir(parents=True)
        providers = ("codex", "kimi", "qwen", "factory", "claude", "google", "zai")
        rows = [{"provider": provider, "status": "ok", "windows": []} for provider in providers]
        updated = "2026-12-10T12:00:00+00:00"
        snapshot.write_text(json.dumps({"envelope": {"snapshot": {"providers": rows, "attempted_at": updated}}}),
                            encoding="utf-8")
        (pult / "pult_participants.py").write_text(
            "from gateway.standalone import Registry, cli_command, native_model_id\n", encoding="utf-8")
        (pult / "pult_usage.py").write_text(
            "from gateway.standalone import UsageCollector as Base, MANUAL_SECONDS\n"
            "class UsageCollector(Base):\n"
            f"    def __init__(self): super().__init__(dict.fromkeys({providers!r}, self.offline))\n"
            "    def snapshot(self):\n"
            "        result = super().snapshot()\n"
            "        stamp = result.pop('updated_at')\n"
            "        return dict(result, attempted_at=stamp if self.last_attempt is not None else None)\n"
            "    def offline(self): raise AssertionError('quota adapter called')\n", encoding="utf-8")
        # Optional Pult modules are process-local imports. Exercise the same cold start as the CLI.
        probe = """
import json, sys
from pathlib import Path
from unittest.mock import patch
from gateway.server import Gateway
root, data = map(Path, sys.argv[1:])
with patch("socket.socket.connect", side_effect=AssertionError("network during startup")), patch("gateway.server.clean_droid_settings"):
    gateway = Gateway(data, root / "locks", local=root / "standalone-local", home=root,
                      command=lambda name: None, environ={"ORCH_AUTOSLEEP_SEC": "0"})
    try:
        collector = gateway.quotas.collector
        snapshot = gateway.quotas.project(collector.snapshot())
        print(json.dumps([sorted(collector.adapters), sorted(p["provider"] for p in snapshot["providers"]),
                          snapshot["updated_at"]]))
    finally:
        gateway.stop()
        gateway.close()
"""
        def probe_data(directory):
            env = {k: v for k, v in os.environ.items() if k != "ORCH_PULT_DIR"}
            result = subprocess.run([sys.executable, "-B", "-c", probe, str(self.root), str(directory)],
                                    cwd=ROOT, env=env, capture_output=True, text=True, check=True)
            return json.loads(result.stdout)

        self.assertEqual(probe_data(data), [sorted(providers), sorted(providers), updated])
        (pult / "pult_usage.py").unlink()
        self.assertEqual(probe_data(data), [[], sorted(providers), updated])
        self.assertEqual(probe_data(self.root / "independent/.local/orch-gateway"), [[], [], None])

    def test_standalone_manifests_and_saved_quota(self):
        from gateway.catalog import Quotas
        directory = self.root / "participants"
        directory.mkdir()
        manifest = directory / "qwen.participant.json"
        manifest.write_text(json.dumps({"defaults": {"model": "qwen4.0-max-preview", "effort": ""},
                                        "models": {"qwen4.0-max-preview": {"efforts": []}}}), encoding="utf-8")
        for source in (directory, [manifest]):
            reg = standalone.Registry(source)
            model = reg.items["qwen"]["defaults"]["model"]
            self.assertEqual(standalone.native_model_id("qwen", model), "qwen4-max")
            self.assertEqual(len(reg.items), 8)
        saved = self.local / "orchestra/global-usage.json"
        saved.parent.mkdir(parents=True, exist_ok=True)
        stamp = iso(time.time() - 1000)
        row = {"provider": "codex", "status": "ok", "windows": [quota_window("weekly", "Week", 30)]}
        saved.write_text(json.dumps({"envelope": {"snapshot": {"updated_at": stamp, "providers": [row]}}}),
                         encoding="utf-8")
        quotas = Quotas(self.local)
        self.addCleanup(quotas.close)
        status, snapshot = quotas.read(manual=True)
        self.assertEqual((status, snapshot["updated_at"]), (200, stamp))
        self.assertEqual(snapshot["providers"][0]["windows"][0]["remaining_pct"], 70)
        self.assertEqual(quotas.read(manual=True)[0], 429)

    def test_permission_modes_catalog_and_validation(self):
        models = {row["provider"]: row for row in self.api("GET", "/api/models")[1]["models"]}
        self.assertEqual([row["id"] for row in models["codex"]["permission_modes"]],
                         ["default", "manual", "workspace", "plan"])
        self.assertEqual([row["id"] for row in models["antigravity"]["permission_modes"]],
                         ["default", "bypass", "accept-edits", "manual", "deny", "plan"])
        self.assertEqual([row["id"] for row in models["kimi"]["permission_modes"]],
                         ["default", "auto", "deny", "plan"])
        route = self.create("claude", "accept-edits")
        self.assertEqual(self.detail(route)["session"]["mode"], "accept-edits")
        self.assertEqual(self.api("PATCH", route, {"mode": "workspace"})[0], 400)
        self.assertEqual(self.detail(route)["session"]["mode"], "accept-edits")
        self.assertEqual(self.api("POST", "/api/sessions", {
            "provider": "codex", "mode": "accept-edits", "cwd": str(self.work),
        })[0], 400)
        self.assertEqual(self.api("POST", route + "/handoff", {"provider": "codex", "mode": "accept-edits"})[0], 400)

    def test_quota_get_starts_a_new_collection_only_when_auto_due(self):
        collector = self.server.app.quotas.collector
        now = [1_800_000_000]
        collector.clock = lambda: now[0]
        self.api("GET", "/api/quotas")
        first = wait_for(lambda: (lambda v: v if not v["collecting"] else None)(
            self.api("GET", "/api/quotas")[1]))
        self.assertEqual(first["auto_seconds"], standalone.AUTO_SECONDS)
        now[0] += standalone.AUTO_SECONDS - 1
        cached = self.api("GET", "/api/quotas")[1]
        self.assertEqual((cached["updated_at"], cached["auto_after"]), (first["updated_at"], 1))
        now[0] += 1
        new = self.api("GET", "/api/quotas")[1]
        self.assertEqual((new["updated_at"], new["auto_after"]), (iso(now[0]), standalone.AUTO_SECONDS))
        wait_for(lambda: not self.api("GET", "/api/quotas")[1]["collecting"])
        self.assertEqual(len(self.quota_reads), 2 * len(QUOTA_PROVIDERS))

    def test_fresh_gateway_refreshes_legacy_claude_snapshot_and_serves_all_windows(self):
        from gateway.catalog import Quotas

        now = time.time()
        path = self.local / "orchestra/global-usage.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"envelope": {"snapshot": {
            "attempted_at": iso(now), "providers": [quota_record("claude")],
        }}}), encoding="utf-8")
        def record(provider, windows):
            return dict(quota_record(provider), status="ok", fetched_at=iso(now), windows=windows)
        claude = record("claude", [quota_window("five_hour", "5 часов", 100, 300),
                                  quota_window("weekly", "Неделя", 51, 10080)])
        factory = record("factory", [quota_window("five_hour", "5 часов", 0, 300),
                                     quota_window("weekly", "Неделя", 23, 10080),
                                     quota_window("monthly", "Месяц", 51)])
        google = record("google", [quota_window(prefix + "-" + kind, label, used)
                                   for prefix in ("gemini", "3p")
                                   for kind, label, used in (("5h", "5 часов", 86), ("weekly", "Неделя", 0))])
        live = Mock(return_value=claude)
        adapters = {"claude": live, "factory": lambda: factory, "google": lambda: google}
        self.server.app.quotas.close()
        self.server.app.quotas = Quotas(self.local, lambda: standalone.UsageCollector(adapters=adapters))
        snapshot = self.api("GET", "/api/quotas")[1]
        live.assert_called_once()
        by_provider = {item["provider"]: item["windows"] for item in snapshot["providers"]}
        self.assertEqual([(w["short"], w["remaining_pct"]) for w in by_provider["claude"]], [("5ч", 0), ("нед", 49)])
        self.assertEqual([(w["short"], w["remaining_pct"]) for w in by_provider["factory"]],
                         [("5ч", 100), ("нед", 77), ("мес", 49)])
        self.assertEqual([(w["group"], w["short"]) for w in by_provider["google"]], [
            ("Gemini", "5ч"), ("Gemini", "нед"), ("Claude+GPT", "5ч"), ("Claude+GPT", "нед"),
        ])

    @unittest.skipUnless(os.name == "nt", "Windows npm executable")
    def test_gateway_catalog_uses_npm_codex_without_path(self):
        catalog = self.server.app.catalog
        catalog.command_override = None
        appdata = self.root / "roaming"
        npm = (appdata / "npm/node_modules/@openai/codex-win32-x64"
               / "vendor/x86_64-pc-windows-msvc/bin/codex.exe")
        npm.parent.mkdir(parents=True)
        npm.touch()
        catalog.environ = {"APPDATA": str(appdata), "PATH": ""}
        with patch("gateway.standalone.platform.machine", return_value="AMD64"):
            self.assertEqual(catalog.command("codex"), [str(npm)])

    def test_claude_settings_drive_models_and_new_sessions(self):
        settings_file = self.root / ".claude/settings.json"
        settings_file.parent.mkdir()
        settings_file.write_text(json.dumps({"model": "opus", "modelSettings": {
            "claude-opus-5-5": {"effortLevel": "xhigh"},
            "claude-opus-5": {"effortLevel": "medium"},
            "sonnet": {"effortLevel": "high"},
        }}), encoding="utf-8")
        catalog = self.server.app.catalog
        efforts = ["low", "medium", "high", "xhigh", "max"]
        status, body, _ = self.api("GET", "/api/models")
        self.assertEqual(status, 200)
        claude = next(row for row in body["models"] if row["provider"] == "claude")
        self.assertEqual((claude["default_model"], claude["default_effort"]), ("claude-opus-5-5", "xhigh"))
        rows = {row["id"]: row["efforts"] for row in claude["models"]}
        self.assertEqual(len(rows), len(claude["models"]))
        self.assertNotIn("sonnet", rows)
        for model in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5"):
            self.assertEqual(rows[model], efforts)
        route = self.create("claude")
        session = self.detail(route)["session"]
        self.assertEqual({key: session[key] for key in ("model", "effort")}, catalog.defaults("claude"))
        for model, effort in (("claude-sonnet-5-5", "max"), ("claude-haiku-5-5", "medium")):
            self.assertEqual(self.api("PATCH", route, {"model": model, "effort": effort})[0], 200)
            saved = self.detail(route)["session"]
            self.assertEqual((saved["model"], saved["effort"]), (model, effort))
        settings_file.write_text('{"model":"haiku","modelSettings":[]}', encoding="utf-8")
        self.assertEqual(catalog.defaults("claude"), {"model": "claude-haiku-5-5", "effort": "high"})
        settings_file.write_text("{", encoding="utf-8")
        self.assertEqual(catalog.defaults("claude")["effort"], "high")

    def test_antigravity_high_default_is_applied_by_acp(self):
        agy = next(row for row in self.api("GET", "/api/models")[1]["models"]
                   if row["provider"] == "antigravity")
        self.assertEqual((agy["default_model"], agy["default_effort"]), ("gemini-4-neon", "high"))
        models = {row["id"]: row["efforts"] for row in agy["models"]}
        self.assertEqual(models["gemini-4-carbon"], ["low", "medium", "high"])
        self.assertEqual(models["gemini-4-hydrogen"], ["low", "medium", "high", "xhigh"])
        route = self.create("antigravity")
        self.assertEqual(self.send(route, "Check default effort")[0], 202)
        self.status(route, "idle")
        self.assertEqual(self.fixture("acp-model.json"), {"model": "gemini-4-neon-high"})

    def test_antigravity_orchestrators_set_exact_acp_id(self):
        registry = standalone.Registry()
        catalog = self.server.app.catalog
        rows = {row["id"]: row for entry in catalog.models() if entry["provider"] == "antigravity"
                for row in entry["models"]}
        for suffix, name in (("-neon", "Neon"), ("", "Carbon"), ("-argon", "Argon")):
            model = "gemini-pro-orchestrator" + suffix
            with self.subTest(model=model):
                self.assertEqual(rows[model], {"id": model, "label": f"Orchestrator ({name})", "efforts": []})
                self.assertEqual(registry.items["antigravity"]["models"][model]["efforts"], [])
                route = self.create("antigravity", model=model)
                self.assertEqual(self.detail(route)["session"]["effort"], "")
                self.assertEqual(self.api("PATCH", route, {"effort": "high"})[0], 400)
                self.assertEqual(self.send(route, "Check exact ID")[0], 202)
                self.status(route, "idle")
                self.assertEqual(self.fixture("acp-model.json"), {"model": model})
        self.assertEqual({model for model in rows if model.startswith("claude-")},
                         {"claude-opus-5-5", "claude-sonnet-5-5"})

    def test_claude_handoffs_to_reserve_subscriptions_and_back(self):
        self.native_journals()
        catalog = self.server.app.catalog
        routes = {row["provider"]: row for row in catalog.models()}
        self.assertEqual(routes["antigravity"]["default_model"], "gemini-4-neon")
        self.assertEqual(routes["factory"]["default_model"], "deepseek-v4.1-flash")
        source = self.create("claude", task_key="PROJ-118", title="Interrupted Claude")
        self.assertEqual(self.send(source, "Original request")[0], 202)
        self.status(source, "idle")
        choices = ("claude-opus-5-5", "claude-sonnet-5-5")
        for provider, levels in (("antigravity", ["low", "medium", "high"]),
                                 ("factory", ["low", "medium", "high", "xhigh", "max"])):
            models = {item["id"]: item["efforts"] for item in routes[provider]["models"]}
            for model in choices:
                with self.subTest(provider=provider, model=model):
                    self.assertEqual(models[model], levels)
                    effort = levels[-1]
                    args = {"provider": provider, "model": model, "effort": effort}
                    status, data, _ = self.api("POST", source + "/handoff", args)
                    self.assertEqual(status, 201, data)
                    target = data["session"]
                    self.assertEqual((target["provider"], target["model"], target["effort"], target["native_session_id"]),
                                     (provider, model, effort, ""))
                    path = "/api/sessions/" + target["id"]
                    self.assertEqual(self.send(path, "Continue from the original request")[0], 202)
                    self.status(path, "idle")
                    if provider == "antigravity":
                        self.assertEqual(self.fixture("acp-model.json"), {"model": f"{model}-high"})
                    else:
                        command = self.fixture("factory-args.json")["args"]
                        self.assertEqual(command[command.index("-m") + 1], model)
                        self.assertEqual(command[command.index("-r") + 1], effort)
                    status, result, _ = self.api("POST", path + "/handoff", {
                        "provider": "claude", "model": "claude-opus-5-5", "effort": "xhigh",
                    })
                    self.assertEqual(status, 201, result)
                    restored = result["session"]
                    self.assertEqual((restored["provider"], restored["effort"], restored["task_key"], restored["native_session_id"]),
                                     ("claude", "xhigh", "PROJ-118", ""))
        for effort in ("xhigh", "max"):
            status, data, _ = self.api("POST", source + "/handoff", {
                "provider": "antigravity", "model": "claude-opus-5-5", "effort": effort,
            })
            self.assertEqual(status, 400)
            self.assertIn("low, medium, high", data["error"])

    def test_real_entrypoint_and_occupied_port(self):
        env = {**os.environ, "TEMP": str(self.root), "TMP": str(self.root), "PYTHONDONTWRITEBYTECODE": "1"}
        base = [sys.executable, "-X", "utf8", "-m", "gateway", "serve", "--data-dir",
                str(self.root / "cli-state"), "--locks-dir", str(self.root / "cli-locks"), "--port"]
        result = subprocess.run([*base, str(self.port)], cwd=ROOT, env=env,
                                capture_output=True, timeout=8, encoding="utf-8")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("уже занят", result.stderr)
        self.assertFalse((self.root / "cli-state").exists())

    def native_journals(self, *, agy_ide=False):
        peer = load_peer()
        roots = {
            "CLAUDE_PROJECTS": self.root / "claude",
            "CODEX_SESSIONS": self.root / "codex",
            "CODEX_TASKS": self.root / "tasks",
            "AGY_BRAIN": self.root / ("antigravity/brain" if agy_ide else "agy"),
            "AGY_SUMMARIES_DB": self.root / "agy.db",
            "KIMI_SESSIONS": self.root / "kimi",
            "QWEN_PROJECTS": self.root / "qwen",
            "DROID_SESSIONS": self.root / "droid",
        }
        overlay = patch.multiple(peer, **roots)
        overlay.start()
        self.addCleanup(overlay.stop)
        cwd = str(self.work)

        def write(root, relative, *rows):
            path = roots[root] / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(json.dumps(item) + "\n" for item in rows), encoding="utf-8")
            return path

        claude = write("CLAUDE_PROJECTS", f"workspace/{CLAUDE_NATIVE}.jsonl",
                       {"sessionId": CLAUDE_NATIVE, "cwd": cwd, "type": "ai-title",
                        "aiTitle": "Searchable " + FILE_SECRET},
                       {"type": "user", "message": {"content": "Native question " + FILE_SECRET}},
                       {"type": "api-request", "params": {"model": "claude-opus-5-5", "output_config": {"effort": "xhigh"}}},
                       {"type": "assistant", "message": {"model": "claude-opus-5-5", "content": [
                           {"type": "tool_use", "name": "Read", "input": {"path": FILE_SECRET}},
                           {"type": "text", "text": "Native answer " + REGEX_SECRET}]}})
        write("CODEX_SESSIONS", "2026/rollout-fake.jsonl",
              {"type": "session_meta", "payload": {"id": NATIVE, "cwd": cwd}},
              {"type": "turn_context", "payload": {"model": "gpt-6.2-astra", "effort": "max"}},
              {"type": "event_msg", "payload": {"type": "user_message", "message": "Codex journal"}},
              {"type": "event_msg", "payload": {"type": "agent_message", "message": "Codex native reply"}})
        write("CODEX_SESSIONS", "2026/rollout-subagent.jsonl",
              {"type": "session_meta", "payload": {"id": "hidden-subagent", "cwd": cwd,
                                                   "thread_source": "subagent"}})
        write("AGY_BRAIN", ACP_NATIVE + "/.system_generated/logs/transcript.jsonl",
              {"type": "USER_INPUT", "content": "<USER_REQUEST>Antigravity journal</USER_REQUEST>"},
              {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-xhigh", "content": "Antigravity answer"})
        with closing(sqlite3.connect(str(roots["AGY_SUMMARIES_DB"]))) as db, db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id, title, workspace_uris)")
            db.execute("INSERT INTO conversation_summaries VALUES(?,?,?)",
                       (ACP_NATIVE, "Antigravity title", json.dumps([cwd])))
        write("KIMI_SESSIONS", f"workspace/session_{KIMI_NATIVE}/state.json",
              {"id": "session_" + KIMI_NATIVE, "cwd": cwd})
        write("KIMI_SESSIONS", f"workspace/session_{KIMI_NATIVE}/agents/main/wire.jsonl",
              {"type": "context.append_message", "message": {"role": "user", "origin": {"kind": "user"},
                                                             "content": [{"type": "text", "text": "Kimi journal"}]}},
              {"type": "context.append_loop_event", "event": {"type": "content.part",
                                                             "part": {"type": "text", "text": "Kimi reply"}}},
              {"type": "usage.record", "model": "kimi-code/k3.1-pro"})
        write("QWEN_PROJECTS", f"workspace/chats/{QWEN_NATIVE}.jsonl",
              {"sessionId": QWEN_NATIVE, "cwd": cwd, "type": "user",
               "message": {"parts": [{"text": "Qwen journal"}]}},
              {"type": "assistant", "model": "qwen4-max", "message": {"parts": [{"text": "Qwen reply"}]}})
        write("DROID_SESSIONS", f"workspace/{DROID_NATIVE}.jsonl",
              {"type": "session_start", "id": DROID_NATIVE, "cwd": cwd},
              {"type": "message", "message": {"role": "user", "content": "Droid journal"}},
              {"type": "message", "message": {"role": "assistant", "content": "Droid reply"}})
        write("DROID_SESSIONS", f"workspace/{DROID_NATIVE}.settings.json",
              {"model": "minimax-m3", "reasoningEffort": "high"})
        now = time.time()
        os.utime(claude, (now + 10, now + 10))
        return peer, claude

    def test_native_history_index_detail_filters_and_cache(self):
        peer, claude = self.native_journals()
        history = self.server.app.manager.history
        tick = [0]
        history.clock = lambda: tick[0]
        route = "/api/history"

        def settled(query=""):
            def read():
                status, data, headers = self.api("GET", route + query)
                self.assertEqual(status, 200, data)
                if "X-History-Indexing" not in headers:
                    return data
                return None
            return wait_for(read)

        with patch.object(peer, "session_info", wraps=peer.session_info) as read:
            items = settled()["items"]
            expected_settings = {
                "claude": ("claude-opus-5-5", "xhigh"), "codex": ("gpt-6.2-astra", "max"),
                "antigravity": ("gemini-4-neon", "xhigh"), "kimi": ("kimi-code/k3.1-pro", None),
                "qwen": ("qwen4-max", None), "droid": ("minimax-m3", "high"),
            }
            self.assertEqual({item["provider"]: (item["model"], item["effort"]) for item in items}, expected_settings)
            detail = self.detail("/api/history/codex/" + NATIVE)["item"]
            self.assertEqual((detail["model"], detail["effort"]), expected_settings["codex"])
            self.assertEqual([item["provider"] for item in items[:1]], ["claude"])
            self.assertEqual(len(items), 6)
            self.assertEqual({item["provider"] for item in items},
                             {"claude", "codex", "antigravity", "kimi", "qwen", "droid"})
            self.assertNotIn(FILE_SECRET, json.dumps(items))
            count = read.call_count
            filters = urlencode({"cwd": str(self.work).upper() if os.name == "nt" else str(self.work),
                                 "q": "SEARCHABLE", "provider": "claude", "limit": 1})
            self.assertEqual(self.detail(route + "?" + filters)["items"], items[:1])
            self.assertEqual(read.call_count, count)
            tick[0] += 16
            settled()
            self.assertEqual(read.call_count, count)
            with claude.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"type": "ai-title", "aiTitle": "New title"}) + "\n")
            tick[0] += 16
            self.assertEqual(settled("?provider=claude")["items"][0]["title"], "New title")
            self.assertEqual(read.call_count, count + 1)
        for item in items:
            data = self.detail(f"{route}/{item['provider']}/{item['native_id']}?max_messages=1")
            self.assertTrue(data["truncated"], item)
            self.assertEqual(len(data["messages"]), 1)
        native = route + "/claude/" + CLAUDE_NATIVE
        data = self.detail(native)
        self.assertEqual(len(data["messages"]), 3)
        self.assertEqual(data["messages"][1]["tools"][0]["input"], "[REDACTED]")
        self.assertNotIn(REGEX_SECRET, json.dumps(data))
        for suffix in ("claude/%2e%2e%2fprivate", "claude/../../private", "droid/abcd%5Cprivate",
                       "claude/unknown-id", "unknown/" + CLAUDE_NATIVE):
            self.assertEqual(self.api("GET", route + "/" + suffix)[0], 404, suffix)
        self.assertEqual(self.api("GET", native, auth=False)[0], 401)
        self.assertEqual(self.api("POST", native + "/open", headers={"Origin": "https://other.example"})[0], 403)
        self.assertEqual(self.api("GET", route + "?limit=0")[0], 400)
        self.assertEqual(self.api("GET", route + "?provider=unknown")[0], 400)

    def append_peer(self, run_id, **event):
        with self.peer_links.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"run_id": run_id, **event}) + "\n")

    def test_peer_registry_merge_cache_and_liveness(self):
        now = time.time()
        alive = Mock(return_value=True)
        with patch.dict(os.environ, ORCH_PEER_LINKS_PATH=str(self.peer_links)):
            history = History(self.server.app.store, pid_alive=alive)
            override = History(self.server.app.store, peer_links_path=self.root / "different")
        self.assertEqual(history.peer_links_path, self.peer_links)
        self.assertNotEqual(history.peer_links_path, override.peer_links_path)
        self.assertEqual(history.read_peer_links(), {})
        self.peer_links.write_bytes(b'{invalid}\n\xff\n[]\n{"run_id":3}\n')
        self.append_peer("pr_live", event="start", pid=71, title="title " + FILE_SECRET, started_at=iso(now - 5))
        runs = history.read_peer_links()
        run = runs["pr_live"]
        self.assertEqual(list(runs), ["pr_live"])
        self.assertEqual(run["title"], "title [REDACTED]")
        with patch.object(Path, "open", side_effect=AssertionError("unchanged registry reopened")):
            self.assertIs(history.read_peer_links(), runs)
        self.assertEqual(history.live_status(run), "working")
        alive.assert_called_once_with(71)
        alive.return_value = False
        self.assertEqual(history.live_status(run), "idle")
        for fields in ({"pid": 0}, {"started_at": iso(now - 21601)}, {"started_at": "invalid"},
                       {"finished_at": iso(now)}):
            alive.reset_mock()
            self.assertEqual(history.live_status({**run, **fields}), "idle")
            alive.assert_not_called()
        stat = self.peer_links.stat()
        self.append_peer("pr_live", event="finish", child_native_id="native-id", exit_code=7, finished_at=iso(now))
        os.utime(self.peer_links, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        done = history.read_peer_links()["pr_live"]
        self.assertEqual((done["pid"], done["title"], done["child_native_id"], history.live_status(done)),
                         (71, run["title"], "native-id", "error"))
        # A same-size replacement is detected by mtime alone.
        data = self.peer_links.read_bytes().replace(b'"exit_code": 7', b'"exit_code": 0')
        self.peer_links.write_bytes(data)
        os.utime(self.peer_links, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000000))
        self.assertEqual(history.live_status(history.read_peer_links()["pr_live"]), "idle")
        for code in ("1", True, None):
            self.assertEqual(history.live_status({"exit_code": code}), "idle")
        self.append_peer("pr_cut", title="x" * 135 + FILE_SECRET[:5] + " … [ещё 24 зн.]")
        self.assertNotIn(FILE_SECRET[:5], history.read_peer_links()["pr_cut"]["title"])

    def test_live_peer_before_journal_then_exact_marker_and_native_id(self):
        peer, _ = self.native_journals()
        history = self.server.app.manager.history
        parent = self.create("claude", title="Gateway parent").rsplit("/", 1)[1]
        with self.server.app.store.transaction():
            self.server.app.store.native(parent, CLAUDE_NATIVE)
        start = iso(time.time() - 20)
        run = "pr_20261207_101500_ab12cd34"
        self.append_peer(run, event="start", parent_gateway_id="missing", parent_provider="claude",
                         parent_native_id=CLAUDE_NATIVE, child_provider="codex", child_profile="codex", mode="review",
                         title="PROJ-118 Review " + FILE_SECRET, cwd=str(self.work), pid=os.getpid(), started_at=start)
        history.refresh()
        page = self.detail("/api/history")
        active, = page["active_peer_runs"]
        self.assertEqual(active, self.detail("/api/sessions")["active_peer_runs"][0])
        expected = dict(source="peer_run", run_id=run, provider="codex", profile="codex", peer_mode="review",
                        title="PROJ-118 Review [REDACTED]", task_key="PROJ-118", live_status="working",
                        parent_gateway_id=parent, parent_native_key="claude:" + CLAUDE_NATIVE, parent_title="Gateway parent",
                        link_kind="peer", link_confidence="exact", cwd=str(self.work), updated_at=start)
        self.assertEqual({k: active[k] for k in expected}, expected)
        self.assertEqual(self.detail("/api/history?" + urlencode({"cwd": str(self.root)}))["active_peer_runs"], [])
        ident = "child-with-marker"
        first = (f"Тебя позвала другая модель — Claude — через навык peer (peer.py run) [peer-run:{run}].\n"
                 "Режим — подзадача: ...\n\n## Задача\n# Заголовок из промпта")
        path = peer.CODEX_SESSIONS / "2026" / "rollout-marker.jsonl"
        path.write_text("\n".join(json.dumps(row) for row in (
            {"type": "session_meta", "timestamp": start, "payload": {"id": ident, "cwd": str(self.work)}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": first}},
        )), encoding="utf-8")
        history.refresh()
        page = self.detail("/api/history?provider=claude&limit=1")
        self.assertEqual(page["active_peer_runs"], [])
        child = next(row for row in page["items"] if row["native_id"] == ident)
        self.assertEqual((child["is_peer"], child["peer_run_id"], child["peer_caller"], child["started_at"]),
                         (True, run, "claude", start))
        for key in ("peer_mode", "title", "task_key", "live_status", "parent_gateway_id", "parent_native_key",
                    "parent_title", "link_kind", "link_confidence"):
            self.assertEqual(child[key], active[key], key)
        self.assertEqual(self.detail("/api/sessions")["active_peer_runs"], [])
        history.pid_alive = lambda pid: False
        self.assertEqual(self.detail("/api/history/codex/" + ident)["item"]["live_status"], "idle")
        history.pid_alive = lambda pid: True
        self.assertEqual(self.detail("/api/history/codex/" + ident)["item"]["live_status"], "working")
        self.append_peer(run, event="finish", child_native_id=ident, exit_code=2, finished_at=iso(time.time()))
        self.assertEqual(self.detail("/api/history/codex/" + ident)["item"]["live_status"], "error")

        # A journal without a marker is still an exact match by its native ID.
        second = "pr_native"
        self.append_peer(second, event="start", child_provider="glm-zai", parent_gateway_id=parent,
                         title="X" * 135 + FILE_SECRET, mode="consult")
        self.append_peer(second, event="finish", child_native_id=DROID_NATIVE, exit_code=0, finished_at=start)
        item = self.detail("/api/history/droid/" + DROID_NATIVE)["item"]
        self.assertEqual((item["is_peer"], item["peer_run_id"], item["link_confidence"], item["parent_title"],
                          item["parent_native_key"], item["live_status"], item["title"]),
                         (True, second, "exact", "Gateway parent", "claude:" + CLAUDE_NATIVE, "idle",
                          ("X" * 135 + "[REDACTED]")[:140]))

    def test_old_peer_inference_search_ancestors_and_provider_page(self):
        peer, journal = self.native_journals()
        when = int(time.time()) - 86400
        def write(path, *records, updated):
            path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
            os.utime(path, (updated, updated))

        write(journal, {"sessionId": CLAUDE_NATIVE, "cwd": str(self.work), "type": "ai-title",
                        "aiTitle": "Parent PROJ-118", "timestamp": iso(when - 100)},
              {"type": "user", "message": {"content": "Root"}}, updated=when + 60)
        prompt = ("Тебя позвала другая модель — Claude — через навык peer (peer.py run).\n"
                  "Режим — проверка: только читай.\n\n## Исходная формулировка пользователя\nНеверный заголовок\n\n"
                  "## Задача\n\n---\n#\n**- # Уникальная проверка " + FILE_SECRET + "\nПодробности PROJ-118")
        child_path = peer.CODEX_SESSIONS / "2026" / "rollout-fake.jsonl"
        write(child_path, {"type": "session_meta", "payload": {"id": NATIVE, "cwd": str(self.work)},
                           "timestamp": iso(when)},
              {"type": "event_msg", "payload": {"type": "user_message", "message": prompt}}, updated=when + 5)
        self.server.app.manager.history.refresh()
        page = self.detail("/api/history?provider=claude&limit=1")["items"]
        self.assertEqual([i["native_id"] for i in page], [CLAUDE_NATIVE, NATIVE])
        expected = dict(title="Уникальная проверка [REDACTED]", peer_caller="claude", peer_mode="review", task_key="PROJ-118",
                        started_at=iso(when), is_peer=True, live_status="idle", parent_gateway_id="",
                        parent_title="Parent PROJ-118", parent_native_key="claude:" + CLAUDE_NATIVE,
                        link_kind="peer", link_confidence="inferred")
        self.assertEqual({k: page[1][k] for k in expected}, expected)
        query = urlencode({"q": "Уникальная", "limit": 1, "provider": "codex"})
        child, ancestor = self.detail("/api/history?" + query)["items"]
        self.assertEqual((child["native_id"], ancestor["native_id"], ancestor["matched_via_child"]),
                         (NATIVE, CLAUDE_NATIVE, True))
        self.assertNotIn("matched_via_child", self.detail("/api/history/claude/" + CLAUDE_NATIVE)["item"])

        status, opened, _ = self.api("POST", "/api/history/codex/" + NATIVE + "/open")
        self.assertEqual(status, 201, opened)
        child_id = opened["session"]["id"]
        stored_child = next(row for row in self.detail("/api/sessions")["sessions"] if row["id"] == child_id)
        self.assertEqual((stored_child["link_confidence"], stored_child["parent_title"]), ("inferred", "Parent PROJ-118"))
        self.assertEqual(self.detail("/api/sessions/" + child_id)["session"]["link_confidence"], "inferred")

        # A gateway-only parent and its own native ancestor must also be representable in a search result.
        gateway = self.create("claude", title="Gateway only", parent_native_key="claude:" + CLAUDE_NATIVE,
                              link_kind="handoff").rsplit("/", 1)[1]
        self.append_peer("pr_from_gateway", event="start", parent_gateway_id=gateway, child_native_id=NATIVE,
                         child_provider="codex")
        child, ancestor, root = self.detail("/api/history?" + query)["items"]
        self.assertEqual((child["parent_gateway_id"], ancestor["source"], ancestor["gateway_session_id"],
                          ancestor["matched_via_child"], root["native_id"], root["matched_via_child"]),
                         (gateway, "gateway", gateway, True, CLAUDE_NATIVE, True))
        listed_parent = next(row for row in self.detail("/api/sessions")["sessions"] if row["id"] == gateway)
        self.assertEqual(listed_parent["parent_title"], "Parent PROJ-118")
        self.assertEqual(self.detail("/api/sessions/" + gateway)["session"]["parent_title"], "Parent PROJ-118")
        # The gateway parent can be current even when its journal is absent from a limited native page.
        self.assertIn(NATIVE, [i["native_id"] for i in self.detail("/api/history?provider=claude&limit=1")["items"]])

    def test_context_stats_and_last_provider_usage(self):
        parent = self.create(title="Parent").rsplit("/", 1)[1]
        route = self.create(parent_session_id=parent)
        sid = route.rsplit("/", 1)[1]
        store = self.server.app.store
        with store.transaction():
            store.message(sid, "user", "привет!")
            store.message(sid, "assistant", "OK", "мысль")
        self.assertEqual(self.detail(route)["context_stats"],
                         {"chars": 14, "tokens_est": 4, "tokens_exact": None, "messages": 2, "turns": 1})
        row = next(s for s in self.detail("/api/sessions")["sessions"] if s["id"] == sid)
        self.assertEqual((row["parent_title"], row["context_chars"], row["context_tokens_est"], row["message_count"],
                          row["turn_count"]), ("Parent", 14, 4, 2, 1))
        for provider, exact in (("claude", 401), ("codex", 402), ("factory", 403), ("kimi", 404),
                                ("antigravity", 405), ("qwen", 9999)):
            with self.subTest(provider=provider):
                route = self.create(provider)
                self.assertEqual(self.send(route, "Usage probe")[0], 202)
                result = self.status(route, "idle")
                stats = result["context_stats"]
                self.assertEqual((stats["messages"], stats["turns"], stats["tokens_exact"]), (2, 1, exact))
                self.assertEqual(stats["tokens_est"], round(stats["chars"] / 3.5))
                row = next(s for s in self.detail("/api/sessions")["sessions"] if s["id"] == result["session"]["id"])
                self.assertEqual((row["context_tokens"], row["context_tokens_est"]), (exact, exact))
        # A later turn with no usage leaves the last reported exact input in place.
        self.assertEqual(self.send(route, "Answer again", key="second")[0], 202)
        self.assertEqual(self.status(route, "idle")["context_stats"]["tokens_exact"], 9999)

    def test_history_responsive_during_indexing_and_antigravity_workspace_fallback(self):
        peer, _ = self.native_journals()
        with closing(sqlite3.connect(str(peer.AGY_SUMMARIES_DB))) as db, db:
            db.execute("UPDATE conversation_summaries SET workspace_uris=?", (json.dumps([self.work.as_uri()]),))
        prepare = peer.session_info
        unblock = threading.Event()

        def blocked(provider, path):
            if provider == "claude" and not unblock.wait(5):
                raise AssertionError("Test did not release journal reader")
            return prepare(provider, path)

        with patch.object(peer, "session_info", side_effect=blocked), patch.object(
                peer, "_agy_summary_meta", return_value=("", "")):
            try:
                status, data, headers = self.api("GET", "/api/history")
                self.assertEqual((status, data, headers.get("X-History-Indexing")),
                                 (200, {"items": [], "active_peer_runs": []}, "true"))
            finally:
                unblock.set()
            route = "/api/history/antigravity/" + ACP_NATIVE
            detail = self.detail(route)
            self.assertEqual(detail["item"]["cwd"], str(self.work))
            self.assertTrue(detail["item"]["resumable"])
            status, opened, _ = self.api("POST", route + "/open")
            self.assertEqual(status, 201, opened)
            self.assertEqual(opened["session"]["native_session_id"], ACP_NATIVE)

    def test_history_open_native_and_cross_provider(self):
        self.native_journals()
        native = "/api/history/claude/" + CLAUDE_NATIVE
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.api("POST", native + "/open", {"mode": "plan"}), range(2)))
        self.assertCountEqual([result[0] for result in results], [200, 201])
        opened = next(data["session"] for status, data, _ in results if status == 201)
        reused = next(data for status, data, _ in results if status == 200)
        self.assertEqual(reused, {"session": opened, "reused": True})
        self.assertEqual(opened["native_session_id"], CLAUDE_NATIVE)
        self.assertEqual(self.detail(native)["item"]["gateway_session_id"], opened["id"])
        route = "/api/sessions/" + opened["id"]
        self.assertEqual(len(self.detail(route)["messages"]), 3)
        self.assertEqual(self.send(route, "Continue native")[0], 202)
        self.status(route, "idle")
        command = self.fixture("claude-args.json")
        self.assertIn("--resume", command["args"])
        self.assertIn(CLAUDE_NATIVE, command["args"])
        self.assertEqual(command["args"][command["args"].index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(command["args"][command["args"].index("--effort") + 1], "xhigh")
        self.assertEqual(command["prompt"], "Continue native")
        status, payload, _ = self.api("POST", native + "/open", {"target_provider": "qwen"})
        self.assertEqual(status, 201, payload)
        target = payload["session"]
        self.assertEqual((target["parent_session_id"], target["parent_native_key"], target["link_kind"]),
                         (opened["id"], "claude:" + CLAUDE_NATIVE, "transfer"))
        self.assertEqual((target["provider"], target["native_session_id"]), ("qwen", ""))
        route = "/api/sessions/" + target["id"]
        messages = self.detail(route)["messages"]
        self.assertEqual(messages[-1]["role"], "system")
        self.assertIn("Native question", messages[-1]["text"])
        self.assertNotIn(FILE_SECRET, json.dumps(messages))
        self.assertEqual(self.send(route, "Continue on Qwen")[0], 202)
        self.status(route, "idle")
        self.assertIn("Native question", self.fixture("qwen-args.json")["prompt"])
        droid = "/api/history/droid/" + DROID_NATIVE + "/open"
        status, data, _ = self.api("POST", droid)
        self.assertEqual(status, 201, data)
        self.assertEqual((data["session"]["provider"], data["session"]["native_session_id"]),
                         ("factory", DROID_NATIVE))
        self.assertEqual(self.api("POST", droid)[0], 200)
        status, data, _ = self.api("POST", droid, {"target_provider": "glm-zai"})
        self.assertEqual(status, 201, data)
        self.assertEqual((data["session"]["provider"], data["session"]["native_session_id"]), ("glm-zai", ""))

        journal, _ = self.server.app.manager.history.lookup("droid", DROID_NATIVE)
        journal.with_suffix(".settings.json").write_text('{"model":"custom:GLM-5.4-zai-0"}', encoding="utf-8")
        status, data, _ = self.api("POST", droid)
        self.assertEqual(status, 201, data)
        self.assertEqual((data["session"]["provider"], data["session"]["native_session_id"]),
                         ("glm-zai", DROID_NATIVE))
        self.assertEqual((data["session"]["model"], data["session"]["effort"]), ("glm-5.4", ""))
        self.assertEqual(self.api("POST", droid)[0], 200)

    def test_task_keys_links_and_deleting_a_parent(self):
        _, journal = self.native_journals()
        journal.write_text(journal.read_text(encoding="utf-8").replace("Searchable", "Review PROJ-101, TASK-42"),
                           encoding="utf-8")
        native = "/api/history/claude/" + CLAUDE_NATIVE + "/open"
        parent = self.api("POST", native)[1]["session"]
        self.assertEqual(parent["task_key"], "PROJ-101")
        route = "/api/sessions/" + parent["id"]
        self.assertEqual(self.api("PATCH", route, {"task_key": ""})[0], 200)
        self.assertEqual(self.api("POST", native)[1]["session"]["task_key"], "PROJ-101")
        self.assertEqual(self.api("PATCH", route, {"task_key": ""})[0], 200)
        handoff = self.api("POST", route + "/handoff", {"provider": "qwen"})[1]["session"]
        transfer = self.api("POST", native, {"target_provider": "codex"})[1]["session"]
        for child, kind in ((handoff, "handoff"), (transfer, "transfer")):
            self.assertEqual((child["link_kind"], child["parent_session_id"], child["parent_native_key"], child["task_key"]),
                             (kind, parent["id"], "claude:" + CLAUDE_NATIVE, "PROJ-101"))
        self.assertEqual(self.api("DELETE", route)[0], 200)
        for child in (handoff, transfer):
            row = self.detail("/api/sessions/" + child["id"])["session"]
            self.assertEqual((row["parent_session_id"], row["parent_native_key"]), ("", "claude:" + CLAUDE_NATIVE))
        independent = self.api("POST", native, {"target_provider": "qwen", "task_key": "DEMO-78"})[1]["session"]
        self.assertEqual((independent["parent_session_id"], independent["task_key"]), ("", "DEMO-78"))
        fresh = self.create(title="X-2 AAAA-1234567 xTASK-22 PROJ-118")
        self.assertEqual(self.detail(fresh)["session"]["task_key"], "PROJ-118")
        self.assertEqual(self.api("PATCH", fresh, {"task_key": "TASK-1/#x"})[0], 400)
        peer = self.create(parent_session_id=independent["id"], link_kind="peer", task_key="TASK-42", title="TASK-1")
        self.assertEqual(self.detail(peer)["session"]["task_key"], "TASK-42")
        self.assertEqual(self.api("PATCH", peer, {"task_key": "1A-9"})[1]["session"]["task_key"], "1A-9")
        self.assertEqual(self.api("POST", "/api/sessions", {"provider": "codex", "link_kind": "other"})[0], 400)

    def test_archive_metadata_during_active_turn_and_cwd_count(self):
        route = self.create()
        sid = route.rsplit("/", 1)[1]
        store = self.server.app.store
        self.create(cwd=str(self.root), archived=True)
        for status in ("starting", "working", "awaiting_permission"):
            with store.transaction():
                store.status(sid, "test", status)
            response, data, _ = self.api("PATCH", route, {"title": "Новое имя", "task_key": "PROJ-118", "archived": True})
            self.assertEqual(response, 200, data)
            self.assertEqual((data["session"]["archived"], data["session"]["status"]), (1, status))
            for key in ("model", "effort", "mode"):
                self.assertEqual(self.api("PATCH", route, {key: "test", "title": "Lost"})[0], 409)
        listing = self.detail("/api/sessions")
        self.assertEqual(listing, {"sessions": [], "archived_count": 2, "deleted_count": 0, "active_peer_runs": []})
        scoped = self.detail("/api/sessions?" + urlencode({"cwd": self.work, "include_archived": 1}))
        self.assertEqual((scoped["archived_count"], [s["id"] for s in scoped["sessions"]]), (1, [sid]))
        self.assertEqual(self.api("PATCH", route, {"archived": "false"})[0], 400)
        self.assertEqual(self.api("PATCH", route, {"archived": False})[1]["session"]["archived"], 0)
        self.assertEqual(self.detail("/api/sessions")["sessions"][0]["title"], "Новое имя")

    def test_trash_stops_turn_and_restore_preserves_links_and_messages(self):
        parent = self.create()
        parent_id = parent.rsplit("/", 1)[1]
        route = self.create(provider="antigravity", parent_session_id=parent_id, link_kind="peer")
        sid = route.rsplit("/", 1)[1]
        store = self.server.app.store
        self.assertEqual(self.send(route, "permission")[0], 202)
        detail = self.status(route, "awaiting_permission")
        native = detail["session"]["native_session_id"]
        self.assertEqual(self.api("POST", route + "/messages", {"idempotency_key": "later", "text": "later",
                                                                "delivery": "queue"})[0], 202)
        self.assertEqual(self.api("PATCH", route, {"archived": True})[0], 200)
        status, data, _ = self.api("POST", route + "/trash")
        self.assertEqual((status, data["deleted_count"], data["session"]["status"]), (200, 1, "stopped"))
        self.assertTrue(data["session"]["deleted_at"])
        self.assertNotIn(sid, self.server.app.manager.turns)
        self.assertNotIn(sid, self.server.app.manager.acp)
        trashed = self.detail(route)
        self.assertEqual(self.api("POST", route + "/messages", {})[:2],
                         (409, {"error": "Чат находится в «Удалённых». Сначала восстановите его."}))
        self.assertEqual((trashed["pending_permissions"], trashed["queued_messages"]), ([], []))
        self.assertEqual(trashed["messages"][:len(detail["messages"])], detail["messages"])
        self.assertEqual((self.send(route, "again")[0], self.api("POST", route + "/handoff", {})[0]), (409, 409))
        self.assertNotIn(sid, [s["id"] for s in self.detail("/api/sessions?include_archived=1")["sessions"]])
        self.assertEqual([s["id"] for s in self.detail("/api/sessions?only_deleted=1")["sessions"]], [sid])
        with store.changed:
            self.assertNotIn(sid, [s["id"] for s in store.tree_sessions()])
            self.assertIsNone(store.find_native("antigravity", native))
            snapshot = store.global_snapshot()["payload"]
            self.assertEqual((snapshot["archived_count"], snapshot["deleted_count"]), (0, 1))
            self.assertEqual(snapshot["deleted_by_cwd"], {data["session"]["cwd"]: 1})
        restored = self.api("POST", route + "/restore")[1]["session"]
        self.assertEqual((restored["deleted_at"], restored["archived"], restored["parent_session_id"]), ("", 0, parent_id))
        self.assertEqual(self.detail(route)["messages"], trashed["messages"])
        self.assertIn(sid, [s["id"] for s in store.tree_sessions()])
        self.assertEqual(store.find_native("antigravity", native)["id"], sid)
        self.assertEqual(self.detail("/api/sessions")["deleted_count"], 0)

    def test_purge_expired_deleted_and_hourly_read(self):
        old, recent = (self.create().rsplit("/", 1)[1] for _ in range(2))
        child = self.create(parent_session_id=old, link_kind="peer")
        store = self.server.app.store
        now = datetime.now(timezone.utc)
        with store.transaction():
            for sid, days in [(old, 30), (recent, 29)]:
                store.patch(sid, {"deleted_at": (now - timedelta(days=days)).isoformat()})
        self.assertEqual(store.purge_expired_deleted(retention_days=30, now=now), 1)
        self.assertEqual(self.detail(child)["session"]["parent_session_id"], "")
        self.assertEqual(store.global_events[-1]["type"], "session_deleted")
        self.assertEqual([s["id"] for s in store.list(None, 10, only_deleted=True)], [recent])
        with store.transaction():
            store.patch(recent, {"deleted_at": (now - timedelta(days=31)).isoformat()})
        self.assertEqual(len(store.list(None, 10, only_deleted=True)), 1)
        store.next_purge = 0
        self.assertEqual(store.global_snapshot()["payload"]["deleted_count"], 0)
        self.assertEqual(self.api("GET", "/api/sessions/" + recent)[0], 404)

    def test_dismiss_attention_and_new_turn(self):
        route = self.create()
        sid = route.rsplit("/", 1)[1]
        store = self.server.app.store
        for status in ("working", "error"):
            with store.transaction():
                store.status(sid, "test", status)
            for flag in (True, False, True):
                code, data, _ = self.api("PATCH", route, {"attention_dismissed": flag})
                self.assertEqual(code, 200)
                session = data["session"]
                self.assertEqual((session["status"], bool(session["attention_dismissed_at"])), (status, flag))
                self.assertEqual(session["attention_dismissed_event_id"], session["last_event_id"] if flag else 0)
        self.assertEqual(self.api("PATCH", route, {"attention_dismissed": "false"})[0], 400)
        self.assertEqual(self.send(route, "next")[0], 202)
        session = self.detail(route)["session"]
        self.assertEqual((session["attention_dismissed_at"], session["attention_dismissed_event_id"]), ("", 0))

    def test_bulk_dismiss_only_current_errors_in_scope(self):
        routes = [self.create(), self.create(cwd=str(self.root)), self.create(archived=True), self.create(), self.create()]
        ids = [route.rsplit("/", 1)[1] for route in routes]
        store = self.server.app.store
        with store.transaction():
            for sid in ids[:4]:
                store.status(sid, "test", "error")
        self.assertEqual(self.api("POST", routes[3] + "/trash")[0], 200)
        path = "/api/sessions/dismiss-errors"
        self.assertEqual(self.api("POST", path, {"cwd": {}})[0], 400)
        for data, expected in [({"cwd": str(self.work)}, [ids[0]]), ({}, [ids[1]]), ({}, [])]:
            self.assertEqual(self.api("POST", path, data)[:2], (200, {"session_ids": expected, "dismissed": len(expected)}))
        with store.transaction():
            store.event(ids[0], "", "notice", {})
        self.assertEqual(self.api("POST", path, {})[1]["session_ids"], [ids[0]])
        s = self.detail(routes[0])["session"]
        self.assertEqual((s["status"], s["deleted_at"], s["archived"]), ("error", "", 0))
        for route in routes[2:]:
            self.assertFalse(self.detail(route)["session"]["attention_dismissed_at"])

    def test_global_events_snapshot_incrementals_and_scoped_tickets(self):
        route = self.create(title="PROJ-118 " + FILE_SECRET)
        sid = route.rsplit("/", 1)[1]
        store = self.server.app.store
        secret_message = "This private conversation must stay in its own stream"
        request = {"request_id": "p_first", "tool": "Read", "title": "Read " + REGEX_SECRET,
                   "detail": secret_message, "options": [{"id": "allow"}]}
        with store.transaction():
            store.db.execute("ALTER TABLE sessions ADD COLUMN local_note TEXT NOT NULL DEFAULT ''")
            store.db.execute("UPDATE sessions SET local_note=? WHERE id=?", (secret_message, sid))
            store.message(sid, "user", secret_message)
            store.ask(sid, "t_test", request)
        url = "/api/events"
        self.assertEqual(self.api("GET", url, auth=False)[0], 401)
        self.assertEqual(self.api("GET", url, headers={"Origin": "https://bad.example"})[0], 403)
        self.assertEqual(self.api("GET", url, headers={"Host": "bad.example"})[0], 403)
        self.assertEqual(self.api("GET", url, headers={"Last-Event-ID": "-1"})[0], 400)
        ticket = "?ticket=" + self.api("POST", url + "/stream-ticket")[1]["ticket"]
        self.assertEqual(self.api("GET", route + "/stream" + ticket, auth=False)[0], 401)
        own_ticket = "?ticket=" + self.api("POST", route + "/stream-ticket")[1]["ticket"]
        self.assertEqual(self.api("GET", url + own_ticket, auth=False)[0], 401)
        conn, response = self.conn("GET", url + ticket, auth=False)
        with closing(conn), response:
            self.assertEqual(response.status, 200)
            self.assertEqual(self.api("GET", url + ticket, auth=False)[0], 401)
            snapshot = self.receive(response)
            payload = snapshot["payload"]
            self.assertEqual((snapshot["type"], payload["archived_count"]), ("snapshot", 0))
            self.assertEqual([s["id"] for s in payload["sessions"]], [sid])
            first, = payload["pending_permissions"]
            self.assertEqual(set(first), {"request_id", "session_id", "title", "tool"})
            self.assertEqual(first["request_id"], "p_first")
            with store.transaction():
                store.resolve(store.permission(sid, "p_first"), "allow")
                store.ask(sid, "t_test", {**request, "request_id": "p_next"})
                store.enqueue(sid, "q_one", "k_one", secret_message, [])
                store.queue_event(sid)
                store.event(sid, "t_test", "text_delta", {"delta": secret_message})
            self.assertEqual(self.api("DELETE", route)[0], 200)
            events = [self.receive(response) for _ in range(6)]
            self.assertEqual([e["type"] for e in events], ["permission_resolved", "session_updated", "session_updated",
                                                           "permission_request", "queue_updated", "session_deleted"])
            self.assertEqual(events[3]["payload"], {**first, "request_id": "p_next"})
            self.assertEqual(events[4]["payload"], {"count": 1, "session_id": sid})
            self.assertEqual(events[-1]["payload"]["session_id"], sid)
            raw = json.dumps([snapshot, *events])
            for value in (secret_message, REGEX_SECRET, FILE_SECRET, self.token, '"messages"', '"options"'):
                self.assertNotIn(value, raw)
            self.assertIn("[REDACTED]", raw)
        last = events[-2]["event_id"]
        conn, response = self.conn("GET", url + "?after=0", headers={"Last-Event-ID": str(last)})
        with closing(conn), response:
            now = self.receive(response)
            self.assertEqual((now["type"], now["payload"]["sessions"], now["payload"]["pending_permissions"]),
                             ("snapshot", [], []))
            self.assertEqual(self.receive(response), events[-1])

    def test_global_cursor_outside_buffer_and_archive_pagination(self):
        old = self.create(archived=True)
        middle = self.create(archived=True)
        newest = self.create()
        store = self.server.app.store
        # Windows can give consecutive HTTP requests the same wall-clock stamp.
        with store.transaction():
            for n, route in enumerate((old, middle, newest)):
                store.db.execute("UPDATE sessions SET updated_at=? WHERE id=?",
                                 (iso(n), route.rsplit("/", 1)[-1]))
        page = self.detail("/api/sessions?include_archived=1&limit=1")["sessions"][0]
        self.assertEqual(page["id"], newest.rsplit("/", 1)[1])
        self.assertEqual(self.api("DELETE", newest)[0], 200)
        params = {"include_archived": 1, "before": page["updated_at"] + "|" + page["id"]}
        self.assertEqual([s["id"] for s in self.detail("/api/sessions?" + urlencode(params))["sessions"]],
                         [p.rsplit("/", 1)[1] for p in (middle, old)])
        sid = old.rsplit("/", 1)[1]
        with store.transaction():
            for n in range(270):
                store.patch(sid, {"title": "Version " + str(n)})
        with patch("gateway.server.KEEPALIVE", .05):
            conn, response = self.conn("GET", "/api/events", headers={"Last-Event-ID": "1"})
            with closing(conn), response:
                snap = self.receive(response)
                self.assertEqual((snap["type"], snap["event_id"], snap["payload"]["sessions"],
                                  snap["payload"]["archived_count"]), ("snapshot", store.global_seq, [], 2))
                self.assertIsNone(self.receive(response))
                self.assertEqual(self.api("PATCH", old, {"archived": False})[0], 200)
                updated = self.receive(response)
                while updated is None:
                    updated = self.receive(response)
                self.assertEqual(updated["payload"]["session"]["id"], sid)
                self.assertEqual(updated["payload"]["archived_delta"], -1)

    def test_gateway_handoff_combines_history_and_sends_context_once(self):
        self.native_journals()
        source = self.create(task_key="PROJ-118", title="Original")
        self.assertEqual(self.send(source, "Gateway request " + FILE_SECRET)[0], 202)
        self.status(source, "idle")
        status, data, _ = self.api("POST", source + "/handoff",
                                   {"provider": "claude", "mode": "plan", "model": "sonnet", "effort": "high"})
        self.assertEqual(status, 201, data)
        target = data["session"]
        self.assertEqual((target["cwd"], target["task_key"], target["native_session_id"]),
                         (str(self.work), "PROJ-118", ""))
        route = "/api/sessions/" + target["id"]
        context, = self.detail(route)["messages"]
        self.assertEqual(context["role"], "system")
        self.assertIn("Gateway request", context["text"])
        self.assertIn("Codex native reply", context["text"])
        self.assertNotIn(FILE_SECRET, context["text"])
        self.assertEqual(self.send(route, "First request")[0], 202)
        self.status(route, "idle")
        call = self.fixture("claude-args.json")
        self.assertIn(context["text"], call["prompt"])
        self.assertTrue(call["prompt"].endswith("First request"))
        self.assertEqual(self.send(route, "Second request", "second")[0], 202)
        self.status(route, "idle")
        self.assertEqual(self.fixture("claude-args.json")["prompt"], "Second request")

    def test_claude_and_qwen_stream_modes_and_cli_aliases(self):
        app = self.server.app
        catalog = Catalog(self.local, app.manager.locks, registry=app.catalog.registry, home=self.root)
        with patch("gateway.standalone.cli_command", side_effect=lambda name, **kw: [name]):
            for provider, command in (("claude", "cc"), ("kimi", "kimi"), ("qwen", "qwen"),
                                      ("factory", "droid"), ("glm-zai", "droid")):
                self.assertEqual(catalog.command(provider), [command])
        for provider, mode, native_mode in (
                ("claude", "default", "auto"), ("claude", "plan", "plan"),
                ("claude", "accept-edits", "acceptEdits"), ("claude", "manual", "manual"),
                ("qwen", "default", "default"), ("qwen", "plan", "plan"),
                ("qwen", "manual", "default"), ("qwen", "auto-edit", "auto-edit"), ("qwen", "auto", "auto")):
            with self.subTest(provider=provider, mode=mode):
                options = {"model": "sonnet", "effort": "high"} if provider == "claude" else {}
                route = self.create(provider, mode, **options)
                self.assertEqual(self.send(route, "A prompt")[0], 202)
                row = self.status(route, "idle")
                message = row["messages"][-1]
                expected = ("CLI answer\n\nLast answer\nFull block\n\nFinal block"
                            if provider == "claude" else "CLI answer")
                self.assertEqual((message["text"], message["thinking"]), (expected, "reasoning"))
                self.assertEqual(message["tools"][0]["output"], "[REDACTED]")
                self.assertEqual(message["tools"][0]["status"], "completed")
                call = self.fixture(provider + "-args.json")
                args = call["args"]
                self.assertIn("--include-partial-messages", args)
                self.assertEqual(call["prompt"], "A prompt")
                if provider == "claude":
                    self.assertIn("--verbose", args)
                    self.assertEqual(args[args.index("--permission-mode") + 1], native_mode)
                    self.assertEqual(args[args.index("--permission-prompts") + 1], "none")
                    self.assertNotIn("--dangerously-skip-permissions", args)
                    self.assertEqual(args[args.index("--effort") + 1], "high")
                    self.assertEqual(args[args.index("--model") + 1], "sonnet")
                    self.assertEqual(Path(call["config"]).name, "config.json")
                    self.assertEqual(message["tools"][0]["input"], '{"path":"main.py"}')
                    events = self.events(route)
                    self.assertEqual("".join(e["payload"]["delta"] for e in events if e["type"] == "text_delta"),
                                     expected)
                else:
                    self.assertEqual(args[args.index("--approval-mode") + 1], native_mode)
                    allowed = [args[i + 1] for i, arg in enumerate(args) if arg == "--allowed-tools"]
                    self.assertEqual(allowed, ["run_shell_command", "edit", "write_file"] if mode == "default" else [])
                    self.assertEqual(Path(call["config"]).name, "config-qwen.json")
                    self.assertEqual(row["session"]["native_session_id"], QWEN_NATIVE)
                    self.assertEqual(self.send(route, "Resume", "resume")[0], 202)
                    self.status(route, "idle")
                    self.assertIn(QWEN_NATIVE, self.fixture("qwen-args.json")["args"])

    def test_claude_result_error_is_persisted_after_redaction(self):
        route = self.create("claude")
        self.assertEqual(self.send(route, "Report error")[0], 202)
        detail = self.status(route, "error")
        expected = "Claude rejected [REDACTED]"
        self.assertEqual(detail["last_error"], expected)
        self.assertEqual(detail["messages"][-1]["text"], expected)
        self.assertEqual([e["payload"]["message"] for e in self.events(route) if e["type"] == "error"],
                         [expected])

    def test_claude_stop_keeps_partial_text_and_allows_resume(self):
        route = self.create("claude")
        self.assertEqual(self.send(route, "Wait for Stop")[0], 202)
        # Wait for the fake CLI's partial reply before interrupting the real transport.
        wait_for(lambda: "".join(e["payload"]["delta"] for e in self.events(route)
                                 if e["type"] == "text_delta") == "CLI answer")
        self.assertEqual(self.api("POST", route + "/interrupt")[0], 200)
        stopped = self.status(route, "stopped")
        self.assertEqual(stopped["session"]["native_session_id"], CLAUDE_NATIVE)
        self.assertEqual(stopped["messages"][-1]["text"], "CLI answer")
        self.assertEqual(self.events(route)[-1]["payload"]["stop_reason"], "cancelled")
        self.assertEqual(self.send(route, "Resume", "resume")[0], 202)
        self.status(route, "idle")
        args = self.fixture("claude-args.json")["args"]
        self.assertEqual(args[args.index("--resume") + 1], CLAUDE_NATIVE)

    def test_kimi_acp_resumes_and_rejects_live_native_session(self):
        route = self.create("kimi", "plan")
        directory = self.root / ".kimi-code/locks/sessions"
        directory.mkdir(parents=True)
        lock = directory / "live.lock"
        lock.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        self.assertEqual(self.send(route, "Kimi prompt")[0], 409)
        self.assertEqual(self.detail(route)["messages"], [])
        self.assertFalse(self.fixture("kimi-args.json"))
        lock.unlink()
        self.assertEqual(self.send(route, "Kimi prompt")[0], 202)
        result = self.status(route, "idle")
        self.assertEqual(result["session"]["native_session_id"], KIMI_NATIVE)
        reply = result["messages"][-1]
        self.assertEqual((reply["text"], reply["thinking"]), ("Kimi answer", "reasoning"))
        self.assertEqual(reply["tools"][0]["output"], "[REDACTED]")
        call = self.fixture("kimi-args.json")
        self.assertIn("session/new", call["calls"])
        self.assertEqual(Path(call["config"]).name, "config-kimi.json")
        self.assertEqual([row["currentValue"] for row in call["options"]], ["plan", "kimi-code/k3.1-pro", "max"])
        self.assertEqual(self.send(route, "Continue", "continue")[0], 202)
        self.status(route, "idle")
        self.assertIn("session/resume", self.fixture("kimi-args.json")["calls"])

    def test_droid_stream_parallel_profiles_and_glm_temp_cleanup(self):
        factory = self.create("factory", effort="high")
        glm = self.create("glm-zai", "plan")
        secret = self.root / "secrets.json"
        secret.write_text(json.dumps({"openAiApiKey": "fake-settings-secret"}), encoding="utf-8")
        self.assertEqual(self.send(factory, "block")[0], 202)
        call = wait_for(lambda: self.fixture("factory-args.json"))
        self.assertEqual(call["args"][call["args"].index("--auto") + 1], "medium")
        self.assertEqual(call["args"][call["args"].index("-r") + 1], "high")
        self.assertEqual(Path(call["config"]).name, "config-droid.json")
        with patch.object(load_peer(), "CLINE_SECRETS", secret), patch("tempfile.tempdir", str(self.root)):
            self.assertEqual(self.send(glm, "GLM prompt")[0], 202)
            self.status(glm, "idle")
        self.assertEqual(self.detail(factory)["session"]["status"], "working")
        (self.root / "unblock").touch()
        result = self.status(factory, "idle")
        self.assertEqual(result["session"]["native_session_id"], DROID_NATIVE)
        reply = result["messages"][-1]
        self.assertEqual((reply["text"], reply["thinking"]), ("Droid answer", "reasoning"))
        self.assertEqual(reply["tools"][0]["output"], "[REDACTED]")
        for mode in ("low", "high"):
            self.assertEqual(self.api("PATCH", factory, {"mode": mode})[0], 200)
            self.assertEqual(self.send(factory, "Resume", mode)[0], 202)
            self.status(factory, "idle")
            args = self.fixture("factory-args.json")["args"]
            self.assertEqual(args[args.index("-s") + 1], DROID_NATIVE)
            self.assertEqual(args[args.index("--auto") + 1], mode)
        with patch.object(load_peer(), "CLINE_SECRETS", secret), patch("tempfile.tempdir", str(self.root)):
            for prompt, expected in (("Continue GLM", "idle"), ("fail", "error")):
                self.assertEqual(self.send(glm, prompt, prompt)[0], 202)
                self.status(glm, expected)
                call = self.fixture("glm-zai-args.json")
                settings = Path(call["settings"])
                self.assertTrue(call["settings_readable"])
                self.assertTrue(settings.name.startswith("peer-droid-settings-"))
                self.assertFalse(settings.exists())
                self.assertEqual(list(self.root.glob("peer-glm-settings-*.json")), [])
                self.assertNotIn("--auto", call["args"])
                self.assertTrue(call["args"][call["args"].index("-m") + 1].startswith("custom:"))
                self.assertEqual(Path(call["config"]).name, "config-droid.json")

class PeerTreeTests(unittest.TestCase):
    when = 1770000000

    def row(self, ident, provider, **fields):
        return {"source": "native", "native_id": ident, "provider": provider, "gateway_session_id": "",
                "cwd": r"C:\workspace\pult", "started_at": iso(self.when - 200), "updated_at": iso(self.when),
                "task_key": "PROJ-118", "title": ident, "is_peer": False, "live_status": "idle",
                "peer_run_id": "", "peer_mode": "", "peer_caller": "", **fields}

    def test_old_prompt_modes_and_caller_names(self):
        mark = "Тебя позвала другая модель"
        names = {"Claude": "claude", "Codex": "codex", "Antigravity": "antigravity", "Kimi": "kimi",
                 "Qwen": "qwen", "Droid": "droid", "Factory": "droid", "Factory Droid": "droid"}
        modes = {"проверка": "review", "подзадача": "task", "короткое согласование": "consult", "иной": ""}
        for name, caller in names.items():
            for text, mode in modes.items():
                with self.subTest(name=name, mode=mode):
                    preamble = f"{mark} — {name} — через навык peer.\nРежим — {text}: инструкции."
                    fields, title = peer_prompt(preamble + "\n\n## Задача\n---\n#\n* # " + "A" * 150, mark, True)
                    self.assertEqual((fields["peer_caller"], fields["peer_mode"], title), (caller, mode, "A" * 140))
        preamble = f"{mark} — Claude — вызов [peer-run:pr_valid].\nРежим — проверка: только читай."
        fields, title = peer_prompt(preamble + "\n\n---\n- Старый формат\n[peer-run:pr_example]", mark, True)
        self.assertEqual((fields["peer_run_id"], title), ("pr_valid", "Старый формат"))
        fields, title = peer_prompt(f"{mark} — Kimi — peer.\nРежим — иной.\nПродолжение преамбулы.\n\n"
                                   "Содержательный абзац\n## Задача\n---", mark, True)
        self.assertEqual((fields["peer_mode"], title), ("", "Содержательный абзац"))
        fields, _ = peer_prompt("Обычный запрос\n[peer-run:pr_example]", mark, False)
        self.assertEqual((fields["is_peer"], fields["peer_run_id"]), (False, ""))

    def test_inference_window_ranking_aliases_and_exclusions(self):
        child = self.row("child", "codex", is_peer=True, peer_caller="droid", started_at=iso(self.when),
                         updated_at=iso(self.when + 1800))
        def pick(*rows, parents=None, target=child):
            return infer_peer_parent(target, [Candidate.from_row(row) for row in rows], parents or {})

        older = self.row("earlier", "factory", updated_at=iso(self.when - 180), started_at=iso(self.when - 400))
        current = self.row("current", "glm-zai", task_key="OTHER-1")
        same_task = self.row("task", "droid", updated_at=iso(self.when + 90))
        nested = self.row("nested", "droid", cwd=r"c:\workspace")
        peer_parent = self.row("peer", "droid", cwd=r"c:/WORKSPACE/PULT", is_peer=True)
        root = self.row("root", "droid", updated_at=iso(self.when + 60))
        closest = self.row("closest", "droid")
        self.assertEqual(pick(older, current), "droid:current")
        self.assertEqual(pick(current, same_task), "droid:task")
        self.assertEqual(pick(nested), "droid:nested")
        self.assertEqual(pick(nested, peer_parent), "droid:peer")
        self.assertEqual(pick(peer_parent, root), "droid:root")
        self.assertEqual(pick(root, closest), "droid:closest")
        self.assertEqual(pick(self.row("provider", "qwen"), self.row("sibling", "droid", cwd=r"c:\workspace\pultx"),
                              self.row("different", "droid", cwd=r"D:\workspace\pult"),
                              self.row("old", "droid", started_at=iso(self.when - 9000),
                                       updated_at=iso(self.when - 7201)),
                              self.row("future", "droid", started_at=iso(self.when + 121),
                                       updated_at=iso(self.when + 200))), "")
        self.assertEqual(pick(closest, parents={"droid:closest": "codex:child"}), "")
        self.assertEqual(pick(child, target={**child, "peer_caller": "codex"}), "")
        self.assertEqual(pick(older, target={**child, "started_at": iso(self.when + 1), "updated_at": iso(self.when)}),
                         "droid:earlier")

    def test_store_candidates_and_cycle_depth_guards(self):
        child = self.row("child", "codex", peer_caller="droid", is_peer=True)
        session = {"id": "s_parent", "native_session_id": "droid-native", "provider": "glm-zai",
                   "created_at": iso(self.when - 300), "updated_at": iso(self.when), "title": "Store parent",
                   "cwd": child["cwd"], "task_key": "PROJ-118", "link_kind": "", "status": "idle",
                   "parent_session_id": "", "parent_native_key": "", "archived": 0}
        aliases = {("droid", "droid-native"): session["id"]}
        deleted = PeerTree([child], [{**session, "deleted_at": iso(self.when)}], aliases, {}, None)
        self.assertFalse(deleted.gateway or deleted.aliases or deleted.native["codex:child"]["parent_gateway_id"])
        archived = PeerTree([child], [{**session, "archived": 1}], aliases, {}, None).native["codex:child"]
        self.assertEqual((archived["parent_gateway_id"], archived["parent_native_key"], archived["link_confidence"]),
                         ("", "", ""))
        inferred = PeerTree([child], [session], aliases, {}, None).native["codex:child"]
        self.assertEqual((inferred["parent_gateway_id"], inferred["parent_native_key"], inferred["parent_title"],
                          inferred["link_confidence"]), ("s_parent", "droid:droid-native", "Store parent", "inferred"))

        # The store parent's native alias points back to the child. Never infer the reverse edge.
        back = {**session, "parent_native_key": "codex:child"}
        tree = PeerTree([child], [back], aliases, {}, None)
        self.assertEqual(tree.parents, {"s_parent": "codex:child"})
        rows = [self.row(str(i), "codex") for i in range(10)]
        runs = {}
        for i, parent in enumerate([1, 2, 0, 3, 2, 4, 5, 6, 7, 8]):
            run = f"pr_node{i}"
            runs[run] = {"run_id": run, "child_provider": "codex", "child_native_id": str(i),
                         "parent_provider": "codex", "parent_native_id": str(parent)}
        tree = PeerTree(rows, [], {}, runs, lambda _: "idle")
        for key, row in tree.nodes.items():
            chain = [key]
            while chain[-1] in tree.parents:
                parent = tree.parents[chain[-1]]
                self.assertNotIn(parent, chain)
                chain.append(parent)
            self.assertLessEqual(len(chain) - 1, 4)
            if key not in tree.parents:
                self.assertFalse(row["parent_gateway_id"] or row["parent_native_key"] or row["link_confidence"])

    def test_direct_child_expansion_bound_and_workspace(self):
        parent = self.row("root", "claude")
        rows = [self.row(str(i), "codex") for i in range(65)]
        rows[0]["cwd"] = "D:/unrelated"
        runs = {r["native_id"]: {"run_id": r["native_id"], "child_provider": "codex", "child_native_id": r["native_id"],
                                 "parent_provider": "claude", "parent_native_id": "root"} for r in rows}
        tree = PeerTree([parent, *rows], [], {}, runs, lambda _: "idle")
        items = tree.page(parent["cwd"], "claude", "", 1)["items"]
        self.assertEqual(len(items), 61)
        self.assertTrue(all(row["cwd"] == parent["cwd"] for row in items))


class LockTests(unittest.TestCase):
    def test_legacy_writer_after_fts_migration_and_unread_reply(self):
        from gateway.store import SCHEMA
        path = self.root / "rollback.db"
        with closing(sqlite3.connect(path)) as legacy, legacy:
            # Simulate Pult before the pair of Stage A reply counters existed.
            schema = re.sub(r"\b(?:last|read)_reply_event_id INTEGER NOT NULL DEFAULT 0, ", "", SCHEMA)
            legacy.executescript(schema)
            insert = ("INSERT INTO sessions(id,title,provider,model,effort,mode,cwd,task_key,status,created_at,"
                      "updated_at,unread_reply_event_id) VALUES(?,?,'codex','','','default','/work','','idle','a','b',?)")
            legacy.execute(insert, ("old", "Old header", 17))
            legacy.executescript("CREATE VIRTUAL TABLE messages_fts USING fts5(text,session_id UNINDEXED); "
                "CREATE TRIGGER fts_title_update AFTER UPDATE OF title ON sessions BEGIN SELECT orch_redact(NEW.title); END; "
                "CREATE TRIGGER fts_message_insert AFTER INSERT ON messages BEGIN SELECT orch_redact(NEW.text); END;")
        with closing(Store(path, Redactor([FILE_SECRET]))) as store:
            self.assertEqual(store.session("old")["last_reply_event_id"], 17)
            self.assertEqual(store.project_sessions()[0]["attention"], 1)
            with closing(sqlite3.connect(path)) as legacy, legacy:
                self.assertEqual(list(legacy.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name GLOB 'fts_*'")), [])
                legacy.execute(insert, ("rollback", "Prior release", 0))
                legacy.execute("INSERT INTO messages(session_id,role,text,thinking,tools,attachments,created_at) "
                               "VALUES ('rollback','user',?,'','[]','[]','c')", ("Findme " + FILE_SECRET,))
                legacy.execute("UPDATE sessions SET title=? WHERE id='rollback'", ("Renamed " + FILE_SECRET,))
            with store.transaction():
                store.patch("old", {"read_reply_event_id": 17})
        with closing(Store(path, Redactor([FILE_SECRET]))) as reopened:
            self.assertEqual(reopened.session("old")["unread_reply_event_id"], 0)
            for word in ("Findme", "Renamed"):
                hit, = reopened.search(word, None, 3)[0]
                self.assertEqual(hit["session_id"], "rollback")
                self.assertIn("[REDACTED]", hit["snippet"])
            self.assertFalse(any(FILE_SECRET in r[0] for r in reopened.db.execute("SELECT text FROM messages_fts")))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gateway-lock-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_lock_conflict_release_and_dead_pid_recovery(self):
        locks = ProviderLocks(self.root)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            barrier = threading.Barrier(2)
            def acquire(owner):
                barrier.wait(timeout=2)
                try:
                    locks.acquire("codex", owner)
                except ProviderBusy:
                    return None
                return owner
            winners = [future.result() for future in (pool.submit(acquire, "one"), pool.submit(acquire, "two"))]
        owner, = (value for value in winners if value)
        self.assertTrue(locks.busy("codex"))
        locks.release("codex", "foreign")
        self.assertTrue(locks.path("codex").exists())
        locks.release("codex", owner)
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=5)
        locks.path("codex").write_text(json.dumps({"pid": proc.pid, "owner": "old", "provider": "codex",
                                                   "created_at": time.time() - 600}), encoding="utf-8")
        self.assertFalse(locks.busy("codex"))
        locks.acquire("codex", "replacement")
        self.assertEqual(json.loads(locks.path("codex").read_text())["owner"], "replacement")
        locks.release("codex", "replacement")

    def test_token_created_atomically(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            tokens = list(pool.map(lambda _: read_or_create_token(self.root), range(12)))
        self.assertEqual(len(set(tokens)), 1)
        self.assertTrue(re.fullmatch(r"[a-f0-9]{64}", tokens[0]))
        self.assertEqual([p.name for p in self.root.iterdir()], ["orch-gateway.token"])

    def test_redaction_across_arbitrary_chunk_boundaries(self):
        redactor = Redactor([FILE_SECRET, ENV_SECRET])
        lines = [f"before {FILE_SECRET} after", f"before {REGEX_SECRET} after",
                 "before mytoken = quotedfakevalue after", "before Bearer fake.faketoken123 after",
                 "before ghp_abcdefghijklmnopqrstuv after", "before 123456789:abcdefghijklmnopqrstuvwxyz12345 after"]
        for line in lines:
            expected = redactor.redact_text(line)
            self.assertIn("[REDACTED]", expected)
            for index in range(len(line) + 1):
                with self.subTest(line=line, index=index):
                    stream = redactor.stream()
                    self.assertEqual(stream.feed(line[:index]) + stream.feed(line[index:]) + stream.finish(), expected)

    @unittest.skipUnless(os.name == "nt", "Windows startup cleanup")
    def test_droid_settings_cleanup(self):
        older = self.root / "peer-droid-settings-orphan.json"
        fresh = self.root / "peer-droid-settings-fresh.json"
        older.touch()
        fresh.touch()
        os.utime(older, (time.time() - 600,) * 2)
        with patch("gateway.locks.subprocess.run") as command:
            command.return_value.stdout = b'"droid.exe","123"'
            clean_droid_settings(self.root)
            self.assertTrue(older.exists())
            command.return_value.stdout = b"INFO: No tasks are running which match the specified criteria."
            clean_droid_settings(self.root)
            self.assertFalse(older.exists())
            self.assertTrue(fresh.exists())

    @unittest.skipUnless(os.name == "nt", "Windows process creation time check")
    def test_stale_lock_with_reused_pid_is_not_busy(self):
        sessions = self.root / "sessions"
        sessions.mkdir()
        stale_ts = time.time() - 86400
        lock = sessions / "session_stale.lock"
        lock.write_text(
            json.dumps({"pid": os.getpid(), "startedAt": int(stale_ts * 1000)}),
            encoding="utf-8",
        )
        self.assertFalse(kimi_busy(sessions))
        lock.write_text(
            json.dumps({"pid": os.getpid(), "startedAt": int(time.time() * 1000)}),
            encoding="utf-8",
        )
        self.assertTrue(kimi_busy(sessions))
        locks = ProviderLocks(self.root / "providers")
        locks.path("kimi").write_text(
            json.dumps({"pid": os.getpid(), "owner": "old", "provider": "kimi", "created_at": stale_ts}),
            encoding="utf-8",
        )
        self.assertFalse(locks.busy("kimi"))

    def test_legacy_session_migration_is_repeatable_and_preserves_data(self):
        path = self.root / "legacy.db"
        old_message = "Original message " + FILE_SECRET
        with closing(sqlite3.connect(str(path))) as db, db:
            db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT, provider TEXT, model TEXT,"
                       "effort TEXT, mode TEXT, cwd TEXT, task_key TEXT, status TEXT, native_session_id TEXT,"
                       "created_at TEXT, updated_at TEXT, last_event_id INTEGER)")
            db.execute("INSERT INTO sessions VALUES ('old','Legacy','codex','','','default','/work','TASK-1',"
                       "'idle','native','before','before',0)")
            db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT REFERENCES sessions(id),"
                       "role TEXT, text TEXT, thinking TEXT, tools TEXT, attachments TEXT, created_at TEXT)")
            db.execute("INSERT INTO messages VALUES (1,'old','user',?,'','[]','[]','before')", (old_message,))
        for expected in (0, 1):
            store = Store(path, Redactor([FILE_SECRET]))
            try:
                row = store.session("old")
                self.assertEqual((row["deleted_at"], row["attention_dismissed_at"], row["attention_dismissed_event_id"]),
                                 ("", "", 0))
                self.assertEqual((row["title"], row["native_session_id"], row["created_at"]), ("Legacy", "native", "before"))
                self.assertEqual(store.detail("old")["messages"][0]["text"], old_message)
                self.assertEqual((row["sleeping"], row["slept_at"]), (0, ""))
                self.assertEqual(store.search("Original", None, 1)[0][0]["snippet"], "Original message [REDACTED]")
                self.assertEqual(store.search("fake pult", None, 1)[0], [])
                self.assertEqual(store.db.execute("SELECT count(*) FROM messages_fts").fetchone()[0], 2)
                self.assertEqual((row["context_tokens"], row["context_chars"], row["message_count"], row["turn_count"]),
                                 (321 if expected else 0, len(old_message), 1, 1))
                self.assertEqual(store.detail("old")["context_stats"]["tokens_exact"], 321 if expected else None)
                self.assertEqual([row[k] for k in ("parent_session_id", "parent_native_key", "link_kind", "archived")],
                                 ["", "", "", expected])
                with store.transaction():
                    store.set_context_tokens("old", 321)
                    store.patch("old", {"archived": 1})
                before = store.global_seq
                with self.assertRaises(ValueError), store.transaction():
                    store.patch("old", {"title": "rolled back"})
                    raise ValueError("abort")
                self.assertEqual((store.global_seq, store.session("old")["title"]), (before, "Legacy"))
            finally:
                store.close()

    def test_stream_after_event_id_and_attachment_selection_aliases(self):
        from gateway.manager import prompt_with_attachments
        from gateway.store import Store
        store = Store(self.root / "state.db", Redactor())
        self.addCleanup(store.close)
        with store.transaction():
            store.create("s_" + "a" * 32, {"title": "t", "provider": "codex", "model": "m",
                                           "effort": "high", "mode": "default", "cwd": str(self.root), "task_key": ""})
            store.begin("s_" + "a" * 32, "t_1", "k1", "hi", [])
            store.event("s_" + "a" * 32, "t_1", "text_delta", {"delta": "part1"})
        active = store.detail("s_" + "a" * 32)
        self.assertEqual(active["stream_after_event_id"], 0)
        self.assertGreater(active["session"]["last_event_id"], 0)
        with store.transaction():
            store.status("s_" + "a" * 32, "t_1", "idle")
            store.event("s_" + "a" * 32, "t_1", "turn_done", {"stop_reason": "end_turn"})
        idle = store.detail("s_" + "a" * 32)
        self.assertEqual(idle["stream_after_event_id"], idle["session"]["last_event_id"])
        prompt = prompt_with_attachments("q", [
            {"path": "a.py", "start_line": 1, "end_line": 2, "selection": "sel1"},
            {"path": "b.py", "content": "sel2"},
        ])
        self.assertIn("sel1", prompt)
        self.assertIn("sel2", prompt)


class DesignPrivacyTests(unittest.TestCase):
    def test_overlay_shadow_regions_and_iframe(self):
        from gateway.design_mode import overlay
        # Execute the shipped overlay. As in a browser, a TreeWalker does not cross a shadow root.
        script = r"""
const assert = require('node:assert/strict');
const src = require('node:fs').readFileSync(0, 'utf8');
globalThis.window = globalThis.top = globalThis;
globalThis.location = new URL('http://localhost/design');
globalThis.innerWidth = globalThis.innerHeight = 500;
globalThis.scrollX = globalThis.scrollY = 0;
globalThis.devicePixelRatio = 1;
globalThis.getComputedStyle = () => ({getPropertyValue: () => ''});
globalThis.NodeFilter = {SHOW_ELEMENT: 1, SHOW_TEXT: 4};
globalThis.Node = {ELEMENT_NODE: 1, TEXT_NODE: 3};
globalThis.orchDesignClick = () => {};
const listeners = {};
globalThis.addEventListener = (name, callback) => { listeners[name] = callback };
const rect = (x) => ({left:x, right:x+40, top:0, bottom:40, width:40, height:40});
class Element {
  constructor(tag, x, root) {
    this.localName = tag; this.root = root; this.rect = rect(x); this.nodeType = 1;
    this.style = {setProperty(){}}; this.classList = []; this.isConnected = true;
  }
  getRootNode() { return this.root }
  matches(selector) { return selector.split(',').includes(this.localName) }
  closest(selector) { return this.matches(selector) ? this : null }
  getBoundingClientRect() { return this.rect }
  getClientRects() { return [this.rect] }
  getAttribute() { return null }
  contains(node) { return node === this }
}
class ShadowRoot { constructor(host) { this.host = host; this.nodes = [] } }
Object.assign(globalThis, {Element, ShadowRoot});
globalThis.document = {
  nodes: [], documentElement: {clientWidth:500, clientHeight:500},
  createElement: (tag) => new Element(tag, 0, document),
  querySelectorAll: () => [main],
  createRange: () => ({selectNodeContents(n){this.node=n}, getClientRects(){return [this.node.rect]}}),
  createTreeWalker(root) { let i=0; return {nextNode: () => root.nodes[i++] || null} }
};
const main = new Element('main', 0, document); main.id = 'main';
const host = new Element('div', 150, document);
document.nodes.push(main, host);
host.shadowRoot = new ShadowRoot(host);
const inner = new Element('div', 150, host.shadowRoot);
host.shadowRoot.nodes.push(inner);
inner.shadowRoot = new ShadowRoot(inner);
eval(src);
listeners.click({isTrusted:true, button:0, composedPath:()=>[main], preventDefault(){}, stopImmediatePropagation(){}});
const read = () => globalThis.orchDesignRead(1);
assert.equal(read().unsafe, false);
const field = new Element('input', 0, inner.shadowRoot);
inner.shadowRoot.nodes.push(field);
assert.equal(read().unsafe, true);
field.rect = rect(150);
assert.equal(read().unsafe, false);
inner.shadowRoot.nodes.push(new Element('iframe', 0, inner.shadowRoot));
assert.equal(read().unsafe, true);
inner.shadowRoot.nodes.pop();
const text = {nodeType:3, data:'nested content', rect:rect(0), parentElement:inner};
inner.shadowRoot.nodes.push(text);
assert.match(read().pixels, /nested content/);
const box = read().bbox;
const closed = new ShadowRoot(host);
assert.equal(orchDesignOpaqueOverlaps(closed, box), false);
host.rect = rect(0);
assert.equal(orchDesignOpaqueOverlaps(closed, box), true);
host.rect = rect(150);
closed.nodes.push(inner);
assert.equal(orchDesignOpaqueOverlaps(closed, box), true);  // overflowing text in a nested open root
assert.equal(orchDesignOpaqueOverlaps(null, box), true);
"""
        run = subprocess.run(["node", "-e", script], input=overlay(set()), capture_output=True,
                             text=True, encoding="utf-8", timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_closed_shadow_protocol_and_capture_recheck(self):
        from gateway.design_mode import Browser
        box = {"x": 0, "y": 0, "width": 32, "height": 32}
        owner = Mock()
        owner.element.return_value = ({"bbox": box}, False)
        browser = Browser(owner, "unused")
        browser.contexts = {3: "world"}
        browser.evaluate = Mock(return_value={"selection": "unchanged"})
        nested = {"shadowRootType": "closed", "backendNodeId": 17}
        open_root = {"shadowRootType": "open", "children": [{"shadowRoots": [nested]}]}
        for first, second, png in [(True, False, False), (False, True, False), (False, False, True),
                                   (None, False, False)]:
            with self.subTest(first=first, second=second):
                replies = iter((first, second))
                def call(method, **params):
                    if method == "DOM.getDocument":
                        self.assertEqual(params, {"depth": -1, "pierce": True})
                        return {"root": {"children": [{"shadowRoots": [open_root]}]}}
                    if method == "DOM.resolveNode":
                        self.assertEqual(params, {"backendNodeId": 17, "executionContextId": 3})
                        return {"object": {"objectId": "closed"}}
                    if method == "Runtime.callFunctionOn":
                        self.assertEqual(params["arguments"], [{"value": box}])
                        return {"result": {"value": next(replies)}}
                    if method == "Page.captureScreenshot":
                        return {"data": base64.b64encode(DESIGN_PNG).decode()}
                    self.assertEqual(method, "Runtime.releaseObject")
                    return {}
                browser.call = Mock(side_effect=call)
                browser.capture("world", 1)
                self.assertEqual(owner.publish.call_args.args[1], DESIGN_PNG if png else None)
                self.assertEqual(any(c.args[0] == "Page.captureScreenshot" for c in browser.call.call_args_list),
                                 first is False)

    # Optional desktop smoke check: invoke this method explicitly on a host with a functioning browser.
    def smoke_real_chromium_open_and_closed_shadow_and_iframe(self):
        from gateway.design_mode import Browser, DesignMode, browser_binary
        binary = browser_binary(os.environ)
        if not binary:
            self.skipTest("Chromium is not installed")

        class Page(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                body = b'<body style="margin:0"><main style="width:280px;height:120px">Public</main></body>'
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Page) as httpd:
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            owner = DesignMode(Path(tmp), {}, Redactor(), lambda elem: None)
            browser = Browser(owner, binary)
            popen = subprocess.Popen
            try:
                with patch("gateway.design_mode.subprocess.Popen", side_effect=lambda args, **kw:
                           popen([args[0], "--headless=new", "--disable-gpu", "--in-process-gpu", *args[1:]], **kw)):
                    browser.connect()
                browser.navigate(f"http://127.0.0.1:{httpd.server_port}/", None)

                def evaluate(code):
                    result = browser.call("Runtime.evaluate", expression=code, returnByValue=True)
                    self.assertNotIn("exceptionDetails", result)
                    return result["result"].get("value")

                wait_for(lambda: evaluate("!!document.querySelector('main')") and browser.contexts)
                cases = [
                    ("host.textContent='public'", True),
                    ("host.attachShadow({mode:'open'}).innerHTML='<b>readable</b>'", True),
                    ("const inner=document.createElement('div'); host.attachShadow({mode:'open'}).append(inner);"
                     "inner.attachShadow({mode:'open'}).innerHTML='<input value=private>'", False),
                    ("host.attachShadow({mode:'closed'})", False),
                    ("host.style.left='360px'; host.attachShadow({mode:'closed'})", True),
                    ("host.attachShadow({mode:'open'}).innerHTML='<iframe sandbox srcdoc=private></iframe>'", False),
                ]
                for setup, expected_png in cases:
                    with self.subTest(setup=setup):
                        evaluate("(()=>{const main=document.querySelector('main');main.replaceChildren();"
                                 "const host=document.createElement('div');main.append(host);"
                                 "host.style='position:absolute;left:70px;top:20px;width:80px;height:36px';"
                                 + setup + "})()")
                        for kind in ("mousePressed", "mouseReleased"):
                            browser.call("Input.dispatchMouseEvent", type=kind, x=5, y=5, button="left", clickCount=1)
                        wait_for(lambda: (evaluate("1") and browser.pending_click))
                        click, browser.pending_click = browser.pending_click, None
                        owner.last_capture = None
                        browser.capture(*click)
                        self.assertIsNotNone(owner.last_capture)
                        self.assertEqual(bool(owner.last_capture["artifact_id"]), expected_png)
            finally:
                try:
                    browser.cleanup()
                finally:
                    owner.stop(close=True)
                    httpd.shutdown()


class KimiEmptyEndTurnTests(unittest.TestCase):
    def _make_client(self, *, resumed, prompts_behavior):
        from gateway.kimi_client import KimiClient
        client = object.__new__(KimiClient)
        client.cwd = "."
        client.native_id = "session_kimi-1"
        client.config = {"modes": {"currentModeId": "default", "availableModes": [{"id": "default"}]}}
        client.settings = None
        client.permissions = {}
        client.tools = {}
        client.plan = False
        client.deny_permissions = False
        client.resumed = resumed
        client.turn_has_activity = False
        client.EMPTY_RESUME_DELAYS = (0.01, 0.01)
        client.select = lambda turn, categories, value: True
        client.answer_permissions = lambda turn, cancelling=False: None
        calls = []

        def fake_rpc(method, turn, params, timeout=None):
            calls.append(method)
            if method == "session/prompt":
                return prompts_behavior(client, turn, len(calls))
            return {}

        client.rpc = fake_rpc
        return client, calls

    def _make_turn(self):
        from types import SimpleNamespace
        deltas = []
        return SimpleNamespace(
            cancelled=threading.Event(),
            record_usage=lambda *a, **kw: None,
            emit_delta=lambda kind, text: deltas.append((kind, text)),
            emit_tool=lambda *a, **kw: None,
            deltas=deltas,
        )

    def test_kimi_resume_retries_empty_end_turn_and_succeeds(self):
        def behavior(client, turn, n):
            if n == 1:
                return {"stopReason": "end_turn"}
            client.update(turn, {"sessionId": client.native_id, "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Продолжаю"}
            }}, prompting=True)
            return {"stopReason": "end_turn"}

        client, calls = self._make_client(resumed=True, prompts_behavior=behavior)
        turn = self._make_turn()
        session = {"mode": "default", "model": "", "effort": "", "native_session_id": "kimi-1"}
        client.run(session, turn, "продолжай")
        self.assertEqual(calls, ["session/prompt", "session/prompt"])
        self.assertEqual(turn.deltas, [("text_delta", "Продолжаю")])

    def test_kimi_repeated_empty_end_turn_raises_clear_error(self):
        from gateway.process import ClientError
        client, calls = self._make_client(resumed=True, prompts_behavior=lambda c, t, n: {"stopReason": "end_turn"})
        turn = self._make_turn()
        session = {"mode": "default", "model": "", "effort": "", "native_session_id": "kimi-1"}
        with self.assertRaises(ClientError) as ctx:
            client.run(session, turn, "продолжай")
        self.assertEqual(len(calls), 3)
        self.assertIn("пустой ответ", str(ctx.exception))

    def test_kimi_fresh_session_empty_end_turn_fails_without_retry(self):
        from gateway.process import ClientError
        client, calls = self._make_client(resumed=False, prompts_behavior=lambda c, t, n: {"stopReason": "end_turn"})
        turn = self._make_turn()
        session = {"mode": "default", "model": "", "effort": "", "native_session_id": ""}
        with self.assertRaises(ClientError):
            client.run(session, turn, "привет")
        self.assertEqual(len(calls), 1)

    def test_kimi_empty_end_turn_retry_respects_cancel(self):
        from gateway.process import Cancelled
        turn = self._make_turn()

        def behavior(client, t, n):
            t.cancelled.set()
            return {"stopReason": "end_turn"}

        client, calls = self._make_client(resumed=True, prompts_behavior=behavior)
        session = {"mode": "default", "model": "", "effort": "", "native_session_id": "kimi-1"}
        with self.assertRaises(Cancelled):
            client.run(session, turn, "продолжай")
        self.assertEqual(len(calls), 1)


class AutoCompactSettingsTest(unittest.TestCase):
    def test_settings_api_validation_and_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir, lock_dir, local = root / "data", root / "locks", root / "local"
            data_dir.mkdir()
            lock_dir.mkdir()
            local.mkdir()
            with patch("gateway.server.clean_droid_settings"):
                server = GatewayServer(0, data_dir, lock_dir, local=local, home=root,
                                       environ={"PATH": ""}, command=lambda *_: None)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]
                token = server.app.token

                def api(method, route, payload=None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    headers = {"Authorization": "Bearer " + token}
                    body = None
                    if payload is not None:
                        headers["Content-Type"] = "application/json"
                        body = json.dumps(payload).encode("utf-8")
                    with closing(conn):
                        conn.request(method, route, body=body, headers=headers)
                        resp = conn.getresponse()
                        return resp.status, json.loads(resp.read().decode("utf-8"))

                status, data = api("GET", "/api/settings")
                self.assertEqual(status, 200)
                self.assertEqual(data, {"auto_compact_tokens": 0})

                status, data = api("PATCH", "/api/settings", {"auto_compact_tokens": 350000})
                self.assertEqual(status, 200)
                self.assertEqual(data, {"auto_compact_tokens": 350000})

                status, data = api("GET", "/api/settings")
                self.assertEqual(status, 200)
                self.assertEqual(data, {"auto_compact_tokens": 350000})

                with server.app.store.changed:
                    snap = server.app.store.global_snapshot()
                self.assertEqual(snap["payload"]["settings"], {"auto_compact_tokens": 350000})

                for bad in (-1, True, 10000, 3_000_000, "350k"):
                    status, _ = api("PATCH", "/api/settings", {"auto_compact_tokens": bad})
                    self.assertEqual(status, 400, f"expected 400 for {bad!r}")

                status, data = api("PATCH", "/api/settings", {"auto_compact_tokens": 0})
                self.assertEqual(status, 200)
                self.assertEqual(data, {"auto_compact_tokens": 0})
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_codex_command_line_includes_auto_compact_limit(self):
        from gateway import codex_client
        self.assertEqual(codex_client.command_line(["codex"], 0), ["codex", "app-server", "--stdio"])
        self.assertEqual(
            codex_client.command_line(["codex"], 300000),
            ["codex", "app-server", "--stdio", "-c", "model_auto_compact_token_limit=300000"],
        )

    def test_maybe_auto_compact_runs_compact_and_updates_tokens(self):
        from types import SimpleNamespace
        from gateway.manager import Manager, Turn
        from gateway.process import ClientError
        from gateway.redact import Redactor
        from gateway.store import Store
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "state.db", Redactor([]))
            try:
                mgr = Manager(store, SimpleNamespace(), SimpleNamespace(), autosleep_sec=0)
                with store.transaction():
                    session = store.create("s_" + "a" * 32, {
                        "title": "Test", "provider": "antigravity", "model": "gemini-4-neon",
                        "effort": "high", "mode": "default", "cwd": str(root), "task_key": "",
                    })
                    store.native(session["id"], "native-agy-1")
                    store.set_context_tokens(session["id"], 420000)
                    session = store.session(session["id"])

                prompts = []

                class FakeAcp:
                    skip_permissions = False
                    child = SimpleNamespace(running=True)

                    def run(self, sess, turn_obj, prompt):
                        prompts.append(prompt)
                        turn_obj.emit_delta("text_delta", "internal compact summary")
                        turn_obj.record_usage({"inputTokens": 95000})

                turn = Turn(mgr, session, "t_1")
                # Skips when threshold is 0 or below context
                mgr._maybe_auto_compact(["agy"], {}, session, turn, "hello", 0, acp_client=FakeAcp())
                mgr._maybe_auto_compact(["agy"], {}, session, turn, "hello", 500000, acp_client=FakeAcp())
                mgr._maybe_auto_compact(["agy"], {}, session, turn, "/compact", 350000, acp_client=FakeAcp())
                self.assertEqual(prompts, [])

                # Runs /compact when context >= threshold
                mgr._maybe_auto_compact(["agy"], {}, session, turn, "hello", 350000, acp_client=FakeAcp())
                self.assertEqual(prompts, ["/compact"])
                self.assertEqual(turn.chunks["text_delta"], [])
                updated = store.session(session["id"])
                self.assertEqual(updated["context_tokens"], 95000)

                # Soft-fails on ClientError without raising
                class FailingAcp:
                    skip_permissions = False
                    child = SimpleNamespace(running=True)

                    def run(self, sess, turn_obj, prompt):
                        raise ClientError("compact failed")

                res = mgr._maybe_auto_compact(["agy"], {}, session, turn, "hello", 350000, acp_client=FailingAcp())
                self.assertIsNone(res)
            finally:
                store.close()

    def test_codex_sol_and_astra_auto_pick_latest_version(self):
        from gateway.catalog import Catalog
        from gateway.locks import ProviderLocks
        from gateway.manager import Manager
        from gateway.redact import Redactor
        from gateway.router import choose_route
        from gateway.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / ".codex" / "models_cache.json"
            cache.parent.mkdir(parents=True)
            cache.write_text(json.dumps({"models": [
                {"slug": "gpt-6.1-sol", "visibility": "list", "priority": 5,
                 "supported_reasoning_levels": [{"effort": "high"}, {"effort": "max"}]},
                {"slug": "gpt-6.2-sol", "visibility": "list", "priority": 2,
                 "supported_reasoning_levels": [{"effort": "high"}, {"effort": "max"}]},
                {"slug": "gpt-6.3-sol", "visibility": "list", "priority": 1,
                 "supported_reasoning_levels": [{"effort": "high"}, {"effort": "max"}]},
                {"slug": "gpt-6-astra", "visibility": "list", "priority": 6,
                 "supported_reasoning_levels": [{"effort": "high"}, {"effort": "max"}]},
                {"slug": "gpt-7-astra", "visibility": "list", "priority": 2,
                 "supported_reasoning_levels": [{"effort": "high"}, {"effort": "max"}]},
                {"slug": "gpt-8-sol", "visibility": "hide", "priority": 1,
                 "supported_reasoning_levels": [{"effort": "max"}]},
            ]}), encoding="utf-8")
            locks = ProviderLocks(root / "locks")
            cat = Catalog(root / "local", locks, home=root)
            self.assertEqual(cat.defaults("codex")["model"], "gpt-6.3-sol")
            store = Store(root / "state.db", Redactor())
            try:
                mgr = Manager(store, cat, locks)
                work = root / "work"
                work.mkdir()
                self.assertEqual(mgr.session_fields({"provider": "codex", "cwd": str(work)})["model"], "gpt-6.3-sol")
                self.assertEqual(mgr.session_fields({"provider": "codex", "cwd": str(work), "model": "gpt-6-sol"})["model"], "gpt-6.3-sol")
                self.assertEqual(mgr.session_fields({"provider": "codex", "cwd": str(work), "model": "gpt-6.1-sol"})["model"], "gpt-6.3-sol")
                self.assertEqual(mgr.session_fields({"provider": "codex", "cwd": str(work), "model": "astra"})["model"], "gpt-7-astra")
                self.assertEqual(mgr.session_fields({"provider": "codex", "cwd": str(work), "model": "gpt-6-astra"})["model"], "gpt-7-astra")
            finally:
                store.close()
            route = choose_route(
                [{
                    "provider": "codex", "supported": True, "available": True, "busy": False,
                    "default_model": "gpt-6.1-sol", "default_effort": "high",
                    "permission_modes": [{"id": "default"}],
                    "models": [
                        {"id": "gpt-6.1-sol", "efforts": ["high", "max"]},
                        {"id": "gpt-6.2-sol", "efforts": ["high", "max"]},
                        {"id": "gpt-7-sol", "efforts": ["high", "max"]},
                    ],
                }],
                {"providers": [{"provider": "codex", "status": "ok", "stale": False,
                                "windows": [{"id": "codex:primary", "remaining_pct": 80}]}]},
                text="Поправь скрипт обработки в fresh",
            )
            self.assertEqual(route["model"], "gpt-7-sol")


if __name__ == "__main__":
    unittest.main()
