# SPDX-License-Identifier: MIT
# Copyright (c) 2026 David Aluu
"""Fixed-size ADB phone frame capture for GPT-Live video streaming."""

from __future__ import annotations

import subprocess
import threading
import time
from dataclasses import dataclass
from collections.abc import Callable
from typing import Any

from PIL import Image

from phil.adb import DeviceError


@dataclass(frozen=True)
class LiveFrame:
    image: Image.Image
    real_width: int
    real_height: int
    stream_width: int
    stream_height: int
    captured_at: float


def calculate_live_stream_size(
    real_width: int,
    real_height: int,
    max_size: int,
    manual_width: int | None = None,
    manual_height: int | None = None,
) -> tuple[int, int]:
    """Derive even encoder dimensions while preserving the real display aspect ratio."""
    if real_width <= 0 or real_height <= 0:
        raise DeviceError("Display-size detection failed: detected dimensions must be positive.")
    if manual_width is not None and manual_height is not None:
        if manual_width % 2 or manual_height % 2:
            manual_width = manual_width - (manual_width % 2)
            manual_height = manual_height - (manual_height % 2)
        return manual_width, manual_height

    longest = max(real_width, real_height)
    scale = min(1.0, max_size / longest)
    width = round(real_width * scale)
    height = round(real_height * scale)
    width -= width % 2
    height -= height % 2
    width = max(2, width)
    height = max(2, height)
    return width, height


class ADBLiveCapture:
    def __init__(
        self,
        adb_path: str,
        serial: str | None,
        width: int,
        height: int,
        fps: int,
        device: Any | None = None,
        size_changed: Callable[[int, int, int, int], None] | None = None,
    ) -> None:
        self.adb_path = adb_path
        self.serial = serial
        self.width = width
        self.height = height
        self.fps = fps
        self.device = device
        self.size_changed = size_changed
        self._lock = threading.Lock()
        self._frame: LiveFrame | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._real_width = width
        self._real_height = height
        self._error: str | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="phil-live-capture", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def latest(self) -> LiveFrame | None:
        with self._lock:
            return self._frame

    @property
    def error(self) -> str | None:
        return self._error

    def real_size(self) -> tuple[int, int]:
        u2_error: str | None = None
        adb_error: str | None = None
        if self.device is not None:
            try:
                size = self.device.display_size()
                if size is not None:
                    return size
                u2_error = "connected uiautomator2 window-size lookup returned no display size"
            except Exception as exc:  # noqa: BLE001 - third-party uiautomator2 failures vary
                u2_error = f"connected uiautomator2 window-size lookup failed: {exc}"

        prefix = ["-s", self.serial] if self.serial else []
        try:
            completed = subprocess.run(
                [self.adb_path, *prefix, "shell", "wm", "size"],
                capture_output=True, text=True, timeout=10.0, check=False,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
            serial_label = self.serial or "<default>"
            raise DeviceError(
                "Display-size detection failed: "
                f"{u2_error or 'uiautomator2 window size unavailable'}; "
                f"ADB fallback 'adb -s {serial_label} shell wm size' "
                f"could not run: {exc}"
            ) from exc
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip() or f"exit code {completed.returncode}"
            serial_label = self.serial or "<default>"
            raise DeviceError(
                "Display-size detection failed: "
                f"{u2_error or 'uiautomator2 window size unavailable'}; "
                "ADB fallback "
                f"'adb -s {serial_label} shell wm size' failed: {detail}"
            )
        out = completed.stdout
        override: tuple[int, int] | None = None
        physical: tuple[int, int] | None = None
        for line in out.splitlines():
            if ":" not in line:
                continue
            label, value = line.split(":", 1)
            value = value.strip().lower()
            try:
                w_text, h_text = value.split("x", 1)
                size = int(w_text.strip()), int(h_text.strip())
            except ValueError:
                adb_error = f"unparseable wm size line {line.strip()!r}"
                continue
            if size[0] <= 0 or size[1] <= 0:
                adb_error = f"invalid wm size line {line.strip()!r}"
                continue
            if "Override size" in label:
                override = size
            elif "Physical size" in label:
                physical = size
        chosen = override or physical
        if chosen is not None:
            return chosen
        serial_label = self.serial or "<default>"
        raise DeviceError(
            "Display-size detection failed: "
            f"{u2_error or 'uiautomator2 window size unavailable'}; "
            "ADB fallback "
            f"'adb -s {serial_label} shell wm size' returned "
            f"{out.strip() or 'no output'}"
            f"{'; ' + adb_error if adb_error else ''}"
        )

    def resize_stream(self, width: int, height: int) -> None:
        with self._lock:
            self.width = width
            self.height = height

    def update_real_size(self, width: int, height: int) -> None:
        self._real_width = width
        self._real_height = height

    def set_size_changed(
        self, callback: Callable[[int, int, int, int], None] | None
    ) -> None:
        self.size_changed = callback

    def _capture_png(self) -> bytes:
        prefix = ["-s", self.serial] if self.serial else []
        completed = subprocess.run(
            [self.adb_path, *prefix, "exec-out", "screencap", "-p"],
            capture_output=True, timeout=30.0, check=False,
        )
        if completed.returncode != 0 or not completed.stdout:
            raise DeviceError("ADB could not capture the live screen.")
        return completed.stdout

    def _loop(self) -> None:
        real_width, real_height = self.real_size()
        self.update_real_size(real_width, real_height)
        interval = 1.0 / max(1, self.fps)
        next_size_check = 0.0
        while not self._stop.is_set():
            started = time.monotonic()
            if started >= next_size_check:
                try:
                    detected = self.real_size()
                except DeviceError as exc:
                    self._error = str(exc)
                    self._stop.set()
                    break
                if detected != (self._real_width, self._real_height):
                    real_width, real_height = detected
                    self.update_real_size(real_width, real_height)
                    if self.size_changed is not None:
                        self.size_changed(real_width, real_height, self.width, self.height)
                next_size_check = started + 1.0
            try:
                import io
                image = Image.open(io.BytesIO(self._capture_png())).convert("RGB")
                with self._lock:
                    width, height = self.width, self.height
                image = image.resize((width, height), Image.Resampling.LANCZOS)
                frame = LiveFrame(
                    image, real_width, real_height, width, height, time.monotonic()
                )
                with self._lock:
                    self._frame = frame
            except (OSError, DeviceError):
                pass
            remaining = interval - (time.monotonic() - started)
            if remaining > 0:
                time.sleep(remaining)
