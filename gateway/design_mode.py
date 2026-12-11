"""Isolated, local Chromium and the Design Mode capture protocol."""
import base64
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError as FutureTimeout
import hashlib
import html
import http.client
import json
import math
import os
from pathlib import Path
import queue
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from .store import ApiError


ARTIFACT_ID = re.compile(r"d_[a-f0-9]{32}\Z")
PNG = b"\x89PNG\r\n\x1a\n"
MAX_PNG = 4 * 1024 * 1024
MAX_MESSAGE = 8 * 1024 * 1024
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
WORLD = "OrchestraDesign"
BINDING = "orchDesignClick"
STYLES = ("display", "position", "color", "background-color", "font-family",
          "font-size", "font-weight", "line-height", "padding", "border-radius",
          "gap", "align-items", "justify-content")


def parse_url(url):
    if (not isinstance(url, str) or len(url) > 4096
            or re.search(r"[\s\\\x00-\x1f\x7f]", url)):
        raise ValueError
    parts = urlsplit(url)
    host, port = parts.hostname, parts.port
    if (parts.scheme not in ("http", "https") or not host
            or not re.fullmatch(r"(?:[a-z0-9.-]+|::1)", host)
            or parts.username is not None or port == 0):
        raise ValueError
    authority = "[::1]" if host == "::1" else host
    default_port = 443 if parts.scheme == "https" else 80
    if port is not None and port != default_port:
        authority += f":{port}"
    return parts, f"{parts.scheme}://{authority}"


def allowed_origins(raw):
    result = set()
    for url in filter(None, re.split(r"[,\s]+", raw)):
        try:
            parts, origin = parse_url(url)
            if parts.path not in ("", "/") or "?" in url or "#" in url:
                raise ValueError
            result.add(origin)
        except ValueError:
            raise ApiError(400, "Некорректный ORCH_DESIGN_ALLOWED_ORIGINS.") from None
    return result


def validate_url(url, extra):
    try:
        parts, origin = parse_url(url)
    except ValueError:
        raise ApiError(400, "Нужен URL http:// или https:// без учётных данных.") from None
    if not (parts.scheme == "http" and parts.hostname in LOOPBACK or origin in extra):
        raise ApiError(403, "Origin URL запрещён для Design Mode.")
    return origin


def browser_binary(environment):
    if environment.get("ORCH_CHROME_BIN"):
        candidates = [environment["ORCH_CHROME_BIN"]]
    elif os.name == "nt":
        candidates = [str(Path(environment[folder]) / product / binary)
                      for folder in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
                      if environment.get(folder)
                      for product, binary in (("Google/Chrome/Application", "chrome.exe"),
                                              ("Microsoft/Edge/Application", "msedge.exe"))]
        candidates.extend(("chrome.exe", "msedge.exe"))
    elif sys.platform == "darwin":
        candidates = [str(root / f"{name}.app/Contents/MacOS/{name}")
                      for root in (Path("/Applications"), Path.home() / "Applications")
                      for name in ("Google Chrome", "Microsoft Edge", "Chromium")]
    else:
        candidates = ["google-chrome", "google-chrome-stable", "microsoft-edge",
                      "microsoft-edge-stable", "chromium", "chromium-browser"]
    for candidate in candidates:
        found = shutil.which(candidate, path=environment.get("PATH", ""))
        if found:
            return found
    return None


class WebSocket:
    """One reader, client-masked frames, no extensions, no redirects or proxies."""

    def __init__(self, port, path):
        if not re.fullmatch(r"/devtools/page/[A-Za-z0-9_-]+", path):
            raise ValueError("Invalid CDP path")
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=2)
        self.buffer = bytearray()
        try:
            nonce = base64.b64encode(os.urandom(16)).decode("ascii")
            handshake = (f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                         f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {nonce}\r\n"
                         "Sec-WebSocket-Version: 13\r\n\r\n")
            self.sock.sendall(handshake.encode("ascii"))
            deadline = time.monotonic() + 2
            while b"\r\n\r\n" not in self.buffer:
                if len(self.buffer) >= 8192:
                    raise ValueError("CDP handshake too large")
                self.buffer.extend(self.read(4096, deadline))
            head, rest = self.buffer.split(b"\r\n\r\n", 1)
            self.buffer = rest
            status, *lines = head.decode("ascii").split("\r\n")
            headers = dict((name.lower(), value.strip())
                           for name, value in (line.split(":", 1) for line in lines))
            accept = base64.b64encode(hashlib.sha1(
                (nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")
            if (status.split()[:2] != ["HTTP/1.1", "101"] or headers.get("upgrade", "").lower() != "websocket"
                    or "upgrade" not in [item.strip() for item in headers.get("connection", "").lower().split(",")]
                    or headers.get("sec-websocket-accept") != accept
                    or "sec-websocket-extensions" in headers or "sec-websocket-protocol" in headers):
                raise ValueError("Invalid CDP handshake")
        except BaseException:
            self.sock.close()
            raise

    def read(self, size, deadline):
        self.sock.settimeout(max(0.001, deadline - time.monotonic()))
        chunk = self.sock.recv(size)
        if not chunk:
            raise EOFError("CDP disconnected")
        return chunk

    def take(self, size, deadline):
        while len(self.buffer) < size:
            if time.monotonic() >= deadline:
                raise TimeoutError("CDP frame timeout")
            self.buffer.extend(self.read(min(65536, max(4096, size - len(self.buffer))), deadline))
        result = bytes(self.buffer[:size])
        del self.buffer[:size]
        return result

    def send(self, opcode, data):
        size = len(data)
        length = (bytes([size | 128]) if size < 126 else
                  b"\xfe" + struct.pack("!H", size) if size < 65536 else b"\xff" + struct.pack("!Q", size))
        mask = os.urandom(4)
        self.sock.settimeout(2)
        self.sock.sendall(bytes([128 | opcode]) + length + mask
                          + bytes(value ^ mask[index % 4] for index, value in enumerate(data)))

    def ready(self):
        return self.buffer or select.select([self.sock], [], [], 0.05)[0]

    def message(self, deadline):
        data = bytearray()
        fragmented = False
        while time.monotonic() < deadline:
            flags, size = self.take(2, deadline)
            opcode, final = flags & 15, bool(flags & 128)
            if flags & 112 or size & 128 or opcode not in (0, 1, 8, 9, 10):
                raise ValueError("Unsupported CDP frame")
            if opcode >= 8 and (not final or size > 125):
                raise ValueError("Invalid CDP control frame")
            if size in (126, 127):
                extended = size
                size = int.from_bytes(self.take(2 if extended == 126 else 8, deadline), "big")
                if size < (126 if extended == 126 else 65536):
                    raise ValueError("Invalid CDP frame length")
            if len(data) + size > MAX_MESSAGE:
                raise ValueError("CDP message too large")
            payload = self.take(size, deadline)
            if opcode == 8:
                self.send(8, payload)
                raise EOFError("CDP closed")
            if opcode == 9:
                self.send(10, payload)
            if opcode >= 8:
                continue
            if (opcode == 0) != fragmented:
                raise ValueError("Invalid CDP fragmentation")
            data.extend(payload)
            if final:
                result = json.loads(data.decode("utf-8"))
                if not isinstance(result, dict):
                    raise ValueError("Invalid CDP message")
                return result
            fragmented = True
        raise TimeoutError("CDP message timeout")


def overlay(extra):
    return r"""
(() => {
  const allowed = new Set(__ORIGINS__);
  if (window !== top || !(allowed.has(location.origin) ||
      (location.protocol === 'http:' && ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname)))) return;
  const privateNodes = 'input,textarea,select,[data-private],[autocomplete*="cc-" i],[contenteditable],iframe,object,embed';
  const noText = privateNodes + ',script,style,template,noscript';
  const marker = document.createElement('div');
  for (const [name, value] of Object.entries({position:'fixed', display:'none', margin:'0',
    'pointer-events':'none', 'box-sizing':'border-box', border:'2px solid #1686ff', 'z-index':'2147483647'})) {
    marker.style.setProperty(name, value, 'important');
  }
  let picked = null, serial = 0, held = false;
  const eligible = (node) => node instanceof Element && node !== marker
    && node.getRootNode() === document && !node.closest(privateNodes);
  const place = (name, value) => marker.style.setProperty(name, value, 'important');
  const clear = () => place('display', 'none');
  window.addEventListener('pointermove', (event) => {
    const node = event.composedPath()[0];
    if (held || !eligible(node)) return clear();
    if (!marker.isConnected) document.documentElement.appendChild(marker);
    const box = node.getBoundingClientRect();
    place('left', box.x + 'px'); place('top', box.y + 'px');
    place('width', box.width + 'px'); place('height', box.height + 'px');
    place('display', 'block');
  }, true);
  window.addEventListener('pointerout', (event) => { if (!event.relatedTarget) clear(); }, true);
  window.addEventListener('click', (event) => {
    const node = event.composedPath()[0];
    if (!event.isTrusted || event.button !== 0 || held || !eligible(node)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    picked = node;
    held = true;
    clear();
    orchDesignClick(String(++serial));
  }, true);
  function selector(node) {
    const path = [];
    while (node && path.length < 24) {
      const id = '#' + node.id;
      if (/^#[a-zA-Z_][a-zA-Z0-9_-]{0,254}$/.test(id) && document.querySelectorAll(id).length === 1) {
        path.unshift(id);
        break;
      }
      const tag = CSS.escape(node.localName);
      let n = 1;
      for (let sibling = node.previousElementSibling; sibling; sibling = sibling.previousElementSibling) {
        if (sibling.localName === node.localName) n++;
      }
      path.unshift(tag + ':nth-of-type(' + n + ')');
      node = node.parentElement;
    }
    return path.join(' > ');
  }
  const small = (s) => s && s.length <= 256 ? s : '';
  function hasAncestor(el, selector) {
    while (el) {
      if (el.matches(selector)) return true;
      el = el.assignedSlot || el.parentElement || el.getRootNode().host;
    }
    return false;
  }
  // CDP supplies the opaque root in this isolated world. Only geometry leaves it.
  globalThis.orchDesignOpaqueOverlaps = (root, box) => {
    if (!(root instanceof ShadowRoot)) return true;
    const hit = (r) => r.width > 0 && r.height > 0 &&
      r.left + scrollX < box.x + box.width && r.right + scrollX > box.x &&
      r.top + scrollY < box.y + box.height && r.bottom + scrollY > box.y;
    if (Array.from(root.host.getClientRects()).some(hit)) return true;
    const range = document.createRange();
    let count = 0;
    const roots = [root];
    for (const tree of roots) {
      const walker = document.createTreeWalker(tree, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        if (++count > 5000) return true;
        if (node.shadowRoot) roots.push(node.shadowRoot);
        if (node.nodeType === 3) range.selectNodeContents(node);
        if (Array.from((node.nodeType === 3 ? range : node).getClientRects()).some(hit)) return true;
      }
    }
    return false;
  };
  globalThis.orchDesignRead = (id) => {
    if (!held || serial !== id || !picked?.isConnected || !eligible(picked)) return null;
    clear();
    const rect = picked.getBoundingClientRect();
    const left = Math.max(0, rect.left), top = Math.max(0, rect.top);
    const right = Math.min(document.documentElement.clientWidth, rect.right, left + 1400);
    const bottom = Math.min(document.documentElement.clientHeight, rect.bottom, top + 1000);
    if (right - left < 1 || bottom - top < 1 || scrollX + left < 0 || scrollY + top < 0) return null;
    const intersects = (box) => box.width > 0 && box.height > 0 &&
      box.left < right && box.right > left && box.top < bottom && box.bottom > top;
    let unsafe = false;
    // Inspect composed content and overlapping controls outside the selected element.
    const range = document.createRange();
    let text = '', pixels = '', count = 0;
    const roots = [document];
    scan: for (const root of roots) {
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        if (++count > 16000) { unsafe = true; break scan; }
        if (node.nodeType === 1) {
          if (node.shadowRoot) roots.push(node.shadowRoot);
          if (hasAncestor(node, privateNodes) && Array.from(node.getClientRects()).some(intersects)) unsafe = true;
          continue;
        }
        range.selectNodeContents(node);
        if (!Array.from(range.getClientRects()).some(intersects)) continue;
        const parent = node.assignedSlot || node.parentElement || node.getRootNode().host;
        if (hasAncestor(parent, noText)) {
          unsafe ||= hasAncestor(parent, privateNodes);
          continue;
        }
        const part = node.data.replace(/\s+/g, ' ').trim();
        if (pixels.length + part.length > 16384) unsafe = true;
        else pixels += part + ' ';
        if (picked.contains(node) && text.length + part.length <= 700) text += part + ' ';
      }
    }
    const tag = small(picked.localName);
    const classes = Array.from(picked.classList).slice(0, 16).map(small).filter(Boolean);
    const test_id = small(picked.getAttribute('data-testid'));
    const hints = ['data-component', 'data-react-component', 'data-vue-component', 'data-1c-component'];
    const componentNode = picked.closest(hints.map((name) => '[' + name + ']').join(','));
    const component = small(componentNode && hints.map((name) => componentNode.getAttribute(name)).find(Boolean))
      || (tag.includes('-') ? tag : '');
    const style = getComputedStyle(picked);
    const styles = Object.fromEntries(__STYLES__.map((key) => [key, small(style.getPropertyValue(key))]));
    return {url: location.href, viewport: {width: innerWidth, height: innerHeight, dpr: devicePixelRatio},
      selector: selector(picked), tag, classes, test_id, component, styles,
      text_snippet: text.trim(), bbox: {x: left + scrollX, y: top + scrollY, width: right-left, height: bottom-top},
      unsafe, pixels};
  };
  globalThis.orchDesignRelease = (id) => {
    if (serial === id) { picked = null; held = false; }
  };
})();
""".replace("__ORIGINS__", json.dumps(sorted(extra))).replace("__STYLES__", json.dumps(STYLES))


TEXT_LIMITS = {"selector": 4096, "tag": 256, "test_id": 256, "component": 256, "text_snippet": 700}


def number(value, low, high):
    return type(value) in (int, float) and low <= value <= high and math.isfinite(value)


def viewport(value, *, incoming=False):
    if not isinstance(value, dict):
        raise ValueError
    width, height = value.get("width"), value.get("height")
    dpr = value.get("dpr", 1 if incoming else None)
    if (type(width) is not int or type(height) is not int or not 1 <= width <= 8192
            or not 1 <= height <= 8192 or not number(dpr, 0.1, 8)):
        raise ValueError
    return {"width": width, "height": height, "dpr": dpr}


def clip(box):
    if not isinstance(box, dict):
        raise ValueError
    if (any(not number(box.get(key), 0, 10_000_000) for key in ("x", "y"))
            or not number(box.get("width"), 1, 1400) or not number(box.get("height"), 1, 1000)):
        raise ValueError
    return {key: box[key] for key in ("x", "y", "width", "height")}


class Browser:
    """Owns the browser, profile and all CDP I/O on its worker thread."""

    def __init__(self, owner, binary):
        self.owner, self.binary = owner, binary
        self.profile = None
        self.process = self.ws = None
        self.cleanup_error = None
        self.closing = threading.Event()
        self.requests = queue.Queue()
        self.thread = threading.Thread(target=self.run, daemon=True, name="design-chrome")
        self.seq = 0
        self.top_frame = None
        self.contexts = {}
        self.pending_click = None

    def send(self, method, **params):
        self.seq += 1
        self.ws.send(1, json.dumps({"id": self.seq, "method": method, "params": params}).encode("utf-8"))
        return self.seq

    def call(self, method, **params):
        request = self.send(method, **params)
        deadline = time.monotonic() + 3
        while not self.closing.is_set():
            message = self.ws.message(deadline)
            if message.get("id") == request:
                if "error" in message:
                    raise ApiError(502, f"Chrome отклонил команду {method}.")
                return message.get("result", {})
            self.event(message)
        raise EOFError("CDP stopping")

    def event(self, message):
        method, params = message.get("method"), message.get("params", {})
        if method == "Fetch.requestPaused":
            identifier = params["requestId"]
            if params.get("frameId") == self.top_frame:
                try:
                    validate_url(params["request"]["url"], self.owner.extra)
                except ApiError:
                    self.send("Fetch.failRequest", requestId=identifier, errorReason="BlockedByClient")
                    return
            self.send("Fetch.continueRequest", requestId=identifier)
        elif method == "Page.frameNavigated" and not params["frame"].get("parentId"):
            self.top_frame = params["frame"]["id"]
            self.owner.location(params["frame"]["url"])
        elif method == "Page.navigatedWithinDocument" and params["frameId"] == self.top_frame:
            self.owner.location(params["url"])
        elif method == "Runtime.executionContextCreated":
            info = params["context"]
            if info.get("name") == WORLD and info.get("auxData", {}).get("frameId") == self.top_frame:
                self.contexts[info["id"]] = info.get("uniqueId")
        elif method == "Runtime.executionContextDestroyed":
            self.contexts.pop(params["executionContextId"], None)
        elif method == "Runtime.executionContextsCleared":
            self.contexts.clear()
        elif method == "Runtime.bindingCalled" and params.get("name") == BINDING:
            context = self.contexts.get(params.get("executionContextId"))
            payload = params.get("payload", "")
            if context and re.fullmatch(r"[1-9][0-9]{0,8}", payload):
                self.pending_click = context, int(payload)

    def connect(self):
        self.profile = Path(tempfile.mkdtemp(prefix="orch-design-profile-"))
        flags = ["--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1",
                 "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
                 "--disable-sync", "--disable-extensions", "--no-proxy-server", "--new-window", "about:blank"]
        self.process = subprocess.Popen([self.binary, f"--user-data-dir={self.profile}", *flags],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 7
        while not self.closing.is_set() and self.process.poll() is None and time.monotonic() < deadline:
            try:
                active = (self.profile / "DevToolsActivePort").read_text(encoding="ascii").splitlines()
                port = int(active[0])
                if not 1 <= port <= 65535:
                    raise ValueError
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
                try:
                    connection.request("GET", "/json/list")
                    with connection.getresponse() as response:
                        if response.status != 200:
                            raise ValueError
                        targets = json.loads(response.read(65536))
                    page = next(target for target in targets if target["type"] == "page" and target["url"] == "about:blank")
                    self.ws = WebSocket(port, "/devtools/page/" + page["id"])
                    break
                finally:
                    connection.close()
            except (OSError, http.client.HTTPException, ValueError, IndexError, KeyError, StopIteration):
                self.closing.wait(0.05)
        if not self.ws:
            raise ApiError(503, "Не удалось подключиться к изолированному Chrome/Edge.")
        self.call("Page.enable")
        self.top_frame = self.call("Page.getFrameTree")["frameTree"]["frame"]["id"]
        self.call("Browser.setDownloadBehavior", behavior="deny")
        self.call("Fetch.enable", patterns=[{"resourceType": "Document"}])
        self.call("Runtime.enable")
        self.call("Runtime.addBinding", name=BINDING, executionContextName=WORLD)
        self.call("Page.addScriptToEvaluateOnNewDocument", source=overlay(self.owner.extra), worldName=WORLD)

    def navigate(self, url, size):
        if size:
            self.call("Emulation.setDeviceMetricsOverride", width=size["width"], height=size["height"],
                      deviceScaleFactor=size["dpr"], mobile=False)
        else:
            self.call("Emulation.clearDeviceMetricsOverride")
        result = self.call("Page.navigate", url=url)
        if result.get("errorText") or result.get("isDownload"):
            raise ApiError(502, "Chrome не открыл URL. Проверьте адрес и разрешённые перенаправления.")

    def evaluate(self, context, expression):
        result = self.call("Runtime.evaluate", expression=expression, uniqueContextId=context, returnByValue=True)
        return result.get("result", {}).get("value")

    def opaque_region_clear(self, context, box):
        # A closed declarative shadow root, even on an ordinary div, is invisible
        # to page JavaScript. Chromium supplies the actual roots, including empty ones.
        try:
            world = next(key for key, unique in self.contexts.items() if unique == context)
            nodes = [self.call("DOM.getDocument", depth=-1, pierce=True)["root"]]
            while nodes:
                node = nodes.pop()
                nodes.extend(node.get("children", ()))
                for shadow in node.get("shadowRoots", ()):
                    nodes.append(shadow)
                    if shadow.get("shadowRootType") == "open":
                        continue
                    obj = self.call("DOM.resolveNode", backendNodeId=shadow["backendNodeId"],
                                    executionContextId=world)["object"]["objectId"]
                    try:
                        reply = self.call("Runtime.callFunctionOn", objectId=obj, returnByValue=True,
                                          functionDeclaration="function(box){return globalThis.orchDesignOpaqueOverlaps(this,box)}",
                                          arguments=[{"value": box}])
                        if reply.get("result", {}).get("value") is not False:
                            return False
                    finally:
                        self.call("Runtime.releaseObject", objectId=obj)
        except (ApiError, KeyError, TypeError, StopIteration):
            return False
        return True

    def capture(self, context, serial):
        expression = f"globalThis.orchDesignRead?.({serial})"
        try:
            raw = self.evaluate(context, expression)
            if not isinstance(raw, dict):
                return
            element, secret = self.owner.element(raw)
            screenshot = None
            if not secret and self.opaque_region_clear(context, element["bbox"]):
                result = self.call("Page.captureScreenshot", format="png", fromSurface=True,
                                   captureBeyondViewport=False, clip={**element["bbox"], "scale": 1})
                # A changed document or moving target can make the crop belong to another element.
                if self.evaluate(context, expression) != raw:
                    return
                if self.opaque_region_clear(context, element["bbox"]):
                    screenshot = base64.b64decode(result.get("data", ""), validate=True)
                    if not screenshot.startswith(PNG) or len(screenshot) > MAX_PNG:
                        screenshot = None
            self.owner.publish(element, screenshot)
        finally:
            self.evaluate(context, f"globalThis.orchDesignRelease?.({serial})")

    def run(self):
        try:
            first = True
            while not self.closing.is_set():
                try:
                    future, url, size = self.requests.get_nowait()
                except queue.Empty:
                    if self.pending_click:
                        click, self.pending_click = self.pending_click, None
                        try:
                            self.capture(*click)
                        except (ApiError, ValueError):
                            pass  # E.g. a navigation destroyed the isolated world.
                    elif self.ws.ready():
                        self.event(self.ws.message(time.monotonic() + 3))
                    continue
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    if first:
                        self.connect()
                    self.navigate(url, size)
                except ApiError as exc:
                    future.set_exception(exc)
                    if first:
                        return
                except Exception:
                    future.set_exception(ApiError(502, "Соединение с Chrome прервано."))
                    raise
                else:
                    future.set_result(None)
                first = False
        except (OSError, EOFError, ValueError, KeyError):
            pass
        finally:
            try:
                self.cleanup()
            except (OSError, subprocess.TimeoutExpired) as exc:
                self.cleanup_error = exc
            self.owner.location("")

    def cleanup(self):
        try:
            if self.process and self.process.poll() is None:
                try:
                    if self.ws:
                        self.send("Browser.close")
                        self.process.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                if self.process.poll() is None:
                    self.process.kill()
                    self.process.wait(timeout=3)
        finally:
            if self.ws:
                self.ws.sock.close()
                self.ws = None
        if self.profile:
            # Chromium's Windows children can release profile files after the main process exits.
            deadline = time.monotonic() + 4
            while self.profile.exists():
                try:
                    shutil.rmtree(self.profile)
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            self.profile = None

    def stop(self):
        self.closing.set()
        self.thread.join()
        if self.cleanup_error:
            self.cleanup()
            self.cleanup_error = None


class DesignMode:
    def __init__(self, directory, environment, redactor, captured):
        self.directory, self.environment = directory, environment
        self.redactor, self.captured = redactor, captured
        self.extra = set()
        self.actions = threading.Lock()
        self.state = threading.Lock()
        self.browser = None
        self.closed = False
        self.url = self.origin = ""
        self.last_capture = None
        self.artifacts = OrderedDict()
        self.scratch = None

    @property
    def available(self):
        return not self.closed and bool(browser_binary(self.environment))

    def status(self):
        with self.state:
            return {"running": bool(self.browser and self.browser.thread.is_alive() and self.browser.ws),
                    "url": self.url, "origin": self.origin, "last_capture": self.last_capture}

    def safe_url(self, url):
        origin = validate_url(url, self.extra)
        path = urlsplit(url).path or "/"
        # Query strings and fragments can contain opaque credential values.
        if self.redactor.spans(unquote(path)):
            path = "/[REDACTED]"
        return self.redactor.redact_text(origin + path), self.redactor.redact_text(origin)

    def location(self, url):
        try:
            url, origin = self.safe_url(url)
        except ApiError:
            url, origin = "", ""
        with self.state:
            self.url, self.origin = url, origin

    def start(self, data):
        with self.actions:
            if self.closed:
                raise ApiError(503, "Шлюз останавливается.")
            url = data.get("url")
            extra = allowed_origins(self.environment.get("ORCH_DESIGN_ALLOWED_ORIGINS", ""))
            validate_url(url, extra)
            try:
                size = viewport(data["viewport"], incoming=True) if "viewport" in data else None
            except ValueError:
                raise ApiError(400, "Некорректный viewport.") from None
            fresh = not self.browser or not self.browser.thread.is_alive()
            if fresh and self.browser:
                self.browser.stop()
            if fresh:
                path = browser_binary(self.environment)
                if not path:
                    raise ApiError(503, "Chrome/Edge не найден. Укажите ORCH_CHROME_BIN.")
                self.extra = extra
                browser = self.browser = Browser(self, path)
            else:
                validate_url(url, self.extra)
                browser = self.browser
            future = Future()
            browser.requests.put((future, url, size))
            if fresh:
                browser.thread.start()
            try:
                future.result(timeout=12)
            except (FutureTimeout, ApiError) as exc:
                if fresh or isinstance(exc, FutureTimeout):
                    browser.stop()
                if isinstance(exc, FutureTimeout):
                    raise ApiError(504, "Истекло время запуска Chrome/Edge.") from None
                raise
            return self.status()

    def stop(self, *, close=False):
        with self.actions:
            with self.state:
                self.closed |= close
            if self.browser:
                self.browser.stop()
                self.browser = None
            if close:
                with self.state:
                    if self.scratch:
                        self.scratch.cleanup()
                        self.scratch = None
                    self.artifacts.clear()
                    self.last_capture = None
            return self.status()

    def element(self, raw):
        url, _ = self.safe_url(raw.get("url"))
        fields = {}
        for key, limit in TEXT_LIMITS.items():
            text = raw.get(key, "")
            if not isinstance(text, str):
                raise ValueError
            fields[key] = self.redactor.redact_text(text)[:limit]
        classes = raw.get("classes")
        styles = raw.get("styles")
        pixels = raw.get("pixels")
        if (not isinstance(classes, list) or len(classes) > 16 or not all(isinstance(c, str) for c in classes)
                or not isinstance(styles, dict) or not isinstance(pixels, str)):
            raise ValueError
        if fields["tag"].lower() in ("input", "textarea", "select", "iframe", "object", "embed"):
            raise ValueError
        fields["classes"] = [self.redactor.redact_text(c)[:256] for c in classes]
        fields["styles"] = {key: self.redactor.redact_text(styles[key])[:256]
                            for key in STYLES if isinstance(styles.get(key), str)}
        tag = html.escape(fields["tag"])
        attrs = (("class", " ".join(fields["classes"])), ("data-testid", fields["test_id"]))
        quoted = "".join(f' {key}="{html.escape(value)}"' for key, value in attrs if value)
        snippet = f"<{tag}{quoted}>{html.escape(fields['text_snippet'])}</{tag}>"
        fields["dom_snippet"] = self.redactor.redact_text(snippet)[:4096]
        secret = raw.get("unsafe") is not False or bool(self.redactor.spans(pixels))
        return {"schema": "element/v1", "url": url, "viewport": viewport(raw.get("viewport")),
                "bbox": clip(raw.get("bbox")), **fields}, secret

    def publish(self, element, png):
        with self.state:
            if self.closed:
                return
            capture_id = "d_" + uuid4().hex
            identifier = None
            if png:
                if not self.scratch:
                    self.scratch = tempfile.TemporaryDirectory(prefix="design-artifacts-", dir=self.directory)
                identifier = capture_id
                path = Path(self.scratch.name) / f"{identifier}.png"
                path.write_bytes(png)
                self.artifacts[identifier] = path
                if len(self.artifacts) > 32:
                    _, oldest = self.artifacts.popitem(last=False)
                    oldest.unlink(missing_ok=True)
            element = {**element, "capture_id": capture_id, "artifact_id": identifier,
                       "artifact_url": f"/api/design/artifacts/{identifier}" if identifier else None}
            self.last_capture = element
        self.captured(element)

    def artifact(self, identifier):
        with self.state:
            path = self.artifacts.get(identifier)
            if not path:
                raise ApiError(404, "Снимок элемента недоступен.")
            return path.read_bytes()
