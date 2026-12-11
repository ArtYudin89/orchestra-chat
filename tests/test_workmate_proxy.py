"""Unit tests for the local 1C:Workmate OpenAI-compatible proxy and gateway integration."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from gateway import catalog, history, standalone, workmate_proxy


class FakeWorkmateServer:
    """In-process fake of https://code.1c.ai/public/v1."""

    def __init__(self, expected_key="wm-SECRET-fixture-key-987654321"):
        self.expected_key = expected_key
        self.requests = []
        self.responses = []
        self.conv_counter = 0
        self.context_tokens = 4321
        self.deleted = []
        self._server = None
        self._thread = None

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self._server.server_address[1]}/public/v1"

    def start(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _check_auth(self):
                if self.headers.get("Authorization") != f"Bearer {fake.expected_key}":
                    raw = json.dumps({"error": "invalid", "error_type": "invalid_token"}).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return False
                return True

            def _send_json(self, code, obj):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if not self._check_auth():
                    return
                if self.path.endswith("/context_tokens"):
                    self._send_json(200, {"token_count": fake.context_tokens, "max_context_length": 384000})
                    return
                self._send_json(404, {"error": "not found", "error_type": "resource_not_found"})

            def do_DELETE(self):
                if not self._check_auth():
                    return
                cid = self.path.rstrip("/").split("/")[-1]
                fake.deleted.append(cid)
                self.send_response(204)
                self.end_headers()

            def do_POST(self):
                if not self._check_auth():
                    return
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                fake.requests.append((self.path, body))
                if self.path.endswith("/conversations"):
                    fake.conv_counter += 1
                    self._send_json(200, {"uuid": f"conv-{fake.conv_counter}", "create_time": "2026-12-11T10:00:00Z"})
                    return
                if self.path.endswith("/messages"):
                    if not fake.responses:
                        self._send_json(500, {"error": "no stub response", "error_type": "internal"})
                        return
                    spec = fake.responses.pop(0)
                    if "http_error" in spec:
                        code, payload = spec["http_error"]
                        self._send_json(code, payload)
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for ev in spec["events"]:
                        self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    return
                self._send_json(404, {"error": "not found", "error_type": "resource_not_found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def close(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def _post_openai(proxy, payload, *, token=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = Request(
        proxy.base_url + "/chat/completions",
        data=data,
        method="POST",
        headers={
            "Authorization": "Bearer " + (proxy.local_token if token is None else token),
            "Content-Type": "application/json",
        },
    )
    with urlopen(req, timeout=15) as r:
        return r.status, r.read().decode("utf-8")


def _parse_sse_chunks(raw_sse):
    chunks = []
    done = False
    for block in raw_sse.split("\n\n"):
        line = block.strip()
        if not line.startswith("data:"):
            continue
        val = line[5:].strip()
        if val == "[DONE]":
            done = True
        else:
            chunks.append(json.loads(val))
    return chunks, done


class WorkmateProxyTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeWorkmateServer().start()
        self.proxy = workmate_proxy.WorkmateProxyServer(
            api_key=self.fake.expected_key,
            upstream_base=self.fake.base_url,
            cleanup_on_close=True,
        ).start()

    def tearDown(self):
        self.proxy.close()
        self.fake.close()

    def test_auth_and_models_endpoint(self):
        with self.assertRaises(HTTPError) as ctx:
            _post_openai(self.proxy, {"messages": [{"role": "user", "content": "hi"}]}, token="wrong")
        self.assertEqual(ctx.exception.code, 401)
        req = Request(self.proxy.base_url + "/models", headers={"Authorization": "Bearer " + self.proxy.local_token})
        with urlopen(req, timeout=5) as r:
            body = json.loads(r.read().decode("utf-8"))
        self.assertEqual(body["data"][0]["id"], "1c-workmate")

    def test_streaming_reasoning_text_tool_calls_and_conversation_reuse(self):
        # Turn 1: assistant thinks and returns a tool call (with dict arguments to test normalization).
        self.fake.responses.append({"events": [
            {"uuid": "u-1", "parent_uuid": None, "role": "user", "finished": True},
            {"uuid": "", "role": None, "content_delta": {"tool_call_id": "srv-1", "name": "internal"}, "finished": False},
            {"uuid": "a-1", "parent_uuid": "u-1", "role": None,
             "content_delta": {"reasoning_content": "Думаю... ", "content": ""}, "finished": False},
            {"uuid": "a-1", "parent_uuid": "u-1", "role": "assistant", "finished": True,
             "content": {
                 "content": "",
                 "reasoning_content": "Думаю... ",
                 "tool_calls": [{"id": "chatcmpl-tool-wm-1", "function": {"name": "Read", "arguments": {"file_path": "a.txt"}}}],
             }},
        ]})
        # Turn 2: Droid rewrites tool_call_id to call_droid_0 and returns tool result -> MUST reuse conv-1!
        self.fake.responses.append({"events": [
            {"uuid": "t-1", "parent_uuid": "a-1", "role": "tool", "finished": True},
            {"uuid": "a-2", "parent_uuid": "t-1", "role": None, "content_delta": {"content": "Готово"}, "finished": False},
            {"uuid": "a-2", "parent_uuid": "t-1", "role": "assistant", "finished": True,
             "content": {"content": "Готово"}},
        ]})
        # Turn 3: follow-up user turn -> MUST reuse conv-1 with parent_uuid=a-2!
        self.fake.responses.append({"events": [
            {"uuid": "u-2", "parent_uuid": "a-2", "role": "user", "finished": True},
            {"uuid": "a-3", "parent_uuid": "u-2", "role": "assistant", "finished": True,
             "content": {"content": "Второй ответ"}},
        ]})

        tools = [{"type": "function", "function": {
            "name": "Read", "description": "Read file",
            "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}}},
        }}]
        msgs1 = [
            {"role": "system", "content": "System rules"},
            {"role": "user", "content": [{"type": "text", "text": "Read a.txt"}]},
        ]
        st, raw1 = _post_openai(self.proxy, {
            "model": "1c-workmate", "stream": True, "stream_options": {"include_usage": True},
            "messages": msgs1, "tools": tools,
        })
        self.assertEqual(st, 200)
        chunks1, done1 = _parse_sse_chunks(raw1)
        self.assertTrue(done1)
        self.assertEqual(chunks1[0]["choices"][0]["delta"]["reasoning_content"], "Думаю... ")
        tc_chunk = next(c for c in chunks1 if c["choices"][0]["delta"].get("tool_calls"))
        tc = tc_chunk["choices"][0]["delta"]["tool_calls"][0]
        self.assertEqual(tc["id"], "chatcmpl-tool-wm-1")
        self.assertEqual(json.loads(tc["function"]["arguments"]), {"file_path": "a.txt"})
        self.assertEqual(chunks1[-1]["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(chunks1[-1]["usage"]["prompt_tokens"], 4321)

        # Turn 2 with rewritten tool_call_id from Droid
        msgs2 = [
            *msgs1,
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_droid_0", "type": "function", "function": {"name": "Read", "arguments": '{"file_path": "a.txt"}'}}
            ]},
            {"role": "tool", "tool_call_id": "call_droid_0", "content": "file body"},
        ]
        st2, raw2 = _post_openai(self.proxy, {"model": "1c-workmate", "stream": True, "messages": msgs2, "tools": tools})
        self.assertEqual(st2, 200)
        chunks2, _ = _parse_sse_chunks(raw2)
        self.assertEqual(chunks2[0]["choices"][0]["delta"]["content"], "Готово")
        self.assertEqual(self.fake.conv_counter, 1)
        msg_reqs = [b for p, b in self.fake.requests if p.endswith("/messages")]
        self.assertEqual(msg_reqs[1]["role"], "tool")
        self.assertEqual(msg_reqs[1]["parent_uuid"], "a-1")
        self.assertEqual(msg_reqs[1]["content"][0]["tool_call_id"], "chatcmpl-tool-wm-1")

        # Turn 3: second user message continues conv-1
        msgs3 = [
            *msgs2,
            {"role": "assistant", "content": "Готово"},
            {"role": "user", "content": "А ещё?"},
        ]
        st3, raw3 = _post_openai(self.proxy, {"model": "1c-workmate", "stream": False, "messages": msgs3, "tools": tools})
        self.assertEqual(st3, 200)
        body3 = json.loads(raw3)
        self.assertEqual(body3["choices"][0]["message"]["content"], "Второй ответ")
        self.assertEqual(self.fake.conv_counter, 1)
        msg_reqs = [b for p, b in self.fake.requests if p.endswith("/messages")]
        self.assertEqual(msg_reqs[2]["role"], "user")
        self.assertEqual(msg_reqs[2]["parent_uuid"], "a-2")

    def test_tool_growth_uses_no_generate_then_user_with_new_tools(self):
        self.fake.responses.append({"events": [
            {"uuid": "a-1", "parent_uuid": "u-1", "role": "assistant", "finished": True,
             "content": {"content": "", "tool_calls": [{"id": "wm-tc-1", "function": {"name": "ToolSearch", "arguments": "{}"}}]}},
        ]})
        # no_generate=True for tool result
        self.fake.responses.append({"events": [
            {"uuid": "t-saved", "parent_uuid": "a-1", "role": "tool", "finished": True},
        ]})
        # user message carrying expanded tools
        self.fake.responses.append({"events": [
            {"uuid": "a-2", "parent_uuid": "t-saved", "role": "assistant", "finished": True,
             "content": {"content": "Теперь вижу brain MCP."}},
        ]})

        t1 = [{"type": "function", "function": {"name": "ToolSearch", "description": "search", "parameters": {"type": "object"}}}]
        t2 = [*t1, {"type": "function", "function": {"name": "mcp__brain__search", "description": "brain", "parameters": {"type": "object"}}}]
        msgs1 = [{"role": "user", "content": "Найди инструмент brain"}]
        _post_openai(self.proxy, {"messages": msgs1, "tools": t1, "stream": False})
        msgs2 = [
            *msgs1,
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "droid-tc-0", "type": "function", "function": {"name": "ToolSearch", "arguments": "{}"}}
            ]},
            {"role": "tool", "tool_call_id": "droid-tc-0", "content": "Loaded mcp__brain__search"},
        ]
        st, raw = _post_openai(self.proxy, {"messages": msgs2, "tools": t2, "stream": False})
        self.assertEqual(st, 200)
        self.assertEqual(self.fake.conv_counter, 1)
        msg_reqs = [b for p, b in self.fake.requests if p.endswith("/messages")]
        self.assertEqual(len(msg_reqs), 3)
        self.assertTrue(msg_reqs[1]["no_generate"])
        self.assertEqual(msg_reqs[1]["role"], "tool")
        self.assertFalse(msg_reqs[2]["no_generate"])
        self.assertEqual(msg_reqs[2]["role"], "user")
        self.assertEqual(msg_reqs[2]["parent_uuid"], "t-saved")
        self.assertEqual([t["name"] for t in msg_reqs[2]["tools"]], ["ToolSearch", "mcp__brain__search"])

    def test_upstream_budget_error_never_leaks_key(self):
        self.fake.responses.append({"http_error": (402, {"error": "limit reached", "error_type": "budget_exceeded"})})
        with self.assertRaises(HTTPError) as ctx:
            _post_openai(self.proxy, {"messages": [{"role": "user", "content": "hi"}], "stream": True})
        self.assertEqual(ctx.exception.code, 402)
        body = ctx.exception.read().decode("utf-8")
        self.assertIn("Исчерпан лимит 1С:Напарника", body)
        self.assertNotIn(self.fake.expected_key, body)

    def test_droid_settings_never_contains_real_workmate_key(self):
        cfg_path, model_id = workmate_proxy.build_workmate_droid_settings(
            self.proxy.base_url, self.proxy.local_token
        )
        try:
            self.assertEqual(model_id, "custom:1C-Workmate-0")
            text = cfg_path.read_text(encoding="utf-8")
            self.assertNotIn(self.fake.expected_key, text)
            self.assertIn(self.proxy.local_token, text)
            self.assertIn("127.0.0.1", text)
        finally:
            cfg_path.unlink(missing_ok=True)

    def test_history_and_catalog_recognize_workmate(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "sess.jsonl"
            log.write_text("", encoding="utf-8")
            log.with_suffix(".settings.json").write_text(json.dumps({"model": "custom:1C-Workmate-0"}), encoding="utf-8")
            parsed = history.history_settings("droid", log)
        self.assertEqual(parsed["profile"], "workmate")
        self.assertEqual(parsed["model"], "1c-workmate")
        self.assertIn("workmate", catalog.SUPPORTED)
        self.assertIn("workmate", standalone._builtins())


if __name__ == "__main__":
    unittest.main()
