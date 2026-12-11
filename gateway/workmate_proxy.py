"""Local loopback OpenAI-compatible proxy over the 1C:Workmate public API (/public/v1).

Allows Factory Droid (the orchestra's shared aggregator with hooks, memory, skills,
and MCP servers) to run 1C:Workmate as a custom OpenAI-compatible model while keeping
the real 1C API key strictly in memory (never written to temporary Droid settings,
logs, or error messages).
"""
from collections import OrderedDict
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


DEFAULT_BASE_URL = "https://code.1c.ai/public/v1"
DEFAULT_KEY_FILES = (
    Path.home() / ".workmate" / "api_key.txt",
    Path(__file__).resolve().parent.parent.parent / "1с" / "workmate" / "key.txt",
)
DEFAULT_MODEL = "1c-workmate"
DEFAULT_DISPLAY_NAME = "1C Workmate"
MAX_BRANCHES = 256
MAX_BODY_BYTES = 20 * 1024 * 1024


class WorkmateConfigError(RuntimeError):
    """Raised when the 1C:Workmate API key or endpoint configuration is missing or invalid."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def base_url(environ=None):
    env = os.environ if environ is None else environ
    raw = str(env.get("WORKMATE_API_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")
    return raw or DEFAULT_BASE_URL


def key_file_path(environ=None, key_file=None):
    if key_file is not None:
        return Path(key_file)
    env = os.environ if environ is None else environ
    configured = str(env.get("WORKMATE_API_KEY_FILE") or "").strip()
    if configured:
        return Path(configured)
    for candidate in DEFAULT_KEY_FILES:
        if candidate.is_file():
            return candidate
    return DEFAULT_KEY_FILES[0]


def load_api_key(environ=None, key_file=None):
    """Read the 1C:Workmate API key from env or file without exposing it in errors."""
    env = os.environ if environ is None else environ
    key = str(env.get("WORKMATE_API_KEY") or "").strip()
    if not key:
        path = key_file_path(env, key_file)
        try:
            key = path.read_text(encoding="utf-8-sig").strip()
        except FileNotFoundError:
            raise WorkmateConfigError(f"Не найден файл ключа 1С:Напарника: {path}") from None
        except OSError:
            raise WorkmateConfigError(f"Не удалось прочитать файл ключа 1С:Напарника: {path}") from None
    if not key or len(key) > 4096 or not key.isprintable() or any(ch.isspace() for ch in key):
        raise WorkmateConfigError("Ключ 1С:Напарника имеет некорректный формат.")
    return key


def has_api_key(environ=None, key_file=None):
    try:
        load_api_key(environ=environ, key_file=key_file)
        return True
    except WorkmateConfigError:
        return False


def flatten_content(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                kind = item.get("type")
                if kind in ("text", "input_text", "output_text"):
                    text = item.get("text")
                    if isinstance(text, str) and text:
                        parts.append(text)
                elif isinstance(item.get("content"), str) and item["content"]:
                    parts.append(item["content"])
        return "\n".join(parts)
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        return content["text"]
    return str(content)


def normalize_tool_arguments(arguments):
    if arguments is None:
        return "{}"
    if isinstance(arguments, dict):
        return json.dumps(arguments, ensure_ascii=False)
    text = str(arguments).strip()
    if not text:
        return "{}"
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return json.dumps(parsed, ensure_ascii=False)
        return json.dumps({"value": parsed}, ensure_ascii=False)
    except ValueError:
        return "{}"


def convert_tools(openai_tools):
    out = []
    for item in openai_tools or ():
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if item.get("type") == "function" else item
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        out.append({
            "name": name,
            "description": str(fn.get("description") or ""),
            "parameters": params,
        })
    return out


def _canonical_tool_calls(tool_calls):
    result = []
    for tc in tool_calls or ():
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        name = str(fn.get("name") or tc.get("name") or "")
        args = normalize_tool_arguments(fn.get("arguments") if isinstance(fn, dict) else tc.get("arguments"))
        result.append((name, args))
    return result


def _message_digest(msg):
    role = str(msg.get("role") or "")
    text = flatten_content(msg.get("content")).strip()
    tcs = _canonical_tool_calls(msg.get("tool_calls")) if role == "assistant" else []
    payload = json.dumps([role, text, tcs], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _prefix_digest(messages):
    h = hashlib.sha256()
    for msg in messages:
        h.update(_message_digest(msg).encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()[:32]


def _serialize_full_history(messages):
    """Flatten a full OpenAI message list into a single Workmate user turn (initial or resync)."""
    has_dialogue = any(m.get("role") in ("assistant", "tool") for m in messages)
    parts = []
    for msg in messages:
        role = str(msg.get("role") or "user")
        text = flatten_content(msg.get("content")).strip()
        if role == "system":
            if text:
                parts.append(f"[SYSTEM INSTRUCTIONS]\n{text}")
        elif role == "user":
            if text:
                parts.append(f"[USER]\n{text}" if has_dialogue else text)
        elif role == "assistant":
            tcs = _canonical_tool_calls(msg.get("tool_calls"))
            block = []
            if text:
                block.append(text)
            for name, args in tcs:
                block.append(f"[tool_call {name}({args})]")
            if block:
                parts.append("[ASSISTANT]\n" + "\n".join(block))
        elif role == "tool":
            name = str(msg.get("name") or msg.get("tool_call_id") or "tool")
            parts.append(f"[TOOL RESULT {name}]\n{text}")
    return "\n\n".join(parts) or "Продолжай."


class _BranchState:
    __slots__ = ("conv_id", "last_uuid", "tool_call_ids", "tool_names")

    def __init__(self, conv_id, last_uuid, tool_call_ids=(), tool_names=frozenset()):
        self.conv_id = conv_id
        self.last_uuid = last_uuid
        self.tool_call_ids = tuple(tool_call_ids)
        self.tool_names = frozenset(tool_names)


class WorkmateProxyServer:
    """Loopback OpenAI Chat Completions proxy backed by 1C:Workmate /public/v1."""

    def __init__(self, *, api_key=None, upstream_base=None, environ=None, key_file=None,
                 timeout=180, opener=None, cleanup_on_close=False):
        self._explicit_key = api_key
        self._environ = environ
        self._key_file = key_file
        self.upstream_base = (upstream_base or base_url(environ)).rstrip("/")
        self.timeout = timeout
        self._opener = opener
        self.cleanup_on_close = cleanup_on_close
        self.local_token = secrets.token_urlsafe(32)
        self._lock = threading.Lock()
        self._branches = OrderedDict()
        self._by_assistant = OrderedDict()
        self._created_conversations = []
        self._server = None
        self._thread = None

    @property
    def port(self):
        return self._server.server_address[1] if self._server else 0

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    def _api_key(self):
        if self._explicit_key is not None:
            return self._explicit_key
        return load_api_key(environ=self._environ, key_file=self._key_file)

    def _open(self, req, timeout):
        opener = self._opener or build_opener(_NoRedirect())
        return opener.open(req, timeout=timeout)

    def _wm_json(self, path, body=None, method=None, timeout=30):
        key = self._api_key()
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Authorization": "Bearer " + key, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = Request(self.upstream_base + path, data=data, method=method or ("POST" if data is not None else "GET"),
                      headers=headers)
        try:
            with self._open(req, timeout=timeout) as resp:
                raw = resp.read(2 * 1024 * 1024).decode("utf-8", "replace")
                return json.loads(raw) if raw.strip() else None
        finally:
            del key, headers, req

    def _wm_sse_request(self, conv_id, payload):
        key = self._api_key()
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": "Bearer " + key,
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
        }
        return Request(f"{self.upstream_base}/conversations/{conv_id}/messages",
                       data=data, method="POST", headers=headers)

    def _iter_sse(self, response):
        buf = []
        for raw in response:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                buf.append(line[5:].lstrip())
            elif line == "" and buf:
                text = "\n".join(buf)
                buf.clear()
                try:
                    ev = json.loads(text)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    yield ev
        if buf:
            try:
                ev = json.loads("\n".join(buf))
                if isinstance(ev, dict):
                    yield ev
            except ValueError:
                pass

    def _save_branch(self, messages, assistant_msg, state):
        full_key = _prefix_digest([*messages, assistant_msg])
        asst_key = (_message_digest(assistant_msg), len(messages) + 1)
        with self._lock:
            self._branches[full_key] = state
            self._branches.move_to_end(full_key)
            while len(self._branches) > MAX_BRANCHES:
                self._branches.popitem(last=False)
            self._by_assistant[asst_key] = state
            self._by_assistant.move_to_end(asst_key)
            while len(self._by_assistant) > MAX_BRANCHES:
                self._by_assistant.popitem(last=False)

    def _lookup_branch(self, messages, asst_idx):
        prefix = messages[:asst_idx + 1]
        full_key = _prefix_digest(prefix)
        asst_key = (_message_digest(messages[asst_idx]), len(prefix))
        with self._lock:
            state = self._branches.get(full_key) or self._by_assistant.get(asst_key)
            if state is not None and full_key in self._branches:
                self._branches.move_to_end(full_key)
            return state

    def _resolve_plan(self, messages, tools):
        """Decide whether to continue an existing Workmate conversation or create a new one."""
        tool_names = frozenset(t["name"] for t in tools)
        idx = len(messages) - 1
        trailing_users = []
        while idx >= 0 and messages[idx].get("role") == "user":
            trailing_users.append(messages[idx])
            idx -= 1
        trailing_users.reverse()

        trailing_tools = []
        while idx >= 0 and messages[idx].get("role") == "tool":
            trailing_tools.append(messages[idx])
            idx -= 1
        trailing_tools.reverse()

        if idx >= 0 and messages[idx].get("role") == "assistant":
            asst_msg = messages[idx]
            state = self._lookup_branch(messages, idx)
            if state is not None and state.last_uuid:
                if trailing_tools:
                    # Map Droid's (possibly rewritten) tool_call_id -> Workmate's original tool_call_id.
                    asst_tcs = asst_msg.get("tool_calls") or []
                    id_map = {}
                    for pos, tc in enumerate(asst_tcs):
                        if isinstance(tc, dict) and tc.get("id") and pos < len(state.tool_call_ids):
                            id_map[str(tc["id"])] = state.tool_call_ids[pos]
                    known_wm_ids = set(state.tool_call_ids)
                    tool_contents = []
                    all_mapped = True
                    for tm in trailing_tools:
                        raw_id = str(tm.get("tool_call_id") or "")
                        wm_id = id_map.get(raw_id) or (raw_id if raw_id in known_wm_ids else "")
                        if not wm_id:
                            all_mapped = False
                            break
                        tool_contents.append({
                            "tool_call_id": wm_id,
                            "status": "error" if tm.get("is_error") is True else "ok",
                            "content": flatten_content(tm.get("content")),
                        })
                    if all_mapped and tool_contents:
                        tools_grew = bool(tool_names - state.tool_names)
                        if trailing_users or tools_grew:
                            user_text = "\n\n".join(
                                flatten_content(m.get("content")) for m in trailing_users
                                if flatten_content(m.get("content")).strip()
                            ) or "Список доступных инструментов обновлён. Продолжай выполнение задачи."
                            return ("tool_then_user", state.conv_id, state.last_uuid, tool_contents, user_text,
                                    tools, state.tool_names | tool_names)
                        return ("tool", state.conv_id, state.last_uuid, tool_contents, "", tools, state.tool_names)
                elif trailing_users:
                    user_text = "\n\n".join(
                        flatten_content(m.get("content")) for m in trailing_users
                        if flatten_content(m.get("content")).strip()
                    ) or "Продолжай."
                    return ("user", state.conv_id, state.last_uuid, None, user_text, tools, tool_names)

        return ("new", None, None, None, _serialize_full_history(messages), tools, tool_names)

    def _context_tokens(self, conv_id):
        try:
            info = self._wm_json(f"/conversations/{conv_id}/context_tokens", timeout=5)
            if isinstance(info, dict) and isinstance(info.get("token_count"), int):
                return info["token_count"]
        except (HTTPError, URLError, OSError, ValueError, WorkmateConfigError):
            pass
        return None

    def _send_no_generate(self, conv_id, payload):
        req = self._wm_sse_request(conv_id, payload)
        last_uuid = None
        with self._open(req, timeout=self.timeout) as resp:
            for ev in self._iter_sse(resp):
                if ev.get("error"):
                    raise RuntimeError(str(ev.get("error")))
                if ev.get("finished") and ev.get("uuid"):
                    last_uuid = str(ev["uuid"])
        return last_uuid

    def start(self):
        if self._server is not None:
            return self
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def _auth_ok(self):
                auth = str(self.headers.get("Authorization") or "")
                prefix = "Bearer "
                if not auth.startswith(prefix):
                    return False
                return secrets.compare_digest(auth[len(prefix):].strip(), proxy.local_token)

            def _send_json(self, code, payload):
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if not self._auth_ok():
                    self._send_json(401, {"error": {"message": "Unauthorized", "type": "auth_error"}})
                    return
                if self.path.rstrip("/") in ("/v1/models", "/models"):
                    self._send_json(200, {
                        "object": "list",
                        "data": [{"id": DEFAULT_MODEL, "object": "model", "owned_by": "1c-workmate"}],
                    })
                    return
                self._send_json(404, {"error": {"message": "Not found", "type": "not_found"}})

            def do_POST(self):
                if not self._auth_ok():
                    self._send_json(401, {"error": {"message": "Unauthorized", "type": "auth_error"}})
                    return
                if self.path.rstrip("/") not in ("/v1/chat/completions", "/chat/completions"):
                    self._send_json(404, {"error": {"message": "Not found", "type": "not_found"}})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(400, {"error": {"message": "Invalid Content-Length", "type": "invalid_request"}})
                    return
                if length <= 0 or length > MAX_BODY_BYTES:
                    self._send_json(413, {"error": {"message": "Request body size out of range", "type": "invalid_request"}})
                    return
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8", "replace"))
                except ValueError:
                    self._send_json(400, {"error": {"message": "Invalid JSON body", "type": "invalid_request"}})
                    return
                if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
                    self._send_json(400, {"error": {"message": "Missing messages list", "type": "invalid_request"}})
                    return

                messages = body["messages"]
                tools = convert_tools(body.get("tools"))
                model = str(body.get("model") or DEFAULT_MODEL)
                stream = bool(body.get("stream"))
                include_usage = bool((body.get("stream_options") or {}).get("include_usage"))

                try:
                    mode, conv_id, parent_uuid, tool_contents, user_text, req_tools, next_tool_names = (
                        proxy._resolve_plan(messages, tools)
                    )
                    if mode == "new":
                        conv = proxy._wm_json("/conversations", {
                            "ui_language": "ru",
                            "programming_language": "1c",
                            "script_language": "ru",
                        })
                        conv_id = str((conv or {}).get("uuid") or "")
                        if not conv_id:
                            raise RuntimeError("1С:Напарник не вернул идентификатор диалога.")
                        with proxy._lock:
                            proxy._created_conversations.append(conv_id)
                        wm_payload = {
                            "parent_uuid": None,
                            "role": "user",
                            "content": user_text,
                            "tools": req_tools,
                            "no_generate": False,
                        }
                    elif mode == "tool":
                        wm_payload = {
                            "parent_uuid": parent_uuid,
                            "role": "tool",
                            "content": tool_contents,
                            "no_generate": False,
                        }
                    elif mode == "tool_then_user":
                        saved_uuid = proxy._send_no_generate(conv_id, {
                            "parent_uuid": parent_uuid,
                            "role": "tool",
                            "content": tool_contents,
                            "no_generate": True,
                        })
                        wm_payload = {
                            "parent_uuid": saved_uuid or parent_uuid,
                            "role": "user",
                            "content": user_text,
                            "tools": req_tools,
                            "no_generate": False,
                        }
                    else:
                        wm_payload = {
                            "parent_uuid": parent_uuid,
                            "role": "user",
                            "content": user_text,
                            "tools": req_tools,
                            "no_generate": False,
                        }
                    self._forward_stream(conv_id, wm_payload, messages, model, stream, include_usage, next_tool_names)
                except WorkmateConfigError as exc:
                    self._send_json(503, {"error": {"message": str(exc), "type": "config_error"}})
                except HTTPError as exc:
                    status = exc.code if isinstance(exc.code, int) else 502
                    detail = _format_upstream_http_error(exc)
                    self._send_json(status, {"error": {"message": detail, "type": "workmate_http_error"}})
                except (URLError, OSError, TimeoutError):
                    self._send_json(502, {"error": {"message": "Сервер 1С:Напарника недоступен (сеть, TLS или таймаут).",
                                                    "type": "workmate_network_error"}})
                except Exception as exc:
                    self._send_json(502, {"error": {"message": f"Ошибка адаптера 1С:Напарника: {type(exc).__name__}",
                                                    "type": "workmate_proxy_error"}})

            def _forward_stream(self, conv_id, wm_payload, messages, model, stream, include_usage, next_tool_names):
                req = proxy._wm_sse_request(conv_id, wm_payload)
                chat_id = f"chatcmpl-{secrets.token_hex(12)}"
                created = int(time.time())
                headers_sent = False
                sent_role = False
                streamed_text = []
                final_texts = []
                final_tool_calls = []
                last_asst_uuid = None
                usage_obj = None
                sse_error = None

                def ensure_sse_headers():
                    nonlocal headers_sent
                    if stream and not headers_sent:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        headers_sent = True

                def send_chunk(delta, fin=None, usage=None):
                    if not stream:
                        return
                    ensure_sse_headers()
                    chunk = {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": fin}],
                    }
                    if usage is not None:
                        chunk["usage"] = usage
                    self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()

                with proxy._open(req, timeout=proxy.timeout) as resp:
                    for ev in proxy._iter_sse(resp):
                        if ev.get("error"):
                            sse_error = _format_sse_error(ev)
                            break
                        if not ev.get("finished"):
                            # Ignore server-tool progress indicators without a message UUID.
                            if ev.get("uuid") == "":
                                continue
                            cd = ev.get("content_delta")
                            if isinstance(cd, dict):
                                delta = {}
                                if not sent_role and (cd.get("content") or cd.get("reasoning_content")):
                                    delta["role"] = "assistant"
                                    sent_role = True
                                if isinstance(cd.get("reasoning_content"), str) and cd["reasoning_content"]:
                                    delta["reasoning_content"] = cd["reasoning_content"]
                                if isinstance(cd.get("content"), str) and cd["content"]:
                                    delta["content"] = cd["content"]
                                    streamed_text.append(cd["content"])
                                if delta:
                                    send_chunk(delta)
                            continue
                        if ev.get("role") == "assistant":
                            if ev.get("uuid"):
                                last_asst_uuid = str(ev["uuid"])
                            if isinstance(ev.get("usage"), dict):
                                usage_obj = ev["usage"]
                            content = ev.get("content")
                            if isinstance(content, dict):
                                txt = content.get("content")
                                if isinstance(txt, str) and txt:
                                    final_texts.append(txt)
                                tcs = content.get("tool_calls")
                                if isinstance(tcs, list) and tcs:
                                    for tc in tcs:
                                        if not isinstance(tc, dict):
                                            continue
                                        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                                        name = str(fn.get("name") or "").strip()
                                        if not name:
                                            continue
                                        tc_id = str(tc.get("id") or f"call_{secrets.token_hex(8)}")
                                        norm_args = normalize_tool_arguments(fn.get("arguments"))
                                        final_tool_calls.append({
                                            "id": tc_id,
                                            "type": "function",
                                            "function": {"name": name, "arguments": norm_args},
                                        })

                if sse_error and not headers_sent:
                    self._send_json(502, {"error": {"message": sse_error, "type": "workmate_stream_error"}})
                    return

                joined_final = "\n\n".join(final_texts)
                if sse_error and headers_sent:
                    send_chunk({"content": f"\n\n[Ошибка 1С:Напарника: {sse_error}]"}, fin="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    self.close_connection = True
                    return

                if stream and joined_final and not "".join(streamed_text):
                    delta = {"content": joined_final}
                    if not sent_role:
                        delta["role"] = "assistant"
                        sent_role = True
                    send_chunk(delta)

                if stream and final_tool_calls:
                    delta = {
                        "tool_calls": [
                            {"index": idx, "id": tc["id"], "type": "function", "function": tc["function"]}
                            for idx, tc in enumerate(final_tool_calls)
                        ]
                    }
                    if not sent_role:
                        delta["role"] = "assistant"
                        sent_role = True
                    send_chunk(delta)

                finish_reason = "tool_calls" if final_tool_calls else "stop"
                if last_asst_uuid:
                    asst_record = {"role": "assistant", "content": joined_final}
                    if final_tool_calls:
                        asst_record["tool_calls"] = final_tool_calls
                    proxy._save_branch(
                        messages,
                        asst_record,
                        _BranchState(
                            conv_id,
                            last_asst_uuid,
                            [tc["id"] for tc in final_tool_calls],
                            next_tool_names,
                        ),
                    )

                openai_usage = _normalize_usage(usage_obj)
                if openai_usage is None and (include_usage or not stream):
                    ctx = proxy._context_tokens(conv_id)
                    if ctx is not None:
                        openai_usage = {"prompt_tokens": ctx, "completion_tokens": 0, "total_tokens": ctx}

                if stream:
                    send_chunk({}, fin=finish_reason, usage=openai_usage)
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    self.close_connection = True
                else:
                    msg = {"role": "assistant", "content": joined_final or None}
                    if final_tool_calls:
                        msg["tool_calls"] = final_tool_calls
                    payload = {
                        "id": chat_id,
                        "object": "chat.completion",
                        "created": created,
                        "model": model,
                        "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}],
                    }
                    if openai_usage is not None:
                        payload["usage"] = openai_usage
                    self._send_json(200, payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="workmate-openai-proxy", daemon=True)
        self._thread.start()
        return self

    def close(self):
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
            except OSError:
                pass
            try:
                srv.server_close()
            except OSError:
                pass
        if self.cleanup_on_close:
            with self._lock:
                convs = list(self._created_conversations)
                self._created_conversations.clear()
            for cid in convs:
                try:
                    self._wm_json(f"/conversations/{cid}", method="DELETE", timeout=10)
                except Exception:
                    pass

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.close()


def _format_upstream_http_error(exc):
    code = exc.code if isinstance(exc.code, int) else 0
    error_type = ""
    try:
        raw = exc.read(4096).decode("utf-8", "replace")
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("error_type"), str):
            error_type = parsed["error_type"]
    except Exception:
        pass
    messages = {
        "budget_exceeded": "Исчерпан лимит 1С:Напарника (5 часов или неделя).",
        "no_active_tariff": "У ключа 1С:Напарника нет активного тарифа API.",
        "invalid_token": "Недействительный API-ключ 1С:Напарника.",
        "token_not_found": "API-ключ 1С:Напарника не найден на сервере.",
        "rate_limit_exceeded": "Превышен технический лимит частоты запросов 1С:Напарника.",
    }
    if error_type in messages:
        return messages[error_type]
    return f"1С:Напарник вернул HTTP {code}" + (f" ({error_type})" if error_type else "") + "."


def _format_sse_error(ev):
    etype = str(ev.get("error_type") or "").strip()
    if etype == "budget_exceeded":
        return "Исчерпан лимит 1С:Напарника (5 часов или неделя)."
    if etype == "rate_limit_exceeded":
        return "Превышен лимит частоты запросов 1С:Напарника."
    return f"Ошибка потока ({etype})" if etype else "Неизвестная ошибка потока."


def _normalize_usage(usage):
    if not isinstance(usage, dict):
        return None
    prompt = next((usage[k] for k in ("prompt_tokens", "input_tokens")
                   if isinstance(usage.get(k), int) and usage[k] >= 0), None)
    completion = next((usage[k] for k in ("completion_tokens", "output_tokens")
                       if isinstance(usage.get(k), int) and usage[k] >= 0), None)
    if prompt is None and completion is None:
        return None
    prompt = prompt or 0
    completion = completion or 0
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


def build_workmate_droid_settings(proxy_base_url, local_token, model_override=None, *, prefix="peer-droid-settings-"):
    """Build a temporary Factory Droid settings JSON pointing to the local Workmate proxy."""
    model_id = (model_override or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    display = DEFAULT_DISPLAY_NAME if model_id == DEFAULT_MODEL else f"{model_id} Workmate"
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", display).strip("-")
    droid_model_id = f"custom:{slug}-0"
    payload = {
        "customModels": [{
            "model": model_id,
            "displayName": display,
            "baseUrl": proxy_base_url,
            "apiKey": local_token,
            "provider": "generic-chat-completion-api",
        }]
    }
    fd, raw_path = tempfile.mkstemp(prefix=prefix, suffix=".json")
    try:
        os.chmod(raw_path, 0o600)
    except OSError:
        pass
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
    except Exception:
        Path(raw_path).unlink(missing_ok=True)
        raise
    return Path(raw_path), droid_model_id


_SHARED_LOCK = threading.Lock()
_SHARED_PROXY = None


def get_shared_proxy(environ=None):
    """Return a lazily started shared loopback proxy for the gateway process."""
    global _SHARED_PROXY
    with _SHARED_LOCK:
        # Validate key availability eagerly before spinning up or returning the proxy.
        load_api_key(environ=environ)
        if _SHARED_PROXY is None or _SHARED_PROXY._server is None:
            _SHARED_PROXY = WorkmateProxyServer(environ=environ).start()
        return _SHARED_PROXY


def shutdown_shared_proxy():
    global _SHARED_PROXY
    with _SHARED_LOCK:
        proxy = _SHARED_PROXY
        _SHARED_PROXY = None
    if proxy is not None:
        proxy.close()
