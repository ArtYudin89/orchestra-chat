"""python -X utf8 -m gateway serve"""
import argparse
import errno
import signal
import sys

from .server import DEFAULT_DATA, DEFAULT_LOCKS, DEFAULT_PORT, GatewayServer


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m gateway")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", default=DEFAULT_PORT, type=int)
    serve.add_argument("--data-dir", default=DEFAULT_DATA)
    serve.add_argument("--locks-dir", default=DEFAULT_LOCKS)
    serve.add_argument("--allow-origin", action="append", default=[], dest="allow_origins")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("port должен быть от 0 до 65535")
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
