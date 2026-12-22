# SPDX-License-Identifier: MIT
"""Repeatable Live-mode tap accuracy harness.

Phase A uses Phil's coordinate mapping without GPT-Live.
Phase B exercises GPT-Live delegation and is only runnable with a valid Live API key.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from phil.actions import Action
from phil.adb import Device
from phil.config import load_settings
from phil.live import LiveActionLock
from phil.live_capture import LiveFrame, calculate_live_stream_size


PAGE = r"""<!doctype html>
<html><head><meta name=viewport content="width=device-width,initial-scale=1">
<style>*{box-sizing:border-box}html,body{margin:0;width:100%;height:100%;overflow:hidden}
body{background:#f4f6f8}.grid{display:grid;grid-template-columns:repeat(6,1fr);grid-auto-rows:1fr;height:100vh}
button{margin:8px;border:2px solid #334;background:white;border-radius:12px;font-size:18px}
.small button{font-size:12px}.large button{font-size:24px}</style></head>
<body><div class="grid" id="grid"></div><script>
for(let i=1;i<=60;i++){const b=document.createElement('button');b.id='b'+i;b.textContent=i;
if(i%9===0)b.className='large';else if(i%4===0)b.className='small';
b.onclick=e=>{const r=b.getBoundingClientRect();navigator.sendBeacon('/tap',JSON.stringify({target:i,x:e.clientX,y:e.clientY,left:r.left,top:r.top,right:r.right,bottom:r.bottom,width:r.width,height:r.height,time:Date.now()}));};grid.appendChild(b)}
window.addEventListener('touchstart',e=>{});
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    taps: list[dict] = []

    def do_GET(self) -> None:
        if self.path != "/":
            self.send_error(404)
            return
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != "/tap":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        try:
            record = json.loads(self.rfile.read(length))
            Handler.taps.append(record)
        except json.JSONDecodeError:
            pass
        self.send_response(204)
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        return


def map_phase_a(settings: object) -> list[dict]:
    """Known stream coordinates: centers and a few edges/corners."""
    stream_w = getattr(settings, "live_video_width", None)
    stream_h = getattr(settings, "live_video_height", None)
    if stream_w is None or stream_h is None:
        stream_w, stream_h = calculate_live_stream_size(
            1080, 2400, getattr(settings, "live_video_max_size", 1280)
        )
    trials: list[dict] = []
    for sx, sy in [
        (0, 0), (stream_w - 1, 0), (0, stream_h - 1),
        (stream_w - 1, stream_h - 1), (stream_w // 2, stream_h // 2),
    ]:
        frame = LiveFrame(None, 1080, 2400, stream_w, stream_h, time.monotonic())
        rx = round(sx * frame.real_width / frame.stream_width)
        ry = round(sy * frame.real_height / frame.stream_height)
        trials.append({
            "target": "known-coordinate",
            "stream": [sx, sy],
            "real": [rx, ry],
            "within_stream": 0 <= sx < stream_w and 0 <= sy < stream_h,
        })
    return trials


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=("a", "b", "all"), default="all")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    settings = load_settings(require_api_key=False)
    output = Path(settings.reports_dir)
    output.mkdir(parents=True, exist_ok=True)

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    adb_prefix = ["adb", "-s", settings.device_serial] if settings.device_serial else ["adb"]
    subprocess.run([*adb_prefix, "reverse", f"tcp:{args.port}", f"tcp:{args.port}"], check=False)
    subprocess.run([*adb_prefix, "shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", f"http://127.0.0.1:{args.port}/"], check=False)

    phase_a = map_phase_a(settings) if args.phase in {"a", "all"} else []
    phase_b: list[dict] = []
    if args.phase in {"b", "all"}:
        phase_b = [{
            "target": "b",
            "status": "NOT RUN",
            "reason": "Requires 40 live trials x 3 runs and a valid GPT-Live session; no model delegation payload was verified.",
        }]

    report = {
        "phase_a": phase_a,
        "phase_b": phase_b,
        "tap_log": Handler.taps,
        "cost_estimate_per_minute_usd": settings.live_rate_per_minute_usd,
        "startup_seconds_included": 15,
    }
    json_path = output / "live_tap_test.json"
    json_path.write_text(json.dumps(report, indent=2) + "\n")
    md_path = output / "live_tap_test.md"
    md_path.write_text("# Live tap accuracy test\n\n- Phase A: coordinate mapping only\n- Phase B: not run\n- Verdict: not ready (model trial data unavailable)\n")
    print(json_path)
    print(md_path)
    server.shutdown()
    server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
