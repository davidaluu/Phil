# SPDX-License-Identifier: MIT
# Phil - Phone Human Interaction Layer
# Copyright (c) 2026 David Aluu
# Licensed under the MIT License. See the LICENSE file in the project root.
"""Configuration: loads ``.env`` / environment variables into a typed object."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
_PLACEHOLDER_KEYS = frozenset({"", "your-key-here", "your-api-key-here", "changeme"})
_DEFAULT_IGNORED_PACKAGES = ("com.android.systemui",)
_TELEGRAM_TOKEN_RE = re.compile(r"^[0-9]+:[A-Za-z0-9_-]{35}$")
_DEFAULT_APP_LAUNCH_DENY_PACKAGES = (
    "com.miui.contentcenter",
    "com.miui.contentcatcher",
    "com.miui.hybrid",
)

Number = TypeVar("Number", int, float)


class ConfigError(ValueError):
    """Raised when the configuration is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    """All runtime settings. Only ``api_key`` is required to construct one."""

    api_key: str
    api_base_url: str = "https://api.openai.com/v1"
    model_name: str = "gpt-4o-mini"
    planner_model_name: str | None = None
    agent_model_name: str | None = None
    json_mode: bool = True
    temperature: float | None = None
    request_timeout: float = 60.0
    max_retries: int = 2
    device_serial: str | None = None
    adb_path: str = "adb"
    emulator_boot_timeout: float = 180.0
    default_avd: str | None = None
    use_uiautomator2: bool = True
    ignored_packages: tuple[str, ...] = _DEFAULT_IGNORED_PACKAGES
    log_level: str = "INFO"
    log_file: str | None = None
    max_steps: int = 30
    max_plan_steps: int = 20
    max_replan_attempts: int = 3
    max_verification_attempts: int = 3
    plan_streaming: bool = True
    plan_step_wait_timeout: float = 30.0
    plan_prefetch_screen: bool = True
    stabilize_delay: float = 1.0
    settle_mode: str = "fixed"
    settle_min_seconds: float = 0.2
    settle_poll_seconds: float = 0.15
    settle_max_seconds: float = 3.0
    settle_stable_reads: int = 2
    shortcuts_dir: str = "shortcuts"
    shortcut_overlap: float = 0.75
    confirm_risky: bool = True
    always_send_full_tree: bool = False
    overlap_threshold: float = 0.4
    stuck_threshold: int = 4
    records_dir: str = "records"
    reports_dir: str = "reports"
    summary_mode: str = "failed"
    summary_model_name: str | None = None
    hide_private_text: bool = False
    retention_days: int = 7
    time_format: str = "24"
    report_output_dir: str | None = None
    vision_enabled: bool = False
    vision_model_name: str | None = None
    vision_max_size: int = 1024
    vision_jpeg_quality: int = 70
    vision_min_elements: int = 3
    vision_failure_streak: int = 2
    vision_max_per_run: int = 3
    vision_verify_done: bool = False
    vision_save_dir: str | None = None
    # Normal-mode safety settings for app launching and coordinate taps.
    app_resolver_enabled: bool = True
    known_apps_file: str = "known_apps.json"
    app_cache_dir: str = ".phil/app-cache"
    app_cache_days: int = 7
    app_launch_deny_packages: tuple[str, ...] = _DEFAULT_APP_LAUNCH_DENY_PACKAGES
    tap_xy_block_on_launcher: bool = True
    tap_xy_require_normal_click_fallback: bool = True
    post_tap_verify: bool = True
    telegram_bot_token: str | None = field(default=None, repr=False)
    telegram_progress: str = "steps"
    telegram_confirm_timeout: float = 120.0
    telegram_max_task_chars: int = 1000
    telegram_max_paired: int = 1
    telegram_pair_ttl: int = 600
    telegram_pair_max_attempts: int = 5
    telegram_pair_expiry_days: int = 30
    telegram_state_file: str = ".phil/telegram.json"
    telegram_notify_on_start: bool = True
    telegram_allow_screenshot: bool = False
    telegram_allow_unconfirmed: bool = False
    phil_live_mode: bool = False
    live_model_name: str = "gpt-live-1.2"
    live_max_minutes: float = 15.0
    live_max_actions: int = 100
    live_video_width: int | None = None
    live_video_height: int | None = None
    live_video_max_size: int = 1280
    live_fps: int = 10
    live_settle_seconds: float = 0.4
    live_action_wait_seconds: float = 2.0
    live_rate_per_minute_usd: float = 0.07

    @property
    def planner_model(self) -> str:
        """Model used to turn a goal into a plan."""
        return self.planner_model_name or self.model_name

    @property
    def agent_model(self) -> str:
        """Model used to pick each next action."""
        return self.agent_model_name or self.model_name

    @property
    def vision_model(self) -> str:
        """Model used for image requests, falling back through the action and default models."""
        return self.vision_model_name or self.agent_model or self.model_name


def _read(name: str) -> str | None:
    """Return a stripped environment variable, or None if unset or blank."""
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _read_bool(name: str, default: bool) -> bool:
    raw = _read(name)
    if raw is None:
        return default
    lowered = raw.lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be true or false (got {raw!r}).")


def _read_number(
    name: str,
    default: Number,
    cast: Callable[[str], Number],
    *,
    minimum: Number | None = None,
    maximum: Number | None = None,
) -> Number:
    raw = _read(name)
    if raw is None:
        return default
    try:
        value = cast(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number (got {raw!r}).") from None
    if isinstance(value, float) and not math.isfinite(value):
        raise ConfigError(f"{name} must be a finite number (got {raw!r}).")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be at least {minimum} (got {value}).")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be at most {maximum} (got {value}).")
    return value


def _read_packages(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = _read(name)
    if raw is None:
        return default
    if raw.lower() == "none":
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _read_optional_int(name: str, *, minimum: int, maximum: int) -> int | None:
    raw = _read(name)
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number (got {raw!r}).") from None
    if value < minimum or value > maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum} (got {value}).")
    return value


def load_settings(
    *,
    require_api_key: bool = True,
    require_telegram: bool = False,
    include_telegram_settings: bool = False,
) -> Settings:
    """Load settings from ``.env`` (project root, then current directory) and the environment.

    Real environment variables win over ``.env`` values.

    Raises:
        ConfigError: if a value is missing or invalid.
    """
    if load_dotenv is None:
        raise ConfigError("python-dotenv is required to load Phil settings.")
    load_dotenv(PROJECT_ROOT / ".env")
    load_dotenv()

    api_key = _read("API_KEY") or ""
    if require_api_key and api_key.lower() in _PLACEHOLDER_KEYS:
        raise ConfigError(
            "API_KEY is missing. Copy .env.example to .env and put your real key in it."
        )

    telegram_token = _read("TELEGRAM_BOT_TOKEN")
    if require_telegram:
        if telegram_token is None:
            raise ConfigError("TELEGRAM_BOT_TOKEN is required when --telegram is used.")
        if not _TELEGRAM_TOKEN_RE.fullmatch(telegram_token):
            raise ConfigError("TELEGRAM_BOT_TOKEN has an invalid format.")

    log_level = (_read("LOG_LEVEL") or "INFO").upper()
    if log_level not in _VALID_LOG_LEVELS:
        raise ConfigError(f"LOG_LEVEL must be one of {', '.join(_VALID_LOG_LEVELS)}.")

    temperature_raw = _read("TEMPERATURE")
    temperature: float | None = None
    if temperature_raw is not None:
        temperature = _read_number("TEMPERATURE", 0.0, float, minimum=0.0, maximum=2.0)

    summary_mode = (_read("RUN_SUMMARY") or "failed").lower()
    if summary_mode not in {"failed", "every", "never"}:
        raise ConfigError("RUN_SUMMARY must be failed, every, or never.")
    time_format = (_read("TIME_FORMAT") or "24").lower()
    if time_format not in {"24", "12"}:
        raise ConfigError("TIME_FORMAT must be 24 or 12.")
    settle_mode = (_read("SETTLE_MODE") or "fixed").lower()
    if settle_mode not in {"fixed", "adaptive"}:
        raise ConfigError("SETTLE_MODE must be fixed or adaptive.")
    read_telegram_settings = require_telegram or include_telegram_settings
    telegram_progress = "steps"
    telegram_state_file = ".phil/telegram.json"
    if read_telegram_settings:
        telegram_progress = (_read("TELEGRAM_PROGRESS") or "steps").lower()
        if telegram_progress not in {"steps", "summary", "off"}:
            raise ConfigError("TELEGRAM_PROGRESS must be steps, summary, or off.")
        telegram_state_file = _read("TELEGRAM_STATE_FILE") or ".phil/telegram.json"
        if not telegram_state_file.strip():
            raise ConfigError("TELEGRAM_STATE_FILE must not be empty.")

    live_video_width = _read_optional_int("LIVE_VIDEO_WIDTH", minimum=160, maximum=7680)
    live_video_height = _read_optional_int("LIVE_VIDEO_HEIGHT", minimum=160, maximum=7680)
    if (live_video_width is None) != (live_video_height is None):
        raise ConfigError("LIVE_VIDEO_WIDTH and LIVE_VIDEO_HEIGHT must both be blank or both be set.")

    return Settings(
        api_key=api_key,
        api_base_url=_read("API_BASE_URL") or Settings.api_base_url,
        model_name=_read("MODEL_NAME") or Settings.model_name,
        planner_model_name=_read("PLANNER_MODEL_NAME"),
        agent_model_name=_read("AGENT_MODEL_NAME"),
        json_mode=_read_bool("JSON_MODE", True),
        temperature=temperature,
        request_timeout=_read_number("REQUEST_TIMEOUT", 60.0, float, minimum=1.0),
        max_retries=_read_number("MAX_RETRIES", 2, int, minimum=0, maximum=10),
        device_serial=_read("DEVICE_SERIAL"),
        adb_path=_read("ADB_PATH") or "adb",
        default_avd=_read("DEFAULT_AVD"),
        emulator_boot_timeout=_read_number(
            "EMULATOR_BOOT_TIMEOUT", 180.0, float, minimum=30.0, maximum=900.0
        ),
        use_uiautomator2=_read_bool("USE_UIAUTOMATOR2", True),
        ignored_packages=_read_packages("IGNORED_PACKAGES", _DEFAULT_IGNORED_PACKAGES),
        log_level=log_level,
        log_file=_read("LOG_FILE"),
        max_steps=_read_number("MAX_STEPS", 30, int, minimum=1, maximum=500),
        max_plan_steps=_read_number("MAX_PLAN_STEPS", 20, int, minimum=1, maximum=100),
        max_replan_attempts=_read_number(
            "MAX_REPLAN_ATTEMPTS", 3, int, minimum=0, maximum=20
        ),
        max_verification_attempts=_read_number(
            "MAX_VERIFICATION_ATTEMPTS", 3, int, minimum=1, maximum=20
        ),
        plan_streaming=_read_bool("PLAN_STREAMING", True),
        plan_step_wait_timeout=_read_number(
            "PLAN_STEP_WAIT_TIMEOUT", 30.0, float, minimum=1.0, maximum=300.0
        ),
        plan_prefetch_screen=_read_bool("PLAN_PREFETCH_SCREEN", True),
        stabilize_delay=_read_number("STABILIZE_DELAY", 1.0, float, minimum=0.0, maximum=10.0),
        settle_mode=settle_mode,
        settle_min_seconds=_read_number(
            "SETTLE_MIN_SECONDS", 0.2, float, minimum=0.0, maximum=5.0
        ),
        settle_poll_seconds=_read_number(
            "SETTLE_POLL_SECONDS", 0.15, float, minimum=0.05, maximum=2.0
        ),
        settle_max_seconds=_read_number(
            "SETTLE_MAX_SECONDS", 3.0, float, minimum=0.5, maximum=30.0
        ),
        settle_stable_reads=_read_number(
            "SETTLE_STABLE_READS", 2, int, minimum=2, maximum=5
        ),
        shortcuts_dir=_read("SHORTCUTS_DIR") or "shortcuts",
        shortcut_overlap=_read_number(
            "SHORTCUT_OVERLAP", 0.75, float, minimum=0.0, maximum=1.0
        ),
        confirm_risky=_read_bool("CONFIRM_RISKY", True),
        always_send_full_tree=_read_bool("ALWAYS_SEND_FULL_TREE", False),
        overlap_threshold=_read_number("OVERLAP_THRESHOLD", 0.4, float, minimum=0.0, maximum=1.0),
        stuck_threshold=_read_number("STUCK_THRESHOLD", 4, int, minimum=1, maximum=50),
        records_dir=_read("RECORDS_DIR") or "records",
        reports_dir=_read("REPORTS_DIR") or "reports",
        summary_mode=summary_mode,
        summary_model_name=_read("SUMMARY_MODEL_NAME"),
        hide_private_text=_read_bool("HIDE_PRIVATE_TEXT", False),
        retention_days=_read_number("RETENTION_DAYS", 7, int, minimum=1, maximum=3650),
        time_format=time_format,
        report_output_dir=_read("REPORT_OUTPUT_DIR"),
        vision_enabled=_read_bool("VISION_ENABLED", False),
        vision_model_name=_read("VISION_MODEL_NAME"),
        vision_max_size=_read_number("VISION_MAX_SIZE", 1024, int, minimum=256, maximum=2048),
        vision_jpeg_quality=_read_number(
            "VISION_JPEG_QUALITY", 70, int, minimum=30, maximum=95
        ),
        vision_min_elements=_read_number(
            "VISION_MIN_ELEMENTS", 3, int, minimum=0, maximum=1000
        ),
        vision_failure_streak=_read_number(
            "VISION_FAILURE_STREAK", 2, int, minimum=1, maximum=50
        ),
        vision_max_per_run=_read_number(
            "VISION_MAX_PER_RUN", 3, int, minimum=0, maximum=20
        ),
        vision_verify_done=_read_bool("VISION_VERIFY_DONE", False),
        vision_save_dir=_read("VISION_SAVE_DIR"),
        app_resolver_enabled=_read_bool("APP_RESOLVER_ENABLED", True),
        known_apps_file=_read("KNOWN_APPS_FILE") or "known_apps.json",
        app_cache_dir=_read("APP_CACHE_DIR") or ".phil/app-cache",
        app_cache_days=_read_number("APP_CACHE_DAYS", 7, int, minimum=1, maximum=365),
        app_launch_deny_packages=_read_packages(
            "APP_LAUNCH_DENY_PACKAGES",
            _DEFAULT_APP_LAUNCH_DENY_PACKAGES,
        ),
        tap_xy_block_on_launcher=_read_bool("TAP_XY_BLOCK_ON_LAUNCHER", True),
        tap_xy_require_normal_click_fallback=_read_bool(
            "TAP_XY_REQUIRE_NORMAL_CLICK_FALLBACK", True
        ),
        post_tap_verify=_read_bool("POST_TAP_VERIFY", True),
        telegram_bot_token=telegram_token,
        telegram_progress=telegram_progress,
        telegram_confirm_timeout=(
            _read_number(
                "TELEGRAM_CONFIRM_TIMEOUT", 120.0, float, minimum=1.0, maximum=3600.0
            )
            if read_telegram_settings else 120.0
        ),
        telegram_max_task_chars=(
            _read_number("TELEGRAM_MAX_TASK_CHARS", 1000, int, minimum=1, maximum=4096)
            if read_telegram_settings else 1000
        ),
        telegram_max_paired=(
            _read_number("TELEGRAM_MAX_PAIRED", 1, int, minimum=1, maximum=100)
            if read_telegram_settings else 1
        ),
        telegram_pair_ttl=(
            _read_number("TELEGRAM_PAIR_TTL", 600, int, minimum=1, maximum=86400)
            if read_telegram_settings else 600
        ),
        telegram_pair_max_attempts=(
            _read_number("TELEGRAM_PAIR_MAX_ATTEMPTS", 5, int, minimum=1, maximum=100)
            if read_telegram_settings else 5
        ),
        telegram_pair_expiry_days=(
            _read_number("TELEGRAM_PAIR_EXPIRY_DAYS", 30, int, minimum=0, maximum=36500)
            if read_telegram_settings else 30
        ),
        telegram_state_file=telegram_state_file,
        telegram_notify_on_start=(
            _read_bool("TELEGRAM_NOTIFY_ON_START", True) if read_telegram_settings else True
        ),
        telegram_allow_screenshot=(
            _read_bool("TELEGRAM_ALLOW_SCREENSHOT", False) if read_telegram_settings else False
        ),
        telegram_allow_unconfirmed=(
            _read_bool("TELEGRAM_ALLOW_UNCONFIRMED", False) if read_telegram_settings else False
        ),
        phil_live_mode=_read_bool("PHIL_LIVE_MODE", False),
        live_model_name=_read("LIVE_MODEL_NAME") or "gpt-live-1.2",
        live_max_minutes=_read_number("LIVE_MAX_MINUTES", 15.0, float, minimum=0.1, maximum=1440.0),
        live_max_actions=_read_number("LIVE_MAX_ACTIONS", 100, int, minimum=1, maximum=10000),
        live_video_width=live_video_width,
        live_video_height=live_video_height,
        live_video_max_size=_read_number("LIVE_VIDEO_MAX_SIZE", 1280, int, minimum=160, maximum=7680),
        live_fps=_read_number("LIVE_FPS", 10, int, minimum=1, maximum=30),
        live_settle_seconds=_read_number(
            "LIVE_SETTLE_SECONDS", 0.4, float, minimum=0.0, maximum=10.0
        ),
        live_action_wait_seconds=_read_number(
            "LIVE_ACTION_WAIT_SECONDS", 2.0, float, minimum=0.0, maximum=30.0
        ),
        live_rate_per_minute_usd=_read_number(
            "LIVE_RATE_PER_MINUTE_USD", 0.07, float, minimum=0.0, maximum=100.0
        ),
    )
