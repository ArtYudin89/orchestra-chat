"""python -X utf8 -m gateway {serve,hosts}"""
import argparse
import errno
import json
import os
import signal
import sys

from .hosts import HOST_ID, TOKEN, RemoteHost, gather, load_hosts, probe
from .redact import Redactor
from .server import DEFAULT_LOCKS, DEFAULT_PORT, GatewayServer, data_directory


def hosts_command(args):
    directory = data_directory(args.data_dir)
    self_id = os.environ.get("ORCH_HOST_ID", "").strip()
    try:
        if not self_id:
            try:
                self_id = (directory / "host_id").read_text(encoding="utf-8-sig").strip()
            except FileNotFoundError:
                self_id = "local"
        if not HOST_ID.fullmatch(self_id):
            raise ValueError
        hosts = load_hosts(directory, os.environ, self_id)
        try:
            token = (directory / "orch-gateway.token").read_text(encoding="ascii").strip()
        except FileNotFoundError:
            token = ""
        if token and not TOKEN.fullmatch(token):
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        print("orch-gateway: не удалось прочитать конфигурацию хостов.", file=sys.stderr)
        return 1
    redactor = Redactor([token, *(host.token for host in hosts.values())])
    if args.host_action == "status":
        local = RemoteHost(self_id, "127.0.0.1", args.port, token, "Локальный")
        rows = [probe(local, local=True), *gather(hosts, probe)]
        for row in rows:
            row["status"] = "online" if row["online"] else "offline"
        print(json.dumps(redactor.value({"hosts": rows}), ensure_ascii=False, indent=2))
        return 0
    host = hosts.get(args.host_id)
    command = host.tunnel_command() if host else None
    if not command or redactor.redact_text(command) != command:
        print("orch-gateway: безопасная команда туннеля для хоста недоступна.", file=sys.stderr)
        return 1
    print(command)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m gateway")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", default=DEFAULT_PORT, type=int)
    serve.add_argument("--data-dir", help="Каталог данных шлюза (по умолчанию ORCH_DATA_DIR или .local/orch-gateway)")
    serve.add_argument("--locks-dir", default=DEFAULT_LOCKS)
    serve.add_argument("--allow-origin", action="append", default=[], dest="allow_origins")
    hosts = commands.add_parser("hosts")
    actions = hosts.add_subparsers(dest="host_action", required=True)
    status = actions.add_parser("status")
    tunnel = actions.add_parser("tunnel-cmd")
    tunnel.add_argument("host_id")
    for action in (status, tunnel):
        action.add_argument("--data-dir", help="Каталог данных шлюза")
    status.add_argument("--port", default=DEFAULT_PORT, type=int)
    tunnel.set_defaults(port=DEFAULT_PORT)
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("port должен быть от 0 до 65535")
    if args.command == "hosts":
        return hosts_command(args)
    try:
        server = GatewayServer(args.port, args.data_dir, args.locks_dir, args.allow_origins)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048:
            print(f"orch-gateway: порт 127.0.0.1:{args.port} уже занят.", file=sys.stderr)
        else:
            print(f"orch-gateway: ошибка запуска ({type(exc).__name__}, errno={exc.errno}).", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"orch-gateway: не удалось запустить шлюз ({type(exc).__name__}).", file=sys.stderr)
        return 1

    def stop(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        with server:
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, previous)
    return 0


if __name__ == "__main__":
    sys.exit(main())
