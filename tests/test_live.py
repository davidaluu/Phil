# SPDX-License-Identifier: MIT
# Copyright (c) 2026 David Aluu
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from phil.actions import Action, ActionError, ExecutionResult
from phil.live import (
    LiveActionLock,
    LiveCostMeter,
    LiveSession,
    _event_field_shape,
    _extract_sdp_and_ids,
    _safe_response_shape,
    extract_actions_from_text,
    manual_override_warning,
    map_stream_coordinate,
    parse_live_delegation,
)
from phil.live_capture import ADBLiveCapture, LiveFrame, calculate_live_stream_size

try:
    from PIL import Image
except ImportError:
    Image = None


def test_live_delegation_parses_one_exact_action():
    payload = parse_live_delegation('{"action":"tap_xy","x":270,"y":600,"reason":"center"}')
    action = Action.from_payload(payload, live_mode=True)
    assert action.name == "tap_xy"
    assert action.x == 270 and action.y == 600


@pytest.mark.parametrize("raw", ["not json", "[]", '{"action":"click","target":"x"}'])
def test_live_delegation_rejects_malformed_or_ui_actions(raw):
    with pytest.raises((ActionError, ValueError)):
        payload = parse_live_delegation(raw)
        Action.from_payload(payload, live_mode=True)


def test_live_coordinate_mapping_and_rejection():
    frame = LiveFrame(
        Image.new("RGB", (540, 1200)) if Image else None,
        1080, 2400, 540, 1200, time.monotonic(),
    )
    assert map_stream_coordinate(frame, 270, 600) == (540, 1200)
    with pytest.raises(ActionError):
        map_stream_coordinate(frame, 540, 600)


def test_live_action_lock_queue_rejects_second():
    lock = LiveActionLock()
    assert lock.submit("1", {"action": "back"})[0] is True
    accepted, message = lock.submit("2", {"action": "home"})
    assert accepted is False
    assert "queued" in message
    assert len(lock.queue) == 1


def test_cost_meter_estimate_has_startup_seconds():
    meter = LiveCostMeter(0.07, started_at=time.monotonic())
    assert meter.estimate() >= 15 / 60 * 0.07
    assert "ESTIMATE" in meter.estimate_line()


def test_aiortc_silent_audio_and_media_blackhole_are_available():
    from aiortc import AudioStreamTrack
    from aiortc.contrib.media import MediaBlackhole

    track = AudioStreamTrack()
    assert track.kind == "audio"
    assert isinstance(MediaBlackhole(), MediaBlackhole)


@pytest.mark.parametrize(
    ("phone", "maximum", "expected"),
    [
        ((720, 1640), 1280, (562, 1280)),
        ((1080, 1920), 1280, (720, 1280)),
        ((2560, 1600), 1280, (1280, 800)),
        ((1024, 768), 1280, (1024, 768)),
        ((2160, 3840), 1280, (720, 1280)),
    ],
)
def test_automatic_live_stream_size(phone, maximum, expected):
    assert calculate_live_stream_size(*phone, maximum) == expected


def test_manual_override_rounding_and_warning_ratio_is_available():
    assert calculate_live_stream_size(720, 1640, 1280, 540, 1080) == (540, 1080)
    warning = manual_override_warning(720, 1640, 540, 1080)
    assert warning is not None and "aspect ratio" in warning


def test_live_capture_prefers_uiautomator2_display_size(monkeypatch):
    class FakeDevice:
        def display_size(self):
            return 720, 1640

    capture = ADBLiveCapture("adb", "SERIAL", 1280, 1280, 10, device=FakeDevice())
    monkeypatch.setattr(
        "phil.live_capture.subprocess.run",
        lambda *args, **kwargs: pytest.fail("ADB fallback should not run"),
    )
    assert capture.real_size() == (720, 1640)


def test_live_capture_adb_fallback_prefers_override(monkeypatch):

    class FakeDevice:
        def display_size(self):
            return None

    class Result:
        returncode = 0
        stdout = "Physical size: 1080x1920\nOverride size: 900x1600\n"
        stderr = ""

    monkeypatch.setattr("phil.live_capture.subprocess.run", lambda *args, **kwargs: Result())
    capture = ADBLiveCapture("custom-adb", "SERIAL", 1280, 1280, 10, device=FakeDevice())
    assert capture.real_size() == (900, 1600)


def test_live_capture_reports_both_failed_lookup_methods(monkeypatch):
    class FakeDevice:
        def display_size(self):
            return None

    class Result:
        returncode = 1
        stdout = ""
        stderr = "device offline"

    monkeypatch.setattr("phil.live_capture.subprocess.run", lambda *args, **kwargs: Result())
    capture = ADBLiveCapture("adb", "SERIAL", 1280, 1280, 10, device=FakeDevice())
    with pytest.raises(Exception, match=r"uiautomator2.*ADB fallback.*device offline"):
        capture.real_size()


def test_capture_rotation_change_reconfigures_stream_and_frame_coordinates():
    capture = ADBLiveCapture("adb", "SERIAL", 720, 1280, 10)
    capture.update_real_size(720, 1640)
    capture.update_real_size(1640, 720)
    assert capture._real_width == 1640
    assert capture._real_height == 720
    stream_width, stream_height = calculate_live_stream_size(1640, 720, 1280)
    capture.resize_stream(stream_width, stream_height)
    assert (capture.width, capture.height) == (1280, 562)


def test_extracts_sdk_structured_live_response():
    transport = SimpleNamespace(sdp="v=0\r\nanswer")
    session = SimpleNamespace(id="live_session_123")
    response = SimpleNamespace(
        transport=transport,
        session=session,
    )
    result = _extract_sdp_and_ids(response)
    assert result.sdp == "v=0\r\nanswer"
    assert result.session_id == "live_session_123"


def test_extracts_mapping_with_nested_session_and_transport():
    response = {
        "session": {"id": "live_session_456"},
        "transport": {"type": "webrtc", "sdp": "v=0\r\nanswer"},
    }
    result = _extract_sdp_and_ids(response)
    assert result.sdp == "v=0\r\nanswer"
    assert result.session_id == "live_session_456"


def test_extracts_raw_sdp_string():
    result = _extract_sdp_and_ids("v=0\r\nraw-answer")
    assert result.sdp == "v=0\r\nraw-answer"
    assert result.session_id is None
    assert result.response_shape == "raw-sdp-string"


def test_extracts_raw_http_response_shape_and_ids():
    http_response = SimpleNamespace(
        headers={"content-type": "application/json", "x-request-id": "req_123"},
        content=b'{"session":{"id":"live_789"},"transport":{"sdp":"v=0\\r\\nanswer"}}',
    )
    response = SimpleNamespace(http_response=http_response)
    result = _extract_sdp_and_ids(response)
    assert result.sdp == "v=0\r\nanswer"
    assert result.session_id == "live_789"
    assert result.call_id == "req_123"
    assert "body-length" in result.response_shape
    assert "sdp" not in result.response_shape


def test_safe_response_shape_does_not_include_sdp():
    response = {
        "session": {"id": "live_1"},
        "transport": {"sdp": "v=0\r\nsecret-looking-answer"},
    }
    shape = _safe_response_shape(response)
    assert "mapping" in shape
    assert "v=0" not in shape


def test_failed_create_cleanup_closes_peer_data_and_capture():
    class FakeChannel:
        readyState = "open"
        sent = []

        def send(self, value):
            self.sent.append(value)

    class FakePC:
        closed = False

        async def close(self):
            self.closed = True

    class FakeBlackhole:
        stopped = False

        async def stop(self):
            self.stopped = True

    class FakeCapture:
        stopped = False

        def stop(self):
            self.stopped = True

    session = LiveSession.__new__(LiveSession)
    session.data_channel = FakeChannel()
    session._blackhole = FakeBlackhole()
    session.pc = FakePC()
    session.capture = FakeCapture()
    asyncio.run(session._cleanup_failed_create())
    assert session.data_channel.sent
    assert session._blackhole.stopped
    assert session.pc.closed
    assert session.capture.stopped


def test_extract_actions_uses_real_broken_and_duplicate_fixture():
    text = (
        '{"action":"launch_app","package":"com.android.settings","reason":"Open Settings."}'
        'I’ll switch that for you.\n\n'
        '{"action":"tap_xy","x":180,"y":1060,"reason":"Open the Display settings.'
        '{"action":"tap_xy","x":180,"y":1060,"reason":"Open Display.'
    )
    candidates = extract_actions_from_text(text)
    assert len(candidates) == 2
    assert candidates[0][0]["action"] == "launch_app"
    assert candidates[1][0]["action"] == "tap_xy"
    assert candidates[1][0]["x"] == 180
    assert candidates[1][0]["y"] == 1060


def test_event_field_shape_redacts_sensitive_and_sdp_fields():
    shape = _event_field_shape({
        "type": "session.started",
        "transport": {"sdp": "v=0 secret"},
        "api_key": "sk-secret",
        "delta": "hello",
    })
    assert "sdp:<redacted>" in shape
    assert "api_key:<redacted>" in shape
    assert "v=0" not in shape
    assert "sk-secret" not in shape
    assert "string(length=5)" in shape


def test_fake_started_session_sends_text_task_as_user_and_starts_response():
    class FakeChannel:
        readyState = "open"
        sent = []

        def send(self, value):
            self.sent.append(value)

    session = LiveSession.__new__(LiveSession)
    session._started = False
    session._closed = False
    session._transcript = []
    session._input_transcript = []
    session._output_transcript = []
    session._timeline = __import__("collections").deque(maxlen=500)
    session._task_sent = False
    session._task_sent_at = None
    session._last_activity_at = None
    session._response_started_sent = False
    session._model_spoke = False
    session._delegation_received = False
    session._action_executed = False
    session._action_rejected = False
    session.data_channel = FakeChannel()
    session._timeline = __import__("collections").deque(maxlen=500)

    session._on_message(
        '{"type":"session.started","session":{"id":"live_1"},"transport":{"type":"webrtc"}}'
    )
    assert session._task_sent is True
    assert session._response_started_sent is True
    assert len(FakeChannel.sent) == 1
    sent = __import__("json").loads(FakeChannel.sent[0])
    assert sent["type"] == "response.create"
    assert sent["event_id"].startswith("task_response_")


def test_fake_metadata_delegation_uses_json_from_output_transcript():
    from phil.live import ExecutionResult

    class FakeChannel:
        readyState = "open"
        sent = []

        def send(self, value):
            self.sent.append(value)

    class FakeCapture:
        def latest(self):
            return object()

    class FakeRunner:
        errors = 0
        repeats = 0
        action_count = 0

        def execute(self, action, frame):
            self.action_count += 1
            return ExecutionResult(True, "Delegated action executed.")

    class FakeCost:
        def elapsed_seconds(self):
            return 1.0

    class FakeSettings:
        stuck_threshold = 3
        live_max_minutes = 15.0
        live_max_actions = 100
        stabilize_delay = 0.0
        live_action_wait_seconds = 0.0
        live_settle_seconds = 0.0

    session = LiveSession.__new__(LiveSession)
    session._output_transcript = ['{"action":"back","reason":"return"}']
    session._output_buffer = '{"action":"back","reason":"return"}'
    session._consumed_action_offsets = set()
    session._missing_action_retries = 0
    session._consecutive_action_signature = None
    session._consecutive_action_count = 0
    session._repeat_block_hits = 0
    session._response_active = False
    session._response_create_pending = None
    session._lock = LiveActionLock()
    session._runner = FakeRunner()
    session.capture = FakeCapture()
    session.settings = FakeSettings()
    session._cost = FakeCost()
    session.data_channel = FakeChannel()
    session._stop = threading.Event()
    session._action_executed = False
    session._action_rejected = False
    session._last_activity_at = None
    session._timeline = __import__("collections").deque(maxlen=500)

    asyncio.run(session._handle_delegation_async("delegation_1", None))
    assert session._action_executed is True
    assert session._runner.action_count == 1


def test_data_channel_send_is_marshaled_to_aiortc_loop_thread():
    loop = asyncio.new_event_loop()
    loop_thread = threading.current_thread()

    class FakeChannel:
        readyState = "open"

        def send(self, value):
            assert threading.current_thread() is loop_thread

    session = LiveSession.__new__(LiveSession)
    session.data_channel = FakeChannel()
    session._loop = loop
    session._timeline = __import__("collections").deque(maxlen=500)

    def call_from_worker():
        session._send_event({"type": "session.thinking.append", "delegation_id": "d1"})

    worker = threading.Thread(target=call_from_worker)
    worker.start()
    loop.call_later(0.01, loop.stop)
    loop.run_forever()
    worker.join(timeout=1)
    loop.close()


def test_missing_action_retries_three_times_then_stops():
    async def run_fake():
        class FakeChannel:
            readyState = "open"
            sent = []

            def send(self, value):
                self.sent.append(value)

        session = LiveSession.__new__(LiveSession)
        session._loop = asyncio.get_running_loop()
        session.data_channel = FakeChannel()
        session._timeline = __import__("collections").deque(maxlen=500)
        session._output_transcript = []
        session._output_buffer = ""
        session._consumed_action_offsets = set()
        session._latest_matched_action = None
        session._missing_action_retries = 0
        session._action_rejected = False
        session._stop = threading.Event()
        session._lock = LiveActionLock()
        session._consecutive_action_signature = None
        session._consecutive_action_count = 0
        session._repeat_block_hits = 0
        session._response_active = False
        session._response_create_pending = None

        class FakeSettings:
            live_action_wait_seconds = 0.0

        session.settings = FakeSettings()

        for _retry in range(3):
            await session._handle_delegation_async("delegation_retry", None)
        assert session._missing_action_retries == 3
        assert session._stop.is_set()
        assert any("No new action was found" in sent for sent in FakeChannel.sent)
        assert any(
            "Stopped: no valid action JSON was found after 3 retries" in sent
            for sent in FakeChannel.sent
        )

    asyncio.run(run_fake())


def test_real_broken_fixture_consumes_launch_then_tap_then_stops_missing():
    async def run_fake():
        class FakeChannel:
            readyState = "open"
            sent = []

            def send(self, value):
                self.sent.append(value)

        class FakeCapture:
            def latest(self):
                return object()

        class FakeRunner:
            errors = 0
            repeats = 0
            action_count = 0

            def execute(self, action, frame):
                self.action_count += 1
                return ExecutionResult(True, f"Executed {action.name}.")

        class FakeCost:
            def elapsed_seconds(self):
                return 1.0

        class FakeSettings:
            stuck_threshold = 3
            live_max_minutes = 15.0
            live_max_actions = 100
            live_action_wait_seconds = 0.0
            live_settle_seconds = 0.0

        text = (
            '{"action":"launch_app","package":"com.android.settings","reason":"Open Settings."}'
            'I’ll switch that for you.\n\n'
            '{"action":"tap_xy","x":180,"y":1060,"reason":"Open the Display settings.'
            '{"action":"tap_xy","x":180,"y":1060,"reason":"Open Display.'
        )
        session = LiveSession.__new__(LiveSession)
        session._loop = asyncio.get_running_loop()
        session.data_channel = FakeChannel()
        session._timeline = __import__("collections").deque(maxlen=500)
        session._output_buffer = text
        session._consumed_action_offsets = set()
        session._missing_action_retries = 0
        session._consecutive_action_signature = None
        session._consecutive_action_count = 0
        session._repeat_block_hits = 0
        session._response_active = False
        session._response_create_pending = None
        session._action_executed = False
        session._action_rejected = False
        session._last_activity_at = None
        session._lock = LiveActionLock()
        session._runner = FakeRunner()
        session.capture = FakeCapture()
        session.settings = FakeSettings()
        session._cost = FakeCost()
        session._stop = threading.Event()

        await session._handle_delegation_async("delegation_1", None)
        await session._handle_delegation_async("delegation_2", None)
        await session._handle_delegation_async("delegation_3", None)

        assert session._runner.action_count == 2
        assert session._latest_matched_action["action"] == "tap_xy"
        assert any("No new action was found" in sent for sent in FakeChannel.sent)

    asyncio.run(run_fake())


def test_same_action_is_blocked_on_third_consecutive_attempt():
    async def run_fake():
        class FakeChannel:
            readyState = "open"
            sent = []

            def send(self, value):
                self.sent.append(value)

        class FakeCapture:
            def latest(self):
                return object()

        class FakeRunner:
            errors = 0
            repeats = 0
            action_count = 0

            def execute(self, action, frame):
                self.action_count += 1
                return ExecutionResult(True, "Executed back.")

        class FakeCost:
            def elapsed_seconds(self):
                return 1.0

        class FakeSettings:
            stuck_threshold = 3
            live_max_minutes = 15.0
            live_max_actions = 100
            live_action_wait_seconds = 0.0
            live_settle_seconds = 0.0

        session = LiveSession.__new__(LiveSession)
        session._loop = asyncio.get_running_loop()
        session.data_channel = FakeChannel()
        session._timeline = __import__("collections").deque(maxlen=500)
        session._output_buffer = (
            '{"action":"back"}'
            '{"action":"back"}'
            '{"action":"back"}'
        )
        session._consumed_action_offsets = set()
        session._missing_action_retries = 0
        session._consecutive_action_signature = None
        session._consecutive_action_count = 0
        session._repeat_block_hits = 0
        session._response_active = False
        session._response_create_pending = None
        session._action_executed = False
        session._action_rejected = False
        session._last_activity_at = None
        session._lock = LiveActionLock()
        session._runner = FakeRunner()
        session.capture = FakeCapture()
        session.settings = FakeSettings()
        session._cost = FakeCost()
        session._stop = threading.Event()

        await session._handle_delegation_async("d1", None)
        await session._handle_delegation_async("d2", None)
        await session._handle_delegation_async("d3", None)

        assert session._runner.action_count == 2
        assert session._repeat_block_hits == 1
        assert any(
            "That action was already done 3 times in a row" in sent
            for sent in FakeChannel.sent
        )

    asyncio.run(run_fake())


def test_error_event_logs_code_type_param_and_message(monkeypatch):
    session = LiveSession.__new__(LiveSession)
    session._loop = None
    session._timeline = __import__("collections").deque(maxlen=500)
    session._last_activity_at = None
    session.data_channel = None
    logged = []

    class FakeLogger:
        def warning(self, *args, **kwargs):
            logged.append(args)
        def debug(self, *args, **kwargs):
            pass

    live_module = __import__("phil.live", fromlist=["logger"])
    monkeypatch.setattr(live_module, "logger", FakeLogger())
    session._process_message(
        '{"type":"error","error":{"code":"response_in_progress","type":"invalid_request",'
        '"param":"response.create","message":"Response already in progress."}}'
    )
    rendered = " ".join(str(part) for args in logged for part in args)
    assert "response_in_progress" in rendered
    assert "Response already in progress." in rendered
    assert "param=response.create" in rendered
