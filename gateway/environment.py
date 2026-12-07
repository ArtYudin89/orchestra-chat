"""System environment shared with child CLIs; credentials and parent session IDs stay private."""
import os
from pathlib import Path


_SYSTEM = set("""
    PATH PATHEXT SYSTEMROOT WINDIR SYSTEMDRIVE COMSPEC OS PROCESSOR_ARCHITECTURE
    PROCESSOR_IDENTIFIER NUMBER_OF_PROCESSORS PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432
    PROGRAMDATA COMMONPROGRAMFILES COMMONPROGRAMFILES(X86) APPDATA LOCALAPPDATA
    USERPROFILE USERNAME USER HOME HOMEDRIVE HOMEPATH TEMP TMP TMPDIR SHELL
    LANG LANGUAGE TERM COLORTERM TZ SSH_AUTH_SOCK SSL_CERT_FILE SSL_CERT_DIR
    XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_CACHE_HOME XDG_RUNTIME_DIR
    PYTHONUTF8 PYTHONIOENCODING PYTHONDONTWRITEBYTECODE ORCH_PEER_LINKS_PATH ORCH_PULT_DIR
    PULT_AGY_PERMISSION_TIMEOUT_SECONDS
""".split())


def child_environment(environ=None, commands=()):
    source = os.environ if environ is None else environ
    env = {key: value for key, value in source.items()
           if key.upper() in _SYSTEM or key.upper().startswith("LC_")}
    path_key = next((key for key in env if key.upper() == "PATH"), "PATH")
    search_path = env.get(path_key, os.defpath)
    paths = search_path.split(os.pathsep) if search_path else []
    known = {os.path.normcase(os.path.normpath(p)) for p in paths}
    extra = []
    for command in commands:
        if isinstance(command, (tuple, list)):
            command = command[0] if command else None
        if not command:
            continue
        binary = Path(command)
        if binary.is_absolute() and binary.is_file():
            directory = str(binary.parent)
            key = os.path.normcase(directory)
            if key not in known:
                extra.append(directory)
                known.add(key)
    env[path_key] = os.pathsep.join(extra + paths)
    return env
