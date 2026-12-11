"""Kimi Code ACP v1 with native journal IDs normalized for history."""
from .acp_client import AcpClient
from .process import Cancelled, ClientError


class KimiClient(AcpClient):
    label = "Kimi"
    EMPTY_RESUME_DELAYS = (2.0, 4.0, 6.0, 8.0, 10.0)
    MODE_MAP = {
        "default": "default",
        "deny": "default",
        "plan": "plan",
    }

    def __init__(self, command, env, cwd):
        super().__init__(command, env, cwd)
        self.resumed = False
        self.turn_has_activity = False

    def initialize(self, session, turn):
        init = self.rpc("initialize", turn, {"protocolVersion": 1, "clientCapabilities": {}})
        if init.get("protocolVersion") != 1:
            raise ClientError("Kimi не подтвердил ACP v1.")
        params = {"cwd": self.cwd, "mcpServers": []}
        native_id = session["native_session_id"]
        if native_id:
            self.resumed = True
            self.native_id = "session_" + native_id
            caps = init.get("agentCapabilities") or {}
            if (caps.get("sessionCapabilities") or {}).get("resume") is not None:
                method = "session/resume"
            elif caps.get("loadSession"):
                method = "session/load"
            else:
                raise ClientError("Эта версия Kimi ACP не поддерживает восстановление сессии.")
            self.config = self.rpc(method, turn, {**params, "sessionId": self.native_id})
        else:
            self.resumed = False
            self.config = self.rpc("session/new", turn, params)
            self.native_id = self.config.get("sessionId")
            if isinstance(self.native_id, str):
                native_id = self.native_id.removeprefix("session_")
        turn.set_native(native_id)

    def configure(self, session, turn):
        mode, model, effort = (session[key] for key in ("mode", "model", "effort"))
        if not self.select(turn, {"mode"}, mode):
            modes = self.config.get("modes") or {}
            if mode != modes.get("currentModeId"):
                if not any(option.get("id") == mode for option in modes.get("availableModes", [])):
                    raise ClientError(f"Kimi не поддерживает режим {mode}.")
                self.rpc("session/set_mode", turn, {"sessionId": self.native_id, "modeId": mode})
        if model and not self.select(turn, {"model"}, model):
            raise ClientError("Kimi не поддерживает выбранную модель.")
        if effort and not self.select(turn, {"thinking", "thought_level"}, effort):
            raise ClientError("Kimi не поддерживает выбранное усилие.")
        self.plan = mode == "plan"

    def update(self, turn, params, prompting):
        if prompting and self.native_id and params.get("sessionId") == self.native_id:
            update = params.get("update") or {}
            kind = update.get("sessionUpdate")
            if kind in ("agent_message_chunk", "agent_thought_chunk"):
                content = update.get("content") or {}
                if content.get("type") == "text" and isinstance(content.get("text"), str) and content["text"]:
                    self.turn_has_activity = True
            elif kind in ("tool_call", "tool_call_update"):
                self.turn_has_activity = True
        super().update(turn, params, prompting)

    def ask(self, turn, rpc_id, params, prompting):
        if prompting and params.get("sessionId") == self.native_id:
            self.turn_has_activity = True
        super().ask(turn, rpc_id, params, prompting)

    def run(self, session, turn, prompt):
        mode = session["mode"]
        self.deny_permissions = mode == "deny"
        if self.config is None:
            self.initialize(session, turn)
        acp_mode = self.MODE_MAP.get(mode, mode)
        self.configure({**session, "mode": acp_mode}, turn)
        delays = iter(self.EMPTY_RESUME_DELAYS) if self.resumed else iter(())
        while True:
            self.tools.clear()
            self.turn_has_activity = False
            result = self.rpc("session/prompt", turn,
                              {"sessionId": self.native_id, "prompt": [{"type": "text", "text": prompt}]},
                              timeout=None)
            reason = result.get("stopReason")
            turn.record_usage(result.get("usage", result), fallback=True)
            if reason == "cancelled":
                raise Cancelled
            if reason != "end_turn":
                raise ClientError(f"{self.label} завершил ход: " + str(reason or "unknown"))
            if self.turn_has_activity:
                break
            delay = next(delays, None)
            if delay is None:
                raise ClientError(
                    "Kimi вернул пустой ответ (end_turn): сессия, вероятно, занята фоновой задачей "
                    "при продолжении. Передайте чат в новую сессию через «Передать ⇄»."
                )
            if turn.cancelled.wait(delay):
                raise Cancelled
        self.answer_permissions(turn, cancelling=True)
