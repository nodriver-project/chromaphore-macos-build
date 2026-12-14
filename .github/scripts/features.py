#!/usr/bin/env python3
"""Feature-level probe for Chromaphore macOS arm64 builds on GitHub macOS runners.

Reuses the dependency-free WebSocket/CDP client, process tracker, crash-report
collector, and helpers from smoke.py. Exercises Chromaphore's custom DevTools
commands and platform-identity surfaces in headless and headed modes against a
local HTTP server (plus https://example.com for HTTPS identity/EME checks).

Exit code is non-zero only if the artifact cannot be unpacked/used or if the
browser cannot be launched at all (neither headless nor headed).
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import datetime
import hashlib
import http.server
import json
import math
import mmap
import os
import plistlib
import select
import shutil
import socketserver
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
import zlib
from pathlib import Path
from typing import Any

# Reuse smoke.py's CDP client, launcher helpers, PID tracker, and crash collector.
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from smoke import (  # noqa: E402
    CDPClient,
    CDPError,
    ProcessTracker,
    attach_page_session,
    capture_cdp_screenshot,
    classify_cdp_probe_error,
    collect_new_crash_reports,
    log,
    navigate_and_wait,
    pick_free_port,
    run_cmd,
    snapshot_diagnostic_reports,
    tail_file,
    wait_for_json_version,
)


# ---------------------------------------------------------------------------
# Local test HTTP server
# ---------------------------------------------------------------------------

POINTER_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Pointer Test</title>
<style>
  html, body { margin: 0; padding: 0; height: 2400px; font-family: -apple-system, sans-serif; }
  #btn {
    position: absolute; left: 260px; top: 120px; width: 160px; height: 48px;
    background: #2563eb; color: #fff; border: none; border-radius: 6px; font-size: 15px;
  }
  #drag-src {
    position: absolute; left: 80px; top: 240px; width: 100px; height: 60px;
    background: #f59e0b; color: #111; display: flex; align-items: center; justify-content: center;
    user-select: none; cursor: grab;
  }
  #drag-dst {
    position: absolute; left: 320px; top: 240px; width: 140px; height: 80px;
    background: #e2e8f0; border: 2px dashed #475569;
    display: flex; align-items: center; justify-content: center;
  }
</style>
</head>
<body>
  <button id="btn">Click Me</button>
  <div id="drag-src" draggable="true">Drag Me</div>
  <div id="drag-dst">Drop Here</div>
  <script>
    window.__events = [];
    window.__dropped = false;
    window.__btnClicks = 0;
    function rec(e) {
      window.__events.push({
        type: e.type,
        isTrusted: !!e.isTrusted,
        clientX: e.clientX ?? null,
        clientY: e.clientY ?? null,
        screenX: e.screenX ?? null,
        screenY: e.screenY ?? null,
        button: e.button ?? null,
        deltaX: e.deltaX ?? null,
        deltaY: e.deltaY ?? null,
        targetId: e.target && e.target.id ? e.target.id : "",
        t: performance.now(),
      });
    }
    for (const ev of ['mousemove', 'mousedown', 'mouseup', 'click', 'wheel',
                      'dragstart', 'dragover', 'drop', 'dragend',
                      'pointerdown', 'pointermove', 'pointerup']) {
      window.addEventListener(ev, rec, { passive: ev !== 'dragover' && ev !== 'drop' });
    }
    document.getElementById('btn').addEventListener('click', () => { window.__btnClicks += 1; });
    const src = document.getElementById('drag-src');
    const dst = document.getElementById('drag-dst');
    src.addEventListener('dragstart', (e) => {
      try { e.dataTransfer.setData('text/plain', 'drag-payload'); } catch (_) {}
    });
    dst.addEventListener('dragover', (e) => { e.preventDefault(); });
    dst.addEventListener('drop', (e) => {
      e.preventDefault();
      window.__dropped = true;
      dst.textContent = 'Dropped!';
    });
  </script>
</body>
</html>
"""

TYPING_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Typing and Paste Test</title>
<style>
  body { font-family: -apple-system, sans-serif; margin: 32px; }
  input { display: block; margin: 12px 0; padding: 8px; width: 320px; font-size: 16px; }
</style>
</head>
<body>
  <input id="type-input-1" type="text" placeholder="Type here 1">
  <input id="type-input-2" type="text" placeholder="Type here 2">
  <input id="chord-input" type="text" placeholder="Chord here">
  <input id="paste-input" type="text" placeholder="Paste here">
  <input id="paste-chord-input" type="text" placeholder="Paste Cmd+V here">
  <script>
    window.__keyEvents = [];
    for (const ev of ['keydown', 'keyup', 'input', 'paste']) {
      window.addEventListener(ev, (e) => {
        let clip = null;
        if (ev === 'paste' && e.clipboardData) {
          try { clip = e.clipboardData.getData('text/plain'); } catch (_) {}
        }
        window.__keyEvents.push({
          type: e.type,
          isTrusted: !!e.isTrusted,
          key: e.key ?? null,
          code: e.code ?? null,
          ctrlKey: !!e.ctrlKey,
          metaKey: !!e.metaKey,
          shiftKey: !!e.shiftKey,
          altKey: !!e.altKey,
          clipboardText: clip,
          targetId: e.target && e.target.id ? e.target.id : "",
          t: performance.now(),
        });
      }, true);
    }
  </script>
</body>
</html>
"""

SNAPSHOT_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Snapshot Test</title>
<style>
  body { font-family: -apple-system, sans-serif; margin: 24px; }
  button, a, input { display: inline-block; margin: 8px; padding: 8px 12px; }
  iframe { display: block; margin-top: 16px; width: 360px; height: 120px; border: 1px solid #94a3b8; }
</style>
</head>
<body>
  <h1>Snapshot Test Page</h1>
  <button id="snap-btn">Action Button</button>
  <a id="snap-link" href="/fetch-target">Go Target</a>
  <input id="snap-input" type="text" placeholder="Snapshot input">
  <iframe id="snap-frame" src="/iframe-inner"></iframe>
</body>
</html>
"""

IFRAME_INNER_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Inner Frame</title></head>
<body style="font-family:-apple-system,sans-serif;margin:12px;">
  <p>Iframe content</p>
  <button id="inner-btn">Inner Button</button>
</body>
</html>
"""

RECORDING_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Recording Test</title></head>
<body>
  <div id="status">pending</div>
  <script src="/recording-script.js"></script>
</body>
</html>
"""

RECORDING_JS = """
fetch('/api/ping')
  .then(r => r.json())
  .then(d => { document.getElementById('status').textContent = d.msg || 'ok'; })
  .catch(err => { document.getElementById('status').textContent = 'err:' + err; });
"""

VIDEO_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Video Recording Test</title>
<style>
  body { margin: 24px; font-family: -apple-system, sans-serif; background: #0f172a; color: #f8fafc; }
  #box { width: 120px; height: 80px; background: #38bdf8; border-radius: 8px; margin-top: 16px; }
</style>
</head>
<body>
  <h1>Video Test <span id="tick">0</span></h1>
  <div id="box"></div>
  <script>
    let n = 0;
    const tick = document.getElementById('tick');
    const box = document.getElementById('box');
    setInterval(() => {
      n += 1;
      tick.textContent = String(n);
      box.style.transform = `translateX(${(n * 18) % 260}px)`;
      box.style.background = n % 2 === 0 ? '#38bdf8' : '#f472b6';
    }, 100);
  </script>
</body>
</html>
"""

FETCH_TARGET_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Agent Fetch Test Page</title></head>
<body>
  <main>
    <article>
      <h1>Agent Fetch Heading</h1>
      <p>This is a local article paragraph served to verify Browser.agentFetch extraction on macOS.</p>
      <p>Second paragraph with enough prose to give readability extraction clean structure.</p>
      <a href="/api/ping">API Ping Link</a>
    </article>
  </main>
</body>
</html>
"""

CURSOR_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Cursor Overlay Test</title></head>
<body style="margin:0;width:100vw;height:100vh;background:#f8fafc;"></body>
</html>
"""

CANVAS_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Canvas Text Test</title></head>
<body style="margin:24px;">
  <canvas id="c" width="420" height="120" style="border:1px solid #ccc;"></canvas>
  <script>
    const ctx = document.getElementById('c').getContext('2d');
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, 420, 120);
    ctx.fillStyle = '#111111';
    ctx.font = '24px sans-serif';
    ctx.fillText('Hello Chromaphore', 20, 64);
  </script>
</body>
</html>
"""

EXTRAS_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Extras Test</title></head>
<body>
  <h1>Extras Test Page</h1>
  <script>
    window.__printLog = [];
    window.addEventListener('beforeprint', () => window.__printLog.push('beforeprint'));
    window.addEventListener('afterprint', () => window.__printLog.push('afterprint'));
    window.__permStatus = null;
    window.__dialogResult = null;
  </script>
</body>
</html>
"""


class LocalTestHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, code: int, content_type: str, body: str | bytes) -> None:
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/pointer":
            self._send(200, "text/html; charset=utf-8", POINTER_HTML)
        elif path == "/typing":
            self._send(200, "text/html; charset=utf-8", TYPING_HTML)
        elif path == "/snapshot":
            self._send(200, "text/html; charset=utf-8", SNAPSHOT_HTML)
        elif path == "/iframe-inner":
            self._send(200, "text/html; charset=utf-8", IFRAME_INNER_HTML)
        elif path == "/recording":
            self._send(200, "text/html; charset=utf-8", RECORDING_HTML)
        elif path == "/recording-script.js":
            self._send(200, "application/javascript; charset=utf-8", RECORDING_JS)
        elif path == "/api/ping":
            self._send(200, "application/json; charset=utf-8", json.dumps({"ok": True, "msg": "pong"}))
        elif path == "/video":
            self._send(200, "text/html; charset=utf-8", VIDEO_HTML)
        elif path == "/fetch-target":
            self._send(200, "text/html; charset=utf-8", FETCH_TARGET_HTML)
        elif path == "/fetch-slow":
            time.sleep(2.0)
            self._send(200, "text/html; charset=utf-8", FETCH_TARGET_HTML)
        elif path == "/cursor":
            self._send(200, "text/html; charset=utf-8", CURSOR_HTML)
        elif path == "/canvas":
            self._send(200, "text/html; charset=utf-8", CANVAS_HTML)
        elif path == "/extras":
            self._send(200, "text/html; charset=utf-8", EXTRAS_HTML)
        else:
            self._send(404, "text/plain; charset=utf-8", f"Not found: {path}")


class ReusableThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_local_server() -> tuple[ReusableThreadingHTTPServer, str]:
    server = ReusableThreadingHTTPServer(("127.0.0.1", 0), LocalTestHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def eval_js(
    cdp: CDPClient,
    session_id: str,
    expression: str,
    *,
    await_promise: bool = False,
    user_gesture: bool = False,
    timeout: float = 15.0,
) -> Any:
    params: dict[str, Any] = {
        "expression": expression,
        "returnByValue": True,
    }
    if await_promise:
        params["awaitPromise"] = True
    if user_gesture:
        params["userGesture"] = True
    res = cdp.call("Runtime.evaluate", params, session_id=session_id, timeout=timeout)
    if "exceptionDetails" in res:
        raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
    return res.get("result", {}).get("value")


def classify_error_status(exc: Exception) -> str:
    if isinstance(exc, CDPError):
        if classify_cdp_probe_error(exc) == "method not found":
            return "not available"
        msg = (exc.message or "").lower()
        if "only available on windows and linux" in msg or "not supported on" in msg:
            return "not available"
    return "fails"


def count_macos_windows_for_pid(pid: int) -> dict[str, Any]:
    """Counts on-screen normal-layer macOS windows owned by `pid` using CoreGraphics via swift."""
    if sys.platform != "darwin":
        return {"available": False, "reason": "not macOS"}
    swift = shutil.which("swift")
    if not swift:
        return {"available": False, "reason": "swift not found"}
    code = (
        "import CoreGraphics\n"
        "import Foundation\n"
        f"let pid = {int(pid)}\n"
        "let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]\n"
        "let list = CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]] ?? []\n"
        "let matched = list.filter { ($0[kCGWindowOwnerPID as String] as? Int) == pid "
        "&& (($0[kCGWindowLayer as String] as? Int) ?? -1) == 0 }\n"
        "print(matched.count)\n"
    )
    try:
        rc, out = run_cmd([swift, "-e", code], timeout=20.0)
        if rc == 0 and out.strip().isdigit():
            return {"available": True, "count": int(out.strip())}
        return {"available": False, "returncode": rc, "output": out}
    except Exception as exc:
        return {"available": False, "error": str(exc)}


def make_result(
    feature: str,
    mode: str,
    status: str,
    summary: str,
    evidence: dict[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    return {
        "feature": feature,
        "mode": mode,
        "status": status,  # "works" | "fails" | "not available"
        "summary": summary,
        "evidence": evidence or {},
        "error": error,
    }


# ---------------------------------------------------------------------------
# Pointer tracking helpers (matching chromaphore-mcp/server/src/actions.ts)
# ---------------------------------------------------------------------------

def get_view_centre(cdp: CDPClient, session_id: str) -> dict[str, float]:
    metrics = cdp.call("Page.getLayoutMetrics", {}, session_id=session_id, timeout=10.0)
    vp = metrics.get("cssVisualViewport") or metrics.get("visualViewport") or {}
    w = float(vp.get("clientWidth") or 800)
    h = float(vp.get("clientHeight") or 600)
    return {"x": float(round(w / 2)), "y": float(round(h / 2))}


def call_with_pointer(
    cdp: CDPClient,
    session_id: str,
    method: str,
    params: dict[str, Any],
    pointer_state: dict[str, float | None],
    *,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Mirrors withPointer / pointerParams in actions.ts."""
    if pointer_state.get("x") is None or pointer_state.get("y") is None:
        centre = get_view_centre(cdp, session_id)
        pointer_state["x"] = centre["x"]
        pointer_state["y"] = centre["y"]

    def _send() -> dict[str, Any]:
        full = dict(params)
        full["pointerX"] = pointer_state["x"]
        full["pointerY"] = pointer_state["y"]
        return cdp.call(method, full, session_id=session_id, timeout=timeout)

    try:
        res = _send()
    except CDPError as exc:
        if "outside the page's view" not in (exc.message or ""):
            raise
        centre = get_view_centre(cdp, session_id)
        pointer_state["x"] = centre["x"]
        pointer_state["y"] = centre["y"]
        res = _send()

    if isinstance(res, dict):
        if res.get("x") is not None and res.get("y") is not None:
            pointer_state["x"] = float(res["x"])
            pointer_state["y"] = float(res["y"])
        elif res.get("pointerX") is not None and res.get("pointerY") is not None:
            pointer_state["x"] = float(res["pointerX"])
            pointer_state["y"] = float(res["pointerY"])
    return res


# ---------------------------------------------------------------------------
# Stdlib MP4 box parser (ISO/IEC 14496-12)
# ---------------------------------------------------------------------------

def _iter_mp4_boxes(data: bytes, start: int, end: int) -> list[tuple[str, int, int]]:
    boxes: list[tuple[str, int, int]] = []
    pos = start
    while pos + 8 <= end:
        size, raw_type = struct.unpack_from(">I4s", data, pos)
        hdr = 8
        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            break
        box_type = raw_type.decode("latin-1", errors="replace")
        boxes.append((box_type, pos + hdr, pos + size))
        pos += size
    return boxes


def parse_mp4_boxes(mp4_path: Path) -> dict[str, Any]:
    """Parses MP4 boxes with stdlib only: track count, video/audio codecs, dimensions, duration."""
    if not mp4_path.is_file():
        return {"parsed": False, "error": "file missing"}
    data = mp4_path.read_bytes()
    size = len(data)
    if size < 12:
        return {"parsed": False, "error": "file too small"}

    top_boxes = _iter_mp4_boxes(data, 0, size)
    top_types = [b[0] for b in top_boxes]
    ftyp_ok = any(b[0] == "ftyp" for b in top_boxes)

    moov_duration_sec: float | None = None
    moov_timescale: int | None = None
    tracks: list[dict[str, Any]] = []
    video_codec: str | None = None
    audio_codec: str | None = None
    video_width: int | None = None
    video_height: int | None = None

    for btype, bstart, bend in top_boxes:
        if btype != "moov":
            continue
        for mtype, mstart, mend in _iter_mp4_boxes(data, bstart, bend):
            if mtype == "mvhd" and mend - mstart >= 20:
                version = data[mstart]
                if version == 0 and mend - mstart >= 20:
                    timescale, duration = struct.unpack_from(">II", data, mstart + 12)
                    moov_timescale = timescale
                    if timescale > 0:
                        moov_duration_sec = round(duration / timescale, 3)
                elif version == 1 and mend - mstart >= 32:
                    timescale, duration = struct.unpack_from(">IQ", data, mstart + 20)
                    moov_timescale = timescale
                    if timescale > 0:
                        moov_duration_sec = round(duration / timescale, 3)
            elif mtype == "mvex":
                for xtype, xstart, xend in _iter_mp4_boxes(data, mstart, mend):
                    if xtype == "mehd" and xend - xstart >= 8 and (moov_duration_sec is None or moov_duration_sec == 0):
                        ver = data[xstart]
                        if ver == 0 and xend - xstart >= 8 and moov_timescale:
                            frag_dur = struct.unpack_from(">I", data, xstart + 4)[0]
                            moov_duration_sec = round(frag_dur / moov_timescale, 3)
                        elif ver == 1 and xend - xstart >= 12 and moov_timescale:
                            frag_dur = struct.unpack_from(">Q", data, xstart + 4)[0]
                            moov_duration_sec = round(frag_dur / moov_timescale, 3)
            elif mtype == "trak":
                track_info: dict[str, Any] = {
                    "handler": None,
                    "codec": None,
                    "width": None,
                    "height": None,
                    "duration_sec": None,
                }
                tkhd_w: int | None = None
                tkhd_h: int | None = None
                for ttype, tstart, tend in _iter_mp4_boxes(data, mstart, mend):
                    if ttype == "tkhd" and tend - tstart >= 84:
                        ver = data[tstart]
                        wh_off = tstart + (76 if ver == 0 else 88)
                        if wh_off + 8 <= tend:
                            w_fixed, h_fixed = struct.unpack_from(">II", data, wh_off)
                            tkhd_w = w_fixed >> 16
                            tkhd_h = h_fixed >> 16
                    elif ttype == "mdia":
                        for dtype, dstart, dend in _iter_mp4_boxes(data, tstart, tend):
                            if dtype == "mdhd" and dend - dstart >= 20:
                                ver = data[dstart]
                                if ver == 0 and dend - dstart >= 20:
                                    ts, dur = struct.unpack_from(">II", data, dstart + 12)
                                    if ts > 0:
                                        track_info["duration_sec"] = round(dur / ts, 3)
                                elif ver == 1 and dend - dstart >= 32:
                                    ts, dur = struct.unpack_from(">IQ", data, dstart + 20)
                                    if ts > 0:
                                        track_info["duration_sec"] = round(dur / ts, 3)
                            elif dtype == "hdlr" and dend - dstart >= 12:
                                track_info["handler"] = data[dstart + 8 : dstart + 12].decode("latin-1", errors="replace")
                            elif dtype == "minf":
                                for ftype, fstart, fend in _iter_mp4_boxes(data, dstart, dend):
                                    if ftype != "stbl":
                                        continue
                                    for stype, sstart, send in _iter_mp4_boxes(data, fstart, fend):
                                        if stype == "stsd" and send - sstart >= 16:
                                            entry_count = struct.unpack_from(">I", data, sstart + 4)[0]
                                            if entry_count >= 1:
                                                entry_start = sstart + 8
                                                entry_size, fourcc = struct.unpack_from(">I4s", data, entry_start)
                                                codec = fourcc.decode("latin-1", errors="replace")
                                                track_info["codec"] = codec
                                                if track_info["handler"] == "vide" and entry_start + 36 <= min(send, entry_start + entry_size):
                                                    vw, vh = struct.unpack_from(">HH", data, entry_start + 32)
                                                    if vw > 0 and vh > 0:
                                                        track_info["width"] = vw
                                                        track_info["height"] = vh
                if track_info["handler"] == "vide":
                    if track_info["width"] is None and tkhd_w:
                        track_info["width"] = tkhd_w
                    if track_info["height"] is None and tkhd_h:
                        track_info["height"] = tkhd_h
                    if video_codec is None and track_info["codec"]:
                        video_codec = track_info["codec"]
                    if video_width is None and track_info["width"]:
                        video_width = track_info["width"]
                    if video_height is None and track_info["height"]:
                        video_height = track_info["height"]
                elif track_info["handler"] == "soun":
                    if audio_codec is None and track_info["codec"]:
                        audio_codec = track_info["codec"]
                tracks.append(track_info)

    duration_sec = moov_duration_sec
    if (duration_sec is None or duration_sec == 0) and tracks:
        durs = [t["duration_sec"] for t in tracks if isinstance(t.get("duration_sec"), (int, float)) and t["duration_sec"] > 0]
        if durs:
            duration_sec = max(durs)

    return {
        "parsed": True,
        "ftyp_ok": ftyp_ok,
        "top_boxes": top_types,
        "track_count": len(tracks),
        "video_codec": video_codec,
        "width": video_width,
        "height": video_height,
        "audio_codec": audio_codec,
        "duration_sec": duration_sec,
        "tracks": tracks,
    }


# ---------------------------------------------------------------------------
# Stdlib PNG helpers (dimensions, pixel decode/diff, sips crop with fallback)
# ---------------------------------------------------------------------------

def read_png_dimensions(png_path: Path) -> tuple[int, int] | None:
    if not png_path.is_file():
        return None
    head = png_path.read_bytes()[:24]
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", head[16:24])
    return int(w), int(h)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png_pixels(png_path: Path) -> tuple[int, int, int, int, list[bytearray]] | None:
    """Decodes an 8-bit non-interlaced PNG into (width, height, color_type, bpp, rows)."""
    raw = png_path.read_bytes()
    if len(raw) < 33 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    idat_parts: list[bytes] = []
    while pos + 12 <= len(raw):
        length = struct.unpack_from(">I", raw, pos)[0]
        ctype = raw[pos + 4 : pos + 8]
        chunk_data = raw[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR" and len(chunk_data) >= 13:
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", chunk_data[:13])
        elif ctype == b"IDAT":
            idat_parts.append(chunk_data)
        elif ctype == b"IEND":
            break
    if width <= 0 or height <= 0 or bit_depth != 8 or interlace != 0:
        return None
    channels_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    bpp = channels_map.get(color_type)
    if bpp is None:
        return None
    stride = width * bpp
    try:
        inflated = zlib.decompress(b"".join(idat_parts))
    except Exception:
        return None
    if len(inflated) < height * (1 + stride):
        return None

    rows: list[bytearray] = []
    prev = bytearray(stride)
    idx = 0
    for _ in range(height):
        filt = inflated[idx]
        idx += 1
        src = inflated[idx : idx + stride]
        idx += stride
        cur = bytearray(stride)
        if filt == 0:
            cur[:] = src
        elif filt == 1:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                cur[i] = (src[i] + left) & 0xFF
        elif filt == 2:
            for i in range(stride):
                cur[i] = (src[i] + prev[i]) & 0xFF
        elif filt == 3:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                cur[i] = (src[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif filt == 4:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                up = prev[i]
                up_left = prev[i - bpp] if i >= bpp else 0
                cur[i] = (src[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            return None
        rows.append(cur)
        prev = cur
    return width, height, color_type, bpp, rows


def _png_chunk(ctype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)


def write_png_pixels(png_path: Path, width: int, height: int, color_type: int, rows: list[bytearray]) -> None:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    raw = bytearray()
    for row in rows:
        raw.append(0)  # filter type 0 (None)
        raw.extend(row)
    compressed = zlib.compress(bytes(raw), level=6)
    data = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", compressed) + _png_chunk(b"IEND", b"")
    png_path.write_bytes(data)


def crop_png_image(
    src_path: Path,
    dst_path: Path,
    crop_x: int,
    crop_y: int,
    crop_w: int,
    crop_h: int,
) -> dict[str, Any]:
    """Crops a PNG using macOS sips when available, falling back to pure-Python stdlib PNG cropping."""
    sips = shutil.which("sips")
    if sips:
        # sips takes --cropOffset <offsetY> <offsetX> --cropToHeightWidth <pixelsH> <pixelsW>
        rc, out = run_cmd(
            [
                sips,
                "--cropOffset",
                str(crop_y),
                str(crop_x),
                "--cropToHeightWidth",
                str(crop_h),
                str(crop_w),
                str(src_path),
                "--out",
                str(dst_path),
            ],
            timeout=20.0,
        )
        if rc == 0 and dst_path.is_file() and dst_path.stat().st_size > 0:
            dims = read_png_dimensions(dst_path)
            return {"ok": True, "tool": "sips", "dimensions": list(dims) if dims else None}
        sips_err = f"rc={rc}: {out}"
    else:
        sips_err = "sips not found"

    decoded = decode_png_pixels(src_path)
    if decoded is None:
        return {"ok": False, "tool": "stdlib", "error": f"sips failed ({sips_err}) and stdlib PNG decode failed"}
    w, h, color_type, bpp, rows = decoded
    x0 = max(0, min(w, crop_x))
    y0 = max(0, min(h, crop_y))
    x1 = max(x0, min(w, x0 + crop_w))
    y1 = max(y0, min(h, y0 + crop_h))
    cropped_rows = [bytearray(rows[y][x0 * bpp : x1 * bpp]) for y in range(y0, y1)]
    write_png_pixels(dst_path, x1 - x0, y1 - y0, color_type, cropped_rows)
    return {"ok": True, "tool": "stdlib", "dimensions": [x1 - x0, y1 - y0]}


def compare_png_files(path_a: Path, path_b: Path) -> dict[str, Any]:
    """Compares two PNGs at the pixel level (stdlib), falling back to SHA-256 if decode fails."""
    if not path_a.is_file() or not path_b.is_file():
        return {"ok": False, "changed": False, "method": "missing"}
    dec_a = decode_png_pixels(path_a)
    dec_b = decode_png_pixels(path_b)
    if dec_a is not None and dec_b is not None:
        wa, ha, _, bppa, rows_a = dec_a
        wb, hb, _, bppb, rows_b = dec_b
        if wa == wb and ha == hb and bppa == bppb:
            total = wa * ha
            diff_pixels = 0
            for y in range(ha):
                ra = rows_a[y]
                rb = rows_b[y]
                if ra == rb:
                    continue
                for x in range(0, wa * bppa, bppa):
                    if ra[x : x + bppa] != rb[x : x + bppa]:
                        diff_pixels += 1
            return {
                "ok": True,
                "changed": diff_pixels > 0,
                "diff_pixels": diff_pixels,
                "total_pixels": total,
                "dimensions": [wa, ha],
                "method": "pixels",
            }
    sha_a = hashlib.sha256(path_a.read_bytes()).hexdigest()
    sha_b = hashlib.sha256(path_b.read_bytes()).hexdigest()
    return {
        "ok": True,
        "changed": sha_a != sha_b,
        "sha_before": sha_a,
        "sha_after": sha_b,
        "method": "sha256",
    }


# ---------------------------------------------------------------------------
# Feature checks (1-12)
# ---------------------------------------------------------------------------

def _summarize_mouse_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    mm_events = [e for e in events if e.get("type") == "mousemove"]
    click_types = [e.get("type") for e in events if e.get("type") in ("mousedown", "mouseup", "click")]
    all_trusted = bool(events) and all(e.get("isTrusted") is True for e in events)
    screen_differs = any(
        (e.get("screenX") is not None and e.get("clientX") is not None and e["screenX"] != e["clientX"])
        or (e.get("screenY") is not None and e.get("clientY") is not None and e["screenY"] != e["clientY"])
        for e in events
    )
    sample_coords = None
    if mm_events:
        last_mm = mm_events[-1]
        sample_coords = {
            "clientX": last_mm.get("clientX"),
            "clientY": last_mm.get("clientY"),
            "screenX": last_mm.get("screenX"),
            "screenY": last_mm.get("screenY"),
        }
    elif events:
        last_ev = events[-1]
        sample_coords = {
            "clientX": last_ev.get("clientX"),
            "clientY": last_ev.get("clientY"),
            "screenX": last_ev.get("screenX"),
            "screenY": last_ev.get("screenY"),
        }
    return {
        "event_count": len(events),
        "mousemove_count": len(mm_events),
        "click_order": click_types,
        "all_trusted": all_trusted,
        "screen_differs_from_client": screen_differs,
        "sample_coords": sample_coords,
    }


def test_pointer_input(cdp: CDPClient, session_id: str, mode: str, base_url: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    pointer_state: dict[str, float | None] = {"x": None, "y": None}
    persona: dict[str, Any] = {}
    btn_rect: dict[str, Any] | None = None

    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/pointer", timeout=20.0)
        try:
            persona = cdp.call("Input.probeMovementPersona", {}, session_id=session_id, timeout=10.0)
        except Exception:
            persona = {}
        centre = get_view_centre(cdp, session_id)
        pointer_state["x"] = centre["x"]
        pointer_state["y"] = centre["y"]
        btn_rect = eval_js(
            cdp,
            session_id,
            "(() => { const r = document.getElementById('btn').getBoundingClientRect();"
            " return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()",
        )
    except Exception as exc:
        err_status = classify_error_status(exc)
        for feat in ("pointer_move_to", "pointer_remembers", "pointer_mouse_path", "pointer_drag", "pointer_scroll"):
            results.append(make_result(feat, mode, err_status, f"setup failed: {exc}", error=str(exc)))
        return results

    # 1. Input.moveTo with click (passing pointerX/pointerY starting from view centre)
    move_succeeded = False
    try:
        eval_js(cdp, session_id, "window.__events = []; window.__btnClicks = 0;")
        start_ptr = {"x": pointer_state["x"], "y": pointer_state["y"]}
        move_res = call_with_pointer(
            cdp,
            session_id,
            "Input.moveTo",
            {
                "x": btn_rect["x"],
                "y": btn_rect["y"],
                "end": {"action": "click", "button": "left", "clickCount": 1},
                "modifiers": 0,
            },
            pointer_state,
            timeout=20.0,
        )
        time.sleep(0.2)
        move_events = eval_js(cdp, session_id, "window.__events") or []
        btn_clicks = eval_js(cdp, session_id, "window.__btnClicks") or 0
        dom = _summarize_mouse_events(move_events)
        click_types = dom["click_order"]
        order_ok = (
            "mousedown" in click_types
            and "mouseup" in click_types
            and "click" in click_types
            and click_types.index("mousedown") < click_types.index("mouseup") <= click_types.index("click")
        )
        move_ok = (
            move_res.get("outcome") == "clicked"
            and dom["mousemove_count"] >= 3
            and order_ok
            and dom["all_trusted"]
            and btn_clicks >= 1
        )
        coords_ok = dom["screen_differs_from_client"] if mode == "headed" else True
        ok = move_ok and coords_ok
        move_succeeded = move_res.get("outcome") in ("clicked", "arrived")
        summary = (
            f"outcome={move_res.get('outcome')}, mm={dom['mousemove_count']}, clicks={btn_clicks}, "
            f"trusted={dom['all_trusted']}, screen!=client={dom['screen_differs_from_client']}, "
            f"end=({move_res.get('x')},{move_res.get('y')})"
        )
        results.append(
            make_result(
                "pointer_move_to",
                mode,
                "works" if ok else "fails",
                summary,
                evidence={
                    "persona_pollingRateHz": persona.get("pollingRateHz"),
                    "start_pointer": start_ptr,
                    "response": move_res,
                    "btn_clicks": btn_clicks,
                    "order_ok": order_ok,
                    **dom,
                },
                error=None if ok else (
                    "screenX/Y matched clientX/Y in headed mode"
                    if (move_ok and not coords_ok)
                    else f"outcome={move_res.get('outcome')}, mm={dom['mousemove_count']}, order_ok={order_ok}, btn_clicks={btn_clicks}"
                ),
            )
        )
    except Exception as exc:
        results.append(make_result("pointer_move_to", mode, classify_error_status(exc), str(exc), error=str(exc)))

    # 2. Browser remembers the pointer: call Input.moveTo WITHOUT pointerX/pointerY right after moveTo
    try:
        eval_js(cdp, session_id, "window.__events = [];")
        target_x = float(btn_rect["x"]) + 25.0
        target_y = float(btn_rect["y"]) + 25.0
        rem_res = cdp.call(
            "Input.moveTo",
            {"x": target_x, "y": target_y, "modifiers": 0},
            session_id=session_id,
            timeout=20.0,
        )
        if rem_res.get("x") is not None and rem_res.get("y") is not None:
            pointer_state["x"] = float(rem_res["x"])
            pointer_state["y"] = float(rem_res["y"])
        time.sleep(0.15)
        rem_events = eval_js(cdp, session_id, "window.__events") or []
        dom = _summarize_mouse_events(rem_events)
        ok = rem_res.get("outcome") == "arrived" and dom["all_trusted"]
        summary = (
            f"remembered=True, outcome={rem_res.get('outcome')}, mm={dom['mousemove_count']}, "
            f"end=({rem_res.get('x')},{rem_res.get('y')}), prior_moveTo_ok={move_succeeded}"
        )
        results.append(
            make_result(
                "pointer_remembers",
                mode,
                "works" if ok else "fails",
                summary,
                evidence={
                    "remembered": True,
                    "prior_moveTo_succeeded": move_succeeded,
                    "response": rem_res,
                    **dom,
                },
                error=None if ok else f"outcome={rem_res.get('outcome')}, trusted={dom['all_trusted']}",
            )
        )
    except Exception as exc:
        err_msg = str(exc)
        is_not_known = "where the pointer is is not known" in err_msg.lower()
        results.append(
            make_result(
                "pointer_remembers",
                mode,
                classify_error_status(exc),
                f"remembered=False ({'not known error' if is_not_known else err_msg})",
                evidence={
                    "remembered": False,
                    "prior_moveTo_succeeded": move_succeeded,
                    "is_not_known_error": is_not_known,
                    "error_code": exc.code if isinstance(exc, CDPError) else None,
                    "error_message": exc.message if isinstance(exc, CDPError) else err_msg,
                },
                error=err_msg,
            )
        )

    # 3. Input.dispatchMousePath (low-level batched path; does not take pointerX/pointerY)
    try:
        eval_js(cdp, session_id, "window.__events = [];")
        path_points = [{"x": 100 + i * 20, "y": 80 + i * 8} for i in range(6)]
        path_res = cdp.call(
            "Input.dispatchMousePath",
            {
                "path": path_points,
                "pollingRateHz": 250,
                "end": {"action": "click", "button": "left", "delayMs": 30, "holdMs": 30},
            },
            session_id=session_id,
            timeout=15.0,
        )
        pointer_state["x"] = float(path_points[-1]["x"])
        pointer_state["y"] = float(path_points[-1]["y"])
        time.sleep(0.15)
        path_events = eval_js(cdp, session_id, "window.__events") or []
        dom = _summarize_mouse_events(path_events)
        # Six points at 250 Hz span about 20 ms, so the page sees them coalesced into two or three
        # mousemove events (the released Windows and Linux builds give 3; headless Mac gives 2).
        ok = dom["mousemove_count"] >= 2 and dom["all_trusted"] and "click" in dom["click_order"]
        summary = (
            f"mm={dom['mousemove_count']}, clicks={dom['click_order']}, trusted={dom['all_trusted']}, "
            f"screen!=client={dom['screen_differs_from_client']}"
        )
        results.append(
            make_result(
                "pointer_mouse_path",
                mode,
                "works" if ok else "fails",
                summary,
                evidence={
                    "path_points": len(path_points),
                    "response": path_res,
                    **dom,
                },
                error=None if ok else f"mm={dom['mousemove_count']}, clicks={dom['click_order']}, trusted={dom['all_trusted']}",
            )
        )
    except Exception as exc:
        results.append(make_result("pointer_mouse_path", mode, classify_error_status(exc), str(exc), error=str(exc)))

    # 4. Input.performDrag (with pointerX/pointerY carried forward)
    try:
        drag_rects = eval_js(
            cdp,
            session_id,
            "(() => { const s = document.getElementById('drag-src').getBoundingClientRect();"
            " const d = document.getElementById('drag-dst').getBoundingClientRect();"
            " return { sx: s.left + s.width/2, sy: s.top + s.height/2,"
            " dx: d.left + d.width/2, dy: d.top + d.height/2 }; })()",
        )
        eval_js(cdp, session_id, "window.__events = []; window.__dropped = false;")
        start_ptr = {"x": pointer_state["x"], "y": pointer_state["y"]}
        drag_res = call_with_pointer(
            cdp,
            session_id,
            "Input.performDrag",
            {
                "grabX": drag_rects["sx"],
                "grabY": drag_rects["sy"],
                "pointX": drag_rects["dx"],
                "pointY": drag_rects["dy"],
                "modifiers": 0,
                "timeoutMs": 15000,
            },
            pointer_state,
            timeout=20.0,
        )
        time.sleep(0.15)
        drag_events = eval_js(cdp, session_id, "window.__events") or []
        dropped = bool(eval_js(cdp, session_id, "window.__dropped"))
        drag_event_types = sorted({str(e.get("type")) for e in drag_events})
        dom = _summarize_mouse_events(drag_events)
        drag_ok = drag_res.get("outcome") in ("dropped", "released") and dom["all_trusted"]
        summary = (
            f"outcome={drag_res.get('outcome')}/{drag_res.get('kind')}, dropped={dropped}, "
            f"mm={dom['mousemove_count']}, trusted={dom['all_trusted']}, events={drag_event_types}"
        )
        results.append(
            make_result(
                "pointer_drag",
                mode,
                "works" if drag_ok else "fails",
                summary,
                evidence={
                    "start_pointer": start_ptr,
                    "response": drag_res,
                    "dropped": dropped,
                    "drag_event_types": drag_event_types,
                    **dom,
                },
                error=None if drag_ok else f"outcome={drag_res.get('outcome')}, reason={drag_res.get('reason')}, dropped={dropped}",
            )
        )
    except Exception as exc:
        results.append(make_result("pointer_drag", mode, classify_error_status(exc), str(exc), error=str(exc)))

    # 5. Input.scrollBy (with pointerX/pointerY carried forward)
    try:
        eval_js(cdp, session_id, "window.__events = []; window.scrollTo(0, 0);")
        start_ptr = {"x": pointer_state["x"], "y": pointer_state["y"]}
        scroll_res = call_with_pointer(
            cdp,
            session_id,
            "Input.scrollBy",
            {"direction": "down", "amount": 400, "pace": "read", "timeoutMs": 15000},
            pointer_state,
            timeout=20.0,
        )
        time.sleep(0.2)
        scroll_events = eval_js(cdp, session_id, "window.__events") or []
        wheel_events = [e for e in scroll_events if e.get("type") == "wheel"]
        scroll_y = eval_js(cdp, session_id, "window.scrollY") or 0
        wheels_trusted = bool(wheel_events) and all(e.get("isTrusted") is True for e in wheel_events)
        scroll_ok = scroll_res.get("outcome") == "scrolled" and len(wheel_events) > 0 and wheels_trusted and scroll_y > 0
        summary = (
            f"outcome={scroll_res.get('outcome')}, notches={scroll_res.get('notches')}, "
            f"wheels={len(wheel_events)}, trusted={wheels_trusted}, scrollY={scroll_y}"
        )
        results.append(
            make_result(
                "pointer_scroll",
                mode,
                "works" if scroll_ok else "fails",
                summary,
                evidence={
                    "start_pointer": start_ptr,
                    "response": scroll_res,
                    "wheel_events": len(wheel_events),
                    "all_trusted": wheels_trusted,
                    "scrollY": scroll_y,
                    "sample_wheel": wheel_events[0] if wheel_events else None,
                },
                error=None if scroll_ok else f"outcome={scroll_res.get('outcome')}, wheels={len(wheel_events)}, scrollY={scroll_y}",
            )
        )
    except Exception as exc:
        results.append(make_result("pointer_scroll", mode, classify_error_status(exc), str(exc), error=str(exc)))

    return results


def _first_three_keys_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Returns all key/input DOM events with timestamps covering the first three keyups."""
    if not events:
        return []
    t0 = events[0].get("t") or 0.0
    out: list[dict[str, Any]] = []
    keyups_seen = 0
    for ev in events:
        t = ev.get("t")
        out.append({
            "type": ev.get("type"),
            "key": ev.get("key"),
            "code": ev.get("code"),
            "shiftKey": ev.get("shiftKey"),
            "isTrusted": ev.get("isTrusted"),
            "targetId": ev.get("targetId"),
            "t_ms": round(float(t), 2) if t is not None else None,
            "dt_ms": round(float(t) - float(t0), 2) if t is not None else None,
        })
        if ev.get("type") == "keyup":
            keyups_seen += 1
            if keyups_seen >= 3:
                break
        if len(out) >= 18:
            break
    return out


def test_typing(cdp: CDPClient, session_id: str, mode: str, base_url: str) -> dict[str, Any]:
    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/typing", timeout=20.0)
        pointer_state: dict[str, float | None] = {"x": None, "y": None}
        centre = get_view_centre(cdp, session_id)
        pointer_state["x"] = centre["x"]
        pointer_state["y"] = centre["y"]

        target_text = "Hello Mac 123"
        runs: list[dict[str, Any]] = []

        for run_idx, input_id in enumerate(("type-input-1", "type-input-2"), start=1):
            rect = eval_js(
                cdp,
                session_id,
                f"(() => {{ const r = document.getElementById({json.dumps(input_id)}).getBoundingClientRect();"
                " return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()",
            )
            click_res = call_with_pointer(
                cdp,
                session_id,
                "Input.moveTo",
                {
                    "x": rect["x"],
                    "y": rect["y"],
                    "end": {"action": "click", "button": "left", "clickCount": 1},
                    "modifiers": 0,
                },
                pointer_state,
                timeout=20.0,
            )
            focused = cdp.call("Input.readFocusedField", {}, session_id=session_id, timeout=10.0)
            field = (focused.get("field") or {}) if isinstance(focused, dict) else {}
            expect_field: dict[str, Any] | None = None
            if field.get("kind") != "none" and field.get("backendNodeId") is not None and field.get("frameId"):
                expect_field = {
                    "backendNodeId": field["backendNodeId"],
                    "frameId": field["frameId"],
                }

            eval_js(cdp, session_id, "window.__keyEvents = [];")
            ks_params: dict[str, Any] = {
                "text": target_text,
                "keystrokeDelayMin": 60,
                "keystrokeDelayMax": 260,
                "speedMultiplier": 1.5,
                "thinkingPauseProbability": 0.02,
                "thinkingPauseMin": 300,
                "thinkingPauseMax": 800,
                "typoProbability": 0,
                "typosAllowed": False,
                "readBack": True,
                "timeline": True,
            }
            if expect_field is not None:
                ks_params["stopWhenFocusLeaves"] = True
                ks_params["expectField"] = expect_field

            t0 = time.monotonic()
            res = cdp.call("Input.dispatchKeystrokes", ks_params, session_id=session_id, timeout=25.0)
            elapsed_ms = int((time.monotonic() - t0) * 1000)

            val = eval_js(cdp, session_id, f"document.getElementById({json.dumps(input_id)}).value")
            events = eval_js(cdp, session_id, "window.__keyEvents") or []
            downs = [e for e in events if e.get("type") == "keydown"]
            ups = [e for e in events if e.get("type") == "keyup"]
            codes = [e.get("code") for e in downs if e.get("code")]
            all_trusted = bool(downs) and all(e.get("isTrusted") is True for e in downs + ups)
            deltas = [downs[i + 1]["t"] - downs[i]["t"] for i in range(len(downs) - 1)]
            nonzero_deltas = sum(1 for d in deltas if d > 0.5)
            avg_delta = round(sum(deltas) / len(deltas), 1) if deltas else 0.0

            run_ok = (
                click_res.get("outcome") == "clicked"
                and expect_field is not None
                and val == target_text
                and len(downs) >= len(target_text)
                and len(ups) >= len(target_text)
                and all_trusted
                and nonzero_deltas > 0
                and "KeyH" in codes
                and "Digit1" in codes
            )
            runs.append({
                "run": run_idx,
                "input_id": input_id,
                "ok": run_ok,
                "click_outcome": click_res.get("outcome"),
                "readFocusedField": focused,
                "expectField": expect_field,
                "dispatchKeystrokes_durationMs": res.get("durationMs"),
                "stopped": res.get("stopped"),
                "fieldBefore": res.get("fieldBefore"),
                "fieldAfter": res.get("fieldAfter"),
                "value": val,
                "match": val == target_text,
                "keydown_count": len(downs),
                "keyup_count": len(ups),
                "sample_codes": codes[:10],
                "all_trusted": all_trusted,
                "avg_keydown_delta_ms": avg_delta,
                "nonzero_deltas": nonzero_deltas,
                "elapsed_ms": elapsed_ms,
                "first_three_keys_events": _first_three_keys_events(events),
                "timeline_first_events": (res.get("timeline") or [])[:10],
            })

        # Also exercise Input.dispatchKeyChord (Shift+a -> 'A')
        chord_rect = eval_js(
            cdp,
            session_id,
            "(() => { const r = document.getElementById('chord-input').getBoundingClientRect();"
            " return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()",
        )
        call_with_pointer(
            cdp,
            session_id,
            "Input.moveTo",
            {
                "x": chord_rect["x"],
                "y": chord_rect["y"],
                "end": {"action": "click", "button": "left", "clickCount": 1},
                "modifiers": 0,
            },
            pointer_state,
            timeout=20.0,
        )
        eval_js(cdp, session_id, "window.__keyEvents = [];")
        chord_res = cdp.call(
            "Input.dispatchKeyChord",
            {"modifiers": 8, "key": "a"},
            session_id=session_id,
            timeout=10.0,
        )
        chord_val = eval_js(cdp, session_id, "document.getElementById('chord-input').value")

        ok = all(r["ok"] for r in runs)
        r1, r2 = runs[0], runs[1]
        summary = (
            f"run1={r1['value']!r} ({r1['keydown_count']}d/{r1['keyup_count']}u, ok={r1['ok']}); "
            f"run2={r2['value']!r} ({r2['keydown_count']}d/{r2['keyup_count']}u, ok={r2['ok']}); "
            f"chord={chord_val!r}"
        )
        return make_result(
            "typing",
            mode,
            "works" if ok else "fails",
            summary,
            evidence={
                "runs": runs,
                "chord_value": chord_val,
                "chord_outcome": (chord_res.get("actionOutcome") or {}).get("handled"),
            },
            error=None if ok else "; ".join(
                f"run{r['run']}: value={r['value']!r} downs={r['keydown_count']} ups={r['keyup_count']}"
                for r in runs
                if not r["ok"]
            ),
        )
    except Exception as exc:
        return make_result("typing", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_paste(cdp: CDPClient, session_id: str, mode: str, base_url: str) -> dict[str, Any]:
    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/typing", timeout=20.0)
        eval_js(cdp, session_id, "document.getElementById('paste-input').focus(); window.__keyEvents = [];")
        payload = "Pasted on macOS!"
        res = cdp.call(
            "Input.dispatchPaste",
            {"text": payload, "readBack": True},
            session_id=session_id,
            timeout=15.0,
        )
        time.sleep(0.15)
        val = eval_js(cdp, session_id, "document.getElementById('paste-input').value")
        events = eval_js(cdp, session_id, "window.__keyEvents") or []
        paste_evs = [e for e in events if e.get("type") == "paste"]
        key_downs = [
            {
                "key": e.get("key"),
                "code": e.get("code"),
                "ctrlKey": e.get("ctrlKey"),
                "metaKey": e.get("metaKey"),
            }
            for e in events
            if e.get("type") == "keydown"
        ]
        saw_ctrl = any(k.get("ctrlKey") for k in key_downs)
        saw_meta = any(k.get("metaKey") for k in key_downs)
        mod_ok = (saw_meta and not saw_ctrl) if sys.platform == "darwin" else True
        ok = val == payload and bool(paste_evs) and all(e.get("isTrusted") for e in paste_evs) and mod_ok
        summary = (
            f"arrived={val == payload} (value={val!r}), pasteEvents={len(paste_evs)}, "
            f"ctrlKey={saw_ctrl}, metaKey={saw_meta}"
        )
        return make_result(
            "paste",
            mode,
            "works" if ok else "fails",
            summary,
            evidence={
                "expected": payload,
                "value": val,
                "paste_events": len(paste_evs),
                "keydowns": key_downs,
                "saw_ctrlKey": saw_ctrl,
                "saw_metaKey": saw_meta,
                "fieldAfter": res.get("fieldAfter"),
            },
            error=None if ok else f"Text did not arrive via dispatchPaste (ctrlKey={saw_ctrl}, metaKey={saw_meta})",
        )
    except Exception as exc:
        return make_result("paste", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_paste_cmd_v(cdp: CDPClient, session_id: str, mode: str, base_url: str) -> dict[str, Any]:
    """Sets the private clipboard via writeClipboard and sends Cmd+V via dispatchKeyChord (modifiers=4, key='v')."""
    if sys.platform != "darwin":
        return make_result(
            "paste_cmd_v",
            mode,
            "not available",
            "not checked on this platform (Cmd+V is macOS-only)",
            evidence={"platform": sys.platform, "skipped": True},
        )
    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/typing", timeout=20.0)
        pointer_state: dict[str, float | None] = {"x": None, "y": None}
        centre = get_view_centre(cdp, session_id)
        pointer_state["x"] = centre["x"]
        pointer_state["y"] = centre["y"]
        rect = eval_js(
            cdp,
            session_id,
            "(() => { const r = document.getElementById('paste-chord-input').getBoundingClientRect();"
            " return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()",
        )
        call_with_pointer(
            cdp,
            session_id,
            "Input.moveTo",
            {
                "x": rect["x"],
                "y": rect["y"],
                "end": {"action": "click", "button": "left", "clickCount": 1},
                "modifiers": 0,
            },
            pointer_state,
            timeout=20.0,
        )
        focused = cdp.call("Input.readFocusedField", {}, session_id=session_id, timeout=10.0)
        eval_js(cdp, session_id, "window.__keyEvents = [];")

        payload = "Pasted via Cmd+V on macOS!"
        write_res = cdp.call("Input.writeClipboard", {"text": payload}, session_id=session_id, timeout=10.0)
        # Input.pdl dispatchKeyChord: Alt=1, Ctrl=2, Meta/Command=4, Shift=8.
        chord_res = cdp.call(
            "Input.dispatchKeyChord",
            {"modifiers": 4, "key": "v"},
            session_id=session_id,
            timeout=15.0,
        )
        time.sleep(0.15)
        val = eval_js(cdp, session_id, "document.getElementById('paste-chord-input').value")
        events = eval_js(cdp, session_id, "window.__keyEvents") or []
        paste_evs = [e for e in events if e.get("type") == "paste"]
        key_downs = [
            {
                "key": e.get("key"),
                "code": e.get("code"),
                "ctrlKey": e.get("ctrlKey"),
                "metaKey": e.get("metaKey"),
            }
            for e in events
            if e.get("type") == "keydown"
        ]
        saw_ctrl = any(k.get("ctrlKey") for k in key_downs)
        saw_meta = any(k.get("metaKey") for k in key_downs)
        field_after = cdp.call("Input.readFocusedField", {}, session_id=session_id, timeout=10.0)
        ok = val == payload and bool(paste_evs) and all(e.get("isTrusted") for e in paste_evs)
        summary = (
            f"arrived={val == payload} (value={val!r}), pasteEvents={len(paste_evs)}, "
            f"ctrlKey={saw_ctrl}, metaKey={saw_meta}"
        )
        return make_result(
            "paste_cmd_v",
            mode,
            "works" if ok else "fails",
            summary,
            evidence={
                "expected": payload,
                "value": val,
                "writeClipboard": write_res,
                "dispatchKeyChord": chord_res,
                "readFocusedField_before": focused,
                "readFocusedField_after": field_after,
                "paste_events": len(paste_evs),
                "keydowns": key_downs,
                "saw_ctrlKey": saw_ctrl,
                "saw_metaKey": saw_meta,
            },
            error=None if ok else f"Text did not arrive via writeClipboard + Cmd+V (ctrlKey={saw_ctrl}, metaKey={saw_meta})",
        )
    except Exception as exc:
        return make_result("paste_cmd_v", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_agent_snapshot(
    cdp: CDPClient,
    session_id: str,
    mode: str,
    base_url: str,
    output_dir: Path,
) -> dict[str, Any]:
    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/snapshot", timeout=20.0)
        time.sleep(0.3)
        snap = cdp.call(
            "Page.captureAgentSnapshot",
            {
                "includeScreenshot": True,
                "format": "png",
                "offscreenMode": "summary",
                "scope": "on",
            },
            session_id=session_id,
            timeout=25.0,
        )
        elements = snap.get("elements") or []
        tags = {str(el.get("tag", "")).lower() for el in elements}
        names = [str(el.get("name") or "") for el in elements]

        has_button = any(el.get("tag") == "button" and "Action Button" in str(el.get("name") or "") for el in elements)
        has_link = any(el.get("tag") == "a" and "Go Target" in str(el.get("name") or "") for el in elements)
        has_input = any(el.get("tag") == "input" for el in elements)
        has_iframe_content = any(
            (el.get("tag") == "button" and "Inner Button" in str(el.get("name") or ""))
            or el.get("tag") == "iframe"
            for el in elements
        )

        shot_b64 = snap.get("screenshot")
        shot_bytes = 0
        shot_file = None
        png_magic_ok = False
        if shot_b64:
            raw = base64.b64decode(shot_b64)
            shot_bytes = len(raw)
            png_magic_ok = raw[:8] == b"\x89PNG\r\n\x1a\n"
            shot_path = output_dir / f"snapshot-{mode}.png"
            shot_path.write_bytes(raw)
            shot_file = shot_path.name

        # Exercise Page.resolveAgentNode and Page.agentNodesAlive on first button
        resolved = None
        alive = None
        btn_el = next((el for el in elements if el.get("tag") == "button"), None)
        if btn_el and btn_el.get("agentNodeId") is not None:
            nid = btn_el["agentNodeId"]
            resolved = cdp.call("Page.resolveAgentNode", {"agentNodeId": nid}, session_id=session_id, timeout=10.0)
            alive = cdp.call("Page.agentNodesAlive", {"agentNodeIds": [nid]}, session_id=session_id, timeout=10.0)

        ok = has_button and has_link and has_input and has_iframe_content and png_magic_ok and shot_bytes > 0
        summary = (
            f"{len(elements)} elements (btn={has_button}, link={has_link}, input={has_input}, "
            f"iframe={has_iframe_content}); screenshot={shot_bytes}B (png={png_magic_ok})"
        )
        return make_result(
            "agent_snapshot",
            mode,
            "works" if ok else "fails",
            summary,
            evidence={
                "element_count": len(elements),
                "tags": sorted(tags),
                "names": names[:15],
                "has_button": has_button,
                "has_link": has_link,
                "has_input": has_input,
                "has_iframe_content": has_iframe_content,
                "screenshot_file": shot_file,
                "screenshot_bytes": shot_bytes,
                "png_magic_ok": png_magic_ok,
                "unansweredFrames": snap.get("unansweredFrames"),
                "resolveAgentNode": resolved,
                "agentNodesAlive": alive,
            },
            error=None if ok else summary,
        )
    except Exception as exc:
        return make_result("agent_snapshot", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_recording(
    cdp: CDPClient,
    session_id: str,
    mode: str,
    base_url: str,
    work_dir: Path,
) -> dict[str, Any]:
    rec_id: str | None = None
    try:
        rec_dir = work_dir / f"recording-{mode}"
        start_res = cdp.call(
            "Browser.startRecording",
            {"level": "full", "path": str(rec_dir), "minutes": 5},
            session_id=None,
            timeout=15.0,
        )
        rec_id = start_res.get("recordingId")

        navigate_and_wait(cdp, session_id, f"{base_url}/recording", timeout=20.0)
        # Wait up to 5s for /api/ping fetch to complete
        deadline = time.monotonic() + 5.0
        status_text = ""
        while time.monotonic() < deadline:
            status_text = str(eval_js(cdp, session_id, "document.getElementById('status')?.textContent || ''") or "")
            if status_text == "pong":
                break
            time.sleep(0.1)

        mid_status = cdp.call("Browser.recordingStatus", {}, session_id=None, timeout=10.0)
        stop_res = cdp.call(
            "Browser.stopRecording",
            {"recordingId": rec_id},
            session_id=None,
            timeout=30.0,
        )
        rec_id = None

        har_path = Path(stop_res.get("path") or rec_dir) / "recording.har"
        req_path = Path(stop_res.get("path") or rec_dir) / "requests.txt"
        entries = stop_res.get("entries") or 0
        scripts = stop_res.get("scripts") or 0
        ok = entries > 0 and har_path.is_file() and har_path.stat().st_size > 0
        summary = (
            f"entries={entries}, scripts={scripts}, bytes={stop_res.get('bytes', 0)}, "
            f"har={har_path.stat().st_size if har_path.is_file() else 0}B"
        )
        return make_result(
            "recording",
            mode,
            "works" if ok else "fails",
            summary,
            evidence={
                "start": start_res,
                "mid_status": mid_status,
                "stop": stop_res,
                "fetch_status_text": status_text,
                "har_exists": har_path.is_file(),
                "requests_txt_exists": req_path.is_file(),
            },
            error=None if ok else f"entries={entries}, har_exists={har_path.is_file()}",
        )
    except Exception as exc:
        if rec_id:
            try:
                cdp.call("Browser.stopRecording", {"recordingId": rec_id}, session_id=None, timeout=10.0)
            except Exception:
                pass
        return make_result("recording", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_video_recording(
    cdp: CDPClient,
    target_id: str,
    session_id: str,
    mode: str,
    base_url: str,
    output_dir: Path,
) -> dict[str, Any]:
    vid_id: str | None = None
    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/video", timeout=20.0)
        mp4_path = output_dir / f"video-{mode}.mp4"
        start_res = cdp.call(
            "Browser.startVideoRecording",
            {
                "targetId": target_id,
                "path": str(mp4_path),
                "fps": 15,
                "width": 640,
                "height": 360,
            },
            session_id=None,
            timeout=25.0,
        )
        vid_id = start_res.get("recordingId")
        t_start = time.monotonic()

        mark_res = cdp.call(
            "Browser.markVideoRecording",
            {"recordingId": vid_id, "event": json.dumps({"step": "mid-activity"})},
            session_id=None,
            timeout=10.0,
        )
        try:
            cdp.call(
                "Input.moveTo",
                {"x": 200, "y": 150, "pointerX": 40, "pointerY": 40, "end": {"action": "click"}},
                session_id=session_id,
                timeout=10.0,
            )
        except Exception:
            pass
        remaining = 3.2 - (time.monotonic() - t_start)
        if remaining > 0:
            time.sleep(remaining)

        mid_status = cdp.call("Browser.videoRecordingStatus", {}, session_id=None, timeout=10.0)
        stop_res = cdp.call(
            "Browser.stopVideoRecording",
            {"recordingId": vid_id},
            session_id=None,
            timeout=30.0,
        )
        vid_id = None

        result_obj = stop_res.get("result") or {}
        file_size = mp4_path.stat().st_size if mp4_path.is_file() else 0
        mp4_info = parse_mp4_boxes(mp4_path)
        ftyp_ok = bool(mp4_info.get("ftyp_ok"))

        encoder = result_obj.get("encoder") or start_res.get("encoder")
        audio = result_obj.get("audio") or start_res.get("audio")
        frames = result_obj.get("frames", 0)
        duration_ms = result_obj.get("durationMs", 0)
        mp4_tracks = mp4_info.get("track_count") or 0
        mp4_vcodec = mp4_info.get("video_codec")
        mp4_acodec = mp4_info.get("audio_codec")
        mp4_w = mp4_info.get("width")
        mp4_h = mp4_info.get("height")
        mp4_dur = mp4_info.get("duration_sec")

        playable = (
            file_size > 4096
            and ftyp_ok
            and mp4_tracks >= 1
            and bool(mp4_vcodec)
            and bool(mp4_w)
            and bool(mp4_h)
        )
        ok = playable and result_obj.get("reason") == "stopped"
        summary = (
            f"encoder={encoder}, audio={audio}, {file_size}B, frames={frames}, "
            f"mp4: tracks={mp4_tracks} video={mp4_vcodec} {mp4_w}x{mp4_h} audio={mp4_acodec} dur={mp4_dur}s"
        )
        return make_result(
            "video_recording",
            mode,
            "works" if ok else "fails",
            summary,
            evidence={
                "start": start_res,
                "mark": mark_res,
                "mid_status": mid_status,
                "stop_result": result_obj,
                "file": mp4_path.name if mp4_path.is_file() else None,
                "file_bytes": file_size,
                "ftyp_magic_ok": ftyp_ok,
                "mp4_boxes": mp4_info,
            },
            error=None if ok else (result_obj.get("error") or f"playable={playable}, reason={result_obj.get('reason')}, mp4={mp4_info}"),
        )
    except Exception as exc:
        if vid_id:
            try:
                cdp.call("Browser.stopVideoRecording", {"recordingId": vid_id}, session_id=None, timeout=10.0)
            except Exception:
                pass
        return make_result("video_recording", mode, classify_error_status(exc), str(exc), error=str(exc))


FRAME_STREAM_MAGIC_INT = 0x4D52464E  # "NFRM" little-endian
FRAME_STREAM_MAGIC_STR = "NFRM"
FRAME_STREAM_VERSION = 1
FRAME_STREAM_SECTION_HDR = struct.Struct("<IIIIQQ")  # 32 bytes
FRAME_STREAM_SLOT_HDR = struct.Struct("<QIIIIq")     # 32 bytes


def _expected_frame_stream_size(
    slot_width: int,
    slot_height: int,
    max_width: int,
    max_height: int,
) -> tuple[int, int] | None:
    """Mirrors DevToolsFrameStream::ApplyLimits() in devtools_frame_stream.cc."""
    if slot_width <= 0 or slot_height <= 0:
        return None
    fit_w = min(max_width, slot_width) / float(slot_width)
    fit_h = min(max_height, slot_height) / float(slot_height)
    scale = min(1.0, fit_w, fit_h)
    exp_w = max(1, int(math.floor(slot_width * scale)))
    exp_h = max(1, int(math.floor(slot_height * scale)))
    return exp_w, exp_h


def _parse_frame_section_header(buf: bytes, total_size: int) -> tuple[dict[str, Any] | None, str | None]:
    """Parses and validates the 32-byte SectionHeader prefix of a frame-stream mapping."""
    if len(buf) < FRAME_STREAM_SECTION_HDR.size:
        return None, f"section too small ({len(buf)}B)"
    magic_int, version, slot_count, header_size, slot_bytes, latest = FRAME_STREAM_SECTION_HDR.unpack_from(buf, 0)
    magic_str = buf[:4].decode("latin-1", errors="replace")
    hdr = {
        "magic": magic_str,
        "magic_int": magic_int,
        "version": version,
        "slot_count": slot_count,
        "header_size": header_size,
        "slot_bytes": slot_bytes,
        "latest": latest,
    }
    if magic_int != FRAME_STREAM_MAGIC_INT:
        return hdr, f"unexpected magic {magic_str!r}"
    if version != FRAME_STREAM_VERSION:
        return hdr, f"unexpected version {version}"
    min_hdr = FRAME_STREAM_SECTION_HDR.size + slot_count * FRAME_STREAM_SLOT_HDR.size
    if not (1 <= slot_count <= 4) or header_size < min_hdr or slot_bytes <= 0:
        return hdr, f"invalid layout (slots={slot_count}, header_size={header_size}, slot_bytes={slot_bytes})"
    if total_size > 0 and header_size + slot_count * slot_bytes > total_size:
        return hdr, f"layout exceeds section size ({header_size + slot_count * slot_bytes} > {total_size})"
    return hdr, None


def _read_latest_frame_from_reader(
    read_slice: Any,
    section_hdr: dict[str, Any],
    *,
    last_seq: int | None,
    expected_size: tuple[int, int] | None,
    max_width: int,
    max_height: int,
) -> tuple[dict[str, Any] | None, str | None]:
    """Reads the latest complete frame (torn-read safe) using a `read_slice(offset, length)` callback."""
    latest = struct.unpack_from("<Q", read_slice(24, 8), 0)[0]
    if latest == 0:
        return None, None
    slot = int(latest & 3)
    seq = int(latest >> 2)
    if last_seq is not None and seq == last_seq:
        return None, None
    slot_count = int(section_hdr["slot_count"])
    if slot >= slot_count or seq == 0 or (seq & 1) != 0:
        return None, f"invalid latest field (slot={slot}, seq={seq})"

    record_off = FRAME_STREAM_SECTION_HDR.size + slot * FRAME_STREAM_SLOT_HDR.size
    slot_seq, width, height, stride, reserved, timestamp_us = FRAME_STREAM_SLOT_HDR.unpack_from(
        read_slice(record_off, FRAME_STREAM_SLOT_HDR.size), 0
    )
    if slot_seq != seq:
        return None, None  # slot is being rewritten; retry on next wake

    slot_bytes = int(section_hdr["slot_bytes"])
    header_size = int(section_hdr["header_size"])
    if width <= 0 or height <= 0 or stride != width * 4 or stride * height > slot_bytes:
        return None, f"invalid slot geometry ({width}x{height}, stride={stride}, slot_bytes={slot_bytes})"

    pixel_off = header_size + slot * slot_bytes
    pixel_len = stride * height
    pixels = read_slice(pixel_off, pixel_len)

    # Torn-read check: verify the browser did not start overwriting this slot during the copy.
    slot_seq_after = struct.unpack_from("<Q", read_slice(record_off, 8), 0)[0]
    if slot_seq_after != seq:
        return None, None

    nonzero_pixels = bool(pixels.lstrip(b"\x00"))
    if expected_size is not None:
        exp_w, exp_h = expected_size
        size_ok = abs(width - exp_w) <= 2 and abs(height - exp_h) <= 2
    else:
        size_ok = 0 < width <= max_width and 0 < height <= max_height
    seq_ok = (last_seq is None) or (seq > last_seq)

    frame_info = {
        "sequence": seq,
        "slot": slot,
        "width": width,
        "height": height,
        "stride": stride,
        "reserved": reserved,
        "timestamp_us": timestamp_us,
        "pixel_bytes": pixel_len,
        "nonzero_pixels": nonzero_pixels,
        "size_ok": size_ok,
        "seq_ok": seq_ok,
        "received_at": time.monotonic(),
    }
    return frame_info, None


def _collect_frame_stream_frames(
    shm_name: str,
    event_name: str,
    shm_size: int,
    *,
    min_frames: int = 3,
    target_frames: int = 5,
    timeout_sec: float = 5.0,
    expected_size: tuple[int, int] | None = None,
    max_width: int = 640,
    max_height: int = 360,
) -> dict[str, Any]:
    """Opens the frame-stream shared memory and notification channel like a real client and validates frames."""
    result: dict[str, Any] = {
        "magic": None,
        "event_ok": False,
        "header_valid": False,
        "section_header": None,
        "frame_count": 0,
        "measured_fps": 0.0,
        "first_frame": None,
        "sequences": [],
        "validation_errors": [],
        "all_frames_valid": False,
    }
    if not shm_name:
        result["validation_errors"].append("missing sharedMemoryName")
        return result
    if not event_name:
        result["validation_errors"].append("missing frameEventName")
        return result

    frames: list[dict[str, Any]] = []
    errors: list[str] = result["validation_errors"]

    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenFileMappingW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.OpenFileMappingW.restype = ctypes.c_void_p
        kernel32.MapViewOfFile.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_size_t]
        kernel32.MapViewOfFile.restype = ctypes.c_void_p
        kernel32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
        kernel32.UnmapViewOfFile.restype = ctypes.c_int
        kernel32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.OpenEventW.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        FILE_MAP_READ = 0x0004
        SYNCHRONIZE = 0x00100000
        WAIT_OBJECT_0 = 0x00000000

        h_map = kernel32.OpenFileMappingW(FILE_MAP_READ, 0, shm_name)
        if not h_map:
            errors.append(f"OpenFileMappingW failed for {shm_name!r}")
            return result
        ptr = None
        h_ev = None
        try:
            map_len = max(int(shm_size), FRAME_STREAM_SECTION_HDR.size)
            ptr = kernel32.MapViewOfFile(h_map, FILE_MAP_READ, 0, 0, map_len)
            if not ptr:
                errors.append("MapViewOfFile failed")
                return result
            h_ev = kernel32.OpenEventW(SYNCHRONIZE, 0, event_name)
            if not h_ev:
                errors.append(f"OpenEventW failed for {event_name!r}")
                return result
            result["event_ok"] = True

            def _read_win(offset: int, length: int) -> bytes:
                return ctypes.string_at(ptr + offset, length)

            hdr, hdr_err = _parse_frame_section_header(_read_win(0, FRAME_STREAM_SECTION_HDR.size), map_len)
            result["section_header"] = hdr
            result["magic"] = hdr["magic"] if hdr else None
            if hdr_err or hdr is None:
                errors.append(hdr_err or "invalid section header")
                return result
            result["header_valid"] = True

            deadline = time.monotonic() + timeout_sec
            last_seq: int | None = None
            first_try = True
            while time.monotonic() < deadline:
                if not first_try:
                    rem_ms = max(1, min(250, int((deadline - time.monotonic()) * 1000)))
                    wait_rc = kernel32.WaitForSingleObject(h_ev, rem_ms)
                    if wait_rc != WAIT_OBJECT_0:
                        continue
                first_try = False
                frame_info, frame_err = _read_latest_frame_from_reader(
                    _read_win,
                    hdr,
                    last_seq=last_seq,
                    expected_size=expected_size,
                    max_width=max_width,
                    max_height=max_height,
                )
                if frame_err:
                    errors.append(frame_err)
                    continue
                if frame_info is not None:
                    frames.append(frame_info)
                    last_seq = frame_info["sequence"]
                    if len(frames) >= target_frames or (
                        len(frames) >= min_frames and (frame_info["received_at"] - frames[0]["received_at"]) >= 0.4
                    ):
                        break
        finally:
            if h_ev:
                kernel32.CloseHandle(h_ev)
            if ptr:
                kernel32.UnmapViewOfFile(ptr)
            kernel32.CloseHandle(h_map)
    else:
        shm_path = Path(shm_name)
        if not shm_path.is_file() and shm_name.startswith("/"):
            alt = Path("/dev/shm") / shm_name.lstrip("/")
            if alt.is_file():
                shm_path = alt
        if not shm_path.is_file():
            errors.append(f"shared memory file missing: {shm_name!r}")
            return result
        if not os.path.exists(event_name) or not stat.S_ISFIFO(os.stat(event_name).st_mode):
            errors.append(f"frame event FIFO missing or not a FIFO: {event_name!r}")
            return result

        shm_fd: int | None = None
        fifo_fd: int | None = None
        mm: mmap.mmap | None = None
        try:
            shm_fd = os.open(str(shm_path), os.O_RDONLY)
            file_size = os.fstat(shm_fd).st_size
            map_len = int(shm_size) if int(shm_size) > 0 else file_size
            if map_len < FRAME_STREAM_SECTION_HDR.size or file_size < map_len:
                errors.append(f"shared memory file too small (file={file_size}, expected={map_len})")
                return result
            mm = mmap.mmap(shm_fd, map_len, access=mmap.ACCESS_READ)
            fifo_fd = os.open(event_name, os.O_RDONLY | os.O_NONBLOCK)
            result["event_ok"] = True

            def _read_posix(offset: int, length: int) -> bytes:
                assert mm is not None
                return mm[offset : offset + length]

            hdr, hdr_err = _parse_frame_section_header(_read_posix(0, FRAME_STREAM_SECTION_HDR.size), map_len)
            result["section_header"] = hdr
            result["magic"] = hdr["magic"] if hdr else None
            if hdr_err or hdr is None:
                errors.append(hdr_err or "invalid section header")
                return result
            result["header_valid"] = True

            deadline = time.monotonic() + timeout_sec
            last_seq = None
            first_try = True
            while time.monotonic() < deadline:
                if not first_try:
                    rem = max(0.01, min(0.25, deadline - time.monotonic()))
                    ready, _, _ = select.select([fifo_fd], [], [], rem)
                    if not ready:
                        continue
                    # Drain all queued notification bytes from the FIFO.
                    eof = False
                    while True:
                        try:
                            chunk = os.read(fifo_fd, 4096)
                            if not chunk:
                                eof = True
                                break
                        except BlockingIOError:
                            break
                    if eof and len(frames) >= min_frames:
                        break
                first_try = False
                frame_info, frame_err = _read_latest_frame_from_reader(
                    _read_posix,
                    hdr,
                    last_seq=last_seq,
                    expected_size=expected_size,
                    max_width=max_width,
                    max_height=max_height,
                )
                if frame_err:
                    errors.append(frame_err)
                    continue
                if frame_info is not None:
                    frames.append(frame_info)
                    last_seq = frame_info["sequence"]
                    if len(frames) >= target_frames or (
                        len(frames) >= min_frames and (frame_info["received_at"] - frames[0]["received_at"]) >= 0.4
                    ):
                        break
        finally:
            if fifo_fd is not None:
                os.close(fifo_fd)
            if mm is not None:
                mm.close()
            if shm_fd is not None:
                os.close(shm_fd)

    result["frame_count"] = len(frames)
    result["sequences"] = [f["sequence"] for f in frames]
    if frames:
        f0 = frames[0]
        hdr0 = result["section_header"] or {}
        result["first_frame"] = {
            "magic": hdr0.get("magic"),
            "version": hdr0.get("version"),
            "slot_count": hdr0.get("slot_count"),
            "header_size": hdr0.get("header_size"),
            "slot_bytes": hdr0.get("slot_bytes"),
            "slot": f0["slot"],
            "sequence": f0["sequence"],
            "width": f0["width"],
            "height": f0["height"],
            "stride": f0["stride"],
            "timestamp_us": f0["timestamp_us"],
            "nonzero_pixels": f0["nonzero_pixels"],
        }
    if len(frames) >= 2:
        dt_us = frames[-1]["timestamp_us"] - frames[0]["timestamp_us"]
        dt_sec = (dt_us / 1_000_000.0) if dt_us > 0 else (frames[-1]["received_at"] - frames[0]["received_at"])
        if dt_sec > 0:
            result["measured_fps"] = round((len(frames) - 1) / dt_sec, 1)

    for idx, fr in enumerate(frames):
        if not fr["seq_ok"]:
            errors.append(f"frame[{idx}] sequence not increasing ({fr['sequence']})")
        if not fr["size_ok"]:
            errors.append(f"frame[{idx}] size {fr['width']}x{fr['height']} != expected {expected_size}")
        if not fr["nonzero_pixels"]:
            errors.append(f"frame[{idx}] pixel buffer is all zeros")

    result["all_frames_valid"] = (
        result["event_ok"]
        and result["header_valid"]
        and len(frames) >= min_frames
        and all(fr["seq_ok"] and fr["size_ok"] and fr["nonzero_pixels"] for fr in frames)
    )
    return result


def test_frame_stream(
    cdp: CDPClient,
    session_id: str,
    mode: str,
    base_url: str | None = None,
) -> dict[str, Any]:
    started = False
    try:
        if base_url:
            navigate_and_wait(cdp, session_id, f"{base_url}/video", timeout=20.0)
            time.sleep(0.15)
        page_viewport = None
        try:
            page_viewport = eval_js(
                cdp,
                session_id,
                "({ innerWidth: window.innerWidth, innerHeight: window.innerHeight, "
                "devicePixelRatio: window.devicePixelRatio })",
                timeout=5.0,
            )
        except Exception:
            page_viewport = None

        max_w, max_h, max_fps = 640, 360, 15
        res = cdp.call(
            "Page.startFrameStream",
            {"maxWidth": max_w, "maxHeight": max_h, "maxFps": max_fps},
            session_id=session_id,
            timeout=15.0,
        )
        started = True
        shm_name = res.get("sharedMemoryName", "")
        event_name = res.get("frameEventName", "")
        shm_size = int(res.get("sharedMemorySize") or 0)
        slot_w = int(res.get("slotWidth") or 0)
        slot_h = int(res.get("slotHeight") or 0)
        expected_size = _expected_frame_stream_size(slot_w, slot_h, max_w, max_h)

        probe = _collect_frame_stream_frames(
            shm_name,
            event_name,
            shm_size,
            min_frames=3,
            target_frames=5,
            timeout_sec=5.0,
            expected_size=expected_size,
            max_width=max_w,
            max_height=max_h,
        )
        cdp.call("Page.stopFrameStream", {}, session_id=session_id, timeout=10.0)
        started = False

        ok = bool(shm_name) and bool(probe["all_frames_valid"])
        first = probe.get("first_frame") or {}
        if first:
            first_desc = (
                f"first={first.get('width')}x{first.get('height')} "
                f"seq={first.get('sequence')} stride={first.get('stride')} "
                f"ts={first.get('timestamp_us')} nonzero={first.get('nonzero_pixels')}"
            )
        else:
            first_desc = "first=none"
        summary = (
            f"frames={probe['frame_count']}, fps={probe['measured_fps']}, "
            f"magic={probe['magic']!r}, {first_desc}, event={probe['event_ok']}"
        )
        err_msg = None if ok else ("; ".join(probe["validation_errors"]) or f"received {probe['frame_count']} frames (<3)")
        return make_result(
            "frame_stream",
            mode,
            "works" if ok else "fails",
            summary,
            evidence={
                "start": res,
                "magic": probe["magic"],
                "event_name": event_name,
                "event_ok": probe["event_ok"],
                "fifo_ok": probe["event_ok"] if sys.platform != "win32" else False,
                "page_viewport": page_viewport,
                "expected_size": list(expected_size) if expected_size else None,
                "section_header": probe["section_header"],
                "frame_count": probe["frame_count"],
                "measured_fps": probe["measured_fps"],
                "first_frame": probe["first_frame"],
                "sequences": probe["sequences"],
                "validation_errors": probe["validation_errors"],
            },
            error=err_msg,
        )
    except Exception as exc:
        if started:
            try:
                cdp.call("Page.stopFrameStream", {}, session_id=session_id, timeout=5.0)
            except Exception:
                pass
        status = classify_error_status(exc)
        return make_result(
            "frame_stream",
            mode,
            status,
            f"{status}: {exc}",
            evidence={
                "error_code": exc.code if isinstance(exc, CDPError) else None,
                "error_message": exc.message if isinstance(exc, CDPError) else str(exc),
            },
            error=str(exc),
        )


def test_agent_fetch(
    cdp: CDPClient,
    mode: str,
    base_url: str,
    output_dir: Path,
    browser_pid: int | None,
) -> dict[str, Any]:
    try:
        before_windows = None
        during_windows: dict[str, Any] = {}
        shot_before_bytes = 0
        shot_during_bytes = 0

        if mode == "headed" and sys.platform == "darwin":
            if browser_pid is not None:
                before_windows = count_macos_windows_for_pid(browser_pid)
            before_path = output_dir / "agent-fetch-headed-before.png"
            rc_b, _ = run_cmd(["screencapture", "-x", str(before_path)], timeout=15.0)
            if rc_b == 0 and before_path.is_file():
                shot_before_bytes = before_path.stat().st_size

            # Probe window count + desktop screenshot while a slow agentFetch is in flight.
            def probe_during() -> None:
                if browser_pid is not None:
                    during_windows["windows"] = count_macos_windows_for_pid(browser_pid)
                during_path = output_dir / "agent-fetch-headed-during.png"
                rc_d, _ = run_cmd(["screencapture", "-x", str(during_path)], timeout=15.0)
                if rc_d == 0 and during_path.is_file():
                    during_windows["screenshot_bytes"] = during_path.stat().st_size

            timer = threading.Timer(0.8, probe_during)
            timer.start()
            try:
                res = cdp.call(
                    "Browser.agentFetch",
                    {"url": f"{base_url}/fetch-slow", "links": True, "timeoutMs": 20000},
                    session_id=None,
                    timeout=30.0,
                )
            finally:
                timer.join(timeout=10.0)
            shot_during_bytes = int(during_windows.get("screenshot_bytes") or 0)
        else:
            res = cdp.call(
                "Browser.agentFetch",
                {"url": f"{base_url}/fetch-target", "links": True, "timeoutMs": 20000},
                session_id=None,
                timeout=30.0,
            )

        md = str(res.get("markdown") or "")
        links = res.get("links") or []
        extra_window = None
        w_before = (before_windows or {}).get("count")
        w_during = ((during_windows.get("windows") or {}) if isinstance(during_windows, dict) else {}).get("count")
        if isinstance(w_before, int) and isinstance(w_during, int):
            extra_window = w_during > w_before

        ok = (
            res.get("outcome") == "ok"
            and res.get("status") == 200
            and res.get("title") == "Agent Fetch Test Page"
            and "Agent Fetch Heading" in md
            and (extra_window is not True)
        )
        if extra_window is not None:
            win_note = f", windows={w_before}->{w_during} (extra={extra_window})"
        elif mode == "headed" and sys.platform == "darwin":
            win_note = f", screencapture={shot_before_bytes}B/{shot_during_bytes}B"
        elif mode == "headed":
            win_note = ", window_check=not checked on this platform"
        else:
            win_note = ""
        summary = (
            f"outcome={res.get('outcome')}, status={res.get('status')}, "
            f"title={res.get('title')!r}, md={len(md)}ch, links={len(links)}{win_note}"
        )
        return make_result(
            "agent_fetch",
            mode,
            "works" if ok else "fails",
            summary,
            evidence={
                "outcome": res.get("outcome"),
                "status": res.get("status"),
                "kind": res.get("kind"),
                "title": res.get("title"),
                "extractor": res.get("extractor"),
                "markdown_len": len(md),
                "links_count": len(links),
                "timings": res.get("timings"),
                "windows_before": before_windows,
                "windows_during": during_windows.get("windows"),
                "extra_window_appeared": extra_window,
                "screencapture_before_bytes": shot_before_bytes,
                "screencapture_during_bytes": shot_during_bytes,
            },
            error=None if ok else (
                "Extra visible window appeared during headed agentFetch"
                if extra_window is True
                else (res.get("error") or summary)
            ),
        )
    except Exception as exc:
        return make_result("agent_fetch", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_headless_identity(cdp: CDPClient, session_id: str, base_url: str) -> dict[str, Any]:
    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/pointer", timeout=20.0)
        data = eval_js(
            cdp,
            session_id,
            """(() => ({
              screenWidth: screen.width,
              screenHeight: screen.height,
              availWidth: screen.availWidth,
              availHeight: screen.availHeight,
              colorDepth: screen.colorDepth,
              pixelDepth: screen.pixelDepth,
              devicePixelRatio: window.devicePixelRatio,
              outerWidth: window.outerWidth,
              outerHeight: window.outerHeight,
              innerWidth: window.innerWidth,
              innerHeight: window.innerHeight,
              screenX: window.screenX,
              screenY: window.screenY,
            }))()""",
        )
        w = data.get("screenWidth", 0)
        h = data.get("screenHeight", 0)
        aw = data.get("availWidth", 0)
        ah = data.get("availHeight", 0)
        dpr = data.get("devicePixelRatio", 0)
        looks_headless_default = (w == 800 and h == 600) or (ah == h and dpr == 1 and w <= 800)
        if sys.platform == "darwin":
            # 1024 wide counts: GitHub's Mac runner is a virtual machine with a 1024x768 display.
            looks_real_display = (w >= 1024 and h >= 720 and not looks_headless_default and (ah < h or dpr >= 2))
            good_verdict = "real-mac-like"
        else:
            looks_real_display = (w >= 1024 and h >= 720 and not looks_headless_default and (ah < h or dpr >= 2))
            good_verdict = "real-desktop-like"
        verdict = good_verdict if looks_real_display else ("headless-default" if looks_headless_default else "non-default-no-insets")
        summary = (
            f"{verdict}: screen={w}x{h} avail={aw}x{ah} dpr={dpr} "
            f"outer={data.get('outerWidth')}x{data.get('outerHeight')} "
            f"pos=({data.get('screenX')},{data.get('screenY')})"
        )
        return make_result(
            "headless_identity",
            "headless",
            "works" if looks_real_display else "fails",
            summary,
            evidence={"metrics": data, "verdict": verdict},
            error=None if looks_real_display else f"Headless screen metrics look like {verdict}",
        )
    except Exception as exc:
        return make_result("headless_identity", "headless", classify_error_status(exc), str(exc), error=str(exc))


SPEECH_VOICES_JS = r"""
(async () => {
  if (!window.speechSynthesis) {
    return { href: location.href, supported: false, count: 0, voices: [], waitedMs: 0, viaVoicesChanged: false };
  }
  const t0 = performance.now();
  const mapVoices = (list) => (list || []).map(v => ({
    name: v.name,
    lang: v.lang,
    localService: !!v.localService,
    default: !!v.default,
  }));
  const initial = speechSynthesis.getVoices();
  if (initial && initial.length > 0) {
    return {
      href: location.href,
      supported: true,
      count: initial.length,
      voices: mapVoices(initial),
      waitedMs: Math.round(performance.now() - t0),
      viaVoicesChanged: false,
    };
  }
  return await new Promise((resolve) => {
    let done = false;
    const finish = (viaEvent) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      clearInterval(poll);
      speechSynthesis.removeEventListener('voiceschanged', onChanged);
      const list = speechSynthesis.getVoices() || [];
      resolve({
        href: location.href,
        supported: true,
        count: list.length,
        voices: mapVoices(list),
        waitedMs: Math.round(performance.now() - t0),
        viaVoicesChanged: viaEvent,
      });
    };
    const onChanged = () => {
      const list = speechSynthesis.getVoices() || [];
      if (list.length > 0) finish(true);
    };
    speechSynthesis.addEventListener('voiceschanged', onChanged);
    const poll = setInterval(() => {
      const list = speechSynthesis.getVoices() || [];
      if (list.length > 0) finish(false);
    }, 250);
    const timer = setTimeout(() => finish(false), 5000);
  });
})()
"""


IDENTITY_JS = r"""
(async () => {
  const uaData = navigator.userAgentData ? {
    brands: navigator.userAgentData.brands,
    mobile: navigator.userAgentData.mobile,
    platform: navigator.userAgentData.platform,
    highEntropy: await navigator.userAgentData.getHighEntropyValues([
      'brands', 'platform', 'platformVersion', 'architecture', 'model',
      'uaFullVersion', 'fullVersionList'
    ]),
  } : null;

  const getVoices = () => new Promise((resolve) => {
    if (!window.speechSynthesis) { resolve([]); return; }
    const mapV = (list) => (list || []).map(v => ({ name: v.name, lang: v.lang, local: !!v.localService }));
    const now = speechSynthesis.getVoices();
    if (now && now.length > 0) { resolve(mapV(now)); return; }
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      clearInterval(poll);
      speechSynthesis.removeEventListener('voiceschanged', onChanged);
      resolve(mapV(speechSynthesis.getVoices()));
    };
    const onChanged = () => {
      if ((speechSynthesis.getVoices() || []).length > 0) finish();
    };
    speechSynthesis.addEventListener('voiceschanged', onChanged);
    const poll = setInterval(() => {
      if ((speechSynthesis.getVoices() || []).length > 0) finish();
    }, 250);
    const timer = setTimeout(finish, 5000);
  });
  const voices = await getVoices();

  const plugins = Array.from(navigator.plugins || []).map(p => p.name);
  const video = document.createElement('video');
  const canPlay = {
    h264: video.canPlayType('video/mp4; codecs="avc1.42E01E"'),
    vp9: video.canPlayType('video/webm; codecs="vp9"'),
  };

  async function probeKeySystem(ks) {
    if (!navigator.requestMediaKeySystemAccess) return { supported: false, error: 'EME API absent' };
    try {
      const access = await navigator.requestMediaKeySystemAccess(ks, [{
        initDataTypes: ['cenc'],
        videoCapabilities: [{ contentType: 'video/mp4; codecs="avc1.42E01E"' }],
      }]);
      return { supported: true, keySystem: access.keySystem };
    } catch (e) {
      return { supported: false, error: `${e.name}: ${e.message}` };
    }
  }

  const eme = {
    widevine: await probeKeySystem('com.widevine.alpha'),
    playready3000: await probeKeySystem('com.microsoft.playready.recommendation.3000'),
    playready: await probeKeySystem('com.microsoft.playready.recommendation'),
  };

  return {
    href: location.href,
    userAgent: navigator.userAgent,
    userAgentData: uaData,
    platform: navigator.platform,
    webdriver: navigator.webdriver,
    voiceCount: voices.length,
    voices: voices.slice(0, 20),
    voiceNames: voices.slice(0, 12).map(v => v.name),
    pluginsLength: plugins.length,
    plugins,
    canPlay,
    eme,
  };
})()
"""


def test_speech_voices(
    cdp: CDPClient,
    session_id: str,
    mode: str,
    base_url: str,
    *,
    skip_external_https: bool = False,
) -> dict[str, Any]:
    """Waits up to 5s for voiceschanged on both a local page and https://example.com."""
    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/extras", timeout=20.0)
        local_res = eval_js(cdp, session_id, SPEECH_VOICES_JS, await_promise=True, timeout=15.0) or {}

        https_res: dict[str, Any] | None = None
        if not skip_external_https:
            navigate_and_wait(cdp, session_id, "https://example.com", timeout=25.0)
            https_res = eval_js(cdp, session_id, SPEECH_VOICES_JS, await_promise=True, timeout=15.0) or {}

        local_count = int(local_res.get("count") or 0)
        https_count = int(https_res.get("count") or 0) if https_res is not None else None

        def _fmt_sample(res: dict[str, Any] | None) -> str:
            if not res:
                return "skipped"
            vs = res.get("voices") or []
            sample = ", ".join(f"{v.get('name')} ({v.get('lang')})" for v in vs[:4])
            return f"{res.get('count', 0)} (waited={res.get('waitedMs')}ms, event={res.get('viaVoicesChanged')}" + (
                f", sample=[{sample}]" if sample else ""
            ) + ")"

        ok = local_count > 0 and (skip_external_https or (https_count is not None and https_count > 0))
        summary = f"local={_fmt_sample(local_res)}; https={_fmt_sample(https_res)}"
        return make_result(
            "speech_voices",
            mode,
            "works" if ok else "fails",
            summary,
            evidence={
                "local": local_res,
                "https": https_res,
            },
            error=None if ok else f"Expected >0 voices after 5s voiceschanged wait (local={local_count}, https={https_count})",
        )
    except Exception as exc:
        return make_result("speech_voices", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_version_numbers(
    cdp: CDPClient,
    session_id: str,
    mode: str,
    base_url: str,
    browser_version: str | None,
    plist_version: str | None,
    *,
    skip_external_https: bool = False,
) -> dict[str, Any]:
    """Records uaFullVersion, fullVersionList, /json/version Browser, and CFBundleShortVersionString."""
    try:
        url = f"{base_url}/extras" if skip_external_https else "https://example.com"
        navigate_and_wait(cdp, session_id, url, timeout=25.0)
        he = eval_js(
            cdp,
            session_id,
            """(async () => {
              if (!navigator.userAgentData) return null;
              return await navigator.userAgentData.getHighEntropyValues(['uaFullVersion', 'fullVersionList']);
            })()""",
            await_promise=True,
            timeout=15.0,
        ) or {}
        ua_full = he.get("uaFullVersion")
        fvl = he.get("fullVersionList") or []
        fvl_str = ", ".join(f"{item.get('brand')}:{item.get('version')}" for item in fvl)
        ok = bool(ua_full) and bool(fvl) and bool(browser_version)
        summary = (
            f"uaFullVersion={ua_full}, Browser={browser_version}, "
            f"CFBundleShortVersionString={plist_version}, fullVersionList=[{fvl_str}]"
        )
        return make_result(
            "version_numbers",
            mode,
            "works" if ok else "fails",
            summary,
            evidence={
                "url": url,
                "uaFullVersion": ua_full,
                "fullVersionList": fvl,
                "json_version_browser": browser_version,
                "cf_bundle_short_version_string": plist_version,
            },
            error=None if ok else f"Missing version fields (uaFullVersion={ua_full!r}, Browser={browser_version!r})",
        )
    except Exception as exc:
        return make_result("version_numbers", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_identity_https(cdp: CDPClient, session_id: str, mode: str) -> dict[str, Any]:
    try:
        navigate_and_wait(cdp, session_id, "https://example.com", timeout=25.0)
        data = eval_js(cdp, session_id, IDENTITY_JS, await_promise=True, timeout=20.0)
        ua = str(data.get("userAgent") or "")
        platform = str(data.get("platform") or "")
        webdriver = data.get("webdriver")
        voices = data.get("voiceNames") or []
        win_voices = [v for v in voices if "microsoft " in v.lower()]
        eme = data.get("eme") or {}
        playready_claimed = bool(
            (eme.get("playready3000") or {}).get("supported")
            or (eme.get("playready") or {}).get("supported")
        )
        widevine_ok = bool((eme.get("widevine") or {}).get("supported"))
        headless_leaked = "HeadlessChrome" in ua

        issues: list[str] = []
        if headless_leaked:
            issues.append("HeadlessChrome in UA")
        if webdriver is not False:
            issues.append(f"webdriver={webdriver}")
        if sys.platform == "darwin":
            if platform != "MacIntel":
                issues.append(f"platform={platform!r}")
            if win_voices:
                issues.append(f"Windows voices on Mac ({win_voices[:3]})")
            if playready_claimed:
                issues.append("PlayReady claimed on Mac")
        else:
            # Windows and Linux release builds both present as Windows (Win32) by design.
            if platform != "Win32":
                issues.append(f"platform={platform!r}")

        ok = len(issues) == 0
        he = ((data.get("userAgentData") or {}).get("highEntropy") or {})
        summary = (
            f"platform={platform}, uaPlatform={he.get('platform')}/{he.get('architecture')}, "
            f"uaFull={he.get('uaFullVersion')}, webdriver={webdriver}, "
            f"voices={data.get('voiceCount')} (winVoices={len(win_voices)}), "
            f"plugins={data.get('pluginsLength')}, widevine={widevine_ok}, playready={playready_claimed}"
        )
        return make_result(
            "identity_https",
            mode,
            "works" if ok else "fails",
            summary,
            evidence={"data": data, "issues": issues},
            error="; ".join(issues) if issues else None,
        )
    except Exception as exc:
        return make_result("identity_https", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_private_clipboard(cdp: CDPClient, session_id: str, mode: str) -> dict[str, Any]:
    try:
        token = f"chromaphore-mac-clip-{mode}"
        w_res = cdp.call("Input.writeClipboard", {"text": token}, session_id=session_id, timeout=10.0)
        r_res = cdp.call("Input.readClipboard", {}, session_id=session_id, timeout=10.0)
        ok = r_res.get("text") == token and bool(r_res.get("sequence"))
        return make_result(
            "private_clipboard",
            mode,
            "works" if ok else "fails",
            f"wrote={token!r}, read={r_res.get('text')!r}, seq={r_res.get('sequence')}",
            evidence={"write": w_res, "read": r_res},
            error=None if ok else f"readClipboard returned {r_res!r}",
        )
    except Exception as exc:
        return make_result("private_clipboard", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_permission_dismissal(cdp: CDPClient, session_id: str, mode: str, base_url: str) -> dict[str, Any]:
    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/extras", timeout=20.0)
        cdp.drain_events()
        eval_js(
            cdp,
            session_id,
            "Notification.requestPermission().then(s => { window.__permStatus = s; }); true;",
            user_gesture=True,
            timeout=10.0,
        )
        ev = cdp.wait_for_event("Input.permissionPromptDismissed", session_id=session_id, timeout=9.0)
        params = ev.get("params") or {}
        time.sleep(0.2)
        perm_status = eval_js(cdp, session_id, "window.__permStatus")
        ok = bool(params.get("permissions"))
        return make_result(
            "permission_dismissal",
            mode,
            "works" if ok else "fails",
            f"permissions={params.get('permissions')}, shownMs={params.get('shownMs')}, jsStatus={perm_status!r}",
            evidence={"event": params, "jsStatus": perm_status},
        )
    except Exception as exc:
        return make_result("permission_dismissal", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_dialog_handling(cdp: CDPClient, session_id: str, mode: str, base_url: str) -> dict[str, Any]:
    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/extras", timeout=20.0)
        cdp.drain_events()
        eval_js(
            cdp,
            session_id,
            "setTimeout(() => { window.__dialogResult = confirm('mac-dialog-check'); }, 50); true;",
            timeout=10.0,
        )
        ev = cdp.wait_for_event("Page.javascriptDialogOpening", session_id=session_id, timeout=10.0)
        cdp.call("Page.handleJavaScriptDialog", {"accept": True}, session_id=session_id, timeout=10.0)
        time.sleep(0.2)
        dlg_res = eval_js(cdp, session_id, "window.__dialogResult")
        ok = dlg_res is True
        return make_result(
            "dialog_handling",
            mode,
            "works" if ok else "fails",
            f"type={(ev.get('params') or {}).get('type')}, accepted -> result={dlg_res}",
            evidence={"event": ev.get("params"), "dialogResult": dlg_res},
            error=None if ok else f"dialogResult={dlg_res!r}",
        )
    except Exception as exc:
        return make_result("dialog_handling", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_print_preview_cancel(cdp: CDPClient, mode: str, base_url: str) -> dict[str, Any]:
    # Run in an isolated tab so a hung window.print() cannot stall the main test tab.
    temp_target_id: str | None = None
    try:
        created = cdp.call("Target.createTarget", {"url": "about:blank"}, timeout=10.0)
        temp_target_id = created["targetId"]
        attached = cdp.call("Target.attachToTarget", {"targetId": temp_target_id, "flatten": True}, timeout=10.0)
        temp_sid = attached["sessionId"]
        cdp.call("Page.enable", session_id=temp_sid, timeout=10.0)
        cdp.call("Runtime.enable", session_id=temp_sid, timeout=10.0)

        navigate_and_wait(cdp, temp_sid, f"{base_url}/extras", timeout=20.0)
        res = eval_js(
            cdp,
            temp_sid,
            "(() => { const t0 = performance.now(); window.print();"
            " return { elapsedMs: Math.round(performance.now() - t0), log: window.__printLog }; })()",
            timeout=10.0,
        )
        log_list = res.get("log") or []
        elapsed_ms = res.get("elapsedMs", 0)
        ok = "beforeprint" in log_list and "afterprint" in log_list and elapsed_ms >= 500
        return make_result(
            "print_preview_cancel",
            mode,
            "works" if ok else "fails",
            f"returned in {elapsed_ms}ms, events={log_list}",
            evidence={"result": res},
            error=None if ok else f"elapsedMs={elapsed_ms}, log={log_list}",
        )
    except Exception as exc:
        return make_result("print_preview_cancel", mode, classify_error_status(exc), str(exc), error=str(exc))
    finally:
        if temp_target_id:
            try:
                cdp.call("Target.closeTarget", {"targetId": temp_target_id}, timeout=5.0)
            except Exception:
                pass


def test_canvas_text(cdp: CDPClient, session_id: str, mode: str, base_url: str) -> dict[str, Any]:
    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/canvas", timeout=20.0)
        time.sleep(0.2)
        res = cdp.call("Page.agentCanvasText", {"inView": True}, session_id=session_id, timeout=15.0)
        canvases = res.get("canvases") or []
        runs = [r.get("text") for c in canvases for r in (c.get("runs") or [])]
        ok = any("Hello Chromaphore" in str(t or "") for t in runs)
        return make_result(
            "canvas_text_record",
            mode,
            "works" if ok else "fails",
            f"canvases={len(canvases)}, runs={runs[:5]}",
            evidence={"canvas_count": len(canvases), "runs": runs[:10]},
            error=None if ok else f"Expected 'Hello Chromaphore' in {runs!r}",
        )
    except Exception as exc:
        return make_result("canvas_text_record", mode, classify_error_status(exc), str(exc), error=str(exc))


def _candidate_browser_binaries(app_binary: Path | None) -> list[Path]:
    if app_binary is None:
        return []
    if sys.platform == "darwin":
        frameworks_dir = app_binary.parent.parent / "Frameworks"
        candidates = list(frameworks_dir.rglob("Chromium Framework")) if frameworks_dir.is_dir() else []
        candidates = [p for p in candidates if p.is_file() and not p.is_symlink()]
        if not candidates:
            candidates = [app_binary]
        return candidates
    if sys.platform == "win32":
        chrome_dll = app_binary.parent / "chrome.dll"
        return [p for p in (chrome_dll, app_binary) if p.is_file()]
    return [app_binary] if app_binary.is_file() else []


def _binary_has_switch(app_binary: Path | None, switch_name: str) -> bool | None:
    """Checks whether a compiled switch string literal (e.g. 'fingerprint-seed') exists in the browser binary."""
    candidates = _candidate_browser_binaries(app_binary)
    if not candidates:
        return None
    needle = switch_name.encode("ascii") + b"\x00"
    scanned = False
    for binary in candidates:
        try:
            with binary.open("rb") as fh:
                scanned = True
                tail = b""
                while True:
                    chunk = fh.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    buf = tail + chunk
                    if needle in buf:
                        return True
                    tail = buf[-128:]
        except OSError:
            continue
    return False if scanned else None


def _detect_stable_version_platform(app_binary: Path | None) -> str | None:
    candidates = _candidate_browser_binaries(app_binary)
    prefix = b"versionhistory.googleapis.com/v1/chrome/platforms/"
    for binary in candidates:
        try:
            with binary.open("rb") as fh:
                tail = b""
                while True:
                    chunk = fh.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    buf = tail + chunk
                    idx = buf.find(prefix)
                    if idx != -1:
                        rest = buf[idx + len(prefix) : idx + len(prefix) + 32]
                        plat = rest.split(b"/", 1)[0].decode("ascii", errors="replace")
                        if plat:
                            return plat
                    tail = buf[-128:]
        except OSError:
            continue
    return None


def test_stable_version_lookup(
    profile_dir: Path,
    plist_version: str | None,
    app_binary: Path | None = None,
) -> dict[str, Any]:
    if sys.platform == "darwin":
        releases_path = Path.home() / "Library" / "Application Support" / "Served Chrome Releases"
        expected_platforms: tuple[str | None, ...] = (None, "mac_arm64", "mac")
        expected_label = "mac_arm64/mac"
    elif sys.platform == "win32":
        local_app_data = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        releases_path = local_app_data / "Served Chrome Releases"
        expected_platforms = (None, "win64", "win")
        expected_label = "win64/win"
    else:
        xdg_config = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
        releases_path = xdg_config / "Served Chrome Releases"
        expected_platforms = (None, "win64", "win", "linux")
        expected_label = "win64/win/linux"
    reported_path = profile_dir / "Reported Chrome Version"
    releases_data = None
    reported_text = None
    if releases_path.is_file():
        try:
            releases_data = json.loads(releases_path.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:
            releases_data = {"parse_error": str(exc)}
    if reported_path.is_file():
        reported_text = reported_path.read_text(encoding="utf-8", errors="replace").strip()

    count = len((releases_data or {}).get("releases", [])) if isinstance(releases_data, dict) else 0
    platform = _detect_stable_version_platform(app_binary)
    platform_ok = platform in expected_platforms
    ok = releases_path.is_file() and count > 0 and platform_ok
    summary = (
        f"Served Chrome Releases exists={releases_path.is_file()} ({count} releases), "
        f"Reported Chrome Version={reported_text!r}, appVersion={plist_version!r}, "
        f"platform={platform!r}"
    )
    return make_result(
        "stable_version_lookup",
        "headless",
        "works" if ok else "fails",
        summary,
        evidence={
            "releases_path": str(releases_path),
            "releases_exists": releases_path.is_file(),
            "releases_count": count,
            "releases_sample": (releases_data.get("releases", [])[:3] if isinstance(releases_data, dict) else None),
            "reported_path": str(reported_path),
            "reported_version": reported_text,
            "app_plist_version": plist_version,
            "queried_platform": platform,
        },
        error=(
            None
            if ok
            else (
                f"Expected {expected_label} stable-version platform, found {platform!r}"
                if not platform_ok
                else "Served Chrome Releases not written (no matching v158 stable release or fetch failed)"
            )
        ),
    )


def run_cursor_overlay_check(
    app_binary: Path,
    tracker: ProcessTracker,
    work_dir: Path,
    output_dir: Path,
    base_url: str,
) -> dict[str, Any]:
    if sys.platform != "darwin":
        return make_result(
            "cursor_overlay",
            "headed",
            "not available",
            "not checked on this platform (desktop screencapture is macOS-only)",
            evidence={"platform": sys.platform, "skipped": True},
        )
    port = pick_free_port()
    profile_dir = work_dir / "profile-cursor-overlay"
    profile_dir.mkdir(parents=True, exist_ok=True)
    log_path = work_dir / "cursor-overlay.log"
    cmd = [
        str(app_binary),
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--show-cdp-cursor",
    ]
    proc = None
    cdp: CDPClient | None = None
    try:
        proc = tracker.start("chromium-cursor-overlay", cmd, log_path)
        version_info, err, _ = wait_for_json_version(port, proc, timeout=30.0)
        if version_info is None:
            return make_result(
                "cursor_overlay",
                "headed",
                "fails",
                f"launch failed: {err}",
                evidence={"stderr_tail": tail_file(log_path)},
                error=err,
            )
        cdp = CDPClient(version_info["webSocketDebuggerUrl"], timeout=20.0)
        _, session_id = attach_page_session(cdp)
        navigate_and_wait(cdp, session_id, f"{base_url}/cursor", timeout=20.0)
        time.sleep(0.5)

        page_before = output_dir / "cursor-overlay-page-before.png"
        page_after = output_dir / "cursor-overlay-page-after.png"
        desk_before = output_dir / "cursor-overlay-desktop-before.png"
        desk_after = output_dir / "cursor-overlay-desktop-after.png"
        crop_before = output_dir / "cursor-overlay-crop-before.png"
        crop_after = output_dir / "cursor-overlay-crop-after.png"

        geo = eval_js(
            cdp,
            session_id,
            """(() => ({
              screenX: window.screenX,
              screenY: window.screenY,
              outerWidth: window.outerWidth,
              outerHeight: window.outerHeight,
              innerWidth: window.innerWidth,
              innerHeight: window.innerHeight,
              screenWidth: screen.width,
              screenHeight: screen.height,
              devicePixelRatio: window.devicePixelRatio,
            }))()""",
        ) or {}

        capture_cdp_screenshot(cdp, session_id, page_before)
        run_cmd(["screencapture", "-x", str(desk_before)], timeout=15.0)

        centre = get_view_centre(cdp, session_id)
        move_res = cdp.call(
            "Input.moveTo",
            {"x": 320, "y": 240, "pointerX": centre["x"], "pointerY": centre["y"]},
            session_id=session_id,
            timeout=15.0,
        )
        time.sleep(0.3)

        capture_cdp_screenshot(cdp, session_id, page_after)
        run_cmd(["screencapture", "-x", str(desk_after)], timeout=15.0)

        p_before_sha = hashlib.sha256(page_before.read_bytes()).hexdigest()
        p_after_sha = hashlib.sha256(page_after.read_bytes()).hexdigest()
        d_before_sha = hashlib.sha256(desk_before.read_bytes()).hexdigest() if desk_before.is_file() else None
        d_after_sha = hashlib.sha256(desk_after.read_bytes()).hexdigest() if desk_after.is_file() else None
        page_changed = p_before_sha != p_after_sha
        desk_changed = d_before_sha is not None and d_after_sha is not None and d_before_sha != d_after_sha

        toolbar_height = max(0.0, float(geo.get("outerHeight") or 0) - float(geo.get("innerHeight") or 0))
        target_x = float(move_res.get("x") if move_res.get("x") is not None else 320)
        target_y = float(move_res.get("y") if move_res.get("y") is not None else 240)
        screen_pt_x = float(geo.get("screenX") or 0) + target_x
        screen_pt_y = float(geo.get("screenY") or 0) + toolbar_height + target_y

        crop_box: dict[str, Any] = {}
        crop_before_info: dict[str, Any] = {"ok": False}
        crop_after_info: dict[str, Any] = {"ok": False}
        crop_compare: dict[str, Any] = {"ok": False, "changed": False}

        dims = read_png_dimensions(desk_before) if desk_before.is_file() else None
        if dims and desk_after.is_file():
            img_w, img_h = dims
            sw = float(geo.get("screenWidth") or 0)
            sh = float(geo.get("screenHeight") or 0)
            dpr = float(geo.get("devicePixelRatio") or 1.0)
            scale_x = (img_w / sw) if sw > 0 else dpr
            scale_y = (img_h / sh) if sh > 0 else dpr
            center_px_x = round(screen_pt_x * scale_x)
            center_px_y = round(screen_pt_y * scale_y)
            crop_size = 120
            crop_w = min(crop_size, img_w)
            crop_h = min(crop_size, img_h)
            crop_x = max(0, min(img_w - crop_w, center_px_x - crop_w // 2))
            crop_y = max(0, min(img_h - crop_h, center_px_y - crop_h // 2))
            crop_box = {
                "desktop_dimensions": [img_w, img_h],
                "toolbar_height": toolbar_height,
                "screen_point": [screen_pt_x, screen_pt_y],
                "scale": [round(scale_x, 3), round(scale_y, 3)],
                "center_px": [center_px_x, center_px_y],
                "x": crop_x,
                "y": crop_y,
                "width": crop_w,
                "height": crop_h,
            }
            crop_before_info = crop_png_image(desk_before, crop_before, crop_x, crop_y, crop_w, crop_h)
            crop_after_info = crop_png_image(desk_after, crop_after, crop_x, crop_y, crop_w, crop_h)
            if crop_before_info.get("ok") and crop_after_info.get("ok"):
                crop_compare = compare_png_files(crop_before, crop_after)

        crop_changed = bool(crop_compare.get("ok") and crop_compare.get("changed"))
        verdict = "a cursor shape is drawn" if crop_changed else "nothing drawn at the pointer"
        diff_note = (
            f"diff={crop_compare.get('diff_pixels')}/{crop_compare.get('total_pixels')}px"
            if crop_compare.get("method") == "pixels"
            else f"method={crop_compare.get('method')}"
        )
        summary = (
            f"{verdict} ({diff_note}, moveTo={move_res.get('outcome')}, "
            f"pageChanged={page_changed}, desktopChanged={desk_changed})"
        )
        return make_result(
            "cursor_overlay",
            "headed",
            "works" if crop_changed else "fails",
            summary,
            evidence={
                "verdict": verdict,
                "moveTo": move_res,
                "geometry": geo,
                "crop_box": crop_box,
                "crop_before": crop_before.name if crop_before.is_file() else None,
                "crop_after": crop_after.name if crop_after.is_file() else None,
                "crop_before_info": crop_before_info,
                "crop_after_info": crop_after_info,
                "crop_compare": crop_compare,
                "page_before": page_before.name,
                "page_after": page_after.name,
                "desktop_before": desk_before.name if desk_before.is_file() else None,
                "desktop_after": desk_after.name if desk_after.is_file() else None,
                "page_changed": page_changed,
                "desktop_changed": desk_changed,
            },
            error=None if crop_changed else verdict,
        )
    except Exception as exc:
        return make_result("cursor_overlay", "headed", classify_error_status(exc), str(exc), error=str(exc))
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None:
            tracker.stop(proc)


# ---------------------------------------------------------------------------
# Private identity layer probe (no-seed, seeded, seeded+hostile, determinism)
# ---------------------------------------------------------------------------

IDENTITY_LAYER_SEED = "12345"
IDENTITY_WINDOWS_FONTS = ("Segoe UI", "Calibri", "Consolas")
IDENTITY_MAC_FONTS = ("Helvetica Neue", "SF Pro Text", "Menlo")
IDENTITY_ALL_FONTS = IDENTITY_WINDOWS_FONTS + IDENTITY_MAC_FONTS

# Switch names for GPU vendor/renderer and font bundle are NOT declared in
# patches/public/0001-switch-resolver.patch or any other public patch, so we
# do not guess them here. Extra switches can be passed via --hostile-switch.
UNDECLARED_PUBLIC_HOSTILE_SWITCHES = (
    "gpu_vendor",
    "gpu_renderer",
    "font_bundle",
)

IDENTITY_LAYER_JS = r"""
(async () => {
  async function sha256Hex(uint8) {
    if (window.crypto && crypto.subtle && crypto.subtle.digest) {
      const digest = await crypto.subtle.digest('SHA-256', uint8);
      return Array.from(new Uint8Array(digest)).map(b => b.toString(16).padStart(2, '0')).join('');
    }
    // Deterministic FNV-1a fallback if crypto.subtle is unavailable.
    let h1 = 0x811c9dc5;
    let h2 = 0x811c9dc5;
    for (let i = 0; i < uint8.length; i++) {
      h1 ^= uint8[i];
      h1 = Math.imul(h1, 0x01000193) >>> 0;
      h2 ^= uint8[uint8.length - 1 - i];
      h2 = Math.imul(h2, 0x01000193) >>> 0;
    }
    return 'fnv-' + h1.toString(16).padStart(8, '0') + h2.toString(16).padStart(8, '0');
  }

  // 1. WebGL unmasked vendor & renderer + WebGL triangle readPixels hash
  let webgl = { unmaskedVendor: null, unmaskedRenderer: null, vendor: null, renderer: null, contextType: null };
  let webglCanvasHash = null;
  let webglPixelsNonZero = false;
  try {
    const glCanvas = document.createElement('canvas');
    glCanvas.width = 128;
    glCanvas.height = 128;
    let gl = glCanvas.getContext('webgl2', { preserveDrawingBuffer: true });
    let ctxType = 'webgl2';
    if (!gl) {
      gl = glCanvas.getContext('webgl', { preserveDrawingBuffer: true });
      ctxType = 'webgl';
    }
    if (gl) {
      const ext = gl.getExtension('WEBGL_debug_renderer_info');
      webgl = {
        unmaskedVendor: ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : null,
        unmaskedRenderer: ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : null,
        vendor: gl.getParameter(gl.VENDOR),
        renderer: gl.getParameter(gl.RENDERER),
        contextType: ctxType,
      };
      const vsSrc = `
        attribute vec2 a_pos;
        attribute vec3 a_col;
        varying vec3 v_col;
        void main() {
          v_col = a_col;
          gl_Position = vec4(a_pos, 0.0, 1.0);
        }
      `;
      const fsSrc = `
        precision mediump float;
        varying vec3 v_col;
        void main() {
          gl_FragColor = vec4(v_col, 1.0);
        }
      `;
      const vs = gl.createShader(gl.VERTEX_SHADER);
      gl.shaderSource(vs, vsSrc);
      gl.compileShader(vs);
      const fs = gl.createShader(gl.FRAGMENT_SHADER);
      gl.shaderSource(fs, fsSrc);
      gl.compileShader(fs);
      const prog = gl.createProgram();
      gl.attachShader(prog, vs);
      gl.attachShader(prog, fs);
      gl.linkProgram(prog);
      gl.useProgram(prog);
      const verts = new Float32Array([
         0.0,  0.75, 1.0, 0.2, 0.1,
        -0.75, -0.65, 0.1, 0.9, 0.3,
         0.75, -0.65, 0.2, 0.3, 1.0,
      ]);
      const buf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, verts, gl.STATIC_DRAW);
      const posLoc = gl.getAttribLocation(prog, 'a_pos');
      const colLoc = gl.getAttribLocation(prog, 'a_col');
      gl.enableVertexAttribArray(posLoc);
      gl.vertexAttribPointer(posLoc, 2, gl.FLOAT, false, 20, 0);
      gl.enableVertexAttribArray(colLoc);
      gl.vertexAttribPointer(colLoc, 3, gl.FLOAT, false, 20, 8);
      gl.viewport(0, 0, 128, 128);
      gl.clearColor(0.08, 0.12, 0.18, 1.0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
      gl.finish();
      const pixels = new Uint8Array(128 * 128 * 4);
      gl.readPixels(0, 0, 128, 128, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
      for (let i = 0; i < pixels.length; i++) {
        if (pixels[i] !== 0) { webglPixelsNonZero = true; break; }
      }
      webglCanvasHash = await sha256Hex(pixels);
    }
  } catch (e) {
    webgl.error = String(e);
  }

  // 2. WebGPU adapter info
  let webgpu = 'no adapter';
  try {
    if (navigator.gpu && navigator.gpu.requestAdapter) {
      const adapter = await navigator.gpu.requestAdapter();
      if (adapter) {
        let info = adapter.info || null;
        if (!info && typeof adapter.requestAdapterInfo === 'function') {
          info = await adapter.requestAdapterInfo();
        }
        webgpu = {
          vendor: info ? (info.vendor ?? '') : '',
          architecture: info ? (info.architecture ?? '') : '',
          device: info ? (info.device ?? '') : '',
          description: info ? (info.description ?? '') : '',
        };
      }
    }
  } catch (e) {
    webgpu = 'no adapter';
  }

  // 3. Hardware, screen, languages
  const screenInfo = {
    width: screen.width,
    height: screen.height,
    availWidth: screen.availWidth,
    availHeight: screen.availHeight,
    devicePixelRatio: window.devicePixelRatio,
    colorDepth: screen.colorDepth,
  };

  // 4. Installed-font probes (width vs generic fallbacks)
  const fontNames = ['Segoe UI', 'Calibri', 'Consolas', 'Helvetica Neue', 'SF Pro Text', 'Menlo'];
  const fallbacks = ['monospace', 'sans-serif', 'serif'];
  const probeText = 'mmmmmmmmmmlli1234567890WM@#&';
  const fonts = {};
  try {
    const fCanvas = document.createElement('canvas');
    const fCtx = fCanvas.getContext('2d');
    const baseWidths = {};
    for (const fb of fallbacks) {
      fCtx.font = `72px ${fb}`;
      baseWidths[fb] = fCtx.measureText(probeText).width;
    }
    for (const name of fontNames) {
      const widths = {};
      const deltas = {};
      let installed = false;
      for (const fb of fallbacks) {
        fCtx.font = `72px "${name}", ${fb}`;
        const w = fCtx.measureText(probeText).width;
        const d = Number((w - baseWidths[fb]).toFixed(3));
        widths[fb] = Number(w.toFixed(3));
        deltas[fb] = d;
        if (Math.abs(d) > 0.01) installed = true;
      }
      fonts[name] = { installed, widths, deltas };
    }
  } catch (e) {
    fonts._error = String(e);
  }

  // 5. AudioContext sampleRate & baseLatency
  let audio = { sampleRate: null, baseLatency: null };
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (AC) {
      const ac = new AC();
      audio = {
        sampleRate: ac.sampleRate ?? null,
        baseLatency: ac.baseLatency ?? null,
      };
      await ac.close().catch(() => {});
    }
  } catch (e) {
    audio = { sampleRate: null, baseLatency: null, error: String(e) };
  }

  // 6. 2D canvas text drawing hash
  let canvas2dHash = null;
  try {
    const c2 = document.createElement('canvas');
    c2.width = 300;
    c2.height = 100;
    const ctx = c2.getContext('2d');
    const grad = ctx.createLinearGradient(0, 0, 300, 100);
    grad.addColorStop(0, '#0f172a');
    grad.addColorStop(1, '#1e3a8a');
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, 300, 100);
    ctx.fillStyle = '#f59e0b';
    ctx.beginPath();
    ctx.arc(250, 50, 26, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = '#f8fafc';
    ctx.font = '18px sans-serif';
    ctx.fillText('Chromaphore Identity 123 !@#', 14, 56);
    const imgData = ctx.getImageData(0, 0, 300, 100).data;
    canvas2dHash = await sha256Hex(new Uint8Array(imgData.buffer, imgData.byteOffset, imgData.byteLength));
  } catch (e) {
    canvas2dHash = null;
  }

  return {
    href: location.href,
    webgl,
    webgpu,
    hardwareConcurrency: navigator.hardwareConcurrency ?? null,
    deviceMemory: navigator.deviceMemory ?? null,
    screen: screenInfo,
    fonts,
    languages: Array.from(navigator.languages || []),
    audio,
    canvas2dHash,
    webglCanvasHash,
    webglPixelsNonZero,
  };
})()
"""


def evaluate_identity_layer_probe(
    probe: dict[str, Any],
    *,
    platform: str = sys.platform,
) -> tuple[bool, list[str], str]:
    """Evaluates a private-identity probe dict; enforces no-Windows-leak rules on macOS."""
    issues: list[str] = []
    webgl = probe.get("webgl") or {}
    renderer = str(webgl.get("unmaskedRenderer") or webgl.get("renderer") or "")
    webgpu = probe.get("webgpu")
    fonts = probe.get("fonts") or {}
    detected_win_fonts = [
        f for f in IDENTITY_WINDOWS_FONTS if isinstance(fonts.get(f), dict) and fonts[f].get("installed") is True
    ]

    if platform == "darwin":
        r_low = renderer.lower()
        has_apple = "apple" in r_low
        if "direct3d" in r_low or "d3d11" in r_low:
            issues.append(f"Windows WebGL renderer on Mac: {renderer!r}")
        elif not has_apple and any(tok in r_low for tok in ("nvidia", "intel(r)", "amd")):
            issues.append(f"Non-Apple Windows-flavoured WebGL renderer on Mac: {renderer!r}")

        if isinstance(webgpu, dict):
            arch_l = str(webgpu.get("architecture") or "").strip().lower()
            vendor_l = str(webgpu.get("vendor") or "").strip().lower()
            is_win_vendor = any(v in vendor_l for v in ("nvidia", "amd", "intel", "microsoft"))
            is_apple_arch = (
                "apple" in arch_l
                or arch_l.startswith("metal")
                or (vendor_l == "apple" and (arch_l == "" or arch_l.startswith("common")))
            )
            if is_win_vendor or (arch_l and not is_apple_arch):
                issues.append(
                    f"Non-Apple WebGPU adapter on Mac: vendor={webgpu.get('vendor')!r}, "
                    f"architecture={webgpu.get('architecture')!r}"
                )

        if detected_win_fonts:
            issues.append(f"Windows fonts detected on Mac: {detected_win_fonts}")

    if isinstance(webgpu, dict):
        gpu_desc = f"{webgpu.get('vendor') or '?'}/{webgpu.get('architecture') or '?'}"
    else:
        gpu_desc = str(webgpu)

    scr = probe.get("screen") or {}
    aud = probe.get("audio") or {}
    h2d = str(probe.get("canvas2dHash") or "")[:12]
    hwgl = str(probe.get("webglCanvasHash") or "")[:12]
    summary = (
        f"gl={renderer or 'none'}, webgpu={gpu_desc}, "
        f"hw={probe.get('hardwareConcurrency')}c/{probe.get('deviceMemory')}GB, "
        f"scr={scr.get('width')}x{scr.get('height')}@{scr.get('devicePixelRatio')}x, "
        f"winFonts={detected_win_fonts}, lang={probe.get('languages')}, "
        f"audio={aud.get('sampleRate')}Hz/{aud.get('baseLatency')}, "
        f"c2d={h2d or 'none'}, wgl={hwgl or 'none'}"
    )
    return len(issues) == 0, issues, summary


def evaluate_canvas_determinism(
    no_seed: dict[str, Any] | None,
    seeded_1: dict[str, Any] | None,
    seeded_2: dict[str, Any] | None,
) -> dict[str, Any]:
    """Computes informational canvas-hash comparisons (not pass/fail)."""
    def _pair(a: dict[str, Any] | None, b: dict[str, Any] | None, key: str) -> bool | None:
        if not a or not b:
            return None
        va, vb = a.get(key), b.get(key)
        if not va or not vb:
            return None
        return va == vb

    same_2d_vs_noseed = _pair(no_seed, seeded_1, "canvas2dHash")
    same_wgl_vs_noseed = _pair(no_seed, seeded_1, "webglCanvasHash")
    same_2d_seeded = _pair(seeded_1, seeded_2, "canvas2dHash")
    same_wgl_seeded = _pair(seeded_1, seeded_2, "webglCanvasHash")

    diff_2d = (not same_2d_vs_noseed) if same_2d_vs_noseed is not None else None
    diff_wgl = (not same_wgl_vs_noseed) if same_wgl_vs_noseed is not None else None

    summary = (
        f"noSeed!=seeded: 2d={diff_2d}, webgl={diff_wgl}; "
        f"sameSeedMatch: 2d={same_2d_seeded}, webgl={same_wgl_seeded} (info)"
    )
    return make_result(
        "identity_canvas_determinism",
        "headless",
        "works",
        summary,
        evidence={
            "informational": True,
            "seed": IDENTITY_LAYER_SEED,
            "no_seed_vs_seeded_2d_differs": diff_2d,
            "no_seed_vs_seeded_webgl_differs": diff_wgl,
            "same_seed_2d_matches": same_2d_seeded,
            "same_seed_webgl_matches": same_wgl_seeded,
            "hashes": {
                "no_seed": {
                    "canvas2dHash": (no_seed or {}).get("canvas2dHash"),
                    "webglCanvasHash": (no_seed or {}).get("webglCanvasHash"),
                },
                "seeded_1": {
                    "canvas2dHash": (seeded_1 or {}).get("canvas2dHash"),
                    "webglCanvasHash": (seeded_1 or {}).get("webglCanvasHash"),
                },
                "seeded_2": {
                    "canvas2dHash": (seeded_2 or {}).get("canvas2dHash"),
                    "webglCanvasHash": (seeded_2 or {}).get("webglCanvasHash"),
                },
            },
        },
    )


def _launch_identity_probe(
    app_binary: Path,
    tracker: ProcessTracker,
    work_dir: Path,
    label: str,
    extra_switches: list[str],
    *,
    url: str = "https://example.com",
) -> tuple[dict[str, Any] | None, str | None]:
    port = pick_free_port()
    profile_dir = work_dir / f"profile-{label}"
    profile_dir.mkdir(parents=True, exist_ok=True)
    log_path = work_dir / f"{label}.log"

    cmd = [
        str(app_binary),
        "--headless=new",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        *extra_switches,
    ]
    if sys.platform.startswith("linux"):
        cmd.extend([
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-software-rasterizer",
        ])

    proc = None
    cdp: CDPClient | None = None
    try:
        proc = tracker.start(f"chromium-{label}", cmd, log_path)
        version_info, err, _ = wait_for_json_version(port, proc, timeout=45.0)
        if version_info is None:
            return None, f"launch failed: {err}"
        cdp = CDPClient(version_info["webSocketDebuggerUrl"], timeout=20.0)
        _, session_id = attach_page_session(cdp)
        navigate_and_wait(cdp, session_id, url, timeout=25.0)
        data = eval_js(cdp, session_id, IDENTITY_LAYER_JS, await_promise=True, timeout=25.0)
        if not isinstance(data, dict):
            return None, f"unexpected probe result: {data!r}"
        return data, None
    except Exception as exc:
        return None, str(exc)
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None:
            tracker.stop(proc)


def run_identity_layer_checks(
    app_binary: Path,
    tracker: ProcessTracker,
    work_dir: Path,
    *,
    hostile_switches: list[str] | None = None,
    url: str = "https://example.com",
) -> list[dict[str, Any]]:
    """Launches the browser no-seed, seeded (x2 for determinism), and seeded+hostile on https://example.com."""
    results: list[dict[str, Any]] = []
    extra_hostile = list(hostile_switches or [])

    configs: list[tuple[str, str, list[str], dict[str, Any]]] = [
        ("identity_no_seed", "id-no-seed", [], {}),
        ("identity_seeded", "id-seeded-1", [f"--fingerprint-seed={IDENTITY_LAYER_SEED}"], {}),
        (
            "identity_seeded_hostile",
            "id-seeded-hostile",
            [f"--fingerprint-seed={IDENTITY_LAYER_SEED}", *extra_hostile],
            {
                "undeclared_public_switches": list(UNDECLARED_PUBLIC_HOSTILE_SWITCHES),
                "note": (
                    "GPU vendor/renderer and font-bundle switches are not declared in "
                    "patches/public/0001-switch-resolver.patch or other public patches, so none were guessed."
                ),
            },
        ),
    ]

    probes: dict[str, dict[str, Any] | None] = {}
    for feature_name, label, switches, extra_ev in configs:
        log(f"Running {feature_name} ({switches or 'no fingerprint switch'})")
        probe, err = _launch_identity_probe(app_binary, tracker, work_dir, label, switches, url=url)
        probes[feature_name] = probe
        if err or probe is None:
            results.append(
                make_result(
                    feature_name,
                    "headless",
                    "fails",
                    f"probe failed: {err}",
                    evidence={"switches": switches, **extra_ev},
                    error=err,
                )
            )
            continue
        ok, issues, summary = evaluate_identity_layer_probe(probe, platform=sys.platform)
        if feature_name == "identity_seeded_hostile" and not extra_hostile:
            summary += " [no public GPU/font switches declared]"
        results.append(
            make_result(
                feature_name,
                "headless",
                "works" if ok else "fails",
                summary,
                evidence={
                    "switches": switches,
                    "probe": probe,
                    "issues": issues,
                    **extra_ev,
                },
                error="; ".join(issues) if issues else None,
            )
        )

    # Second launch with the same seed to check canvas hash determinism.
    log(f"Running identity_seeded repeat (--fingerprint-seed={IDENTITY_LAYER_SEED}) for canvas determinism")
    seeded_2, _ = _launch_identity_probe(
        app_binary,
        tracker,
        work_dir,
        "id-seeded-2",
        [f"--fingerprint-seed={IDENTITY_LAYER_SEED}"],
        url=url,
    )
    results.append(
        evaluate_canvas_determinism(
            probes.get("identity_no_seed"),
            probes.get("identity_seeded"),
            seeded_2,
        )
    )
    return results


# ---------------------------------------------------------------------------
# Suite runner (callable directly against a live browser or a local stub)
# ---------------------------------------------------------------------------

def run_mode_suite(
    cdp: CDPClient,
    target_id: str,
    session_id: str,
    mode: str,
    base_url: str,
    work_dir: Path,
    output_dir: Path,
    *,
    browser_pid: int | None = None,
    profile_dir: Path | None = None,
    plist_version: str | None = None,
    browser_version: str | None = None,
    app_binary: Path | None = None,
    skip_external_https: bool = False,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    results.extend(test_pointer_input(cdp, session_id, mode, base_url))
    results.append(test_typing(cdp, session_id, mode, base_url))
    results.append(test_paste(cdp, session_id, mode, base_url))
    results.append(test_paste_cmd_v(cdp, session_id, mode, base_url))
    results.append(test_agent_snapshot(cdp, session_id, mode, base_url, output_dir))
    results.append(test_recording(cdp, session_id, mode, base_url, work_dir))
    results.append(test_video_recording(cdp, target_id, session_id, mode, base_url, output_dir))
    results.append(test_frame_stream(cdp, session_id, mode, base_url))
    results.append(test_agent_fetch(cdp, mode, base_url, output_dir, browser_pid))
    if mode == "headless":
        results.append(test_headless_identity(cdp, session_id, base_url))
    if not skip_external_https:
        results.append(test_identity_https(cdp, session_id, mode))
    results.append(test_speech_voices(cdp, session_id, mode, base_url, skip_external_https=skip_external_https))
    results.append(
        test_version_numbers(
            cdp,
            session_id,
            mode,
            base_url,
            browser_version,
            plist_version,
            skip_external_https=skip_external_https,
        )
    )
    results.append(test_private_clipboard(cdp, session_id, mode))
    results.append(test_permission_dismissal(cdp, session_id, mode, base_url))
    results.append(test_dialog_handling(cdp, session_id, mode, base_url))
    results.append(test_print_preview_cancel(cdp, mode, base_url))
    results.append(test_canvas_text(cdp, session_id, mode, base_url))
    if mode == "headless" and profile_dir is not None:
        results.append(test_stable_version_lookup(profile_dir, plist_version, app_binary))
    return results


def launch_and_run_mode(
    app_binary: Path,
    tracker: ProcessTracker,
    mode: str,
    work_dir: Path,
    output_dir: Path,
    base_url: str,
    plist_version: str | None,
) -> tuple[bool, dict[str, Any], list[dict[str, Any]]]:
    port = pick_free_port()
    profile_dir = work_dir / f"profile-{mode}"
    profile_dir.mkdir(parents=True, exist_ok=True)
    log_path = work_dir / f"{mode}.log"

    cmd = [
        str(app_binary),
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--private-clipboard",
        "--dismiss-permission-prompts",
        "--cancel-print-preview",
        "--enable-canvas-text-record",
        "--movement-persona-seed=424242",
    ]
    if mode == "headless":
        cmd.insert(1, "--headless=new")
    if sys.platform.startswith("linux"):
        cmd.extend([
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-software-rasterizer",
        ])
        if mode == "headed" and not os.environ.get("DISPLAY"):
            xvfb = shutil.which("xvfb-run")
            if xvfb:
                cmd = [xvfb, "-a", "-s", "-screen 0 1920x1080x24", *cmd]

    launch_info: dict[str, Any] = {"mode": mode, "launched": False, "port": port}
    proc = None
    cdp: CDPClient | None = None
    try:
        proc = tracker.start(f"chromium-{mode}", cmd, log_path)
        version_info, err, elapsed_ms = wait_for_json_version(port, proc, timeout=45.0)
        if version_info is None:
            launch_info.update({
                "elapsed_ms": elapsed_ms,
                "error": err,
                "stderr_tail": tail_file(log_path),
            })
            return False, launch_info, []

        launch_info.update({
            "launched": True,
            "pid": proc.pid,
            "elapsed_ms": elapsed_ms,
            "browser": version_info.get("Browser"),
        })
        log(f"[{mode}] /json/version ready in {elapsed_ms} ms: {version_info.get('Browser')}")

        cdp = CDPClient(version_info["webSocketDebuggerUrl"], timeout=20.0)
        target_id, session_id = attach_page_session(cdp)
        results = run_mode_suite(
            cdp,
            target_id,
            session_id,
            mode,
            base_url,
            work_dir,
            output_dir,
            browser_pid=proc.pid,
            profile_dir=profile_dir,
            plist_version=plist_version,
            browser_version=version_info.get("Browser"),
            app_binary=app_binary,
        )
        return True, launch_info, results
    except Exception as exc:
        launch_info["error"] = str(exc)
        launch_info["stderr_tail"] = tail_file(log_path)
        return launch_info["launched"], launch_info, []
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None:
            tracker.stop(proc)


# ---------------------------------------------------------------------------
# Report rendering
# ---------------------------------------------------------------------------

def render_features_markdown(report: dict[str, Any]) -> str:
    meta = report.get("meta", {})
    platform = meta.get("platform", sys.platform)
    platform_titles = {
        "darwin": "macOS",
        "win32": "Windows",
        "linux": "Linux",
    }
    title_plat = platform_titles.get(platform, platform)
    lines = [
        f"# Chromaphore {title_plat} Feature Probe Report",
        "",
        f"- **Run ID:** `{meta.get('run_id', '')}`",
        f"- **Artifact:** `{meta.get('artifact_name', '')}`",
        f"- **Timestamp (UTC):** `{meta.get('started_at', '')}`",
        f"- **Overall job status:** `{report.get('job_status', 'unknown')}`",
    ]
    if platform != "darwin":
        lines.append(f"- **Platform:** `{platform}`")
    if meta.get("release"):
        lines.append(f"- **Release:** `{meta.get('release')}`")
    pkg = report.get("package", {})
    if pkg.get("version"):
        lines.append(f"- **App:** `{pkg.get('bundle_id', '?')}` version `{pkg.get('version', '?')}`")
    if meta.get("knows_fingerprint_seed") is False:
        lines.append(
            "- **Identity layer:** browser does not know `--fingerprint-seed` "
            "(public-commits build; identity rows verify native values)"
        )
    elif meta.get("knows_fingerprint_seed") is True:
        lines.append("- **Identity layer:** browser recognizes `--fingerprint-seed`")
    if meta.get("build_note"):
        lines.extend(["", f"> **Note:** {meta['build_note']}"])
    if report.get("fatal_error"):
        lines.extend(["", f"> **Fatal error:** {report['fatal_error']}"])

    results = report.get("results", [])
    works = sum(1 for r in results if r.get("status") == "works")
    fails = sum(1 for r in results if r.get("status") == "fails")
    na = sum(1 for r in results if r.get("status") == "not available")
    lines.extend([
        f"- **Summary:** `{works}` works / `{fails}` fails / `{na}` not available (total `{len(results)}`)",
        "",
        "## Feature Matrix",
        "",
        "| Feature | Mode | Status | Evidence |",
        "| --- | --- | --- | --- |",
    ])
    for r in results:
        ev = str(r.get("summary") or r.get("error") or "").replace("|", "\\|").replace("\n", " ")
        if len(ev) > 180:
            ev = ev[:177] + "..."
        lines.append(f"| `{r.get('feature')}` | {r.get('mode')} | **{r.get('status')}** | {ev} |")

    # One section per feature with its full evidence (grouped in order of first appearance).
    feature_order: list[str] = []
    by_feature: dict[str, list[dict[str, Any]]] = {}
    for r in results:
        feat = str(r.get("feature") or "unknown")
        if feat not in by_feature:
            feature_order.append(feat)
            by_feature[feat] = []
        by_feature[feat].append(r)

    if feature_order:
        lines.extend(["", "## Feature Evidence"])
        for feat in feature_order:
            lines.extend(["", f"### `{feat}`"])
            for r in by_feature[feat]:
                lines.append(f"- **{r.get('mode')}** — **{r.get('status')}**: {r.get('summary') or ''}")
                if r.get("error"):
                    lines.append(f"  - Error: `{r['error']}`")
                evidence = r.get("evidence") or {}
                if evidence:
                    lines.append("```json")
                    lines.append(json.dumps(evidence, indent=2, ensure_ascii=False))
                    lines.append("```")

    crashes = report.get("crash_reports", [])
    lines.extend(["", f"## Crash Reports ({len(crashes)})", ""])
    if crashes:
        for item in crashes:
            lines.append(f"- `{item.get('file')}` ({item.get('bytes', '?')} bytes)")
    elif platform != "darwin":
        lines.append("Not checked on this platform (macOS DiagnosticReports only).")
    else:
        lines.append("None created during the run.")
    lines.append("")
    return "\n".join(lines)


def _find_binary_in_dir(search_dir: Path) -> Path | None:
    if sys.platform == "win32":
        direct = search_dir / "chrome.exe"
        if direct.is_file():
            return direct
        matches = sorted(search_dir.rglob("chrome.exe"), key=lambda p: len(p.parts))
        return matches[0] if matches else None
    # Linux: prefer chromaphore/chrome or chrome executable
    for rel in (Path("chromaphore") / "chrome", Path("chrome")):
        cand = search_dir / rel
        if cand.is_file():
            return cand
    matches = sorted(
        (p for p in search_dir.rglob("chrome") if p.is_file() and os.access(p, os.X_OK)),
        key=lambda p: len(p.parts),
    )
    return matches[0] if matches else None


def unpack_artifact(artifact_dir: Path, work_dir: Path) -> tuple[Path | None, dict[str, Any], str | None]:
    pkg: dict[str, Any] = {}
    if not artifact_dir.is_dir():
        return None, pkg, f"Artifact directory does not exist: {artifact_dir}"
    enc_files = sorted(artifact_dir.glob("*.enc"))
    if enc_files:
        names = ", ".join(p.name for p in enc_files)
        return None, pkg, f"Encrypted artifact ({names}) is not supported."

    if sys.platform == "darwin":
        archives = sorted(artifact_dir.glob("*.tar.xz"))
        if len(archives) != 1:
            return None, pkg, f"Expected exactly one .tar.xz in {artifact_dir}, found {[p.name for p in archives]}"
        archive = archives[0]
        pkg["archive"] = archive.name

        unpack_dir = work_dir / "unpacked"
        unpack_dir.mkdir(parents=True, exist_ok=True)
        log(f"Unpacking {archive.name}")
        rc, out = run_cmd(["tar", "-xf", str(archive), "-C", str(unpack_dir)], timeout=300.0)
        if rc != 0:
            return None, pkg, f"Failed to unpack {archive.name}: {out}"

        app_dir = unpack_dir / "Chromium.app"
        if not app_dir.is_dir():
            return None, pkg, f"Missing Chromium.app after unpacking {archive.name}"

        run_cmd(["xattr", "-cr", str(app_dir)], timeout=60.0)

        executable_name = "Chromium"
        plist_path = app_dir / "Contents" / "Info.plist"
        try:
            with open(plist_path, "rb") as f:
                plist_data = plistlib.load(f)
            pkg["version"] = plist_data.get("CFBundleShortVersionString")
            pkg["bundle_id"] = plist_data.get("CFBundleIdentifier")
            executable_name = plist_data.get("CFBundleExecutable") or "Chromium"
        except Exception as exc:
            pkg["plist_error"] = str(exc)

        app_binary = app_dir / "Contents" / "MacOS" / executable_name
        if not app_binary.is_file():
            return None, pkg, f"App binary not found at {app_binary}"
        return app_binary, pkg, None

    # Windows / Linux: accept an already-unpacked directory or unpack a .zip / .tar.xz archive.
    existing = _find_binary_in_dir(artifact_dir)
    if existing is not None:
        pkg["binary"] = str(existing)
        return existing, pkg, None

    unpack_dir = work_dir / "unpacked"
    unpack_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        zips = sorted(artifact_dir.glob("*.zip"))
        if len(zips) != 1:
            return None, pkg, f"Expected unpacked chrome.exe or one .zip in {artifact_dir}, found {[p.name for p in zips]}"
        archive = zips[0]
        pkg["archive"] = archive.name
        log(f"Unpacking {archive.name}")
        try:
            with zipfile.ZipFile(archive, "r") as zf:
                zf.extractall(unpack_dir)
        except Exception as exc:
            return None, pkg, f"Failed to unpack {archive.name}: {exc}"
    else:
        archives = sorted(artifact_dir.glob("*.tar.xz"))
        if len(archives) != 1:
            return None, pkg, f"Expected unpacked chrome or one .tar.xz in {artifact_dir}, found {[p.name for p in archives]}"
        archive = archives[0]
        pkg["archive"] = archive.name
        log(f"Unpacking {archive.name}")
        rc, out = run_cmd(["tar", "-xf", str(archive), "-C", str(unpack_dir)], timeout=300.0)
        if rc != 0:
            return None, pkg, f"Failed to unpack {archive.name}: {out}"

    app_binary = _find_binary_in_dir(unpack_dir)
    if app_binary is None:
        return None, pkg, f"Browser binary not found after unpacking {pkg.get('archive', artifact_dir)}"
    pkg["binary"] = str(app_binary)
    return app_binary, pkg, None


def locate_unpacked_app(unpacked_dir: Path) -> tuple[Path | None, dict[str, Any], str | None]:
    pkg: dict[str, Any] = {"unpacked_dir": str(unpacked_dir)}
    if not unpacked_dir.is_dir():
        return None, pkg, f"Unpacked directory does not exist: {unpacked_dir}"
    if sys.platform == "darwin":
        app_dir = unpacked_dir / "Chromium.app"
        if not app_dir.is_dir():
            return None, pkg, f"Missing Chromium.app in {unpacked_dir}"
        run_cmd(["xattr", "-cr", str(app_dir)], timeout=60.0)
        executable_name = "Chromium"
        plist_path = app_dir / "Contents" / "Info.plist"
        try:
            with open(plist_path, "rb") as f:
                plist_data = plistlib.load(f)
            pkg["version"] = plist_data.get("CFBundleShortVersionString")
            pkg["bundle_id"] = plist_data.get("CFBundleIdentifier")
            executable_name = plist_data.get("CFBundleExecutable") or "Chromium"
        except Exception as exc:
            pkg["plist_error"] = str(exc)
        app_binary = app_dir / "Contents" / "MacOS" / executable_name
        if not app_binary.is_file():
            return None, pkg, f"App binary not found at {app_binary}"
        return app_binary, pkg, None

    existing = _find_binary_in_dir(unpacked_dir)
    if existing is None:
        return None, pkg, f"Browser binary not found in {unpacked_dir}"
    pkg["binary"] = str(existing)
    return existing, pkg, None


def main() -> int:
    parser = argparse.ArgumentParser(description="Feature probe for Chromaphore builds")
    parser.add_argument("--artifact-dir", default="", help="Directory with downloaded or unpacked artifact files")
    parser.add_argument("--unpacked-dir", default="", help="Directory with already-unpacked Chromium.app")
    parser.add_argument("--binary", default="", help="Direct path to browser executable (optional on Windows/Linux)")
    parser.add_argument("--output-dir", required=True, help="Directory for feature report, screenshots, and video")
    parser.add_argument("--run-id", default="", help="Source workflow run ID")
    parser.add_argument("--artifact-name", default="", help="Source artifact name")
    parser.add_argument("--release", default="", help="Release tag (for baseline runs)")
    parser.add_argument("--build-note", default="", help="Header note describing build scope differences")
    parser.add_argument(
        "--hostile-switch",
        action="append",
        default=[],
        help="Optional extra hostile switch for the identity_seeded_hostile launch (repeatable)",
    )
    args = parser.parse_args()

    if not args.artifact_dir and not args.binary and not args.unpacked_dir:
        parser.error("Either --artifact-dir, --unpacked-dir, or --binary is required.")

    artifact_dir = Path(args.artifact_dir).resolve() if args.artifact_dir else None
    pre_unpacked_dir = Path(args.unpacked_dir).resolve() if args.unpacked_dir else None
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    diag_dir: Path | None = (
        Path.home() / "Library" / "Logs" / "DiagnosticReports" if sys.platform == "darwin" else None
    )
    diag_before = snapshot_diagnostic_reports(diag_dir) if diag_dir is not None else {}
    start_wall = time.time()

    meta: dict[str, Any] = {
        "run_id": args.run_id,
        "artifact_name": args.artifact_name,
        "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "platform": sys.platform,
    }
    if args.release:
        meta["release"] = args.release
    if args.build_note:
        meta["build_note"] = args.build_note

    report: dict[str, Any] = {
        "meta": meta,
        "job_status": "failed",
        "fatal_error": None,
        "package": {},
        "launches": {},
        "results": [],
        "crash_reports": [],
    }

    tracker = ProcessTracker()
    work_dir = Path(tempfile.mkdtemp(prefix="chromaphore-features-"))
    server, base_url = start_local_server()
    exit_code = 1

    try:
        if args.binary:
            bin_path = Path(args.binary).resolve()
            if not bin_path.is_file():
                app_binary, pkg, err = None, {}, f"Browser binary not found: {bin_path}"
            else:
                app_binary, pkg, err = bin_path, {"binary": str(bin_path)}, None
        elif pre_unpacked_dir is not None:
            app_binary, pkg, err = locate_unpacked_app(pre_unpacked_dir)
        else:
            assert artifact_dir is not None
            app_binary, pkg, err = unpack_artifact(artifact_dir, work_dir)
        report["package"] = pkg
        if err or app_binary is None:
            report["fatal_error"] = err or "Unable to locate app binary"
            log(f"ERROR: {report['fatal_error']}")
            return 1

        log(f"Local test server listening at {base_url}")

        knows_seed = _binary_has_switch(app_binary, "fingerprint-seed")
        report["meta"]["knows_fingerprint_seed"] = knows_seed
        log(f"Binary knows --fingerprint-seed: {knows_seed}")

        # 1. Headless feature suite
        log("Starting headless feature suite")
        hl_ok, hl_info, hl_results = launch_and_run_mode(
            app_binary, tracker, "headless", work_dir, output_dir, base_url, pkg.get("version")
        )
        report["launches"]["headless"] = hl_info
        report["results"].extend(hl_results)

        # 2. Headed feature suite
        log("Starting headed feature suite")
        hd_ok, hd_info, hd_results = launch_and_run_mode(
            app_binary, tracker, "headed", work_dir, output_dir, base_url, pkg.get("version")
        )
        report["launches"]["headed"] = hd_info
        report["results"].extend(hd_results)

        # 3. Dedicated headed --show-cdp-cursor check
        log("Starting headed cursor-overlay check (--show-cdp-cursor)")
        report["results"].append(
            run_cursor_overlay_check(app_binary, tracker, work_dir, output_dir, base_url)
        )

        # 4. Private identity layer checks (no-seed, seeded, seeded+hostile, determinism)
        log("Starting private identity layer checks")
        report["results"].extend(
            run_identity_layer_checks(
                app_binary,
                tracker,
                work_dir,
                hostile_switches=args.hostile_switch,
            )
        )

        if hl_ok or hd_ok:
            report["job_status"] = "passed"
            exit_code = 0
        else:
            report["fatal_error"] = "Browser failed to launch in both headless and headed modes."
            report["job_status"] = "failed"
            exit_code = 1
        return exit_code
    finally:
        server.shutdown()
        server.server_close()
        tracker.stop_all()

        if diag_dir is not None:
            crash_dest = output_dir / "crash-reports"
            report["crash_reports"] = collect_new_crash_reports(
                diag_dir, diag_before, start_wall, crash_dest
            )
        report["meta"]["finished_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

        json_path = output_dir / "features-report.json"
        md_path = output_dir / "features-report.md"
        json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
        md_path.write_text(render_features_markdown(report), encoding="utf-8", newline="\n")
        log(f"Wrote {json_path} and {md_path} (exit_code={exit_code})")

        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
