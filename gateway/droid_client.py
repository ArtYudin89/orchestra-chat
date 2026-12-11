"""Factory Droid stream-json and process-local GLM settings."""
import os
from pathlib import Path
import tempfile

from . import catalog, ndjson_client, workmate_proxy
from .process import ClientError


class DroidStream:
    label = "Droid"

    def __init__(self, turn):
        self.turn = turn
        self.tools = {}
        self.has_text = False
        self.done = False

    def feed(self, event):
        kind, text = event.get("type"), event.get("text")
        native_id = event.get("session_id")
        if native_id and native_id != self.turn.native_id:
            self.turn.set_native(native_id)
        if kind == "message" and event.get("role") == "assistant" and isinstance(text, str):
            self.turn.emit_delta("text_delta", text)
            self.has_text = True
        elif kind == "reasoning" and isinstance(text, str):
            self.turn.emit_delta("thinking_delta", text)
        elif kind == "tool_call":
            ident = str(event.get("id") or "")
            name = str(event.get("toolName") or event.get("toolId") or "tool")
            args = event.get("parameters")
            self.tools[ident] = name, args
            self.turn.emit_tool(ident, name, "in_progress", args, None)
        elif kind == "tool_result":
            ident = str(event.get("id") or "")
            name, args = self.tools.get(ident, (str(event.get("toolId") or "tool"), None))
            failed = event.get("isError")
            self.turn.emit_tool(ident, name, "failed" if failed else "completed",
                                args, event.get("error" if failed else "value"))
        elif kind == "completion":
            self.turn.record_usage(event.get("usage", event))
            if not self.has_text and isinstance(event.get("finalText"), str):
                self.turn.emit_delta("text_delta", event["finalText"])
            self.done = True
        elif kind == "error":
            raise ClientError("Ход Droid завершился ошибкой.")


def command_line(command, session, model, settings):
    args = [*command, "exec", "--output-format", "stream-json"]
    autonomy = {"default": "medium", "low": "low", "high": "high"}.get(session["mode"])
    if autonomy:
        args.extend(("--auto", autonomy))
    if settings:
        args.extend(("--settings", str(settings)))
    for value, flag in ((session["native_session_id"], "-s"), (model, "-m"), (session["effort"], "-r")):
        if value:
            args.extend((flag, value))
    return args


def glm_settings(model):
    original, model = catalog.load_peer().build_glm_zai_settings(model_override=model or None)
    settings = None
    try:
        # peer currently creates peer-glm-settings-*.json. Use the same
        # restricted file under the gateway's Droid settings prefix.
        fd, name = tempfile.mkstemp(prefix="peer-droid-settings-", suffix=".json", dir=str(original.parent))
        settings = Path(name)
        os.close(fd)
        os.replace(original, settings)
    except BaseException:
        if settings is not None:
            settings.unlink(missing_ok=True)
        raise
    finally:
        original.unlink(missing_ok=True)
    return settings, model


def workmate_settings(model, environ=None):
    proxy = workmate_proxy.get_shared_proxy(environ=environ)
    return workmate_proxy.build_workmate_droid_settings(
        proxy.base_url, proxy.local_token, model_override=model or None
    )


def run(command, env, session, turn, prompt):
    model, settings = session["model"], None
    try:
        if session["provider"] == "glm-zai":
            try:
                settings, model = glm_settings(model)
            except (OSError, ValueError, RuntimeError, AttributeError):
                raise ClientError("Не удалось подготовить настройки Droid для glm-zai.") from None
        elif session["provider"] == "workmate":
            try:
                settings, model = workmate_settings(model, environ=env)
            except workmate_proxy.WorkmateConfigError as exc:
                raise ClientError(str(exc)) from None
            except (OSError, ValueError, RuntimeError, AttributeError):
                raise ClientError("Не удалось подготовить локальный прокси Droid для 1С:Напарника.") from None
        ndjson_client.run(command_line(command, session, model, settings), env, session, turn, prompt,
                          DroidStream(turn))
    finally:
        if settings is not None:
            settings.unlink(missing_ok=True)
