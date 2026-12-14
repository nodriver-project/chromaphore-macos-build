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
import datetime
import hashlib
import http.server
import json
import plistlib
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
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
  <input id="type-input" type="text" placeholder="Type here">
  <input id="chord-input" type="text" placeholder="Chord here">
  <input id="paste-input" type="text" placeholder="Paste here">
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
# Feature checks (1-12)
# ---------------------------------------------------------------------------

def test_pointer_input(cdp: CDPClient, session_id: str, mode: str, base_url: str) -> dict[str, Any]:
    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/pointer", timeout=20.0)
        persona = cdp.call("Input.probeMovementPersona", {}, session_id=session_id, timeout=10.0)

        rect = eval_js(
            cdp,
            session_id,
            "(() => { const r = document.getElementById('btn').getBoundingClientRect();"
            " return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()",
        )
        eval_js(cdp, session_id, "window.__events = []; window.__btnClicks = 0;")

        move_res = cdp.call(
            "Input.moveTo",
            {
                "x": rect["x"],
                "y": rect["y"],
                "pointerX": 30,
                "pointerY": 30,
                "end": {"action": "click"},
            },
            session_id=session_id,
            timeout=20.0,
        )
        time.sleep(0.2)
        move_events = eval_js(cdp, session_id, "window.__events") or []
        btn_clicks = eval_js(cdp, session_id, "window.__btnClicks") or 0

        mm_events = [e for e in move_events if e.get("type") == "mousemove"]
        click_types = [e.get("type") for e in move_events if e.get("type") in ("mousedown", "mouseup", "click")]
        all_trusted = bool(move_events) and all(e.get("isTrusted") is True for e in move_events)
        screen_differs = any(
            (e.get("screenX") is not None and e.get("clientX") is not None and e["screenX"] != e["clientX"])
            or (e.get("screenY") is not None and e.get("clientY") is not None and e["screenY"] != e["clientY"])
            for e in move_events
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

        # Raw batched mouse path
        eval_js(cdp, session_id, "window.__events = [];")
        path_points = [
            {"x": 100 + i * 20, "y": 80 + i * 8} for i in range(6)
        ]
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
        time.sleep(0.15)
        path_events = eval_js(cdp, session_id, "window.__events") or []
        path_mm = sum(1 for e in path_events if e.get("type") == "mousemove")

        # Drag
        drag_rects = eval_js(
            cdp,
            session_id,
            "(() => { const s = document.getElementById('drag-src').getBoundingClientRect();"
            " const d = document.getElementById('drag-dst').getBoundingClientRect();"
            " return { sx: s.left + s.width/2, sy: s.top + s.height/2,"
            " dx: d.left + d.width/2, dy: d.top + d.height/2 }; })()",
        )
        eval_js(cdp, session_id, "window.__events = []; window.__dropped = false;")
        drag_res = cdp.call(
            "Input.performDrag",
            {
                "grabX": drag_rects["sx"],
                "grabY": drag_rects["sy"],
                "pointX": drag_rects["dx"],
                "pointY": drag_rects["dy"],
                "timeoutMs": 15000,
            },
            session_id=session_id,
            timeout=20.0,
        )
        time.sleep(0.15)
        drag_events = eval_js(cdp, session_id, "window.__events") or []
        dropped = bool(eval_js(cdp, session_id, "window.__dropped"))
        drag_event_types = sorted({e.get("type") for e in drag_events})

        # Scroll
        eval_js(cdp, session_id, "window.__events = []; window.scrollTo(0, 0);")
        scroll_res = cdp.call(
            "Input.scrollBy",
            {"direction": "down", "amount": 400, "pace": "read", "timeoutMs": 15000},
            session_id=session_id,
            timeout=20.0,
        )
        time.sleep(0.2)
        scroll_events = eval_js(cdp, session_id, "window.__events") or []
        wheel_events = [e for e in scroll_events if e.get("type") == "wheel"]
        scroll_y = eval_js(cdp, session_id, "window.scrollY") or 0

        order_ok = (
            "mousedown" in click_types
            and "mouseup" in click_types
            and "click" in click_types
            and click_types.index("mousedown") < click_types.index("mouseup") <= click_types.index("click")
        )
        move_ok = (
            move_res.get("outcome") == "clicked"
            and len(mm_events) >= 3
            and order_ok
            and all_trusted
            and btn_clicks >= 1
        )
        scroll_ok = (
            scroll_res.get("outcome") == "scrolled"
            and len(wheel_events) > 0
            and all(e.get("isTrusted") is True for e in wheel_events)
            and scroll_y > 0
        )
        drag_ok = drag_res.get("outcome") in ("dropped", "released")

        # In headed mode, screenX/screenY should differ from clientX/clientY.
        coords_note = f"screen!=client:{screen_differs}"
        ok = move_ok and scroll_ok and drag_ok and (screen_differs if mode == "headed" else True)
        status = "works" if ok else "fails"
        summary = (
            f"moveTo={move_res.get('outcome')} ({len(mm_events)} mousemoves, trusted={all_trusted}, {coords_note}); "
            f"drag={drag_res.get('outcome')}/{drag_res.get('kind')} (dropped={dropped}); "
            f"scroll={scroll_res.get('outcome')} ({len(wheel_events)} wheels, scrollY={scroll_y})"
        )
        return make_result(
            "pointer_input",
            mode,
            status,
            summary,
            evidence={
                "persona_pollingRateHz": persona.get("pollingRateHz"),
                "moveTo": move_res,
                "move_mousemoves": len(mm_events),
                "click_order": click_types,
                "all_trusted": all_trusted,
                "btn_clicks": btn_clicks,
                "screen_differs_from_client": screen_differs,
                "sample_coords": sample_coords,
                "dispatchMousePath_mousemoves": path_mm,
                "dispatchMousePath_outcome": (path_res.get("actionOutcome") or {}).get("handled"),
                "performDrag": drag_res,
                "dropped": dropped,
                "drag_event_types": drag_event_types,
                "scrollBy": scroll_res,
                "wheel_events": len(wheel_events),
                "scrollY": scroll_y,
            },
            error=None if ok else (
                "screenX/Y matched clientX/Y in headed mode"
                if (move_ok and scroll_ok and drag_ok and mode == "headed" and not screen_differs)
                else f"move_ok={move_ok}, drag_ok={drag_ok}, scroll_ok={scroll_ok}"
            ),
        )
    except Exception as exc:
        return make_result("pointer_input", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_typing(cdp: CDPClient, session_id: str, mode: str, base_url: str) -> dict[str, Any]:
    try:
        navigate_and_wait(cdp, session_id, f"{base_url}/typing", timeout=20.0)
        eval_js(cdp, session_id, "document.getElementById('type-input').focus(); window.__keyEvents = [];")
        focused = cdp.call("Input.readFocusedField", {}, session_id=session_id, timeout=10.0)

        target_text = "Hello Mac 123"
        t0 = time.monotonic()
        res = cdp.call(
            "Input.dispatchKeystrokes",
            {
                "text": target_text,
                "speedMultiplier": 1.5,
                "readBack": True,
                "timeline": True,
            },
            session_id=session_id,
            timeout=25.0,
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)

        val = eval_js(cdp, session_id, "document.getElementById('type-input').value")
        events = eval_js(cdp, session_id, "window.__keyEvents") or []
        downs = [e for e in events if e.get("type") == "keydown"]
        ups = [e for e in events if e.get("type") == "keyup"]
        codes = [e.get("code") for e in downs if e.get("code")]
        all_trusted = bool(downs) and all(e.get("isTrusted") is True for e in downs + ups)
        deltas = [downs[i + 1]["t"] - downs[i]["t"] for i in range(len(downs) - 1)]
        nonzero_deltas = sum(1 for d in deltas if d > 0.5)
        avg_delta = round(sum(deltas) / len(deltas), 1) if deltas else 0.0

        # Also exercise Input.dispatchKeyChord (Shift+a -> 'A')
        eval_js(cdp, session_id, "document.getElementById('chord-input').focus(); window.__keyEvents = [];")
        chord_res = cdp.call(
            "Input.dispatchKeyChord",
            {"modifiers": 8, "key": "a"},
            session_id=session_id,
            timeout=10.0,
        )
        chord_val = eval_js(cdp, session_id, "document.getElementById('chord-input').value")

        ok = (
            val == target_text
            and len(downs) >= len(target_text)
            and len(ups) >= len(target_text)
            and all_trusted
            and nonzero_deltas > 0
            and "KeyH" in codes
            and "Digit1" in codes
        )
        summary = (
            f"value={val!r} (match={val == target_text}), {len(downs)} down/{len(ups)} up, "
            f"avgDelta={avg_delta}ms, elapsed={elapsed_ms}ms, chord={chord_val!r}"
        )
        return make_result(
            "typing",
            mode,
            "works" if ok else "fails",
            summary,
            evidence={
                "readFocusedField": focused,
                "dispatchKeystrokes_durationMs": res.get("durationMs"),
                "fieldAfter": res.get("fieldAfter"),
                "value": val,
                "keydown_count": len(downs),
                "keyup_count": len(ups),
                "sample_codes": codes[:10],
                "all_trusted": all_trusted,
                "avg_keydown_delta_ms": avg_delta,
                "nonzero_deltas": nonzero_deltas,
                "elapsed_ms": elapsed_ms,
                "chord_value": chord_val,
                "chord_outcome": (chord_res.get("actionOutcome") or {}).get("handled"),
            },
            error=None if ok else f"value={val!r}, downs={len(downs)}, nonzero_deltas={nonzero_deltas}",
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
        ok = val == payload and bool(paste_evs) and all(e.get("isTrusted") for e in paste_evs)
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
        ftyp_ok = False
        if file_size >= 12:
            head = mp4_path.read_bytes()[:16]
            ftyp_ok = head[4:8] == b"ftyp"

        ffprobe_info: dict[str, Any] = {"available": False}
        ffprobe_bin = shutil.which("ffprobe")
        if ffprobe_bin and mp4_path.is_file():
            rc, out = run_cmd(
                [
                    ffprobe_bin,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration,size:stream=codec_type,codec_name,width,height,nb_frames",
                    "-of",
                    "json",
                    str(mp4_path),
                ],
                timeout=20.0,
            )
            ffprobe_info = {"available": True, "returncode": rc}
            if rc == 0:
                try:
                    ffprobe_info["data"] = json.loads(out)
                except Exception:
                    ffprobe_info["raw"] = out
            else:
                ffprobe_info["output"] = out

        encoder = result_obj.get("encoder") or start_res.get("encoder")
        audio = result_obj.get("audio") or start_res.get("audio")
        frames = result_obj.get("frames", 0)
        duration_ms = result_obj.get("durationMs", 0)
        playable = file_size > 4096 and ftyp_ok and (
            not ffprobe_info.get("available") or ffprobe_info.get("returncode") == 0
        )
        ffprobe_label = (
            ("ok" if ffprobe_info.get("returncode") == 0 else f"rc{ffprobe_info.get('returncode')}")
            if ffprobe_info.get("available")
            else "absent"
        )
        ok = playable and result_obj.get("reason") == "stopped"
        summary = (
            f"encoder={encoder}, audio={audio}, {file_size}B, frames={frames}, "
            f"durationMs={duration_ms}, ftyp={ftyp_ok}, ffprobe={ffprobe_label}"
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
                "ffprobe": ffprobe_info,
            },
            error=None if ok else (result_obj.get("error") or f"playable={playable}, reason={result_obj.get('reason')}"),
        )
    except Exception as exc:
        if vid_id:
            try:
                cdp.call("Browser.stopVideoRecording", {"recordingId": vid_id}, session_id=None, timeout=10.0)
            except Exception:
                pass
        return make_result("video_recording", mode, classify_error_status(exc), str(exc), error=str(exc))


def test_frame_stream(cdp: CDPClient, session_id: str, mode: str) -> dict[str, Any]:
    started = False
    try:
        res = cdp.call(
            "Page.startFrameStream",
            {"maxWidth": 640, "maxHeight": 360, "maxFps": 15},
            session_id=session_id,
            timeout=15.0,
        )
        started = True
        shm_name = res.get("sharedMemoryName", "")
        magic = None
        if shm_name and Path(shm_name).is_file():
            magic = Path(shm_name).read_bytes()[:4].decode("latin-1", errors="replace")
        cdp.call("Page.stopFrameStream", {}, session_id=session_id, timeout=10.0)
        started = False
        ok = bool(shm_name)
        return make_result(
            "frame_stream",
            mode,
            "works" if ok else "fails",
            f"started shm={shm_name}, magic={magic!r}",
            evidence={"start": res, "magic": magic},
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

        if mode == "headed":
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
        win_note = (
            f", windows={w_before}->{w_during} (extra={extra_window})"
            if extra_window is not None
            else (f", screencapture={shot_before_bytes}B/{shot_during_bytes}B" if mode == "headed" else "")
        )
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
        looks_mac_display = (w >= 1280 and h >= 720 and (ah < h or dpr >= 2))
        verdict = "real-mac-like" if looks_mac_display else ("headless-default" if looks_headless_default else "non-default-no-insets")
        summary = (
            f"{verdict}: screen={w}x{h} avail={aw}x{ah} dpr={dpr} "
            f"outer={data.get('outerWidth')}x{data.get('outerHeight')} "
            f"pos=({data.get('screenX')},{data.get('screenY')})"
        )
        return make_result(
            "headless_identity",
            "headless",
            "works" if looks_mac_display else "fails",
            summary,
            evidence={"metrics": data, "verdict": verdict},
            error=None if looks_mac_display else f"Headless screen metrics look like {verdict}",
        )
    except Exception as exc:
        return make_result("headless_identity", "headless", classify_error_status(exc), str(exc), error=str(exc))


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
    const now = speechSynthesis.getVoices();
    if (now && now.length > 0) { resolve(now.map(v => ({ name: v.name, lang: v.lang, local: v.localService }))); return; }
    const timer = setTimeout(() => {
      resolve((speechSynthesis.getVoices() || []).map(v => ({ name: v.name, lang: v.lang, local: v.localService })));
    }, 1500);
    speechSynthesis.onvoiceschanged = () => {
      clearTimeout(timer);
      resolve((speechSynthesis.getVoices() || []).map(v => ({ name: v.name, lang: v.lang, local: v.localService })));
    };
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
    voiceNames: voices.slice(0, 12).map(v => v.name),
    pluginsLength: plugins.length,
    plugins,
    canPlay,
    eme,
  };
})()
"""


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
        if platform != "MacIntel":
            issues.append(f"platform={platform!r}")
        if win_voices:
            issues.append(f"Windows voices on Mac ({win_voices[:3]})")
        if playready_claimed:
            issues.append("PlayReady claimed on Mac")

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


def test_stable_version_lookup(profile_dir: Path, plist_version: str | None) -> dict[str, Any]:
    releases_path = Path.home() / "Library" / "Application Support" / "Served Chrome Releases"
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
    # Note: 0034-stable-version.patch hardcodes platforms/win64/, so even if a file is written,
    # record whether it exists and note the win64 URL caveat.
    ok = releases_path.is_file() and count > 0
    summary = (
        f"Served Chrome Releases exists={releases_path.is_file()} ({count} releases), "
        f"Reported Chrome Version={reported_text!r}, appVersion={plist_version!r} (patch queries win64)"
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
        },
        error=None if ok else "Served Chrome Releases not written (no matching v158 stable release or fetch failed)",
    )


def run_cursor_overlay_check(
    app_binary: Path,
    tracker: ProcessTracker,
    work_dir: Path,
    output_dir: Path,
    base_url: str,
) -> dict[str, Any]:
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

        capture_cdp_screenshot(cdp, session_id, page_before)
        run_cmd(["screencapture", "-x", str(desk_before)], timeout=15.0)

        move_res = cdp.call(
            "Input.moveTo",
            {"x": 320, "y": 240, "pointerX": 60, "pointerY": 60},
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
        desk_changed = (d_before_sha is not None and d_after_sha is not None and d_before_sha != d_after_sha)
        overlay_drawn = page_changed or desk_changed
        summary = (
            f"moveTo={move_res.get('outcome')}, pageChanged={page_changed}, desktopChanged={desk_changed} "
            f"(before/after screenshots saved)"
        )
        return make_result(
            "cursor_overlay",
            "headed",
            "works" if overlay_drawn else "fails",
            summary,
            evidence={
                "moveTo": move_res,
                "page_before": page_before.name,
                "page_after": page_after.name,
                "desktop_before": desk_before.name if desk_before.is_file() else None,
                "desktop_after": desk_after.name if desk_after.is_file() else None,
                "page_changed": page_changed,
                "desktop_changed": desk_changed,
            },
            error=None if overlay_drawn else "No visible cursor overlay change detected between before/after screenshots",
        )
    except Exception as exc:
        return make_result("cursor_overlay", "headed", classify_error_status(exc), str(exc), error=str(exc))
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None:
            tracker.stop(proc)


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
    skip_external_https: bool = False,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    results.append(test_pointer_input(cdp, session_id, mode, base_url))
    results.append(test_typing(cdp, session_id, mode, base_url))
    results.append(test_paste(cdp, session_id, mode, base_url))
    results.append(test_agent_snapshot(cdp, session_id, mode, base_url, output_dir))
    results.append(test_recording(cdp, session_id, mode, base_url, work_dir))
    results.append(test_video_recording(cdp, target_id, session_id, mode, base_url, output_dir))
    results.append(test_frame_stream(cdp, session_id, mode))
    results.append(test_agent_fetch(cdp, mode, base_url, output_dir, browser_pid))
    if mode == "headless":
        results.append(test_headless_identity(cdp, session_id, base_url))
    if not skip_external_https:
        results.append(test_identity_https(cdp, session_id, mode))
    results.append(test_private_clipboard(cdp, session_id, mode))
    results.append(test_permission_dismissal(cdp, session_id, mode, base_url))
    results.append(test_dialog_handling(cdp, session_id, mode, base_url))
    results.append(test_print_preview_cancel(cdp, mode, base_url))
    results.append(test_canvas_text(cdp, session_id, mode, base_url))
    if mode == "headless" and profile_dir is not None:
        results.append(test_stable_version_lookup(profile_dir, plist_version))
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
    lines = [
        "# Chromaphore macOS Feature Probe Report",
        "",
        f"- **Run ID:** `{meta.get('run_id', '')}`",
        f"- **Artifact:** `{meta.get('artifact_name', '')}`",
        f"- **Timestamp (UTC):** `{meta.get('started_at', '')}`",
        f"- **Overall job status:** `{report.get('job_status', 'unknown')}`",
    ]
    pkg = report.get("package", {})
    if pkg.get("version"):
        lines.append(f"- **App:** `{pkg.get('bundle_id', '?')}` version `{pkg.get('version', '?')}`")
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

    crashes = report.get("crash_reports", [])
    lines.extend(["", f"## Crash Reports ({len(crashes)})", ""])
    if crashes:
        for item in crashes:
            lines.append(f"- `{item.get('file')}` ({item.get('bytes', '?')} bytes)")
    else:
        lines.append("None created during the run.")
    lines.append("")
    return "\n".join(lines)


def unpack_artifact(artifact_dir: Path, work_dir: Path) -> tuple[Path | None, dict[str, Any], str | None]:
    pkg: dict[str, Any] = {}
    if not artifact_dir.is_dir():
        return None, pkg, f"Artifact directory does not exist: {artifact_dir}"
    enc_files = sorted(artifact_dir.glob("*.enc"))
    if enc_files:
        names = ", ".join(p.name for p in enc_files)
        return None, pkg, f"Encrypted artifact ({names}) is not supported."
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Feature probe for Chromaphore macOS arm64 artifact")
    parser.add_argument("--artifact-dir", required=True, help="Directory with downloaded artifact files")
    parser.add_argument("--output-dir", required=True, help="Directory for feature report, screenshots, and video")
    parser.add_argument("--run-id", default="", help="Source workflow run ID")
    parser.add_argument("--artifact-name", default="", help="Source artifact name")
    args = parser.parse_args()

    artifact_dir = Path(args.artifact_dir).resolve()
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
        app_binary, pkg, err = unpack_artifact(artifact_dir, work_dir)
        report["package"] = pkg
        if err or app_binary is None:
            report["fatal_error"] = err or "Unable to locate app binary"
            log(f"ERROR: {report['fatal_error']}")
            return 1

        log(f"Local test server listening at {base_url}")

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
