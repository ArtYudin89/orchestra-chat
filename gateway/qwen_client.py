"""Qwen Code headless stream-json."""
from .standalone import native_model_id

from . import ndjson_client


TASK_TOOLS = ("run_shell_command", "edit", "write_file")


def command_line(command, session):
    args = [*command, "-p", "", "--output-format", "stream-json", "--include-partial-messages"]
    for value, flag in ((session["native_session_id"], "--resume"), (native_model_id("qwen", session["model"]), "-m")):
        if value:
            args.extend((flag, value))
    mode = session["mode"]
    args.extend(("--approval-mode", "default" if mode == "manual" else mode))
    if mode == "default":
        for tool in TASK_TOOLS:
            args.extend(("--allowed-tools", tool))
    return args


def run(command, env, session, turn, prompt):
    ndjson_client.run(command_line(command, session), env, session, turn, prompt,
                      ndjson_client.MessageStream("Qwen", turn))
