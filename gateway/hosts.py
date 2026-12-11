"""Remote gateways reached through local SSH forwards."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
from urllib.parse import urlsplit


HOST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{1,512}\Z")
SSH_TARGET = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*\Z")
UNAVAILABLE = "Удалённый хост недоступен."
MAX_REPLY = 64 << 20
MAX_FRAME = 16 << 20
REQUEST_TIMEOUT = 10
PROBE_TIMEOUT = 8


class RemoteUnavailable(Exception):
    pass


@dataclass(frozen=True)
class RemoteHost:
    host_id: str
    address: str
    port: int
    token: str = field(repr=False)
    label: str = field(repr=False)
    ssh_target: str = field(default="", repr=False)
    remote_port: int = None

    def tunnel_command(self):
        if not self.ssh_target or self.remote_port is None:
            return None
        bind = "[::1]" if self.address == "::1" else "127.0.0.1"
        return (f"ssh -N -L {bind}:{self.port}:127.0.0.1:{self.remote_port} "
                f"-o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 {self.ssh_target}")

    @contextmanager
    def request(self, method, path, body=None, *, cursor=None, epoch=None, stream=False, timeout=REQUEST_TIMEOUT):
        # The HTTP Host names the endpoint behind the forward, whose port can differ.
        headers = {"Host": f"127.0.0.1:{self.remote_port or self.port}",
                   "Accept": "text/event-stream" if stream else "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        if cursor is not None:
            headers["Last-Event-ID"] = str(cursor)
        if epoch is not None:
            headers["X-Expected-Epoch"] = epoch
        conn = HTTPConnection(self.address, self.port, timeout=timeout)
        try:
            conn.connect()
            if stream:
                # The live gateway emits a heartbeat every 15 seconds.
                conn.sock.settimeout(18)
            conn.request(method, path, body=body, headers=headers)
            with conn.getresponse() as response:
                yield response
        except (OSError, HTTPException, ValueError, RecursionError):
            raise RemoteUnavailable(UNAVAILABLE) from None
        finally:
            conn.close()


def load_hosts(data_dir, environ, self_id):
    path = environ.get("ORCH_REMOTE_HOSTS_FILE")
    raw = environ.get("ORCH_REMOTE_HOSTS")
    default = Path(data_dir) / "hosts.json"
    base = Path.cwd()
    try:
        if path or (raw is None and default.exists()):
            source = Path(path) if path else default
            base = source.resolve().parent
            raw = source.read_text(encoding="utf-8-sig")
        rows = json.loads(raw) if raw is not None else {}
        if not isinstance(rows, dict):
            raise ValueError
        hosts = {}
        for host_id, row in rows.items():
            if not HOST_ID.fullmatch(host_id) or host_id in {"local", self_id} or not isinstance(row, dict):
                raise ValueError
            url = row["url"]
            if not isinstance(url, str) or not re.fullmatch(
                    r"http://(?:127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?/?", url):
                raise ValueError
            endpoint = urlsplit(url)
            if endpoint.port == 0:
                raise ValueError
            if ("token" in row) == ("token_file" in row):
                raise ValueError
            token = ((base / row["token_file"]).read_text(encoding="utf-8-sig").strip()
                     if "token_file" in row else row["token"])
            label = row.get("label", host_id)
            ssh_target = row.get("ssh_target", "")
            remote_port = row.get("remote_port")
            if (not isinstance(token, str) or not TOKEN.fullmatch(token) or not isinstance(label, str)
                    or not label.strip() or len(label) > 160 or any(c in label for c in "\r\n\0")
                    or not isinstance(ssh_target, str) or (ssh_target and not SSH_TARGET.fullmatch(ssh_target))
                    or (remote_port is not None and (type(remote_port) is not int or not 1 <= remote_port <= 65535))):
                raise ValueError
            hosts[host_id] = RemoteHost(host_id, endpoint.hostname, endpoint.port or 80, token, label,
                                        ssh_target, remote_port)
        if any(host.token in host_id for host in hosts.values() for host_id in (*hosts, self_id, "local")):
            raise ValueError
        return hosts
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise RuntimeError("Некорректная конфигурация ORCH_REMOTE_HOSTS_FILE или ORCH_REMOTE_HOSTS.") from None


def read_json(response):
    if response.headers.get_content_type() != "application/json":
        raise RemoteUnavailable(UNAVAILABLE)
    raw = response.read(MAX_REPLY + 1)
    if len(raw) > MAX_REPLY or (response.length is not None and response.length != 0):
        raise RemoteUnavailable(UNAVAILABLE)
    data = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
    if not isinstance(data, dict):
        raise RemoteUnavailable(UNAVAILABLE)
    # Reject isolated UTF-16 surrogate code points before sending HTTP headers.
    json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return data


def reject_constant(_value):
    raise ValueError


def stream_frames(response):
    """Parse one upstream SSE frame at a time. Rebuild framing at the downstream boundary."""
    size, data = 0, []
    while True:
        line = response.readline(MAX_FRAME - size + 1)
        if not line:
            return
        size += len(line)
        if size > MAX_FRAME:
            raise RemoteUnavailable(UNAVAILABLE)
        line = line.rstrip(b"\r\n")
        if not line:
            if data:
                event = json.loads(b"\n".join(data).decode("utf-8"), parse_constant=reject_constant)
                if (not isinstance(event, dict)
                        or not isinstance(event.get("type"), str) or not HOST_ID.fullmatch(event["type"])
                        or type(event.get("event_id")) is not int or not 0 <= event["event_id"] <= 2**63 - 1
                        or not isinstance(event.get("epoch"), str) or not HOST_ID.fullmatch(event["epoch"])):
                    raise RemoteUnavailable(UNAVAILABLE)
                yield event
            else:
                yield None
            size, data = 0, []
        elif line.startswith(b"data:"):
            data.append(line[5:].removeprefix(b" "))


def host_status(host_id, label, local, health=None, ssh_command=None):
    data = health or {}
    return {"host_id": host_id, "label": label, "local": local, "online": bool(health),
            **{key: data.get(key) for key in ("epoch", "version", "active_sessions", "attention_count")},
            "ssh_command": ssh_command}


def probe(host, *, local=False):
    health = None
    try:
        with host.request("GET", "/api/health", timeout=PROBE_TIMEOUT) as response:
            if response.status == 200:
                data = read_json(response)
                if data.get("service") == "orch-gateway" and isinstance(data.get("epoch"), str):
                    health = data
    except RemoteUnavailable:
        pass
    return host_status(health.get("host_id", host.host_id) if local and health else host.host_id,
                       host.label, local, health, host.tunnel_command())


def gather(hosts, fetch):
    if not hosts:
        return []
    with ThreadPoolExecutor(max_workers=min(len(hosts), 8)) as executor:
        return list(executor.map(fetch, hosts.values()))


def fetch_quotas(host):
    try:
        with host.request("GET", "/api/quotas") as response:
            if response.status == 200:
                data = read_json(response)
                if isinstance(data.get("providers"), list):
                    return host.host_id, data
    except RemoteUnavailable:
        pass
    return host.host_id, None


def quotas_by_pool(snapshots):
    """Group observations by pool, retaining each host's measurement and freshness."""
    groups = {}
    status = []
    for host_id, snapshot in snapshots:
        snapshot = snapshot or {}
        updated_at = snapshot.get("updated_at")
        try:
            cutoff = max(1, int(snapshot.get("auto_seconds", 300)))
            age = datetime.now(timezone.utc) - datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
            expired = age.total_seconds() > cutoff
        except (AttributeError, ValueError, TypeError, OverflowError):
            expired = True
        providers = [row for row in snapshot.get("providers", []) if isinstance(row, dict)]
        stale = expired or not providers or all(row.get("stale") for row in providers)
        status.append({"host_id": host_id, "online": bool(snapshot), "stale": stale, "updated_at": updated_at})
        for provider in providers:
            name = provider.get("provider")
            windows = provider.get("windows")
            if not isinstance(name, str) or not isinstance(windows, list):
                continue
            for window in windows:
                if not isinstance(window, dict) or not isinstance(window.get("id"), str):
                    continue
                pool = window.get("subscription_pool_ref") or provider.get("subscription_pool_ref")
                pool = pool if isinstance(pool, str) and pool else None
                key = (pool,) if pool else (name, window["id"])
                group = groups.setdefault(key, {"subscription_pool_ref": pool,
                                                "provider": None if pool else name,
                                                "window": None if pool else window["id"], "readings": []})
                group["readings"].append({"host_id": host_id, "provider": name, "window": window,
                                          "updated_at": updated_at, "stale": expired or bool(provider.get("stale"))})
    return {"hosts": status, "pools": list(groups.values())}
