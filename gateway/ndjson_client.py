"""Read a single non-interactive CLI turn over UTF-8 stdin and NDJSON stdout."""
import json

from .process import Cancelled, Child, ClientError


def run(command, env, session, turn, prompt, stream):
    child = Child(command, session["cwd"], env)
    try:
        child.send(prompt.encode("utf-8"), eof=True)
        while not turn.cancelled.is_set():
            line = child.read()
            if line is None or line and not line.strip():
                continue
            if not line:
                break
            try:
                event = json.loads(line)
            except ValueError:
                raise ClientError(f"{stream.label} вернул некорректный NDJSON.") from None
            if not isinstance(event, dict):
                raise ClientError(f"{stream.label} вернул некорректное событие.")
            stream.feed(event)
        if turn.cancelled.is_set():
            raise Cancelled
        status = child.proc.wait(timeout=2)
        if status or not stream.done:
            raise ClientError(f"{stream.label} завершился без успешного хода (код {status}).")
    finally:
        child.close()


class MessageStream:
    """Content blocks and partial messages shared by Claude and Qwen print mode."""
    def __init__(self, label, turn, *, split_assistant_blocks=False):
        self.label = label
        self.turn = turn
        self.split_assistant_blocks = split_assistant_blocks
        self.done = False
        self.has_text = False
        self.text_ends_line = False
        self.message_id = None
        self.block_index = None
        self.partial = set()
        self.seen = set()
        self.tools = {}

    def delta(self, kind, text, *, new_block=True):
        if isinstance(text, str) and text:
            if kind == "text_delta":
                if new_block and self.has_text and not self.text_ends_line:
                    text = "\n\n" + text
                self.has_text = True
                self.text_ends_line = text.endswith(("\r", "\n"))
            self.turn.emit_delta(kind, text)

    def tool_use(self, block):
        ident = str(block.get("id") or "")
        if ident:
            name = str(block.get("name") or "tool")
            args = block.get("input")
            if self.tools.get(ident) == (name, args):
                return
            self.tools[ident] = name, args
            self.turn.emit_tool(ident, name, "in_progress", args, None)

    def tool_result(self, block):
        ident = str(block.get("tool_use_id") or block.get("id") or "")
        if ident:
            name, args = self.tools.get(ident, (str(block.get("name") or "tool"), None))
            self.turn.emit_tool(ident, name, "failed" if block.get("is_error") else "completed",
                                args, block.get("content", block.get("output")))

    def stream_event(self, event):
        kind, index = event.get("type"), event.get("index", 0)
        if kind == "message_start":
            message = event.get("message") or {}
            self.message_id = message.get("id")
            self.turn.record_usage(message.get("usage"))
            self.block_index = None
            self.partial.clear()
        elif kind == "content_block_start":
            self.block_index = index
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                self.tool_use(block)
            self.stream_text(block, index)
        elif kind == "content_block_delta":
            self.block_index = index
            self.stream_text(event.get("delta") or {}, index)
        elif kind in ("content_block_stop", "message_stop"):
            self.block_index = None

    def stream_text(self, block, index):
        for field, event in (("text", "text_delta"), ("thinking", "thinking_delta")):
            if isinstance(block.get(field), str) and block[field]:
                key = index, field
                self.delta(event, block[field], new_block=key not in self.partial)
                self.partial.add(key)

    def message(self, role, message, uuid):
        ident = message.get("id")
        if role == "assistant":
            self.turn.record_usage(message.get("usage"))
        split_blocks = role == "assistant" and self.split_assistant_blocks
        # Claude sends one assistant envelope per completed block. The envelope
        # UUID is unique, while the message ID is shared by the whole response.
        event_id = uuid if split_blocks else ident or uuid
        if event_id:
            if (role, event_id) in self.seen:
                return
            self.seen.add((role, event_id))
        content = message.get("content") or []
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        match = self.message_id is None or ident is None or self.message_id == ident
        start = self.block_index if split_blocks and match and len(content) == 1 else None
        for index, block in enumerate(content, start or 0):
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "tool_result":
                self.tool_result(block)
            elif role == "assistant":
                if kind == "tool_use":
                    self.tool_use(block)
                elif kind in ("thinking", "text") and (not match or (index, kind) not in self.partial):
                    self.delta("thinking_delta" if kind == "thinking" else "text_delta", block.get(kind))
        if role == "assistant" and match and not split_blocks:
            self.partial.clear()
            self.message_id = None
            self.block_index = None

    def feed(self, event):
        kind = event.get("type")
        if kind in ("assistant", "stream_event") and event.get("parent_tool_use_id"):
            return
        native_id = event.get("session_id")
        if kind == "system" and event.get("subtype") == "init":
            self.turn.set_native(native_id)
        elif kind == "stream_event":
            self.stream_event(event.get("event") or {})
        elif kind in ("assistant", "user"):
            self.message(kind, event.get("message") or {}, event.get("uuid"))
        elif kind == "tool_result":
            self.tool_result(event)
        elif kind == "result":
            # A result can aggregate several requests including tool follow-ups.
            self.turn.record_usage(event.get("usage", event), fallback=True)
            if event.get("is_error") or event.get("subtype") not in (None, "success"):
                errors = event.get("errors")
                candidates = errors if isinstance(errors, list) else []
                detail = next((s.strip() for s in [*candidates, event.get("result"), event.get("error"),
                                                   event.get("message")]
                               if isinstance(s, str) and s.strip()), None)
                raise ClientError(detail or f"Ход {self.label} завершился ошибкой.")
            if not self.turn.native_id and native_id:
                self.turn.set_native(native_id)
            if not self.has_text:
                self.delta("text_delta", event.get("result"))
            self.done = True
