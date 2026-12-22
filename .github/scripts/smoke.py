#!/usr/bin/env python3
"""Smoke test packaged Chromaphore macOS arm64 artifacts on a GitHub macOS runner.

Runs:
  1. Encrypted-artifact guard, SHA256SUMS.txt verification, unpack, xattr -cr,
     codesign --verify --deep --strict, Info.plist metadata.
  2. Headless launch (--headless=new), /json/version, CDP page load, navigator/
     screen/WebGL probes, https://example.com navigation + screenshot, and
     Chromaphore custom DevTools method surface checks.
  3. Headed launch (no --headless), /json/version, data URL load,
     Page.captureScreenshot, and full-desktop screencapture -x.
  4. chromedriver WebDriver session against the browser .app in headless mode.
  5. Cleanup of tracked PIDs only, crash-report collection from
     ~/Library/Logs/DiagnosticReports, and writing smoke-report.json +
     smoke-report.md.

Exit code is non-zero only if the artifact is encrypted/unusable or if the
headless launch or its /json/version check fails.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import json
import os
import plistlib
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

DATA_PAGE_TITLE = "Chromaphore Smoke Test"
DATA_PAGE_HTML = (
    "<!doctype html>"
    "<html><head><meta charset='utf-8'>"
    f"<title>{DATA_PAGE_TITLE}</title>"
    "<style>"
    "body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;"
    "margin:40px;background:#f8fafc;color:#0f172a;}"
    "h1{font-size:28px;margin-bottom:12px;}"
    "p{font-size:16px;color:#334155;}"
    "</style></head>"
    "<body>"
    "<h1>Chromaphore macOS Smoke Test</h1>"
    "<p>Packaged macOS browser .app launch verification.</p>"
    "</body></html>"
)
DATA_PAGE_URL = "data:text/html;charset=utf-8," + urllib.parse.quote(DATA_PAGE_HTML)

CUSTOM_CDP_PROBES = [
    {
        "method": "Input.probeMovementPersona",
        "params": {},
        "target": "page",
        "patch": "patches/public/0011-input-actions.patch",
    },
    {
        "method": "Page.captureAgentSnapshot",
        "params": {"includeScreenshot": False},
        "target": "page",
        "patch": "patches/public/0014-agent-snapshot.patch",
    },
    {
        "method": "Browser.recordingStatus",
        "params": {},
        "target": "browser",
        "patch": "patches/public/0019-agent-fetch.patch",
    },
]

ENV_PROBE_JS = r"""
(() => {
  const uaData = navigator.userAgentData ? {
    brands: Array.isArray(navigator.userAgentData.brands)
      ? navigator.userAgentData.brands.map(b => ({ brand: b.brand, version: b.version }))
      : null,
    platform: navigator.userAgentData.platform ?? null,
    mobile: navigator.userAgentData.mobile ?? null,
  } : null;

  let webgl = { available: false, reason: null, unmaskedVendor: null, unmaskedRenderer: null, vendor: null, renderer: null, version: null };
  try {
    const canvas = document.createElement('canvas');
    const gl = canvas.getContext('webgl') || canvas.getContext('webgl2');
    if (!gl) {
      webgl.reason = 'getContext returned null';
    } else {
      webgl.available = true;
      webgl.vendor = gl.getParameter(gl.VENDOR);
      webgl.renderer = gl.getParameter(gl.RENDERER);
      webgl.version = gl.getParameter(gl.VERSION);
      const dbg = gl.getExtension('WEBGL_debug_renderer_info');
      if (dbg) {
        webgl.unmaskedVendor = gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL);
        webgl.unmaskedRenderer = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL);
      } else {
        webgl.reason = 'WEBGL_debug_renderer_info extension unavailable';
      }
    }
  } catch (e) {
    webgl.available = false;
    webgl.reason = String(e);
  }

  return {
    userAgent: navigator.userAgent,
    platform: navigator.platform,
    userAgentData: uaData,
    webdriver: navigator.webdriver,
    hardwareConcurrency: navigator.hardwareConcurrency,
    screen: {
      width: screen.width,
      height: screen.height,
      availWidth: screen.availWidth,
      availHeight: screen.availHeight,
    },
    viewport: {
      innerWidth: window.innerWidth,
      innerHeight: window.innerHeight,
    },
    devicePixelRatio: window.devicePixelRatio,
    webgl,
  };
})()
"""


def find_mac_app_bundle(parent_dir: Path) -> tuple[Path | None, str | None]:
    """Locate the single browser .app bundle directly inside parent_dir."""
    if not parent_dir.is_dir():
        return None, f"Directory does not exist: {parent_dir}"
    apps = sorted(p for p in parent_dir.glob("*.app") if p.is_dir())
    if not apps:
        return None, f"No browser .app bundle found in {parent_dir}"
    if len(apps) > 1:
        names = [p.name for p in apps]
        return None, f"Expected exactly one browser .app bundle in {parent_dir}, found {len(apps)}: {names}"
    return apps[0], None


def read_mac_app_info(app_dir: Path) -> tuple[Path | None, dict[str, Any], str | None]:
    """Read Info.plist metadata and resolve Contents/MacOS/<CFBundleExecutable>."""
    plist_path = app_dir / "Contents" / "Info.plist"
    executable_name = app_dir.stem
    info: dict[str, Any] = {"app_name": app_dir.name}
    try:
        with open(plist_path, "rb") as f:
            plist_data = plistlib.load(f)
        version = plist_data.get("CFBundleShortVersionString")
        bundle_id = plist_data.get("CFBundleIdentifier")
        executable_name = plist_data.get("CFBundleExecutable") or app_dir.stem
        info.update({
            "passed": bool(version and bundle_id),
            "version": version,
            "bundle_id": bundle_id,
            "executable": executable_name,
        })
    except Exception as exc:
        info["passed"] = False
        info["error"] = str(exc)
    app_binary = app_dir / "Contents" / "MacOS" / executable_name
    if not app_binary.is_file():
        return None, info, f"App binary not found at {app_binary}"
    return app_binary, info, None


def find_mac_framework_binaries(app_binary: Path) -> list[Path]:
    """Locate the browser Framework binary inside <app>/Contents/Frameworks/*.framework."""
    frameworks_dir = app_binary.parent.parent / "Frameworks"
    if not frameworks_dir.is_dir():
        return [app_binary] if app_binary.is_file() else []
    candidates: list[Path] = []
    for fw_dir in sorted(p for p in frameworks_dir.glob("*.framework") if p.is_dir()):
        for cand in fw_dir.rglob(fw_dir.stem):
            if cand.is_file() and not cand.is_symlink():
                candidates.append(cand)
    if not candidates and app_binary.is_file():
        candidates = [app_binary]
    return candidates


def log(msg: str) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> tuple[int, Any]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = raw
        return exc.code, body


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def tail_file(path: Path, max_bytes: int = 4096) -> str:
    try:
        data = path.read_bytes()
        if len(data) > max_bytes:
            data = data[-max_bytes:]
        return data.decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


class WebSocketError(Exception):
    pass


class MinimalWebSocket:
    """Minimal RFC 6455 client over plain ws:// using only Python stdlib."""

    def __init__(self, url: str, timeout: float = 15.0) -> None:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "ws":
            raise WebSocketError(f"Unsupported WebSocket scheme: {parsed.scheme}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = f"{host}:{port}" if parsed.port else host
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(req)

        header_end = -1
        while header_end == -1:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise WebSocketError("Connection closed during WebSocket handshake")
            self._buf.extend(chunk)
            header_end = self._buf.find(b"\r\n\r\n")
            if len(self._buf) > 65536 and header_end == -1:
                raise WebSocketError("WebSocket handshake headers too large")

        header_bytes = bytes(self._buf[:header_end])
        del self._buf[: header_end + 4]

        lines = header_bytes.decode("iso-8859-1").split("\r\n")
        if not lines or "101" not in lines[0]:
            raise WebSocketError(f"WebSocket handshake failed: {lines[0] if lines else 'empty'}")

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        expected = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        actual = headers.get("sec-websocket-accept", "")
        if actual != expected:
            raise WebSocketError(
                f"Invalid Sec-WebSocket-Accept header: got {actual!r}, expected {expected!r}"
            )

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise WebSocketError("Unexpected EOF on WebSocket")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, timeout: float = 30.0) -> str:
        deadline = time.monotonic() + timeout
        fragments: list[bytes] = []
        message_opcode: int | None = None

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for WebSocket message")
            self._sock.settimeout(remaining)

            first2 = self._read_exact(2)
            b1, b2 = first2[0], first2[1]
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F

            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]

            mask_key = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x9:  # Ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                raise WebSocketError("WebSocket closed by peer")

            if opcode != 0x0:
                message_opcode = opcode
                fragments = [payload]
            else:
                if message_opcode is None:
                    raise WebSocketError("Unexpected continuation frame")
                fragments.append(payload)

            if fin:
                full = b"".join(fragments)
                return full.decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass


class CDPError(Exception):
    def __init__(self, code: int | None, message: str, data: Any = None) -> None:
        super().__init__(f"CDP error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


class CDPClient:
    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        self._ws = MinimalWebSocket(ws_url, timeout=timeout)
        self._next_id = 1
        self.events: list[dict[str, Any]] = []

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        session_id: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        call_id = self._next_id
        self._next_id += 1
        msg: dict[str, Any] = {
            "id": call_id,
            "method": method,
            "params": params or {},
        }
        if session_id is not None:
            msg["sessionId"] = session_id
        self._ws.send_text(json.dumps(msg))

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"CDP call {method} timed out after {timeout}s")
            raw = self._ws.recv_text(timeout=remaining)
            data = json.loads(raw)
            if data.get("id") == call_id:
                if "error" in data:
                    err = data["error"]
                    raise CDPError(
                        err.get("code"),
                        err.get("message", "unknown error"),
                        err.get("data"),
                    )
                return data.get("result", {})
            if "method" in data:
                self.events.append(data)

    def drain_events(self) -> None:
        self.events.clear()

    def wait_for_event(
        self,
        method: str,
        session_id: str | None = None,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        for idx, ev in enumerate(self.events):
            if ev.get("method") == method and (
                session_id is None or ev.get("sessionId") == session_id
            ):
                return self.events.pop(idx)

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting for CDP event {method}")
            raw = self._ws.recv_text(timeout=remaining)
            data = json.loads(raw)
            if data.get("method") == method and (
                session_id is None or data.get("sessionId") == session_id
            ):
                return data
            if "method" in data:
                self.events.append(data)

    def close(self) -> None:
        self._ws.close()


def classify_cdp_probe_error(exc: CDPError) -> str:
    msg_lower = (exc.message or "").lower()
    if exc.code == -32601 or "wasn't found" in msg_lower or "method not found" in msg_lower:
        return "method not found"
    return "exists"


class ProcessTracker:
    """Tracks only processes started by this script and kills them strictly by PID."""

    def __init__(self) -> None:
        self._entries: list[tuple[str, subprocess.Popen[Any], Any]] = []

    def start(self, label: str, cmd: list[str], log_path: Path) -> subprocess.Popen[Any]:
        log_file = open(log_path, "wb")
        kwargs: dict[str, Any] = {
            "stdout": log_file,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "posix":
            kwargs["start_new_session"] = True
        elif os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen(cmd, **kwargs)
        self._entries.append((label, proc, log_file))
        log(f"Started {label} (PID {proc.pid})")
        return proc

    def stop(self, proc: subprocess.Popen[Any]) -> None:
        if proc.poll() is None:
            pid = proc.pid
            try:
                if os.name == "posix":
                    os.killpg(pid, signal.SIGTERM)
                elif os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                    )
                else:
                    proc.terminate()
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    if os.name == "posix":
                        os.killpg(pid, signal.SIGKILL)
                    elif os.name == "nt":
                        subprocess.run(
                            ["taskkill", "/PID", str(pid), "/T", "/F"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=10,
                        )
                    else:
                        proc.kill()
                except ProcessLookupError:
                    pass
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        for idx, (label, p, log_file) in enumerate(self._entries):
            if p is proc:
                try:
                    log_file.close()
                except Exception:
                    pass
                break

    def stop_all(self) -> list[int]:
        killed_pids: list[int] = []
        for label, proc, log_file in reversed(self._entries):
            if proc.poll() is None:
                killed_pids.append(proc.pid)
                log(f"Cleaning up {label} (PID {proc.pid})")
            self.stop(proc)
        return killed_pids


def snapshot_diagnostic_reports(diag_dir: Path) -> dict[str, float]:
    snap: dict[str, float] = {}
    if not diag_dir.is_dir():
        return snap
    for p in diag_dir.rglob("*"):
        if p.is_file():
            try:
                rel = str(p.relative_to(diag_dir))
                snap[rel] = p.stat().st_mtime
            except OSError:
                pass
    return snap


def collect_new_crash_reports(
    diag_dir: Path,
    before: dict[str, float],
    start_time: float,
    dest_dir: Path,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    if not diag_dir.is_dir():
        return collected
    for p in diag_dir.rglob("*"):
        if not p.is_file():
            continue
        try:
            rel = str(p.relative_to(diag_dir))
            st = p.stat()
        except OSError:
            continue
        prev_mtime = before.get(rel)
        if prev_mtime is None or (st.st_mtime > prev_mtime and st.st_mtime >= start_time - 1.0):
            target = dest_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(p, target)
                collected.append({"file": rel, "bytes": st.st_size})
            except OSError as exc:
                collected.append({"file": rel, "error": str(exc)})
    return collected


def wait_for_json_version(
    port: int,
    proc: subprocess.Popen[Any],
    timeout: float = 45.0,
) -> tuple[dict[str, Any] | None, str | None, int]:
    url = f"http://127.0.0.1:{port}/json/version"
    start = time.monotonic()
    deadline = start + timeout
    last_err = "timed out waiting for /json/version"
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            return None, f"process exited early with code {rc}", int((time.monotonic() - start) * 1000)
        try:
            status, body = http_json(url, timeout=2.0)
            if status == 200 and isinstance(body, dict) and body.get("webSocketDebuggerUrl"):
                return body, None, int((time.monotonic() - start) * 1000)
            last_err = f"HTTP {status}: {body}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.25)
    return None, last_err, int((time.monotonic() - start) * 1000)


def attach_page_session(cdp: CDPClient) -> tuple[str, str]:
    targets_res = cdp.call("Target.getTargets", timeout=15.0)
    target_id = None
    for info in targets_res.get("targetInfos", []):
        if info.get("type") == "page":
            target_id = info.get("targetId")
            break
    if not target_id:
        created = cdp.call("Target.createTarget", {"url": "about:blank"}, timeout=15.0)
        target_id = created["targetId"]
    attached = cdp.call(
        "Target.attachToTarget",
        {"targetId": target_id, "flatten": True},
        timeout=15.0,
    )
    session_id = attached["sessionId"]
    cdp.call("Page.enable", session_id=session_id, timeout=15.0)
    cdp.call("Runtime.enable", session_id=session_id, timeout=15.0)
    return target_id, session_id


def navigate_and_wait(
    cdp: CDPClient,
    session_id: str,
    url: str,
    timeout: float = 25.0,
) -> dict[str, Any]:
    cdp.drain_events()
    nav = cdp.call("Page.navigate", {"url": url}, session_id=session_id, timeout=timeout)
    if nav.get("errorText"):
        raise RuntimeError(f"Page.navigate errorText: {nav['errorText']}")
    try:
        cdp.wait_for_event("Page.loadEventFired", session_id=session_id, timeout=timeout)
    except TimeoutError:
        # Check whether document is already complete before failing.
        ready = cdp.call(
            "Runtime.evaluate",
            {"expression": "document.readyState", "returnByValue": True},
            session_id=session_id,
            timeout=10.0,
        )
        state = ready.get("result", {}).get("value")
        if state != "complete":
            raise TimeoutError(f"Page.loadEventFired timed out (readyState={state!r})")
    return nav


def capture_cdp_screenshot(cdp: CDPClient, session_id: str, out_path: Path) -> int:
    res = cdp.call(
        "Page.captureScreenshot",
        {"format": "png"},
        session_id=session_id,
        timeout=30.0,
    )
    raw = base64.b64decode(res["data"])
    out_path.write_bytes(raw)
    return len(raw)


def run_cmd(cmd: list[str], cwd: Path | None = None, timeout: float = 120.0) -> tuple[int, str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, proc.stdout.strip()


def run_headless_checks(
    app_binary: Path,
    tracker: ProcessTracker,
    work_dir: Path,
    output_dir: Path,
    report: dict[str, Any],
) -> tuple[bool, bool]:
    """Returns (launch_ok, json_version_ok)."""
    headless: dict[str, Any] = {
        "launch": {"passed": False},
        "json_version": {"passed": False},
        "data_page": {"passed": False},
        "environment": {"passed": False},
        "example_com": {"passed": False},
        "custom_cdp": {"passed": False, "methods": {}},
    }
    report["checks"]["headless"] = headless

    port = pick_free_port()
    profile_dir = work_dir / "profile-headless"
    profile_dir.mkdir(parents=True, exist_ok=True)
    log_path = work_dir / "headless.log"

    cmd = [
        str(app_binary),
        "--headless=new",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
    ]
    try:
        proc = tracker.start("chromium-headless", cmd, log_path)
    except Exception as exc:
        headless["launch"] = {"passed": False, "error": str(exc)}
        return False, False

    cdp: CDPClient | None = None
    try:
        version_info, err, elapsed_ms = wait_for_json_version(port, proc, timeout=45.0)
        if version_info is None:
            headless["launch"] = {
                "passed": proc.poll() is None,
                "pid": proc.pid,
                "port": port,
                "elapsed_ms": elapsed_ms,
                "error": err,
                "stderr_tail": tail_file(log_path),
            }
            headless["json_version"] = {"passed": False, "error": err}
            return False, False

        headless["launch"] = {
            "passed": True,
            "pid": proc.pid,
            "port": port,
            "elapsed_ms": elapsed_ms,
        }
        headless["json_version"] = {
            "passed": True,
            "data": version_info,
        }
        log(f"Headless /json/version ready in {elapsed_ms} ms: {version_info.get('Browser')}")

        ws_url = version_info["webSocketDebuggerUrl"]
        cdp = CDPClient(ws_url, timeout=20.0)
        _, session_id = attach_page_session(cdp)

        # Load data:text/html page
        try:
            navigate_and_wait(cdp, session_id, DATA_PAGE_URL, timeout=20.0)
            title_res = cdp.call(
                "Runtime.evaluate",
                {"expression": "document.title", "returnByValue": True},
                session_id=session_id,
                timeout=10.0,
            )
            title = title_res.get("result", {}).get("value")
            headless["data_page"] = {
                "passed": title == DATA_PAGE_TITLE,
                "title": title,
            }
        except Exception as exc:
            headless["data_page"] = {"passed": False, "error": str(exc)}

        # Evaluate navigator/screen/WebGL
        try:
            env_res = cdp.call(
                "Runtime.evaluate",
                {
                    "expression": ENV_PROBE_JS,
                    "returnByValue": True,
                    "awaitPromise": True,
                },
                session_id=session_id,
                timeout=15.0,
            )
            if "exceptionDetails" in env_res:
                headless["environment"] = {
                    "passed": False,
                    "error": str(env_res["exceptionDetails"]),
                }
            else:
                env_val = env_res.get("result", {}).get("value")
                headless["environment"] = {"passed": isinstance(env_val, dict), "data": env_val}
        except Exception as exc:
            headless["environment"] = {"passed": False, "error": str(exc)}

        # Navigate to https://example.com + capture screenshot
        try:
            navigate_and_wait(cdp, session_id, "https://example.com", timeout=25.0)
            info_res = cdp.call(
                "Runtime.evaluate",
                {
                    "expression": "({title: document.title, href: location.href})",
                    "returnByValue": True,
                },
                session_id=session_id,
                timeout=10.0,
            )
            page_info = info_res.get("result", {}).get("value") or {}
            shot_path = output_dir / "headless-example.png"
            shot_bytes = capture_cdp_screenshot(cdp, session_id, shot_path)
            headless["example_com"] = {
                "passed": bool(page_info.get("title")) and shot_bytes > 0,
                "title": page_info.get("title"),
                "href": page_info.get("href"),
                "screenshot": shot_path.name,
                "screenshot_bytes": shot_bytes,
            }
        except Exception as exc:
            headless["example_com"] = {"passed": False, "error": str(exc)}

        # Custom Chromaphore DevTools methods
        all_exist = True
        for probe in CUSTOM_CDP_PROBES:
            method = probe["method"]
            target = probe["target"]
            sid = session_id if target == "page" else None
            entry: dict[str, Any] = {
                "patch": probe["patch"],
                "target": target,
                "params": probe["params"],
            }
            try:
                res = cdp.call(method, probe["params"], session_id=sid, timeout=15.0)
                entry["status"] = "exists"
                entry["passed"] = True
                entry["result_keys"] = sorted(res.keys()) if isinstance(res, dict) else []
            except CDPError as exc:
                status = classify_cdp_probe_error(exc)
                entry["status"] = status
                entry["passed"] = status == "exists"
                entry["error_code"] = exc.code
                entry["error_message"] = exc.message
                if status != "exists":
                    all_exist = False
            except Exception as exc:
                entry["status"] = "error"
                entry["passed"] = False
                entry["error"] = str(exc)
                all_exist = False
            headless["custom_cdp"]["methods"][method] = entry
        headless["custom_cdp"]["passed"] = all_exist

        return True, True
    except Exception as exc:
        headless["error"] = str(exc)
        return headless["launch"].get("passed", False), headless["json_version"].get("passed", False)
    finally:
        if cdp is not None:
            cdp.close()
        tracker.stop(proc)


def run_headed_checks(
    app_binary: Path,
    tracker: ProcessTracker,
    work_dir: Path,
    output_dir: Path,
    report: dict[str, Any],
) -> None:
    headed: dict[str, Any] = {
        "launch": {"passed": False},
        "json_version": {"passed": False},
        "data_page": {"passed": False},
        "page_screenshot": {"passed": False},
        "desktop_screenshot": {"passed": False},
    }
    report["checks"]["headed"] = headed

    port = pick_free_port()
    profile_dir = work_dir / "profile-headed"
    profile_dir.mkdir(parents=True, exist_ok=True)
    log_path = work_dir / "headed.log"

    cmd = [
        str(app_binary),
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
    ]
    try:
        proc = tracker.start("chromium-headed", cmd, log_path)
    except Exception as exc:
        headed["launch"] = {"passed": False, "error": str(exc)}
        return

    cdp: CDPClient | None = None
    try:
        version_info, err, elapsed_ms = wait_for_json_version(port, proc, timeout=30.0)
        if version_info is None:
            headed["launch"] = {
                "passed": proc.poll() is None,
                "pid": proc.pid,
                "port": port,
                "elapsed_ms": elapsed_ms,
                "error": err,
                "stderr_tail": tail_file(log_path),
            }
            headed["json_version"] = {"passed": False, "error": err}
            return

        headed["launch"] = {
            "passed": True,
            "pid": proc.pid,
            "port": port,
            "elapsed_ms": elapsed_ms,
        }
        headed["json_version"] = {"passed": True, "data": version_info}
        log(f"Headed /json/version ready in {elapsed_ms} ms")

        cdp = CDPClient(version_info["webSocketDebuggerUrl"], timeout=20.0)
        _, session_id = attach_page_session(cdp)

        try:
            navigate_and_wait(cdp, session_id, DATA_PAGE_URL, timeout=20.0)
            title_res = cdp.call(
                "Runtime.evaluate",
                {"expression": "document.title", "returnByValue": True},
                session_id=session_id,
                timeout=10.0,
            )
            title = title_res.get("result", {}).get("value")
            headed["data_page"] = {"passed": title == DATA_PAGE_TITLE, "title": title}
        except Exception as exc:
            headed["data_page"] = {"passed": False, "error": str(exc)}

        time.sleep(1.0)

        try:
            shot_path = output_dir / "headed-data.png"
            shot_bytes = capture_cdp_screenshot(cdp, session_id, shot_path)
            headed["page_screenshot"] = {
                "passed": shot_bytes > 0,
                "screenshot": shot_path.name,
                "bytes": shot_bytes,
            }
        except Exception as exc:
            headed["page_screenshot"] = {"passed": False, "error": str(exc)}

        try:
            desktop_path = output_dir / "desktop.png"
            rc, out = run_cmd(["screencapture", "-x", str(desktop_path)], timeout=20.0)
            size = desktop_path.stat().st_size if desktop_path.is_file() else 0
            headed["desktop_screenshot"] = {
                "passed": rc == 0 and size > 0,
                "returncode": rc,
                "screenshot": desktop_path.name if size > 0 else None,
                "bytes": size,
                "output": out,
            }
        except Exception as exc:
            headed["desktop_screenshot"] = {"passed": False, "error": str(exc)}
    except Exception as exc:
        headed["error"] = str(exc)
    finally:
        if cdp is not None:
            cdp.close()
        tracker.stop(proc)


def run_chromedriver_checks(
    chromedriver_bin: Path,
    app_binary: Path,
    tracker: ProcessTracker,
    work_dir: Path,
    report: dict[str, Any],
) -> None:
    cd: dict[str, Any] = {
        "passed": False,
        "status": {"passed": False},
        "session": {"passed": False},
        "title": None,
        "quit": {"passed": False},
    }
    report["checks"]["chromedriver"] = cd

    port = pick_free_port()
    profile_dir = work_dir / "profile-chromedriver"
    profile_dir.mkdir(parents=True, exist_ok=True)
    log_path = work_dir / "chromedriver.log"

    cmd = [str(chromedriver_bin), f"--port={port}"]
    try:
        proc = tracker.start("chromedriver", cmd, log_path)
    except Exception as exc:
        cd["error"] = str(exc)
        return

    session_id: str | None = None
    base_url = f"http://127.0.0.1:{port}"
    try:
        # Wait for /status
        deadline = time.monotonic() + 15.0
        ready = False
        last_err = "timed out waiting for chromedriver /status"
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                last_err = f"chromedriver exited early with code {proc.poll()}"
                break
            try:
                status, body = http_json(f"{base_url}/status", timeout=2.0)
                if status == 200 and isinstance(body, dict) and body.get("value", {}).get("ready"):
                    ready = True
                    cd["status"] = {"passed": True, "data": body.get("value")}
                    break
                last_err = f"HTTP {status}: {body}"
            except Exception as exc:
                last_err = str(exc)
            time.sleep(0.25)

        if not ready:
            cd["status"] = {
                "passed": False,
                "error": last_err,
                "stderr_tail": tail_file(log_path),
            }
            return

        payload = {
            "capabilities": {
                "alwaysMatch": {
                    "browserName": "chrome",
                    "goog:chromeOptions": {
                        "binary": str(app_binary),
                        "args": [
                            "--headless=new",
                            "--no-first-run",
                            f"--user-data-dir={profile_dir}",
                        ],
                    },
                }
            }
        }
        status, body = http_json(f"{base_url}/session", method="POST", payload=payload, timeout=45.0)
        val = body.get("value") if isinstance(body, dict) else None
        if status != 200 or not isinstance(val, dict) or not val.get("sessionId"):
            cd["session"] = {
                "passed": False,
                "http_status": status,
                "response": body,
                "stderr_tail": tail_file(log_path),
            }
            return

        session_id = str(val["sessionId"])
        cd["session"] = {
            "passed": True,
            "session_id": session_id,
            "browser_version": (val.get("capabilities") or {}).get("browserVersion"),
        }

        nav_status, nav_body = http_json(
            f"{base_url}/session/{session_id}/url",
            method="POST",
            payload={"url": DATA_PAGE_URL},
            timeout=20.0,
        )
        if nav_status != 200:
            cd["error"] = f"navigate failed: HTTP {nav_status} {nav_body}"
            return

        title_status, title_body = http_json(
            f"{base_url}/session/{session_id}/title",
            method="GET",
            timeout=15.0,
        )
        title = title_body.get("value") if isinstance(title_body, dict) else None
        cd["title"] = title
        cd["passed"] = title_status == 200 and title == DATA_PAGE_TITLE
    except Exception as exc:
        cd["error"] = str(exc)
    finally:
        if session_id is not None:
            try:
                q_status, _ = http_json(
                    f"{base_url}/session/{session_id}",
                    method="DELETE",
                    timeout=15.0,
                )
                cd["quit"] = {"passed": q_status == 200, "http_status": q_status}
            except Exception as exc:
                cd["quit"] = {"passed": False, "error": str(exc)}
        tracker.stop(proc)


def render_markdown(report: dict[str, Any]) -> str:
    meta = report.get("meta", {})
    checks = report.get("checks", {})
    pkg = checks.get("package", {})
    hl = checks.get("headless", {})
    hd = checks.get("headed", {})
    cd = checks.get("chromedriver", {})

    def badge(ok: bool | None) -> str:
        if ok is True:
            return "PASS"
        if ok is False:
            return "FAIL"
        return "SKIP"

    lines = [
        "# Chromaphore macOS Smoke Report",
        "",
        f"- **Run ID:** `{meta.get('run_id', '')}`",
        f"- **Artifact:** `{meta.get('artifact_name', '')}`",
        f"- **Timestamp (UTC):** `{meta.get('started_at', '')}`",
        f"- **Overall job status:** `{report.get('job_status', 'unknown')}`",
    ]
    plist = pkg.get("plist", {})
    if plist.get("bundle_id") or plist.get("version"):
        lines.append(
            f"- **App:** `{plist.get('bundle_id', '?')}` version `{plist.get('version', '?')}`"
        )
    if report.get("fatal_error"):
        lines.extend(["", f"> **Fatal error:** {report['fatal_error']}"])

    lines.extend([
        "",
        "## Checks",
        "",
        "| Check | Status | Details |",
        "| --- | --- | --- |",
    ])

    def add_row(name: str, ok: bool | None, detail: Any) -> None:
        safe = str(detail or "").replace("|", "\\|").replace("\n", " ")
        if len(safe) > 160:
            safe = safe[:157] + "..."
        lines.append(f"| {name} | {badge(ok)} | {safe} |")

    if pkg:
        add_row(
            "Package SHA256SUMS",
            pkg.get("sha256", {}).get("passed"),
            pkg.get("sha256", {}).get("output") or pkg.get("sha256", {}).get("error", ""),
        )
        add_row(
            "codesign --verify --deep --strict",
            pkg.get("codesign", {}).get("passed"),
            pkg.get("codesign", {}).get("output") or pkg.get("codesign", {}).get("error", ""),
        )

    if hl:
        add_row(
            "Headless launch",
            hl.get("launch", {}).get("passed"),
            f"{hl.get('launch', {}).get('elapsed_ms', '?')} ms"
            if hl.get("launch", {}).get("passed")
            else hl.get("launch", {}).get("error", ""),
        )
        jv = hl.get("json_version", {})
        add_row(
            "Headless /json/version",
            jv.get("passed"),
            (jv.get("data") or {}).get("Browser", "") if jv.get("passed") else jv.get("error", ""),
        )
        add_row(
            "Headless data: page",
            hl.get("data_page", {}).get("passed"),
            f"title={hl.get('data_page', {}).get('title')!r}"
            if hl.get("data_page", {}).get("passed")
            else hl.get("data_page", {}).get("error", ""),
        )
        ex = hl.get("example_com", {})
        add_row(
            "Headless example.com + screenshot",
            ex.get("passed"),
            f"title={ex.get('title')!r}, {ex.get('screenshot_bytes', 0)} bytes"
            if ex.get("passed")
            else ex.get("error", ""),
        )
        methods = hl.get("custom_cdp", {}).get("methods", {})
        for m_name, m_info in methods.items():
            add_row(
                f"CDP `{m_name}`",
                m_info.get("passed"),
                f"{m_info.get('status')} ({m_info.get('patch')})",
            )

    if hd:
        add_row(
            "Headed launch + /json/version",
            hd.get("json_version", {}).get("passed"),
            f"{hd.get('launch', {}).get('elapsed_ms', '?')} ms"
            if hd.get("json_version", {}).get("passed")
            else hd.get("json_version", {}).get("error", ""),
        )
        ps = hd.get("page_screenshot", {})
        add_row(
            "Headed Page.captureScreenshot",
            ps.get("passed"),
            f"{ps.get('screenshot')} ({ps.get('bytes', 0)} bytes)"
            if ps.get("passed")
            else ps.get("error", ""),
        )
        ds = hd.get("desktop_screenshot", {})
        add_row(
            "Headed screencapture -x",
            ds.get("passed"),
            f"{ds.get('screenshot')} ({ds.get('bytes', 0)} bytes)"
            if ds.get("passed")
            else ds.get("error") or ds.get("output", ""),
        )

    if cd:
        add_row(
            "chromedriver headless session",
            cd.get("passed"),
            f"title={cd.get('title')!r}, quit={cd.get('quit', {}).get('passed')}"
            if cd.get("passed")
            else cd.get("error")
            or cd.get("session", {}).get("response", "")
            or cd.get("status", {}).get("error", ""),
        )

    env_data = hl.get("environment", {}).get("data") if isinstance(hl, dict) else None
    if isinstance(env_data, dict):
        webgl = env_data.get("webgl") or {}
        scr = env_data.get("screen") or {}
        lines.extend([
            "",
            "## Headless Environment",
            "",
            f"- `userAgent`: `{env_data.get('userAgent')}`",
            f"- `platform`: `{env_data.get('platform')}`",
            f"- `userAgentData`: `{json.dumps(env_data.get('userAgentData'))}`",
            f"- `webdriver`: `{env_data.get('webdriver')}`",
            f"- `hardwareConcurrency`: `{env_data.get('hardwareConcurrency')}`",
            f"- `screen`: `{scr.get('width')}x{scr.get('height')}` (dpr `{env_data.get('devicePixelRatio')}`)",
            f"- `WebGL`: available=`{webgl.get('available')}`, "
            f"unmaskedVendor=`{webgl.get('unmaskedVendor')}`, "
            f"unmaskedRenderer=`{webgl.get('unmaskedRenderer')}`"
            + (f", reason=`{webgl.get('reason')}`" if webgl.get("reason") else ""),
        ])

    crashes = report.get("crash_reports", [])
    lines.extend(["", f"## Crash Reports ({len(crashes)})", ""])
    if crashes:
        for item in crashes:
            lines.append(f"- `{item.get('file')}` ({item.get('bytes', '?')} bytes)")
    else:
        lines.append("None created during the run.")

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke test packaged Chromaphore macOS arm64 artifact")
    parser.add_argument("--artifact-dir", default="", help="Directory with downloaded artifact files")
    parser.add_argument("--unpacked-dir", default="", help="Directory with already-unpacked browser .app")
    parser.add_argument("--output-dir", required=True, help="Directory for smoke report and screenshots")
    parser.add_argument("--run-id", default="", help="Source workflow run ID")
    parser.add_argument("--artifact-name", default="", help="Source artifact name")
    args = parser.parse_args()

    if not args.artifact_dir and not args.unpacked_dir:
        parser.error("Either --artifact-dir or --unpacked-dir is required.")

    artifact_dir = Path(args.artifact_dir).resolve() if args.artifact_dir else None
    pre_unpacked_dir = Path(args.unpacked_dir).resolve() if args.unpacked_dir else None
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    diag_dir = Path.home() / "Library" / "Logs" / "DiagnosticReports"
    diag_before = snapshot_diagnostic_reports(diag_dir)
    start_wall = time.time()

    report: dict[str, Any] = {
        "meta": {
            "run_id": args.run_id,
            "artifact_name": args.artifact_name,
            "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "platform": sys.platform,
        },
        "job_status": "failed",
        "fatal_error": None,
        "checks": {},
        "crash_reports": [],
    }

    tracker = ProcessTracker()
    work_dir = Path(tempfile.mkdtemp(prefix="chromaphore-smoke-"))
    exit_code = 1

    try:
        pkg: dict[str, Any] = {}
        report["checks"]["package"] = pkg

        if pre_unpacked_dir is not None:
            if not pre_unpacked_dir.is_dir():
                report["fatal_error"] = f"Unpacked directory does not exist: {pre_unpacked_dir}"
                log(f"ERROR: {report['fatal_error']}")
                return 1
            unpack_dir = pre_unpacked_dir
            pkg["unpacked_dir"] = str(unpack_dir)
            pkg["unpack"] = {"passed": True, "skipped": True}
        else:
            assert artifact_dir is not None
            if not artifact_dir.is_dir():
                report["fatal_error"] = f"Artifact directory does not exist: {artifact_dir}"
                log(f"ERROR: {report['fatal_error']}")
                return 1

            # Guard against encrypted series=all artifacts
            enc_files = sorted(artifact_dir.glob("*.enc"))
            if enc_files:
                names = ", ".join(p.name for p in enc_files)
                report["fatal_error"] = (
                    f"Encrypted artifact ({names}) is not supported by smoke.yml. "
                    "Use an unencrypted artifact built with series=public or series=none."
                )
                pkg["encrypted"] = {"passed": False, "files": [p.name for p in enc_files]}
                log(f"ERROR: {report['fatal_error']}")
                return 1

            archives = sorted(artifact_dir.glob("*.tar.xz"))
            if len(archives) != 1:
                report["fatal_error"] = (
                    f"Expected exactly one .tar.xz in {artifact_dir}, found {[p.name for p in archives]}"
                )
                log(f"ERROR: {report['fatal_error']}")
                return 1
            archive = archives[0]
            pkg["archive"] = archive.name

            # Verify SHA256SUMS.txt
            sums_file = artifact_dir / "SHA256SUMS.txt"
            if sums_file.is_file():
                rc, out = run_cmd(["shasum", "-a", "256", "-c", "SHA256SUMS.txt"], cwd=artifact_dir, timeout=120.0)
                pkg["sha256"] = {"passed": rc == 0, "returncode": rc, "output": out}
                log(f"SHA256SUMS.txt verify (rc={rc}): {out}")
            else:
                pkg["sha256"] = {"passed": False, "error": "SHA256SUMS.txt missing"}
                log("WARNING: SHA256SUMS.txt missing")

            # Unpack
            unpack_dir = work_dir / "unpacked"
            unpack_dir.mkdir(parents=True, exist_ok=True)
            log(f"Unpacking {archive.name}")
            rc, out = run_cmd(["tar", "-xf", str(archive), "-C", str(unpack_dir)], timeout=300.0)
            pkg["unpack"] = {"passed": rc == 0, "returncode": rc, "output": out}
            if rc != 0:
                report["fatal_error"] = f"Failed to unpack {archive.name}: {out}"
                log(f"ERROR: {report['fatal_error']}")
                return 1

        app_dir, app_err = find_mac_app_bundle(unpack_dir)
        chromedriver_bin = unpack_dir / "chromedriver"
        if app_err or app_dir is None:
            report["fatal_error"] = app_err or f"Missing browser .app in {unpack_dir}"
            log(f"ERROR: {report['fatal_error']}")
            return 1

        # Clear quarantine attributes
        xattr_targets = [str(app_dir)]
        if chromedriver_bin.is_file():
            xattr_targets.append(str(chromedriver_bin))
        x_rc, x_out = run_cmd(["xattr", "-cr", *xattr_targets], timeout=60.0)
        pkg["xattr"] = {"returncode": x_rc, "output": x_out}

        # codesign --verify --deep --strict on the browser .app
        cs_rc, cs_out = run_cmd(
            ["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(app_dir)],
            timeout=120.0,
        )
        pkg["codesign"] = {"passed": cs_rc == 0, "returncode": cs_rc, "output": cs_out}
        log(f"codesign app verify (rc={cs_rc}): {cs_out}")

        if chromedriver_bin.is_file():
            cd_cs_rc, cd_cs_out = run_cmd(
                ["codesign", "--verify", "--strict", "--verbose=2", str(chromedriver_bin)],
                timeout=60.0,
            )
            pkg["codesign_chromedriver"] = {
                "passed": cd_cs_rc == 0,
                "returncode": cd_cs_rc,
                "output": cd_cs_out,
            }

        # Info.plist metadata
        app_binary, plist_info, bin_err = read_mac_app_info(app_dir)
        pkg["plist"] = plist_info
        if plist_info.get("passed"):
            log(
                f"App Info.plist: CFBundleIdentifier={plist_info.get('bundle_id')}, "
                f"CFBundleShortVersionString={plist_info.get('version')}"
            )
        elif plist_info.get("error"):
            log(f"WARNING: failed to read Info.plist: {plist_info['error']}")

        if bin_err or app_binary is None:
            report["fatal_error"] = bin_err or f"App binary not found in {app_dir}"
            log(f"ERROR: {report['fatal_error']}")
            return 1

        # Step 2: Headless launch (fatal if launch or /json/version fails)
        log("Starting Step 2: Headless launch")
        hl_launch_ok, hl_version_ok = run_headless_checks(
            app_binary, tracker, work_dir, output_dir, report
        )

        # Step 3: Headed launch (non-fatal)
        log("Starting Step 3: Headed launch")
        run_headed_checks(app_binary, tracker, work_dir, output_dir, report)

        # Step 4: chromedriver (non-fatal)
        if chromedriver_bin.is_file():
            log("Starting Step 4: chromedriver")
            run_chromedriver_checks(chromedriver_bin, app_binary, tracker, work_dir, report)
        else:
            report["checks"]["chromedriver"] = {
                "passed": False,
                "error": "chromedriver binary missing from package",
            }

        if hl_launch_ok and hl_version_ok:
            report["job_status"] = "passed"
            exit_code = 0
        else:
            report["job_status"] = "failed"
            exit_code = 1
        return exit_code
    finally:
        tracker.stop_all()
        crash_dest = output_dir / "crash-reports"
        report["crash_reports"] = collect_new_crash_reports(
            diag_dir, diag_before, start_wall, crash_dest
        )
        report["meta"]["finished_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

        json_path = output_dir / "smoke-report.json"
        md_path = output_dir / "smoke-report.md"
        json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
        md_path.write_text(render_markdown(report), encoding="utf-8", newline="\n")
        log(f"Wrote {json_path} and {md_path} (exit_code={exit_code})")

        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
