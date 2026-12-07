"""Claude Code print mode with partial assistant messages."""
from . import ndjson_client


PERMISSION_MODES = {"default": "auto", "plan": "plan", "accept-edits": "acceptEdits", "manual": "manual"}


def command_line(command, session):
    args = [*command, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
    for key, flag in (("native_session_id", "--resume"), ("model", "--model"), ("effort", "--effort")):
        if session[key]:
            args.extend((flag, session[key]))
    mode = PERMISSION_MODES[session["mode"]]
    # Print mode reads a single prompt and closes stdin. Unhandled prompts must
    # be denied by Claude while its permission mode and native hooks still run.
    args.extend(("--permission-mode", mode, "--permission-prompts", "none"))
    return args


def run(command, env, session, turn, prompt):
    ndjson_client.run(command_line(command, session), env, session, turn, prompt,
                      ndjson_client.MessageStream("Claude", turn, split_assistant_blocks=True))
