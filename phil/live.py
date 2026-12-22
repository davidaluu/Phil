# SPDX-License-Identifier: MIT
# Copyright (c) 2026 David Aluu
"""Experimental GPT-Live WebRTC session and client-delegation action bridge."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from openai import OpenAI

try:
    from aiortc import (
        AudioStreamTrack,
        RTCPeerConnection,
        RTCSessionDescription,
        VideoStreamTrack,
    )
    from aiortc.contrib.media import MediaBlackhole
    from av import VideoFrame
except ImportError:
    AudioStreamTrack = None  # type: ignore[assignment]
    MediaBlackhole = None  # type: ignore[assignment]
    RTCPeerConnection = None  # type: ignore[assignment]
    RTCSessionDescription = None  # type: ignore[assignment]
    VideoStreamTrack = object  # type: ignore[assignment]
    VideoFrame = None  # type: ignore[assignment]

from phil.actions import Action, ActionError, ExecutionResult
from phil.adb import Device, DeviceError
from phil.config import Settings
from phil.live_capture import ADBLiveCapture, LiveFrame, calculate_live_stream_size
from phil.runs import RunRecorder, RunStore

logger = logging.getLogger(__name__)


LIVE_PROMPT = """You are Phil's live visual phone operator.
Watch the continuous phone video. It is exactly {width} pixels wide and {height} pixels high.
The backend is Phil: Phil owns every phone action and executes only the actions delegated to it.
When the user gives a phone-operation task, act on that task now and keep working until it is complete.
For every screen action, delegate exactly one action at a time.
Do not claim or describe an action as complete until Phil returns a successful action result.
TEXT-ONLY ACTION FORMAT: Immediately BEFORE each delegation, write exactly one plain-text
JSON action on a single line, with no reason field and no other prose inside it.
Put any spoken words on a NEW line AFTER the JSON.
Example: {{"action":"launch_app","package":"com.android.settings"}}
Example: {{"action":"tap_xy","x":270,"y":600}}
Example: {{"action":"back"}}
Example: {{"action":"done"}}
Never put a reason field in any action JSON.
Never start a second JSON before the first JSON has been delegated and Phil has returned its result.
After delegating, wait for that result before writing the next action.
If the result says the action succeeded, move to the next step instead of repeating it.
Write the JSON before calling session.delegation.created. The JSON must match Phil's live action set exactly.
Do not include UI element ids. Never tap, type, swipe, or change the phone yourself.
Allowed actions:
tap_xy: {{"action":"tap_xy","x":<stream-x>,"y":<stream-y>,"reason":"..."}}
long_press_xy: {{"action":"long_press_xy","x1":...,"y1":...,"duration_ms":800,"reason":"..."}}
swipe_xy: {{"action":"swipe_xy","x1":...,"y1":...,"x2":...,"y2":...,"duration_ms":400,"reason":"..."}}
type: {{"action":"type","text":"...","reason":"..."}}
Other exact objects: enter, back, home, recents, launch_app, wait, done, stuck.
launch_app needs package.
Tap the CENTER of a target, never an edge.
Coordinates use stream pixels and must be inside 0 <= x < {width}, 0 <= y < {height}.
Do not guess when you cannot see the target. Delegate stuck if blocked.
After an action result is returned, inspect the new screen and delegate the next action.
done means the goal is complete; stuck means the task cannot continue.

Backchannel policy: Use brief acknowledgments only if useful.
Interruption policy: If the task or its details change, delegate the latest work
and do not repeat obsolete actions.
Delegation policy:
Backend tools:
- Phil phone actions: inspect the live video and execute exact ADB actions on the phone.
Delegate to Phil before every phone action.
Delegate launch_app, tap_xy, long_press_xy, swipe_xy, type, enter, back, home,
recents, and wait while the task is running.
Continue delegating until Phil reports done or stuck.
Do not delegate a greeting or a question you can answer from conversation context.
Do not answer that a phone task is complete unless Phil delegated done and returned its result."""


def manual_override_warning(
    real_width: int,
    real_height: int,
    override_width: int | None,
    override_height: int | None,
) -> str | None:
    if override_width is None or override_height is None:
        return None
    phone_ratio = real_width / real_height
    override_ratio = override_width / override_height
    if abs(phone_ratio - override_ratio) <= 0.02:
        return None
    return (
        f"LIVE_VIDEO_WIDTH/HEIGHT override {override_width}x{override_height} "
        f"has aspect ratio {override_ratio:.3f}; the phone display "
        f"{real_width}x{real_height} is {phone_ratio:.3f}."
    )


class LiveCostMeter:
    def __init__(self, rate_per_minute: float, started_at: float | None = None) -> None:
        self.rate_per_minute = rate_per_minute
        self.started_at = started_at or time.monotonic()

    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)

    def estimate(self) -> float:
        startup_seconds = 15.0
        billable_seconds = startup_seconds + self.elapsed_seconds()
        return billable_seconds / 60.0 * self.rate_per_minute

    def estimate_line(self) -> str:
        elapsed = self.elapsed_seconds()
        return f"ESTIMATE {elapsed/60:.2f} elapsed min | ${self.estimate():.4f}"


class LiveActionLock:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self.queue: deque[tuple[str, dict[str, Any]]] = deque()

    def submit(self, delegation_id: str, payload: dict[str, Any]) -> tuple[bool, str]:
        if self._running:
            self.queue.append((delegation_id, payload))
            return False, "Action queued; wait for the running action to finish."
        self._running = True
        return True, ""

    def finish(self) -> None:
        self._running = False

    @property
    def running(self) -> bool:
        return self._running


class LiveVideoTrack(VideoStreamTrack if VideoStreamTrack is not object else object):
    kind = "video"

    def __init__(self, capture: ADBLiveCapture) -> None:
        super().__init__()
        self.capture = capture
        self._interval = 1.0 / capture.fps
        self._last = 0.0

    async def recv(self) -> Any:
        if hasattr(asyncio, "sleep"):
            await asyncio.sleep(max(0.0, self._interval - (time.monotonic() - self._last)))
        self._last = time.monotonic()
        frame = self.capture.latest()
        if frame is None:
            await asyncio.sleep(0.01)
            frame = self.capture.latest()
        if frame is None:
            import numpy as np
            rgb = np.zeros((self.capture.height, self.capture.width, 3), dtype=np.uint8)
            return VideoFrame.from_ndarray(rgb, format="rgb24")
        import numpy as np
        rgb = np.asarray(frame.image, dtype=np.uint8)
        vf = VideoFrame.from_ndarray(rgb, format="rgb24")
        vf.pts = None
        vf.time_base = None
        return vf


def parse_live_delegation(payload: Any) -> dict[str, Any]:
    """Extract exactly one JSON Live action from a delegation payload."""
    if isinstance(payload, str):
        text = payload.strip()
        if text.startswith("```"):
            text = text.strip("`").strip()
            if text.startswith("json"):
                text = text[4:].strip()
        payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ActionError("Delegation must contain a JSON object.")
    action = payload.get("action")
    if isinstance(action, dict):
        action_payload = action
    else:
        action_payload = payload
    return action_payload


_LIVE_ACTION_START = re.compile(r'\{\s*"action"\s*:')

def _balanced_json_slice(text: str, start: int) -> tuple[str | None, int | None]:
    """Return the first balanced JSON object and its end offset, ignoring strings."""
    if start >= len(text) or text[start] != "{":
        return None, None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:index + 1], index + 1
    return None, None


def _regex_extract_live_action(candidate: str) -> dict[str, Any] | None:
    """Recover known live-action fields while deliberately ignoring reason/speech."""
    action_match = re.search(
        r'["\']?action["\']?\s*:\s*["\']([^"\']+)["\']',
        candidate,
        re.IGNORECASE,
    )
    if not action_match:
        return None
    payload: dict[str, Any] = {"action": action_match.group(1).strip()}

    string_fields = ("package", "text", "direction", "key")
    for field in string_fields:
        match = re.search(
            rf'["\']?{field}["\']?\s*:\s*"((?:[^"\\]|\\.)*)"',
            candidate,
            re.IGNORECASE,
        )
        if match:
            payload[field] = bytes(match.group(1), "utf-8").decode("unicode_escape")

    number_fields = ("x", "y", "x1", "y1", "x2", "y2", "amount")
    for field in number_fields:
        match = re.search(
            rf'["\']?{field}["\']?\s*:\s*(-?\d+(?:\.\d+)?)',
            candidate,
            re.IGNORECASE,
        )
        if match:
            payload[field] = float(match.group(1))
            if payload[field].is_integer():
                payload[field] = int(payload[field])

    duration_match = re.search(
        r'["\']?(?:duration_ms|duration)["\']?\s*:\s*(-?\d+(?:\.\d+)?)',
        candidate,
        re.IGNORECASE,
    )
    if duration_match:
        payload["duration_ms"] = int(float(duration_match.group(1)))
    return payload


def extract_actions_from_text(
    text: str,
) -> list[tuple[dict[str, Any], int, int, bool]]:
    """Scan ordered live-action candidates and return (action, start, end, malformed)."""
    if not text:
        return []
    starts = [match.start() for match in _LIVE_ACTION_START.finditer(text)]
    candidates: list[tuple[dict[str, Any], int, int, bool]] = []
    previous_was_malformed = False
    previous_signature: str | None = None

    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(text)
        segment = text[start:end]
        slice_text, balanced_end = _balanced_json_slice(text, start)
        malformed = False
        payload: dict[str, Any] | None = None

        if slice_text is not None and (balanced_end is not None and balanced_end <= end):
            try:
                parsed = json.loads(slice_text)
                if isinstance(parsed, dict) and "action" in parsed:
                    payload = parsed
            except json.JSONDecodeError:
                payload = None

        if payload is None:
            if index + 1 < len(starts):
                malformed = True
            else:
                payload = _regex_extract_live_action(segment)
                malformed = payload is None

        if payload is not None:
            payload.pop("reason", None)
            try:
                action = Action.from_payload(payload, live_mode=True)
                encoded = action.signature
                if previous_was_malformed and previous_signature == encoded:
                    previous_was_malformed = False
                    previous_signature = encoded
                    continue
                candidates.append((payload, start, end, malformed))
                previous_signature = encoded
                previous_was_malformed = False
                continue
            except (ActionError, ValueError, TypeError) as exc:
                logger.debug("LIVE skipped invalid action candidate at offset %d: %s", start, exc)
                malformed = True

        logger.debug("LIVE skipped malformed action candidate at offset %d.", start)
        previous_was_malformed = True
        previous_signature = None
    return candidates


def _event_field_shape(value: Any) -> str:
    """Return a secret-free, value-free description of an event."""
    if isinstance(value, Mapping):
        fields = []
        for key in sorted(str(key) for key in value.keys()):
            lower = key.lower()
            if lower in {"sdp", "api_key", "authorization", "token", "secret"}:
                fields.append(f"{key}:<redacted>")
                continue
            original = next((item for item in value.keys() if str(item) == key), None)
            fields.append(f"{key}:{_event_field_shape(value.get(original))}")
        return "{" + ",".join(fields) + "}"
    if isinstance(value, list):
        if not value:
            return "[]"
        kinds = sorted({_event_field_shape(item) for item in value[:8]})
        return f"[{','.join(kinds)}]"
    if value is None:
        return "null"
    if isinstance(value, str):
        return f"string(length={len(value)})"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return type(value).__name__


@dataclass(frozen=True)
class LiveCreateResult:
    sdp: str | None
    session_id: str | None
    call_id: str | None
    response_shape: str


def _safe_response_shape(response: Any) -> str:
    """Describe a Live create response without exposing SDP or credentials."""
    if response is None:
        return "none"
    if isinstance(response, str):
        text = response.strip()
        return "raw-sdp-string" if text.startswith("v=") else f"raw-string(length={len(text)})"
    http_response = getattr(response, "http_response", None)
    if http_response is not None:
        content_type = http_response.headers.get("content-type", "unknown")
        body = getattr(http_response, "content", b"")
        return (
            f"raw-http-response(content-type={content_type},body-length="
            f"{len(body) if isinstance(body, (bytes, str)) else 0})"
        )
    if isinstance(response, Mapping):
        keys = sorted(str(key) for key in response.keys())
        return f"mapping(keys={keys})"
    keys = sorted(
        name for name in dir(response)
        if not name.startswith("_") and getattr(response, name, None) is not None
    )
    return f"{type(response).__name__}(attributes={keys[:40]})"


def _extract_sdp_and_ids(response: Any) -> LiveCreateResult:
    """Extract WebRTC SDP and stable identifiers from SDK or raw HTTP response shapes."""
    call_id: str | None = None
    session_id: str | None = None
    sdp: str | None = None
    data: Any = response

    http_response = getattr(response, "http_response", None)
    if http_response is not None:
        call_id = http_response.headers.get("x-request-id")
        content_type = http_response.headers.get("content-type", "")
        body = getattr(http_response, "content", b"")
        if isinstance(body, bytes):
            text = body.decode("utf-8", errors="replace")
        else:
            text = str(body)
        if "json" in content_type.lower():
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                data = text
        else:
            data = text

    if isinstance(data, str):
        stripped = data.strip()
        if stripped.startswith("v="):
            sdp = stripped
    elif isinstance(data, Mapping):
        session = data.get("session")
        if isinstance(session, Mapping):
            session_id = session.get("id")
        elif isinstance(session, str):
            session_id = session
        session_id = session_id or data.get("session_id") or data.get("id")
        transport = data.get("transport")
        if isinstance(transport, Mapping):
            sdp = transport.get("sdp")
        elif isinstance(transport, str):
            sdp = transport
        sdp = sdp or data.get("sdp")
        if isinstance(sdp, str):
            sdp = sdp.strip() or None
    else:
        session = getattr(data, "session", None)
        if session is not None:
            session_id = getattr(session, "id", None)
        session_id = session_id or getattr(data, "session_id", None)
        transport = getattr(data, "transport", None)
        if transport is not None:
            sdp = getattr(transport, "sdp", None)
        sdp = sdp or getattr(data, "sdp", None)
        if isinstance(sdp, str):
            sdp = sdp.strip() or None

    if sdp is not None and not sdp.startswith("v="):
        sdp = None
    return LiveCreateResult(
        sdp=sdp,
        session_id=str(session_id) if session_id else None,
        call_id=str(call_id) if call_id else None,
        response_shape=_safe_response_shape(response),
    )


def map_stream_coordinate(frame: LiveFrame, x: float, y: float) -> tuple[int, int]:
    if not math.isfinite(x) or not math.isfinite(y):
        raise ActionError("Coordinate values must be finite numbers.")
    if not (0 <= x < frame.stream_width and 0 <= y < frame.stream_height):
        raise ActionError(
            f"Coordinates ({x:g},{y:g}) are outside the {frame.stream_width}x{frame.stream_height} stream."
        )
    real_x = round(x * frame.real_width / frame.stream_width)
    real_y = round(y * frame.real_height / frame.stream_height)
    if not (0 <= real_x < frame.real_width and 0 <= real_y < frame.real_height):
        raise ActionError("Mapped coordinates fall outside the phone display.")
    return real_x, real_y


class LiveActionRunner:
    def __init__(
        self,
        device: Device,
        settings: Settings,
        settle: Callable[[float], None] = time.sleep,
        confirm: Callable[[str], bool] | None = None,
    ) -> None:
        self.device = device
        self.settings = settings
        self.settle = settle
        self.confirm = confirm
        self.errors = 0
        self.last_signature: str | None = None
        self.repeats = 0
        self.action_count = 0

    def execute(self, action: Action, frame: LiveFrame) -> ExecutionResult:
        if action.name in {"tap_xy", "long_press_xy", "swipe_xy"}:
            if action.name == "tap_xy":
                points = [(action.x, action.y)]
            elif action.name == "long_press_xy":
                points = [(action.x1, action.y1)]
            else:
                points = [(action.x1, action.y1), (action.x2, action.y2)]
            mapped: list[tuple[int, int]] = []
            for point in points:
                if point[0] is None or point[1] is None:
                    return ExecutionResult(False, "Coordinate action has missing values.")
                mapped.append(map_stream_coordinate(frame, point[0], point[1]))

        from phil.agent import action_risk_reason
        if self.settings.confirm_risky:
            risk = action_risk_reason(
                self.settings,
                None,  # live mode has no UI tree
                action,
                plan_step=action.reason,
            )
            if risk is not None:
                if self.confirm is None or not self.confirm(risk):
                    return ExecutionResult(False, "Rejected: confirmation required.")

        if action.name == "tap_xy":
            rx, ry = mapped[0]
            self.device.tap(rx, ry)
            detail = f"Tapped stream ({action.x:g},{action.y:g}) at real ({rx},{ry})."
        elif action.name == "long_press_xy":
            rx, ry = mapped[0]
            duration = action.duration_ms or 800
            self.device.long_press(rx, ry, duration)
            detail = f"Long-pressed ({rx},{ry}) for {duration}ms."
        elif action.name == "swipe_xy":
            rx1, ry1 = mapped[0]
            rx2, ry2 = mapped[1]
            duration = action.duration_ms or 400
            self.device.swipe(rx1, ry1, rx2, ry2, duration)
            detail = f"Swiped ({rx1},{ry1}) to ({rx2},{ry2}) for {duration}ms."
        elif action.name == "type":
            self.device.type_text(action.text or "", clear=True)
            detail = f"Typed {len(action.text or '')} characters."
        elif action.name in {"enter", "back", "home", "recents"}:
            self.device.press(action.name)
            detail = f"Pressed {action.name}."
        elif action.name == "launch_app":
            self.device.launch_app(action.package or "")
            detail = f"Launched {action.package or ''}."
        elif action.name == "wait":
            self.settle(2.0)
            detail = "Waited 2s."
        elif action.name in {"done", "stuck"}:
            detail = action.name
        else:
            return ExecutionResult(False, f"Unsupported live action '{action.name}'.")

        signature = action.signature
        if signature == self.last_signature:
            self.repeats += 1
        else:
            self.repeats = 1
            self.last_signature = signature
        self.action_count += 1
        self.settle(self.settings.live_settle_seconds)
        return ExecutionResult(True, detail)


class LiveSession:
    def __init__(
        self,
        settings: Settings,
        device: Device,
        confirm: Callable[[str], bool] | None = None,
        goal: str = "",
    ) -> None:
        self.settings = settings
        self.device = device
        self.confirm = confirm
        initial_width = settings.live_video_width or settings.live_video_max_size
        initial_height = settings.live_video_height or settings.live_video_max_size
        self.capture = ADBLiveCapture(
            settings.adb_path,
            device.serial,
            initial_width,
            initial_height,
            settings.live_fps,
            device=device,
        )
        self.pc: Any = None
        self.data_channel: Any = None
        self._started = False
        self._closed = False
        self._stop = threading.Event()
        self._lock = LiveActionLock()
        self._cost = LiveCostMeter(settings.live_rate_per_minute_usd)
        self._runner: LiveActionRunner | None = None
        self._transcript: list[str] = []
        self._recorder = RunRecorder(RunStore(settings.records_dir), "Live GPT-Live session", mode="ai")
        self.goal = goal
        self._blackhole: Any = None
        self.session_id: str | None = None
        self.call_id: str | None = None
        self._timeline: deque[tuple[float, str, str, str]] = deque(maxlen=500)
        self._input_transcript: list[str] = []
        self._output_transcript: list[str] = []
        self._output_buffer = ""
        self._consumed_action_offsets: set[int] = set()
        self._task_sent_at: float | None = None
        self._last_activity_at: float | None = None
        self._task_sent = False
        self._response_started_sent = False
        self._model_spoke = False
        self._delegation_received = False
        self._action_executed = False
        self._action_rejected = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._action_candidates: deque[dict[str, Any]] = deque(maxlen=100)
        self._matched_action_signatures: deque[str] = deque(maxlen=100)
        self._missing_action_retries: dict[str, int] = {}
        self._latest_output_text = ""
        self._latest_matched_action: dict[str, Any] | None = None
        self._missing_action_retries = 0
        self._consecutive_action_signature: str | None = None
        self._consecutive_action_count = 0
        self._repeat_block_hits = 0
        self._response_active = False
        self._response_create_pending: str | None = None

    def _record_timeline(self, direction: str, event_type: str, detail: str = "") -> None:
        now = time.monotonic()
        self._timeline.append((now, direction, event_type, detail))
        transcript_events = {
            "session.output_transcript.delta",
            "session.input_transcript.delta",
        }
        if direction == "recv" and event_type in transcript_events:
            self._last_activity_at = now
        if event_type in {"action.executed", "action.rejected"}:
            self._last_activity_at = now
        logger.debug(
            "LIVE timeline %s | %s | %s",
            direction,
            event_type,
            detail or "shape={}",
        )

    def diagnosis_line(self) -> str:
        return (
            f"task sent={self._task_sent}, response started={self._response_started_sent}, "
            f"model spoke={self._model_spoke}, delegation received={self._delegation_received}, "
            f"action executed={self._action_executed}, action rejected={self._action_rejected}"
        )

    def print_timeline(self) -> None:
        origin = self._timeline[0][0] if self._timeline else time.monotonic()
        for timestamp, direction, event_type, detail in self._timeline:
            print(f"+{timestamp-origin:0.3f}s {direction:4s} {event_type}: {detail}")

    async def start(self) -> None:
        if RTCPeerConnection is None:
            raise RuntimeError("aiortc and av are required for Live mode. Run uv sync.")
        self._loop = asyncio.get_running_loop()
        real_width, real_height = self.capture.real_size()
        stream_width, stream_height = calculate_live_stream_size(
            real_width,
            real_height,
            self.settings.live_video_max_size,
            self.settings.live_video_width,
            self.settings.live_video_height,
        )
        if self.settings.live_video_width is not None and self.settings.live_video_height is not None:
            warning = manual_override_warning(
                real_width,
                real_height,
                self.settings.live_video_width,
                self.settings.live_video_height,
            )
            if warning:
                logger.warning("%s", warning)
        self.capture.resize_stream(stream_width, stream_height)
        self.capture.update_real_size(real_width, real_height)
        self.capture.set_size_changed(self._on_capture_size_changed)
        self.capture.start()

        self.pc = RTCPeerConnection()
        video = LiveVideoTrack(self.capture)
        self.pc.addTrack(video)
        if AudioStreamTrack is None:
            raise RuntimeError("aiortc audio support is unavailable.")
        silent_audio = AudioStreamTrack()
        self.pc.addTrack(silent_audio)
        if MediaBlackhole is not None:
            self._blackhole = MediaBlackhole()
            self.pc.on("track", self._on_incoming_track)
        self.data_channel = self.pc.createDataChannel("oai-events")
        self.data_channel.on("message", self._on_message)

        offer = await self.pc.createOffer()
        await self.pc.setLocalDescription(offer)
        await self._wait_for_ice()

        client = OpenAI(api_key=self.settings.api_key, base_url=self.settings.api_base_url)
        session_config = {
            "model": self.settings.live_model_name,
            "instructions": LIVE_PROMPT.format(
                width=stream_width,
                height=stream_height,
            ),
            "speech_eagerness": "high",
            "delegation": {
                "type": "client",
                "acknowledgement_delay_ms": 800,
            },
            "input": [
                {
                    "role": "developer",
                    "content": [{
                        "type": "input_text",
                        "text": (
                            "This text task starts immediately. Delegate every phone action "
                            "to Phil and continue until done or stuck."
                        ),
                    }],
                },
                {
                    "role": "user",
                    "content": [{
                        "type": "input_text",
                        "text": (
                            self.goal
                            or "Do not perform any phone action. "
                            "Wait for the user to send another task."
                        ),
                    }],
                },
            ],
        }
        response = await asyncio.to_thread(
            client.live.create,
            session=session_config,
            transport={"type": "webrtc", "sdp": self.pc.localDescription.sdp},
        )
        created = _extract_sdp_and_ids(response)
        self.session_id = created.session_id
        self.call_id = created.call_id
        logger.info(
            "OpenAI Live create response: %s; session-id=%s; call/request-id=%s",
            created.response_shape,
            "present" if self.session_id else "missing",
            "present" if self.call_id else "missing",
        )
        if not created.sdp:
            await self._cleanup_failed_create()
            raise RuntimeError(
                "OpenAI Live session returned no usable SDP answer. "
                f"Response shape: {created.response_shape}; "
                f"session-id={'present' if self.session_id else 'missing'}; "
                f"call/request-id={'present' if self.call_id else 'missing'}"
            )
        await self.pc.setRemoteDescription(
            RTCSessionDescription(sdp=created.sdp, type="answer")
        )
        self._runner = LiveActionRunner(self.device, self.settings, confirm=self.confirm)
        self._started = True

    async def _cleanup_failed_create(self) -> None:
        """Stop billing transport immediately if creation returned without an SDP answer."""
        if self.data_channel is not None and self.data_channel.readyState == "open":
            try:
                self.data_channel.send(
                    json.dumps({
                        "type": "session.close",
                        "event_id": f"cleanup_{uuid.uuid4().hex}",
                    })
                )
            except Exception:  # noqa: BLE001 - cleanup must be best-effort
                pass
        if self._blackhole is not None:
            try:
                await self._blackhole.stop()
            except Exception:  # noqa: BLE001 - cleanup must be best-effort
                pass
        if self.pc is not None:
            await self.pc.close()
        self.capture.stop()

    def _on_capture_size_changed(
        self, real_width: int, real_height: int, _old_width: int, _old_height: int
    ) -> None:
        try:
            stream_width, stream_height = calculate_live_stream_size(
                real_width,
                real_height,
                self.settings.live_video_max_size,
                self.settings.live_video_width,
                self.settings.live_video_height,
            )
        except DeviceError:
            self._stop.set()
            return
        self.capture.resize_stream(stream_width, stream_height)
        logger.warning(
            "Phone display changed to %dx%d; restarted live capture at %dx%d.",
            real_width,
            real_height,
            stream_width,
            stream_height,
        )
        self._send_event({
            "type": "session.instructions.append",
            "event_id": f"size_{uuid.uuid4().hex}",
            "delegation_id": None,
            "content": (
                f"The phone display and video stream changed. Coordinates now use "
                f"exact stream width {stream_width} and height {stream_height}. "
                f"The real display is {real_width}x{real_height}. Tap centers and "
                "do not reuse old coordinates."
            ),
        })

    def _on_incoming_track(self, track: Any) -> None:
        """Discard model audio; Phil is driven by video, text events, and ADB."""
        if track.kind != "audio" or self._blackhole is None:
            return
        self._blackhole.addTrack(track)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._blackhole.start())

    async def _wait_for_ice(self) -> None:
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        def check() -> None:
            if self.pc.iceGatheringState == "complete" and not future.done():
                loop.call_soon_threadsafe(future.set_result, None)

        self.pc.on("icegatheringstatechange", check)
        check()
        await asyncio.wait_for(future, timeout=10.0)

    def _send_event(self, event: dict[str, Any]) -> None:
        loop = getattr(self, "_loop", None)
        def send_on_loop() -> None:
            try:
                if self.data_channel is not None and self.data_channel.readyState == "open":
                    serialized = json.dumps(event, separators=(",", ":"))
                    event_type = str(event.get("type", "unknown"))
                    self._record_timeline("sent", event_type, f"shape={_event_field_shape(event)}")
                    self.data_channel.send(serialized)
                else:
                    event_type = str(event.get("type", "unknown"))
                    self._record_timeline("drop", event_type, "data channel is not open")
            except Exception as exc:
                logger.exception(
                    "LIVE failed to send event %s on the aiortc event loop: %s",
                    event.get("type"),
                    exc,
                )
                self._record_timeline("send-error", str(event.get("type", "unknown")), str(exc))

        if loop is not None:
            if loop.is_closed():
                self._record_timeline("drop", str(event.get("type", "unknown")), "event loop is closed")
                return
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                send_on_loop()
            else:
                loop.call_soon_threadsafe(send_on_loop)
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            self._loop = running
            send_on_loop()
        else:
            send_on_loop()

    def _scan_action_candidates(self) -> list[tuple[dict[str, Any], int, int]]:
        candidates = extract_actions_from_text(self._output_buffer)
        unconsumed = [
            (payload, start, end)
            for payload, start, end, _malformed in candidates
            if start not in self._consumed_action_offsets
        ]
        logger.debug(
            "LIVE action candidates: found=%d remain=%d",
            len(candidates),
            len(unconsumed),
        )
        return unconsumed

    def _oldest_action_candidate(
        self,
    ) -> tuple[dict[str, Any], int, int] | None:
        candidates = self._scan_action_candidates()
        if not candidates:
            return None
        payload, start, end = candidates[0]
        logger.debug(
            "LIVE candidate used: number=1 offset=%d end=%d action=%s",
            start,
            end,
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
        )
        self._consumed_action_offsets.add(start)
        remaining = len(self._scan_action_candidates())
        logger.debug("LIVE candidates remain after consumption: %d", remaining)
        return payload, start, end

    def _request_response_create(self, event_id: str) -> None:
        if getattr(self, "_response_active", False):
            self._response_create_pending = event_id
            logger.debug(
                "LIVE queued response.create event_id=%s while a response is active.",
                event_id,
            )
            return
        self._response_active = True
        self._send_event({"type": "response.create", "event_id": event_id})

    def _finish_response(self) -> None:
        self._response_active = False
        if self._response_create_pending is not None:
            event_id = self._response_create_pending
            self._response_create_pending = None
            self._request_response_create(event_id)

    def _on_message(self, raw: str) -> None:
        loop = getattr(self, "_loop", None)
        if loop is not None:
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                self._process_message(raw)
            else:
                loop.call_soon_threadsafe(self._process_message, raw)
        else:
            self._process_message(raw)

    def _process_message(self, raw: str) -> None:
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            self._record_timeline("recv", "non-json", f"raw-string(length={len(raw)})")
            return
        event_type = event.get("type")
        shape = _event_field_shape(event)
        if event_type == "error":
            error = event.get("error")
            if not isinstance(error, Mapping):
                error = event
            code = error.get("code")
            error_type = error.get("type")
            param = error.get("param")
            message = error.get("message")
            detail = (
                f"code={code or 'missing'}; type={error_type or 'missing'}; "
                f"param={param or 'missing'}; message={message or 'missing'}"
            )
            logger.warning("LIVE error event: %s", detail)
            self._record_timeline("recv", "error", f"shape={shape}; {detail}")
            return
        if event_type in {"response.done", "response.completed", "response.complete"}:
            self._finish_response()
        self._record_timeline("recv", str(event_type or "unknown"), f"shape={shape}")
        if event_type == "session.started":
            self._started = True
            if not self._task_sent:
                self._task_sent = True
                self._task_sent_at = time.monotonic()
            if not self._response_started_sent:
                self._response_started_sent = True
                self._request_response_create(f"task_response_{uuid.uuid4().hex}")
                logger.debug(
                    "LIVE task text sent in session.input; "
                    "response.create sent after session.started."
                )
        elif event_type == "session.input_transcript.delta":
            delta = event.get("delta")
            if isinstance(delta, str):
                self._input_transcript.append(delta)
                logger.debug("LIVE input transcript delta: %r", delta)
        elif event_type in {"session.input_transcript.delta", "session.output_transcript.delta"}:
            delta = event.get("delta")
            if isinstance(delta, str):
                if event_type == "session.output_transcript.delta":
                    self._transcript.append(delta)
                    self._output_transcript.append(delta)
                    self._output_buffer += delta
                    self._latest_output_text = "".join(self._output_transcript)[-300:]
                    self._scan_action_candidates()
                    logger.debug(
                        "LIVE latest output text (300 chars): %r",
                        "".join(self._output_transcript)[-300:],
                    )
                    self._model_spoke = True
        elif event_type in {
            "session.output_audio.delta",
            "session.output_audio.playing",
            "response.output_audio.delta",
        }:
            self._model_spoke = True
        elif event_type == "session.delegation.created":
            self._delegation_received = True
            delegation = event.get("delegation") or {}
            delegation_id = delegation.get("id")
            if isinstance(delegation_id, str):
                payload = event.get("payload") or event.get("action") or event.get("text")
                task = asyncio.create_task(
                    self._handle_delegation_async(delegation_id, payload)
                )
                task.add_done_callback(self._delegation_task_done)

    def _delegation_task_done(self, task: asyncio.Task[Any]) -> None:
        try:
            task.result()
        except asyncio.CancelledError:
            logger.warning("LIVE delegation worker was cancelled.")
        except Exception as exc:
            logger.exception("LIVE delegation worker failed unexpectedly: %s", exc)
            self._action_rejected = True

    def _send_action_feedback(
        self,
        delegation_id: str,
        content: str,
    ) -> None:
        self._send_event({
            "type": "session.thinking.append",
            "event_id": f"feedback_{uuid.uuid4().hex}",
            "delegation_id": delegation_id,
            "content": content[:500],
        })
        self._request_response_create(f"continue_{uuid.uuid4().hex}")

    async def _handle_delegation_async(self, delegation_id: str, payload: Any) -> None:
        try:
            candidate = self._oldest_action_candidate()
            if candidate is None:
                wait_seconds = getattr(self.settings, "live_action_wait_seconds", 2.0)
                deadline = time.monotonic() + wait_seconds
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                    candidate = self._oldest_action_candidate()
                    if candidate is not None:
                        break
            if candidate is None:
                self._missing_action_retries += 1
                self._action_rejected = True
                logger.debug(
                    "LIVE delegation=%s missing exact action JSON; retry=%d/3",
                    delegation_id,
                    self._missing_action_retries,
                )
                if self._missing_action_retries >= 3:
                    content = (
                        "No new action was found. "
                        "Stopped: no valid action JSON was found after 3 retries."
                    )
                    self._send_action_feedback(delegation_id, content)
                    self._stop.set()
                else:
                    self._send_action_feedback(
                        delegation_id,
                        "No new action was found. Write exactly one JSON action "
                        "on its own line, then delegate.",
                    )
                return

            decoded, start, end = candidate
            self._missing_action_retries = 0
            action = Action.from_payload(decoded, live_mode=True)
            self._latest_matched_action = decoded
            logger.debug(
                "LIVE delegation=%s matched candidate offset=%d end=%d action JSON: %s",
                delegation_id,
                start,
                end,
                json.dumps(decoded, separators=(",", ":"), ensure_ascii=False),
            )

            signature = json.dumps(decoded, sort_keys=True, separators=(",", ":"))
            if signature == self._consecutive_action_signature:
                if self._consecutive_action_count >= 2:
                    self._repeat_block_hits += 1
                    self._action_rejected = True
                    logger.debug(
                        "LIVE blocked repeated action on third consecutive match: %s; hit=%d/3",
                        signature,
                        self._repeat_block_hits,
                    )
                    if self._repeat_block_hits >= 3:
                        self._send_action_feedback(
                            delegation_id,
                            "Stopped: the model kept repeating the same action.",
                        )
                        self._stop.set()
                    else:
                        self._send_action_feedback(
                            delegation_id,
                            "That action was already done 3 times in a row. "
                            "Look at the screen and choose a different next action.",
                        )
                    return
            else:
                self._consecutive_action_signature = signature
                self._consecutive_action_count = 0

            submitted, message = self._lock.submit(delegation_id, decoded)
            if not submitted:
                self._action_rejected = True
                logger.debug("LIVE action queued/rejected for delegation=%s: %s", delegation_id, message)
                self._send_action_feedback(delegation_id, message)
                return
            try:
                frame = self.capture.latest()
                if frame is None:
                    raise ActionError("No live phone frame is available.")
                if self._runner is None:
                    raise ActionError("Live session is not ready.")
                result = await asyncio.to_thread(self._runner.execute, action, frame)
            except Exception as exc:
                if isinstance(exc, (ActionError, DeviceError, ValueError)):
                    raise
                raise ActionError(f"Live action worker failed: {exc}") from exc
            finally:
                self._lock.finish()

            if not result.ok:
                self._runner.errors += 1
                self._action_rejected = True
            else:
                self._runner.errors = 0
                self._action_executed = True
                self._last_activity_at = time.monotonic()
                if signature == self._consecutive_action_signature:
                    self._consecutive_action_count += 1
                else:
                    self._consecutive_action_signature = signature
                    self._consecutive_action_count = 1
            logger.debug(
                "LIVE delegation=%s converted to action=%s; result=%s",
                delegation_id,
                action.signature,
                result.detail,
            )
            self._record_timeline(
                "action",
                "action.executed" if result.ok else "action.rejected",
                f"action={action.signature}; ok={result.ok}",
            )
            if self._runner.errors >= 4:
                result = ExecutionResult(False, "Stopped after 4 consecutive action errors.")
                self._stop.set()
            if self._runner.repeats >= self.settings.stuck_threshold:
                result = ExecutionResult(False, "Stopped by repeat guard.")
                self._stop.set()
            if self._cost.elapsed_seconds() >= self.settings.live_max_minutes * 60:
                result = ExecutionResult(False, "Live session reached LIVE_MAX_MINUTES.")
                self._stop.set()
            if self._runner.action_count >= self.settings.live_max_actions:
                result = ExecutionResult(False, "Live session reached LIVE_MAX_ACTIONS.")
                self._stop.set()
            if result.ok:
                content = f"Done: {result.detail} Look at the screen and write the next action."
            else:
                content = f"Rejected or failed: {result.detail} Choose a different next action."
            self._send_action_feedback(delegation_id, content)
        except (ActionError, DeviceError, ValueError) as exc:
            self._action_rejected = True
            logger.exception("LIVE delegation=%s rejected: %s", delegation_id, exc)
            self._send_action_feedback(
                delegation_id,
                f"Rejected malformed or failed delegation: {exc}",
            )
        except Exception as exc:
            self._action_rejected = True
            logger.exception("LIVE unexpected delegation worker error: %s", exc)
            self._send_action_feedback(
                delegation_id,
                f"Phil could not execute the action: {exc}",
            )

    def _handle_delegation(self, delegation_id: str, payload: Any) -> None:
        loop = getattr(self, "_loop", None)
        if loop is not None:
            if loop.is_closed():
                logger.error("LIVE could not handle delegation; event loop is closed.")
                return
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                loop.create_task(self._handle_delegation_async(delegation_id, payload))
            else:
                loop.call_soon_threadsafe(
                    loop.create_task,
                    self._handle_delegation_async(delegation_id, payload),
                )
        else:
            asyncio.run(self._handle_delegation_async(delegation_id, payload))

    async def wait_closed(self) -> None:
        while not self._stop.is_set() and not self._closed:
            if self._cost.elapsed_seconds() >= self.settings.live_max_minutes * 60:
                self._stop.set()
            if (
                self._task_sent_at is not None
                and self._last_activity_at is not None
                and time.monotonic() - self._last_activity_at >= 30.0
            ):
                logger.error(
                    "LIVE inactivity timeout: no event or action for 30 seconds after task sent. %s",
                    self.diagnosis_line(),
                )
                self._stop.set()
            elif (
                self._task_sent_at is not None
                and self._last_activity_at is None
                and time.monotonic() - self._task_sent_at >= 30.0
            ):
                logger.error(
                    "LIVE inactivity timeout: no event or action for 30 seconds after task sent. %s",
                    self.diagnosis_line(),
                )
                self._stop.set()
            await asyncio.sleep(0.25)

    async def close(self) -> dict[str, Any]:
        if self._closed:
            return {}
        self._closed = True
        self.capture.stop()
        if self._blackhole is not None:
            await self._blackhole.stop()
        if self.pc is not None:
            await self.pc.close()
        estimate = self._cost.estimate()
        elapsed = self._cost.elapsed_seconds()
        record = self._recorder.finish(
            status="stopped",
            message="Live session closed.",
            steps=self._runner.action_count if self._runner else 0,
        )
        record["mode"] = "live"
        record["live"] = {
            "elapsed_seconds": round(elapsed, 3),
            "estimated_usd": round(estimate, 6),
            "rate_per_minute_usd": self.settings.live_rate_per_minute_usd,
            "startup_seconds_included": 15,
            "backend_usage_excluded": True,
            "diagnosis": self.diagnosis_line(),
            "latest_output_text": getattr(self, "_latest_output_text", "")[-300:],
            "latest_matched_action": getattr(self, "_latest_matched_action", None),
            "timeline": [
                {
                    "offset_seconds": round(
                        timestamp
                        - (self._timeline[0][0] if self._timeline else timestamp),
                        3,
                    ),
                    "direction": direction,
                    "type": event_type,
                    "detail": detail,
                }
                for timestamp, direction, event_type, detail in self._timeline
            ],
        }
        RunStore(self.settings.records_dir).save(record)
        return record


def run_live_session(
    settings: Settings,
    device: Device,
    *,
    confirm: Callable[[str], bool] | None = None,
    goal: str = "",
) -> dict[str, Any]:
    """Run one live session with a regular terminal cost meter."""
    async def main_loop() -> dict[str, Any]:
        session = LiveSession(settings, device, confirm=confirm, goal=goal)
        try:
            await session.start()
            print(
                f"Live mode: streaming {session.capture.width}x{session.capture.height} "
                f"at {settings.live_fps} FPS. Limits: "
                f"{settings.live_max_minutes:g} min / {settings.live_max_actions} actions."
            )
            ticker = 0.0
            while not session._stop.is_set():
                if time.monotonic() - ticker >= 1.0:
                    print(f"\r{session._cost.estimate_line()} | backend usage excluded", end="", flush=True)
                    ticker = time.monotonic()
                await asyncio.sleep(0.25)
                if session.capture.error:
                    print(f"\nLive capture stopped: {session.capture.error}")
                    session._stop.set()
                if session._cost.elapsed_seconds() >= settings.live_max_minutes * 60:
                    session._stop.set()
                if (
                    session._task_sent_at is not None
                    and session._last_activity_at is not None
                    and time.monotonic() - session._last_activity_at >= 30.0
                ):
                    print("\nLive inactivity timeout: no event or action for 30 seconds after task sent.")
                    session._stop.set()
                elif (
                    session._task_sent_at is not None
                    and session._last_activity_at is None
                    and time.monotonic() - session._task_sent_at >= 30.0
                ):
                    print("\nLive inactivity timeout: no event or action for 30 seconds after task sent.")
                    session._stop.set()
            print()
            record = await session.close()
            print(record.get("live", {}).get("diagnosis", ""))
            if logger.isEnabledFor(logging.DEBUG):
                live = record.get("live") or {}
                print(
                    "LIVE latest output text:",
                    repr(live.get("latest_output_text", "")),
                )
                print(
                    "LIVE latest matched action:",
                    json.dumps(live.get("latest_matched_action"), separators=(",", ":"))
                    if live.get("latest_matched_action") is not None
                    else "none",
                )
                session.print_timeline()
            return record
        except KeyboardInterrupt:
            await session.close()
            raise
        except Exception:
            await session.close()
            raise

    try:
        record = asyncio.run(main_loop())
    except KeyboardInterrupt:
        record = {"status": "aborted", "mode": "live"}
        print("\nLive session interrupted.")
    live = record.get("live") or {}
    estimated = live.get("estimated_usd")
    if estimated is not None:
        print(f"Live session ESTIMATE total: ${estimated:.4f}")
    return record


def run_live_self_test(settings: Settings, device: Device) -> dict[str, Any]:
    """Run a harmless 60-second Live session and print evidence for the protocol flow."""
    async def main_loop() -> dict[str, Any]:
        session = LiveSession(
            settings,
            device,
            confirm=None,
            goal=(
                "Harmless live self-test: do not touch or change the phone. "
                "Confirm that you received this task, delegate a harmless test delegation "
                "if supported, then remain idle."
            ),
        )
        deadline = time.monotonic() + 60.0
        try:
            await session.start()
            print("LIVE SELF-TEST: 60-second harmless session.")
            while not session._stop.is_set() and time.monotonic() < deadline:
                if (
                    session._task_sent_at is not None
                    and session._last_activity_at is not None
                    and time.monotonic() - session._last_activity_at >= 30.0
                ):
                    session._stop.set()
                    print("LIVE SELF-TEST: inactivity timeout after 30 seconds.")
                elif (
                    session._task_sent_at is not None
                    and session._last_activity_at is None
                    and time.monotonic() - session._task_sent_at >= 30.0
                ):
                    session._stop.set()
                    print("LIVE SELF-TEST: inactivity timeout after 30 seconds.")
                await asyncio.sleep(0.25)
            return await session.close()
        except Exception:
            await session.close()
            raise

    record = asyncio.run(main_loop())
    print(record.get("live", {}).get("diagnosis", ""))
    live = record.get("live") or {}
    print("LIVE SELF-TEST latest output text:", repr(live.get("latest_output_text", "")))
    print(
        "LIVE SELF-TEST latest matched action:",
        json.dumps(live.get("latest_matched_action"), separators=(",", ":"))
        if live.get("latest_matched_action") is not None
        else "none",
    )
    print("LIVE SELF-TEST timeline:")
    session_timeline = live.get("timeline") or []
    if not session_timeline:
        print("(no events)")
    for item in session_timeline:
        print(
            f"+{item['offset_seconds']:0.3f}s "
            f"{item['direction']:4s} {item['type']}: {item['detail']}"
        )
    print("LIVE SELF-TEST diagnosis:", live.get("diagnosis", ""))
    return record
