"""Kimi Code ACP v1 with native journal IDs normalized for history."""
from .acp_client import AcpClient
from .process import ClientError


class KimiClient(AcpClient):
    label = "Kimi"

    def initialize(self, session, turn):
        init = self.rpc("initialize", turn, {"protocolVersion": 1, "clientCapabilities": {}})
        if init.get("protocolVersion") != 1:
            raise ClientError("Kimi не подтвердил ACP v1.")
        params = {"cwd": self.cwd, "mcpServers": []}
        native_id = session["native_session_id"]
        if native_id:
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
