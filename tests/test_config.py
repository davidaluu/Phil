# SPDX-License-Identifier: MIT
# Copyright (c) 2026 David Aluu
import pytest

from phil import config
from phil.config import ConfigError, load_settings

_VARS = [
    "API_KEY", "API_BASE_URL", "MODEL_NAME", "PLANNER_MODEL_NAME", "AGENT_MODEL_NAME",
    "EMULATOR_BOOT_TIMEOUT",
    "JSON_MODE", "TEMPERATURE", "MAX_STEPS", "CONFIRM_RISKY", "LOG_LEVEL",
    "MAX_PLAN_STEPS", "MAX_REPLAN_ATTEMPTS", "MAX_VERIFICATION_ATTEMPTS",
    "PLAN_STREAMING", "PLAN_STEP_WAIT_TIMEOUT", "PLAN_PREFETCH_SCREEN",
    "IGNORED_PACKAGES", "STABILIZE_DELAY", "SHORTCUTS_DIR", "SHORTCUT_OVERLAP",
    "SETTLE_MODE", "SETTLE_MIN_SECONDS", "SETTLE_POLL_SECONDS",
    "SETTLE_MAX_SECONDS", "SETTLE_STABLE_READS",
    "OVERLAP_THRESHOLD", "STUCK_THRESHOLD",
    "VISION_ENABLED", "VISION_MODEL_NAME", "VISION_MAX_SIZE", "VISION_JPEG_QUALITY",
    "VISION_MIN_ELEMENTS", "VISION_FAILURE_STREAK", "VISION_MAX_PER_RUN",
    "VISION_VERIFY_DONE", "VISION_SAVE_DIR",
    "APP_RESOLVER_ENABLED", "KNOWN_APPS_FILE", "APP_CACHE_DIR",
    "APP_CACHE_DAYS", "APP_LAUNCH_DENY_PACKAGES",
    "PHIL_LIVE_MODE", "LIVE_MODEL_NAME", "LIVE_MAX_MINUTES", "LIVE_MAX_ACTIONS",
    "LIVE_VIDEO_WIDTH", "LIVE_VIDEO_HEIGHT", "LIVE_FPS", "LIVE_SETTLE_SECONDS",
    "LIVE_ACTION_WAIT_SECONDS", "LIVE_RATE_PER_MINUTE_USD",
    "LIVE_VIDEO_MAX_SIZE",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda *a, **k: False)
    for name in _VARS:
        monkeypatch.delenv(name, raising=False)


def test_missing_or_placeholder_key_is_rejected(monkeypatch):
    with pytest.raises(ConfigError):
        load_settings()
    monkeypatch.setenv("API_KEY", "your-key-here")
    with pytest.raises(ConfigError):
        load_settings()


def test_defaults_and_model_fallbacks(monkeypatch):
    monkeypatch.setenv("API_KEY", "sk-real-key")
    monkeypatch.setenv("MODEL_NAME", "m")
    settings = load_settings()
    assert settings.emulator_boot_timeout == 180
    assert settings.planner_model == settings.agent_model == "m"
    assert settings.confirm_risky is True and settings.max_steps == 30
    assert settings.max_plan_steps == 20
    assert settings.max_replan_attempts == 3
    assert settings.max_verification_attempts == 3
    assert settings.plan_streaming is True
    assert settings.plan_step_wait_timeout == 30
    assert settings.plan_prefetch_screen is True
    assert settings.settle_mode == "fixed"
    assert settings.settle_min_seconds == 0.2
    assert settings.settle_poll_seconds == 0.15
    assert settings.settle_max_seconds == 3.0
    assert settings.settle_stable_reads == 2
    assert settings.shortcuts_dir == "shortcuts" and settings.shortcut_overlap == 0.75
    assert settings.vision_enabled is False
    assert settings.vision_max_size == 1024 and settings.vision_jpeg_quality == 70
    assert settings.vision_min_elements == 3 and settings.vision_failure_streak == 2
    assert settings.vision_max_per_run == 3 and settings.vision_verify_done is False
    assert settings.vision_save_dir is None
    assert settings.live_video_width is None
    assert settings.live_video_height is None
    assert settings.live_video_max_size == 1280
    assert settings.phil_live_mode is False
    assert settings.live_model_name == "gpt-live-1.2"
    assert settings.live_max_minutes == 15
    assert settings.live_max_actions == 100
    assert settings.live_video_width is None
    assert settings.live_video_height is None
    assert settings.live_fps == 10
    assert settings.live_settle_seconds == 0.4
    assert settings.live_action_wait_seconds == 2.0
    assert settings.live_rate_per_minute_usd == 0.07
    monkeypatch.setenv("AGENT_MODEL_NAME", "big")
    assert load_settings().agent_model == "big"
    assert load_settings().vision_model == "big"
    monkeypatch.setenv("VISION_MODEL_NAME", "vision")
    assert load_settings().vision_model == "vision"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("VISION_MAX_SIZE", "255"),
        ("VISION_MAX_SIZE", "2049"),
        ("VISION_JPEG_QUALITY", "29"),
        ("VISION_JPEG_QUALITY", "96"),
        ("VISION_FAILURE_STREAK", "0"),
        ("VISION_MAX_PER_RUN", "21"),
    ],
)
def test_vision_ranges_are_validated(monkeypatch, name, value):
    monkeypatch.setenv("API_KEY", "sk-real-key")
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError):
        load_settings()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SETTLE_MODE", "sometimes"),
        ("SETTLE_MIN_SECONDS", "-0.1"),
        ("SETTLE_MIN_SECONDS", "5.1"),
        ("SETTLE_POLL_SECONDS", "0.04"),
        ("SETTLE_POLL_SECONDS", "2.1"),
        ("SETTLE_MAX_SECONDS", "0.4"),
        ("SETTLE_MAX_SECONDS", "30.1"),
        ("SETTLE_STABLE_READS", "1"),
        ("SETTLE_STABLE_READS", "6"),
    ],
)
def test_settle_ranges_are_validated(monkeypatch, name, value):
    monkeypatch.setenv("API_KEY", "sk-real-key")
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError):
        load_settings()


def test_parsing_and_validation(monkeypatch):
    monkeypatch.setenv("API_KEY", "sk-real-key")
    monkeypatch.setenv("CONFIRM_RISKY", "off")
    monkeypatch.setenv("TEMPERATURE", "0.3")
    monkeypatch.setenv("IGNORED_PACKAGES", "none")
    settings = load_settings()
    assert settings.confirm_risky is False
    assert settings.temperature == 0.3
    assert settings.ignored_packages == ()
    monkeypatch.setenv("MAX_STEPS", "zero")
    with pytest.raises(ConfigError):
        load_settings()
    monkeypatch.setenv("MAX_STEPS", "10")
    monkeypatch.setenv("SHORTCUTS_DIR", "my-shortcuts")
    monkeypatch.setenv("SHORTCUT_OVERLAP", "0.8")
    settings = load_settings()
    assert settings.shortcuts_dir == "my-shortcuts" and settings.shortcut_overlap == 0.8
    monkeypatch.setenv("SHORTCUT_OVERLAP", "1.1")
    with pytest.raises(ConfigError):
        load_settings()
    monkeypatch.setenv("SHORTCUT_OVERLAP", "nan")
    with pytest.raises(ConfigError):
        load_settings()
    monkeypatch.setenv("SHORTCUT_OVERLAP", "0.75")
    monkeypatch.setenv("LOG_LEVEL", "LOUD")
    with pytest.raises(ConfigError):
        load_settings()


@pytest.mark.parametrize("value", ["0", "301"])
def test_plan_step_wait_timeout_is_bounded(monkeypatch, value):
    monkeypatch.setenv("API_KEY", "sk-real-key")
    monkeypatch.setenv("PLAN_STEP_WAIT_TIMEOUT", value)
    with pytest.raises(ConfigError):
        load_settings()


def test_plan_streaming_settings_are_parsed(monkeypatch):
    monkeypatch.setenv("API_KEY", "sk-real-key")
    monkeypatch.setenv("PLAN_STREAMING", "false")
    monkeypatch.setenv("PLAN_PREFETCH_SCREEN", "off")
    monkeypatch.setenv("PLAN_STEP_WAIT_TIMEOUT", "75")

    settings = load_settings()

    assert settings.plan_streaming is False
    assert settings.plan_prefetch_screen is False
    assert settings.plan_step_wait_timeout == 75


def test_live_manual_size_override_requires_both_values(monkeypatch):
    monkeypatch.setenv("API_KEY", "sk-real-key")
    monkeypatch.setenv("LIVE_VIDEO_WIDTH", "720")
    with pytest.raises(ConfigError, match="must both be blank or both be set"):
        load_settings()


def test_live_manual_size_override_and_max_size(monkeypatch):
    monkeypatch.setenv("API_KEY", "sk-real-key")
    monkeypatch.setenv("LIVE_VIDEO_WIDTH", "720")
    monkeypatch.setenv("LIVE_VIDEO_HEIGHT", "1280")
    monkeypatch.setenv("LIVE_VIDEO_MAX_SIZE", "1440")
    settings = load_settings()
    assert (settings.live_video_width, settings.live_video_height) == (720, 1280)
    assert settings.live_video_max_size == 1440
