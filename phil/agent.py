# SPDX-License-Identifier: MIT
# Phil - Phone Human Interaction Layer
# Copyright (c) 2026 David Aluu
# Licensed under the MIT License. See the LICENSE file in the project root.
"""The agent loop: look at the screen, ask the model, do the action, repeat."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol
from urllib.parse import parse_qs, quote_plus, urlsplit

from phil.actions import CONTROL_ACTIONS, Action, ActionError, ActionExecutor, ExecutionResult
from phil.adb import Device, DeviceError, KnownAppsError, load_known_apps
from phil.config import Settings
from phil.model import (
    ModelError,
    ModelImageUnsupportedError,
    ModelResponseError,
    PlanStreamingUnsupportedError,
    parse_json_object,
)
from phil.plan_stream import PlanStreamParser, StreamingPlan
from phil.prompts import (
    build_agent_prompt,
    build_agent_user_prompt,
    build_planner_prompt,
    build_planner_user_prompt,
    build_replan_prompt,
    build_replan_user_prompt,
    build_verification_prompt,
    build_verification_user_prompt,
)
from phil.runs import RunRecorder, RunStore, timestamp_now
from phil.screen import ScreenError, ScreenState, ScreenTracker, screen_hash
from phil.shortcuts import RunCapture, Shortcut, record_step, replay_shortcut
from phil.vision import Screenshot, pillow_available, prepare_screenshot, save_screenshot

logger = logging.getLogger(__name__)

MAX_PLAN_STEPS = 20
HISTORY_WINDOW = 10
MAX_CONSECUTIVE_ERRORS = 4
_OBSERVE_RETRY_SECONDS = 1.0
_PLAIN_SEARCH_RE = re.compile(
    r"^(?:search|google)\s+(?P<terms>.+)$",
    re.IGNORECASE,
)
_SEARCH_TRAILING_RE = re.compile(
    r"\s+(?:and\s+)?(?:tell|find|check|show|give)\s+(?:me\s+)?(?:the\s+)?"
    r"(?:answer|result|value|figure|information)?(?:\s+.*)?$",
    re.IGNORECASE,
)
_APP_PHRASE_RE = re.compile(
    r"\b(?:on|in|using|with|through)\s+([A-Za-z][A-Za-z0-9 ]{0,30})(?=$|[\s,.])",
    re.IGNORECASE,
)

# Words on a button that suggest an action that is hard to undo.
_RISKY_PATTERN = re.compile(
    r"(?<![a-z])(send|pay|buy|purchase|order|checkout|delete|remove|erase|transfer|"
    r"submit|post|publish|uninstall|reset)(?![a-z])"
)


def tap_xy_fallback_allowed(
    *,
    vision_enabled: bool,
    tree_element_count: int,
    vision_min_elements: int,
    is_launcher: bool,
    normal_click_failed: bool,
    no_tree_match: bool,
) -> tuple[bool, str]:
    """Explain whether a NORMAL-mode coordinate tap is allowed."""
    if not vision_enabled:
        return False, "tap_xy blocked: vision is disabled"
    if tree_element_count >= vision_min_elements:
        return False, "tap_xy blocked: the UI tree is not sparse"
    if is_launcher:
        return False, "tap_xy blocked: foreground is the launcher"
    if not (normal_click_failed or no_tree_match):
        return False, "tap_xy blocked: no normal click has failed or lacked a tree match"
    return True, (
        "tap_xy allowed: vision enabled; "
        f"tree sparse ({tree_element_count} < {vision_min_elements}); "
        "not launcher; "
        f"normal fallback evidence: {'failed click' if normal_click_failed else 'no tree match'}"
    )


_BARE_DOMAIN_RE = re.compile(
    r"(?<![@\w])(?:www\.)?[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+(?:/[^\s<>\"]*)?"
)


def _normalize_open_url(url: str) -> str:
    raw = url.strip().rstrip(".,)")
    if "://" not in raw and _BARE_DOMAIN_RE.fullmatch(raw):
        raw = "https://" + raw
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw
    if parsed.scheme.lower() in {"http", "https"}:
        host = (parsed.hostname or "").lower()
        try:
            port = f":{parsed.port}" if parsed.port is not None else ""
        except ValueError:
            return raw
        path = parsed.path or ""
        if path != "/" and path.endswith("/"):
            path = path[:-1]
        suffix = f"?{parsed.query}" if parsed.query else ""
        if parsed.fragment:
            suffix += f"#{parsed.fragment}"
        return f"{parsed.scheme.lower()}://{host}{port}{path}{suffix}"
    return raw


def _plain_search_url(goal: str, app_names: tuple[str, ...]) -> str | None:
    match = _PLAIN_SEARCH_RE.match(goal.strip())
    if match is None:
        return None
    terms = _SEARCH_TRAILING_RE.sub("", match.group("terms")).strip(" .?!")
    if not terms:
        return None
    lowered = goal.casefold()
    for app_name in app_names:
        if app_name.casefold() == "x":
            continue
        if re.search(rf"\b{re.escape(app_name.casefold())}\b", lowered):
            return None
    for app_match in _APP_PHRASE_RE.finditer(goal):
        app = app_match.group(1).strip().casefold()
        if app not in {"google", "web", "internet", "online", "the web", "the internet"}:
            return None
    return "https://www.google.com/search?q=" + quote_plus(terms)


def _is_google_search_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme.lower() == "https"
            and (parsed.hostname or "").lower() in {"google.com", "www.google.com"}
            and parsed.path == "/search"
            and bool(parse_qs(parsed.query).get("q"))
        )
    except ValueError:
        return False


def _url_was_typed_by_user(url: str, user_task: str) -> bool:
    normalized = _normalize_open_url(url)
    candidates = re.findall(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"]+", user_task)
    candidates.extend(_BARE_DOMAIN_RE.findall(user_task))
    for candidate in candidates:
        if _normalize_open_url(candidate) == normalized:
            return True
    return False


def action_risk_reason(
    settings: Settings,
    tracker: ScreenTracker | None,
    action: Action,
    *,
    plan_step: str = "",
    user_approved: bool = False,
    user_task: str = "",
) -> str | None:
    """Return the existing risky-action warning for a single externally chosen action."""
    if action.name == "open_url":
        if not settings.confirm_risky:
            return None
        url = action.url or ""
        if _is_google_search_url(url) or _url_was_typed_by_user(url, user_task):
            return None
        return f"Open this link: {url}"
    if not settings.confirm_risky or user_approved:
        return None
    if action.name == "tap_xy":
        match = _RISKY_PATTERN.search(f"{action.reason} {plan_step}".lower())
        if match is not None:
            return f"This may be a '{match.group(1)}' action and could be hard to undo."
        return None
    if action.name not in {"click", "long_click"}:
        return None
    if tracker is None:
        return None
    node = tracker.find(action.target, climb=True)
    if node is None:
        return None
    label = f"{node.text} {node.desc} {node.resource_id}".lower()
    match = _RISKY_PATTERN.search(label)
    if match is None:
        return None
    return f"This looks like a '{match.group(1)}' control and may be hard to undo."


# Extra settling time after actions that trigger bigger screen changes (multiplier on the base delay).
_DELAY_MULTIPLIERS: dict[str, float] = {
    "launch_app": 1.5,
    "home": 1.3,
    "recents": 1.3,
    "notifications": 1.3,
    "quick_settings": 1.3,
    "type": 0.7,
}

_SETTLE_MIN_MULTIPLIERS: dict[str, float] = {
    "scroll": 1.5,
    "swipe": 1.5,
    "type": 0.5,
    "launch_app": 2.5,
    "home": 2.5,
    "recents": 2.5,
    "notifications": 2.5,
    "quick_settings": 2.5,
}
_SETTLE_MAX_MULTIPLIERS: dict[str, float] = {
    "launch_app": 1.5,
    "home": 1.5,
    "recents": 1.5,
    "notifications": 1.5,
    "quick_settings": 1.5,
}


@dataclass(frozen=True)
class SettlingResult:
    """Outcome of one adaptive settle step."""

    raw_dump: str | None
    seconds: float
    reads: int
    settled: bool
    max_reached: bool
    slow_read_disabled: bool = False


def settle_adaptive(
    action_name: str,
    settings: Settings,
    read_screen: Callable[[], str],
    *,
    backend: str = "uiautomator2",
    ignored_packages: Iterable[str] = (),
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    should_stop: Callable[[], bool] | None = None,
) -> SettlingResult:
    """Poll the pruned screen until consecutive reads match or the cap is reached."""
    stop = should_stop or (lambda: False)
    minimum = settings.settle_min_seconds * _SETTLE_MIN_MULTIPLIERS.get(action_name, 1.0)
    max_seconds = settings.settle_max_seconds * _SETTLE_MAX_MULTIPLIERS.get(action_name, 1.0)
    fixed_wait = settings.stabilize_delay * _DELAY_MULTIPLIERS.get(action_name, 1.0)
    started = monotonic()

    remaining = max(0.0, minimum)
    while remaining > 0 and not stop():
        interval = min(0.1, remaining)
        sleep(interval)
        remaining -= interval
    if stop():
        return SettlingResult(None, max(0.0, monotonic() - started), 0, False, False)

    previous_hash: str | None = None
    latest_raw: str | None = None
    consecutive = 0
    reads = 0
    slow_read_disabled = False

    while monotonic() - started < max_seconds and not stop():
        read_started = monotonic()
        reads += 1
        try:
            raw = read_screen()
            current_hash = screen_hash(raw, ignored_packages)
            read_seconds = max(0.0, monotonic() - read_started)
            latest_raw = raw
            matched = previous_hash is not None and current_hash == previous_hash
            consecutive = consecutive + 1 if matched else 1
            previous_hash = current_hash
            logger.debug(
                "Adaptive settle read %d: hash %s, matched previous=%s",
                reads,
                current_hash[:8],
                "yes" if matched else "no",
            )
            if backend == "adb" or read_seconds > fixed_wait:
                slow_read_disabled = backend == "adb" or read_seconds > fixed_wait
                if slow_read_disabled:
                    break
            if consecutive >= settings.settle_stable_reads:
                return SettlingResult(
                    latest_raw,
                    max(0.0, monotonic() - started),
                    reads,
                    True,
                    False,
                    False,
                )
        except (DeviceError, ScreenError):
            consecutive = 0
            logger.debug("Adaptive settle read %d: failed read", reads)

        if stop():
            break
        elapsed = monotonic() - started
        if elapsed >= max_seconds or elapsed >= fixed_wait:
            break
        pause = min(settings.settle_poll_seconds, max(0.0, max_seconds - elapsed))
        remaining = pause
        while remaining > 0 and not stop():
            interval = min(0.1, remaining)
            sleep(interval)
            remaining -= interval

    return SettlingResult(
        latest_raw,
        max(0.0, monotonic() - started),
        reads,
        False,
        monotonic() - started >= max_seconds,
        slow_read_disabled,
    )


class SupportsJsonCompletion(Protocol):
    """Anything that can answer a prompt with a JSON object (``ModelClient`` or a test double)."""

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str | None = None,
        images: list[bytes] | None = None,
    ) -> dict[str, Any]: ...


class RunStatus(str, Enum):
    """How a run ended."""

    COMPLETED = "completed"
    STUCK = "stuck"
    FAILED = "failed"
    MAX_STEPS = "max_steps"
    ABORTED = "aborted"


@dataclass(frozen=True)
class RunResult:
    """Final outcome of one task."""

    status: RunStatus
    steps: int
    message: str

    @property
    def success(self) -> bool:
        return self.status is RunStatus.COMPLETED


@dataclass
class _RunContext:
    """Mutable bookkeeping for a single run."""

    goal: str
    plan: list[str]
    success_criteria: list[str] = field(default_factory=list)
    plan_index: int = 0
    history: list[str] = field(default_factory=list)
    errors: int = 0
    last_signature: str | None = None
    repeats: int = 0
    just_confirmed: bool = False
    user_approved: bool = False
    unchanged_click_signature: str | None = None
    recorded_steps: list[dict[str, Any]] = field(default_factory=list)
    password_type_targeted: bool = False
    completed_steps: int = 0
    screenshot_attempts: int = 0
    last_screenshot: Screenshot | None = None
    pending_screenshot_reason: str | None = None
    device_action_count: int = 0
    last_screenshot_action_count: int = -1
    done_verification_attempted: bool = False
    replan_attempts: int = 0
    verification_attempts: int = 0
    repeat_vision_checkpoint: int = 0
    error_vision_checkpoint: int = 0
    should_stop: Callable[[], bool] = field(default=lambda: False)
    cooperative_stop: bool = False
    event_hook: Callable[[dict[str, Any]], None] | None = None
    confirm_callback: Callable[[str], bool] | None = None
    confirm_action: Callable[[str, Action, bool], bool] | None = None
    streaming_plan: StreamingPlan | None = None
    streaming_thread: threading.Thread | None = None
    streaming_detached: bool = False
    plan_incomplete: bool = False
    plan_failure_logged: bool = False
    plan_usage_recorded: bool = False
    plan_wait_seconds: float = 0.0
    plan_steps_started_before_complete: int = 0
    plan_replaced: bool = False
    fallback_goal_added: bool = False
    settle_seconds: float = 0.0
    settle_action_count: int = 0
    settle_early_count: int = 0
    settle_max_count: int = 0
    settle_fixed_estimate: float = 0.0
    settle_last: SettlingResult | None = None
    settle_max_streak: int = 0
    settle_slow_warning_logged: bool = False
    settle_adaptive_disabled: bool = False
    settle_raw_dump: str | None = None
    settle_raw_at: float = 0.0
    normal_click_failed: bool = False
    no_normal_tree_match: bool = False


@dataclass(frozen=True)
class PlanMetrics:
    """Timing and overlap statistics for one streamed plan."""

    first_step_seconds: float | None
    complete_seconds: float | None
    steps_started_before_complete: int
    wait_seconds: float


@dataclass
class _VisionStats:
    screenshots_sent: int = 0
    reasons: Counter[str] = field(default_factory=Counter)
    estimated_extra_tokens: int = 0
    extra_seconds: float = 0.0
    text_prompt_tokens: list[int] = field(default_factory=list)


class Agent:
    """Runs a goal to completion on a connected phone."""

    def __init__(
        self,
        device: Device,
        model: SupportsJsonCompletion,
        settings: Settings,
        *,
        confirm: Callable[[str], bool] | None = None,
        tracker: ScreenTracker | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if settings.confirm_risky and confirm is None:
            raise ValueError("A confirm callback is required when confirm_risky is enabled.")
        self._device = device
        self._model = model
        self._settings = settings
        self._confirm = confirm
        self._sleep = sleep
        self._active_context: _RunContext | None = None
        self._tracker = tracker or ScreenTracker(
            ignored_packages=settings.ignored_packages,
            overlap_threshold=settings.overlap_threshold,
            always_send_full=settings.always_send_full_tree,
        )
        self._executor = ActionExecutor(
            device,
            self._tracker,
            self._cooperative_sleep,
            app_resolver_enabled=settings.app_resolver_enabled,
            tap_xy_block_on_launcher=settings.tap_xy_block_on_launcher,
        )
        self._planner_prompt = build_planner_prompt()
        self._last_run: RunCapture | None = None
        self._run_store = RunStore(settings.records_dir)
        self._recorder: RunRecorder | None = None
        self._last_plan_metrics: PlanMetrics | None = None
        self._vision_enabled = False
        self._vision_stats = _VisionStats()
        self._pillow_missing_warned = False
        self._streaming_prompt_enabled = False
        self._reset_vision(check_pillow=False)

    # ------------------------------------------------------------------ public

    @property
    def last_run(self) -> RunCapture | None:
        """The most recent run, including whether it completed successfully."""
        return self._last_run

    @property
    def last_plan_metrics(self) -> PlanMetrics | None:
        """Timing metrics for the most recent run when a plan stream was started."""
        return self._last_plan_metrics

    def _plain_search_url(self, goal: str) -> str | None:
        app_names: list[str] = []
        try:
            entries = load_known_apps(self._settings.known_apps_file)
        except (KnownAppsError, OSError):
            entries = []
        for entry in entries:
            app_names.append(str(entry.get("name") or ""))
            app_names.extend(str(item) for item in entry.get("nicknames", []))
        app_names.extend(self._device.installed_app_names)
        return _plain_search_url(goal, tuple(name for name in app_names if name))

    @property
    def settle_summary(self) -> dict[str, float | int | str]:
        """Adaptive settle totals for CLI/run summaries."""
        ctx = self._active_context
        if ctx is None:
            return {
                "settle_seconds": 0.0,
                "settle_mode": self._settings.settle_mode,
                "settle_reads": 0,
                "settled": False,
                "settle_actions": 0,
                "settle_average_seconds": 0.0,
                "settle_early_count": 0,
                "settle_max_count": 0,
                "settle_saved_seconds": 0.0,
            }
        total = ctx.settle_seconds
        count = ctx.settle_action_count
        return {
            "settle_seconds": round(total, 3),
            "settle_mode": self._settings.settle_mode,
            "settle_reads": ctx.settle_last.reads if ctx.settle_last is not None else 0,
            "settled": ctx.settle_last.settled if ctx.settle_last is not None else False,
            "settle_actions": count,
            "settle_average_seconds": round(total / count, 3) if count else 0.0,
            "settle_early_count": ctx.settle_early_count,
            "settle_max_count": ctx.settle_max_count,
            "settle_saved_seconds": round(
                max(0.0, ctx.settle_fixed_estimate - total), 3
            ),
        }

    def run(
        self,
        goal: str,
        *,
        should_stop: Callable[[], bool] | None = None,
        event_hook: Callable[[dict[str, Any]], None] | None = None,
        confirm: Callable[[str], bool] | None = None,
        confirm_action: Callable[[str, Action, bool], bool] | None = None,
    ) -> RunResult:
        """Plan and execute ``goal``. Never raises for expected failures; see ``RunResult``."""
        goal = goal.strip()
        if not goal:
            raise ValueError("The goal must not be empty.")

        ctx = _RunContext(
            goal=goal,
            plan=[],
            should_stop=should_stop or (lambda: False),
            cooperative_stop=should_stop is not None,
            event_hook=event_hook,
            confirm_callback=confirm if confirm is not None else self._confirm,
            confirm_action=confirm_action,
        )
        self._active_context = ctx
        self._last_run = None
        self._last_plan_metrics = None
        self._reset_vision()
        self._recorder = RunRecorder(self._run_store, goal, mode="ai")
        self._run_store.ensure()
        self._tracker.reset()
        logger.info("Goal: %s", goal)
        try:
            search_url = self._plain_search_url(goal)
            if search_url is not None:
                try:
                    self._device.open_url(search_url)
                except DeviceError as exc:
                    result = RunResult(RunStatus.FAILED, 0, f"Could not open search URL: {exc}")
                else:
                    result = self._run_plan_and_loop(ctx)
            else:
                result = self._run_plan_and_loop(ctx)
        finally:
            plan_error = self._finish_plan_stream(ctx)
            self._last_plan_metrics = self._plan_metrics(ctx)
        if plan_error is not None:
            result = RunResult(
                RunStatus.FAILED,
                result.steps,
                f"Model error while planning: {plan_error}",
            )

        self._capture_run(ctx, result)
        self._finish_record(ctx=ctx, result=result)
        self._log_vision_summary()
        self._log_settle_summary()
        self._emit(
            ctx, "finished", status=result.status.value, message=result.message, steps=result.steps
        )
        return result

    def run_shortcut(
        self,
        shortcut: Shortcut,
        *,
        should_stop: Callable[[], bool] | None = None,
        event_hook: Callable[[dict[str, Any]], None] | None = None,
        confirm: Callable[[str], bool] | None = None,
        confirm_action: Callable[[str, Action, bool], bool] | None = None,
    ) -> RunResult:
        """Replay a shortcut, falling back to the AI from the first unsafe step."""
        self._last_plan_metrics = None
        self._active_context = _RunContext(
            goal=shortcut.goal,
            plan=list(shortcut.plan) or [shortcut.goal],
            should_stop=should_stop or (lambda: False),
            cooperative_stop=should_stop is not None,
            event_hook=event_hook,
            confirm_callback=confirm if confirm is not None else self._confirm,
            confirm_action=confirm_action,
        )
        ctx = self._active_context
        self._reset_vision()
        self._recorder = RunRecorder(self._run_store, shortcut.goal, mode="shortcut")
        self._run_store.ensure()
        plan = list(shortcut.plan) or [shortcut.goal]
        ctx.plan = plan
        ctx.success_criteria = list(shortcut.success_criteria) or [shortcut.goal]
        self._emit(ctx, "plan", steps=list(plan))

        def execute_shortcut_action(action: Action) -> ExecutionResult:
            node = self._tracker.find(action.target) if action.target else None
            target = (
                (node.text or node.desc or node.resource_id or node.short_class)
                if node is not None
                else action.target
            )
            self._emit(
                ctx,
                "action_chosen",
                name=action.name,
                target=target,
                text=action.text,
                password=bool(node and node.password),
                package=action.package,
            )
            result = self._executor.execute(action)
            self._emit(
                ctx,
                "action_result",
                name=action.name,
                target=target,
                ok=result.ok,
            )
            return result

        outcome = replay_shortcut(
            shortcut,
            self._tracker,
            self._device.dump_ui,
            execute_shortcut_action if ctx.event_hook is not None else self._executor.execute,
            lambda action: self._authorize_shortcut_action(ctx, action),
            self._cooperative_sleep,
            overlap_threshold=self._settings.shortcut_overlap,
            stabilize_delay=self._settings.stabilize_delay,
            should_stop=ctx.should_stop,
            settle_after_action=(
                (lambda action: self._settle_after_action(ctx, action).raw_dump)
                if self._settings.settle_mode == "adaptive"
                else None
            ),
        )
        ctx.recorded_steps.extend(outcome.replayed_steps)
        ctx.history.extend(outcome.history)
        ctx.completed_steps = len(outcome.replayed_steps)

        if outcome.completed:
            if ctx.should_stop():
                result = RunResult(RunStatus.ABORTED, ctx.completed_steps, "Stopped by user.")
                self._capture_run(ctx, result)
                self._finish_record(ctx=ctx, result=result, run_type={"kind": "shortcut"})
                self._log_vision_summary()
                self._log_settle_summary()
                self._emit(
                    ctx,
                    "finished",
                    status=result.status.value,
                    message=result.message,
                    steps=result.steps,
                )
                return result
            ctx.plan_index = min(len(ctx.plan) - 1, ctx.completed_steps)
            screen = self._observe(ctx)
            if isinstance(screen, RunResult):
                result = screen
            else:
                fresh_screen = screen or self._tracker.update(self._device.dump_ui())
                verified = self._verify_goal(ctx, fresh_screen, ctx.completed_steps)
                if isinstance(verified, RunResult):
                    result = verified
                elif verified is None:
                    result = self._loop(ctx)
                else:
                    result = RunResult(
                        RunStatus.STUCK,
                        ctx.completed_steps,
                        "Shortcut goal could not be verified.",
                    )
        elif outcome.aborted:
            result = RunResult(RunStatus.ABORTED, ctx.completed_steps, outcome.reason)
        else:
            ctx.plan_index = min(ctx.completed_steps, len(ctx.plan) - 1)
            self._reset_vision()
            ctx.screenshot_attempts = 0
            ctx.last_screenshot = None
            ctx.device_action_count = 0
            ctx.last_screenshot_action_count = -1
            result = self._loop(ctx)

        self._capture_run(ctx, result)
        handover_step = (
            len(outcome.replayed_steps) + 1
            if not outcome.completed and not outcome.aborted
            else None
        )
        self._finish_record(
            ctx=ctx,
            result=result,
            run_type={
                "kind": "shortcut",
                "handover_step": handover_step,
                "handover_reason": outcome.reason or None,
            },
        )
        self._log_vision_summary()
        self._log_settle_summary()
        self._emit(
            ctx, "finished", status=result.status.value, message=result.message, steps=result.steps
        )
        return result

    def _emit(self, ctx: _RunContext, event: str, **data: Any) -> None:
        if ctx.event_hook is None:
            return
        try:
            ctx.event_hook({"event": event, **data})
        except Exception:
            logger.warning("Agent event hook failed.")

    def _run_plan_and_loop(self, ctx: _RunContext) -> RunResult:
        if self._plain_search_url(ctx.goal) is not None:
            ctx.plan = ["open the search URL"]
            ctx.success_criteria = ["The current Google search results contain the requested answer."]
            self._emit(ctx, "plan", steps=list(ctx.plan))
            return self._loop(ctx)
        if self._settings.plan_streaming:
            result = self._start_streaming_plan(ctx)
            if result is not None:
                return result
        else:
            result = self._load_synchronous_plan(ctx)
            if result is not None:
                return result

        if ctx.streaming_plan is not None:
            plan_error = self._sync_streaming_plan(ctx)
            if plan_error is not None:
                return RunResult(
                    RunStatus.FAILED, 0, f"Model error while planning: {plan_error}"
                )
        return self._loop(ctx)

    def _load_synchronous_plan(self, ctx: _RunContext) -> RunResult | None:
        self._streaming_prompt_enabled = False
        self._refresh_agent_prompt()
        try:
            plan = self._make_plan(ctx.goal)
        except ModelError as exc:
            logger.error("Could not create a plan: %s", exc)
            ctx.plan = []
            ctx.success_criteria = []
            return RunResult(RunStatus.FAILED, 0, f"Model error while planning: {exc}")

        self._install_plan(ctx, plan, getattr(self, "_last_success_criteria", []))
        return None

    def _install_plan(
        self, ctx: _RunContext, plan: list[str], criteria: list[str]
    ) -> None:
        logger.info("[PLANNER] Generated %d initial steps.", len(plan))
        logger.info("[PLANNER] Defined %d success criteria.", len(criteria))
        for criterion in criteria:
            logger.info("[PLANNER] Success criterion: %s", criterion)
        logger.info("Plan:\n%s", "\n".join(f"  {i}. {step}" for i, step in enumerate(plan, 1)))
        ctx.plan = list(plan)
        ctx.success_criteria = list(criteria)
        self._emit(ctx, "plan", steps=list(plan))

    def _start_streaming_plan(self, ctx: _RunContext) -> RunResult | None:
        stream_method = getattr(self._model, "stream_complete", None)
        if not callable(stream_method):
            return self._load_synchronous_plan(ctx)

        stream = StreamingPlan()
        ctx.streaming_plan = stream
        self._streaming_prompt_enabled = True
        self._refresh_agent_prompt()
        self._emit(ctx, "plan", steps=[], streaming=True)
        worker = threading.Thread(
            target=self._stream_plan_worker,
            args=(ctx, stream, stream_method),
            name="phil-plan-stream",
            daemon=True,
        )
        ctx.streaming_thread = worker
        try:
            worker.start()
        except RuntimeError as exc:
            logger.warning("Could not start the streaming planner (%s); using the normal planner.", exc)
            ctx.streaming_plan = None
            ctx.streaming_thread = None
            return self._load_synchronous_plan(ctx)

        if self._settings.plan_prefetch_screen and not ctx.should_stop():
            screen = self._observe(ctx)
            if isinstance(screen, RunResult):
                return screen

        while not ctx.should_stop():
            stream.wait_for_step(0, timeout=0.1)
            steps, done, failed = stream.snapshot()
            if steps or done or failed is not None:
                break

        if ctx.should_stop():
            return RunResult(RunStatus.ABORTED, 0, "Stopped by user.")

        steps, done, failed = stream.snapshot()
        if steps:
            self._sync_streaming_plan(ctx)
            return None

        self._stop_streaming_worker(ctx, cancel=not done)
        if isinstance(failed, ModelError) and failed.fatal:
            return RunResult(RunStatus.FAILED, 0, f"Model error while planning: {failed}")

        if failed is not None:
            logger.warning("Streaming planner failed before step 1 (%s); using the normal planner.", failed)
        else:
            logger.warning("Streaming planner produced no complete first step; using the normal planner.")
        ctx.streaming_plan = None
        ctx.streaming_thread = None
        return self._load_synchronous_plan(ctx)

    def _stream_plan_worker(
        self,
        ctx: _RunContext,
        stream: StreamingPlan,
        stream_method: Callable[..., Any],
    ) -> None:
        parser = PlanStreamParser(max_steps=self._settings.max_plan_steps)
        call_started = time.perf_counter()
        call_started_at = datetime.now(timezone.utc).isoformat()

        def publish_step(step: str) -> None:
            if ctx.streaming_detached:
                return
            stream.append_step(step)
            index = len(stream.steps)
            logger.info("Plan step %d: %s", index, step)
            if index == 1 and stream.first_step_seconds is not None:
                logger.info("Plan step 1 ready after %.1fs", stream.first_step_seconds)
            self._emit(ctx, "plan_step_added", index=index, step=step)

        def accept_content(content: str) -> None:
            for step in parser.feed(content):
                publish_step(step)
            if parser.limit_reached:
                stream.cancel()

        try:
            result = stream_method(
                self._planner_prompt,
                build_planner_user_prompt(ctx.goal),
                model=self._settings.planner_model,
                on_content=accept_content,
                cancelled=stream.cancel_event,
                set_stream_closer=stream.set_stream_closer,
            )
            call_seconds = time.perf_counter() - call_started

            if result.cancelled:
                if parser.limit_reached:
                    stream.finish(
                        input_tokens=result.input_tokens,
                        output_tokens=result.output_tokens,
                        model_call_seconds=call_seconds,
                    )
                    self._log_streamed_plan_complete(stream)
                else:
                    stream.finish(
                        failed=PlanStreamingUnsupportedError(
                            "The planner stream was cancelled before it completed."
                        ),
                        model_call_seconds=call_seconds,
                    )
                return

            try:
                payload = parse_json_object(result.text)
            except ModelResponseError as exc:
                raise PlanStreamingUnsupportedError(
                    "The planner returned unusable JSON while streaming."
                ) from exc
            raw_plan = payload.get("plan")
            if not isinstance(raw_plan, list):
                raise PlanStreamingUnsupportedError(
                    "The streamed planner response did not contain a plan list."
                )

            final_steps = [
                str(item).strip()
                for item in raw_plan
                if str(item).strip()
            ][: self._settings.max_plan_steps]
            streamed_steps = stream.steps
            if (
                len(final_steps) < len(streamed_steps)
                or final_steps[: len(streamed_steps)] != streamed_steps
            ):
                raise PlanStreamingUnsupportedError(
                    "reconciliation mismatch; keeping the steps already streamed"
                )
            if not final_steps:
                raise PlanStreamingUnsupportedError(
                    "The completed planner response contained no usable plan steps."
                )

            for step in final_steps[len(streamed_steps) :]:
                publish_step(step)

            raw_criteria = payload.get("success_criteria")
            criteria = (
                [
                    item.strip()
                    for item in raw_criteria
                    if isinstance(item, str) and item.strip()
                ]
                if isinstance(raw_criteria, list)
                else []
            )
            stream.finish(
                success_criteria=criteria,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                model_call_seconds=call_seconds,
            )
            if not criteria:
                logger.warning(
                    "Planner returned no reliable success criteria; verification will remain conservative."
                )
            self._log_streamed_plan_complete(stream)
        except ModelError as exc:
            stream.finish(failed=exc, model_call_seconds=time.perf_counter() - call_started)
        except Exception as exc:
            logger.exception("Unexpected error in the streaming planner.")
            stream.finish(
                failed=PlanStreamingUnsupportedError(
                    f"Streaming planner failed: {exc}"
                ),
                model_call_seconds=time.perf_counter() - call_started,
            )
        finally:
            logger.info(
                "TIMING model-call purpose=planner-stream started=%s duration=%.3fs",
                call_started_at,
                time.perf_counter() - call_started,
            )

    @staticmethod
    def _log_streamed_plan_complete(stream: StreamingPlan) -> None:
        steps, _, _ = stream.snapshot()
        _, first_step, total, _, _, _ = stream.metadata_snapshot()
        if total is None:
            return
        first = first_step if first_step is not None else 0.0
        logger.info(
            "Plan complete: %d steps in %.1fs (the first step was ready at %.1fs)",
            len(steps),
            total,
            first,
        )

    def _sync_streaming_plan(self, ctx: _RunContext) -> ModelError | None:
        stream = ctx.streaming_plan
        if stream is None or ctx.streaming_detached:
            return None
        steps, done, failed = stream.snapshot()
        ctx.plan = steps
        if ctx.fallback_goal_added:
            ctx.plan.append(ctx.goal)
        criteria, _, _, _, _, _ = stream.metadata_snapshot()
        if criteria:
            ctx.success_criteria = criteria
        self._record_streaming_plan_usage(ctx, stream, done)

        if failed is not None:
            if isinstance(failed, ModelError) and failed.fatal:
                return failed
            ctx.plan_incomplete = True
            if steps and not ctx.plan_failure_logged:
                logger.warning(
                    "Streaming plan is incomplete (%s); continuing from the known steps and goal.",
                    failed,
                )
                ctx.plan_failure_logged = True
        elif done and stream.is_complete():
            ctx.plan_incomplete = False
        return None

    def _record_streaming_plan_usage(
        self, ctx: _RunContext, stream: StreamingPlan, done: bool
    ) -> None:
        if not done or ctx.plan_usage_recorded or self._recorder is None:
            return
        _, _, _, tokens_in, tokens_out, seconds = stream.metadata_snapshot()
        if seconds is not None:
            self._recorder.model_call(
                model=self._settings.planner_model,
                seconds=seconds,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
            )
        ctx.plan_usage_recorded = True

    def _stop_streaming_worker(self, ctx: _RunContext, *, cancel: bool) -> None:
        stream = ctx.streaming_plan
        worker = ctx.streaming_thread
        if stream is not None and cancel and not stream.done:
            stream.cancel()
        if worker is not None and worker.ident is not None:
            worker.join()

    def _finish_plan_stream(self, ctx: _RunContext) -> ModelError | None:
        stream = ctx.streaming_plan
        if stream is None:
            return None
        self._stop_streaming_worker(ctx, cancel=not stream.done)
        return self._sync_streaming_plan(ctx)

    @staticmethod
    def _plan_metrics(ctx: _RunContext) -> PlanMetrics | None:
        stream = ctx.streaming_plan
        if stream is None:
            return None
        _, first_step, total, _, _, _ = stream.metadata_snapshot()
        complete = total if stream.is_complete() and not ctx.plan_incomplete else None
        return PlanMetrics(
            first_step_seconds=first_step,
            complete_seconds=complete,
            steps_started_before_complete=ctx.plan_steps_started_before_complete,
            wait_seconds=ctx.plan_wait_seconds,
        )

    def _cooperative_sleep(self, seconds: float) -> None:
        context = self._active_context
        if context is None or not context.cooperative_stop:
            self._sleep(seconds)
            return
        remaining = max(0.0, seconds)
        while remaining > 0:
            if context.should_stop():
                return
            interval = min(0.1, remaining)
            self._sleep(interval)
            remaining -= interval

    def _ask_confirmation(
        self, ctx: _RunContext, message: str, action: Action | None = None
    ) -> bool:
        if action is not None and ctx.confirm_action is not None:
            node = self._tracker.find(action.target) if action.target else None
            return ctx.confirm_action(message, action, bool(node and node.password))
        if ctx.confirm_callback is None:
            return False
        return ctx.confirm_callback(message)

    def _reset_vision(
        self, *, check_pillow: bool = True, plan_streaming: bool = False
    ) -> None:
        """Start fresh optional-vision state for a run or shortcut handover."""
        self._vision_stats = _VisionStats()
        self._streaming_prompt_enabled = plan_streaming
        if check_pillow:
            self._vision_enabled = self._settings.vision_enabled
        if check_pillow and self._vision_enabled and not pillow_available():
            if not self._pillow_missing_warned:
                logger.warning(
                    "Pillow is not installed; disabling optional screenshots for this run."
                )
                self._pillow_missing_warned = True
            self._vision_enabled = False
        elif check_pillow:
            self._pillow_missing_warned = False
        self._refresh_agent_prompt()

    def _refresh_agent_prompt(self) -> None:
        names = getattr(self._device, "installed_app_names", ())
        self._agent_prompt = build_agent_prompt(
            self._settings.stuck_threshold,
            vision=self._vision_enabled,
            plan_streaming=self._streaming_prompt_enabled,
            installed_app_names=names if self._settings.app_resolver_enabled else (),
        )

    def _log_vision_summary(self) -> None:
        if not self._settings.vision_enabled:
            return
        reasons = ", ".join(
            f"{reason}={count}" for reason, count in sorted(self._vision_stats.reasons.items())
        ) or "none"
        logger.info(
            "Vision summary: screenshots=%d (sent), reasons: %s, "
            "estimated extra tokens=%d, extra seconds=%.2f",
            self._vision_stats.screenshots_sent,
            reasons,
            self._vision_stats.estimated_extra_tokens,
            self._vision_stats.extra_seconds,
        )

    def _log_settle_summary(self) -> None:
        summary = self.settle_summary
        logger.info(
            "Settle summary: total %.2fs, average %.2fs/action, "
            "settled early %d, hit maximum %d, estimated saved %.2fs",
            summary["settle_seconds"],
            summary["settle_average_seconds"],
            summary["settle_early_count"],
            summary["settle_max_count"],
            summary["settle_saved_seconds"],
        )

    def _capture_action_step(
        self,
        ctx: _RunContext,
        action: Action,
        screen: ScreenState,
        number: int,
        ok: bool,
        detail: str,
        guards: dict[str, Any],
        screen_after: dict[str, Any] | None,
        started_perf: float,
    ) -> None:
        if self._recorder is None:
            return
        action_data = action.as_dict()
        action_data["reason"] = action.reason
        action_data["summary_line"] = action.summary_line()
        if action.name == "type":
            node = self._tracker.find(action.target)
            if node is not None and node.password:
                action_data.pop("text", None)
        if self._settings.hide_private_text:
            action_data.pop("text", None)
            action_data.pop("text", None)
            elements = []
            for element in self._tracker.element_snapshot():
                element["text"] = "[hidden]" if element.get("text") else ""
                element["description"] = "[hidden]" if element.get("description") else ""
                elements.append(element)
        else:
            elements = self._tracker.element_snapshot()
        step = {
            "number": number,
            "time": timestamp_now(),
            "duration_seconds": round(time.perf_counter() - started_perf, 3),
            "screen": {
                "mode": screen.mode,
                "full_tree": screen.mode == "full",
                "changed": screen.changed,
                "reason": screen.reason,
                "elements": elements,
            },
            "action": action_data,
            "result": {
                "ok": ok,
                "status": "OK" if ok else "FAILED",
                "error": None if ok else detail,
                "detail": detail,
            },
            "guards": guards,
        }
        logger.info(
            "TIMING action name=%s started=%s duration=%.3fs",
            action.name,
            datetime.now(timezone.utc).isoformat(),
            time.perf_counter() - started_perf,
        )
        if screen_after is not None:
            step["screen_after"] = screen_after
        previous_steps = self._recorder.record["steps"]
        if not ok and previous_steps:
            for earlier in reversed(previous_steps):
                if earlier.get("result", {}).get("ok"):
                    break
            else:
                pass
        if ok and previous_steps and not previous_steps[-1].get("result", {}).get("ok"):
            step["recovered"] = True
        self._recorder.add_step(step)

    def _capture_run(self, ctx: _RunContext, result: RunResult) -> None:
        plan = list(ctx.plan)
        if (
            ctx.streaming_plan is not None
            and not ctx.streaming_detached
            and not ctx.plan_replaced
        ):
            plan = ctx.streaming_plan.steps
        self._last_run = RunCapture(
            goal=ctx.goal,
            plan=plan,
            steps=list(ctx.recorded_steps),
            completed=result.success,
            password_type_targeted=ctx.password_type_targeted,
            success_criteria=list(ctx.success_criteria),
        )

    def _complete_recorded_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str,
        purpose: str = "action",
        images: list[bytes] | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        started_at = datetime.now(timezone.utc).isoformat()
        try:
            payload = self._model.complete_json(
                system_prompt, user_prompt, model=model, images=images
            )
            return payload
        finally:
            usage = getattr(self._model, "last_usage", {}) or {}
            prompt_tokens = int(usage.get("input_tokens", 0) or 0)
            if not images and prompt_tokens:
                self._vision_stats.text_prompt_tokens.append(prompt_tokens)
            if self._recorder is not None:
                self._recorder.model_call(
                    model=model,
                    seconds=time.perf_counter() - started,
                    tokens_in=prompt_tokens,
                    tokens_out=int(usage.get("output_tokens", 0) or 0),
                )
            logger.info(
                "TIMING model-call purpose=%s started=%s duration=%.3fs",
                purpose,
                started_at,
                time.perf_counter() - started,
            )

    def _vision_can_capture(self, ctx: _RunContext) -> bool:
        return (
            self._vision_enabled
            and ctx.screenshot_attempts < self._settings.vision_max_per_run
        )

    def _capture_screenshot(
        self, ctx: _RunContext, reason: str, step: int
    ) -> Screenshot | None:
        """Capture and prepare one screenshot, respecting the task-local hard cap."""
        if not self._vision_can_capture(ctx):
            return None
        ctx.screenshot_attempts += 1
        ctx.pending_screenshot_reason = reason
        started = time.perf_counter()
        try:
            raw = self._device.screenshot()
            screenshot, unusable_reason = prepare_screenshot(
                raw,
                max_size=self._settings.vision_max_size,
                jpeg_quality=self._settings.vision_jpeg_quality,
            )
        except (DeviceError, OSError, ValueError) as exc:
            self._vision_stats.extra_seconds += time.perf_counter() - started
            logger.warning("Could not capture a usable screenshot (%s): %s", reason, exc)
            return None

        self._vision_stats.extra_seconds += time.perf_counter() - started
        if screenshot is None:
            logger.info("Screenshot skipped (%s, step %d): %s", reason, step, unusable_reason)
            return None

        if self._settings.vision_save_dir:
            try:
                save_screenshot(
                    screenshot,
                    self._settings.vision_save_dir,
                    step,
                    ctx.screenshot_attempts,
                )
            except OSError as exc:
                logger.warning("Could not save screenshot to VISION_SAVE_DIR: %s", exc)

        logger.info(
            "Screenshot (%s, step %d): sent %dx%d (%.1f KB), original %dx%d, "
            "scale %.3fx%.3f",
            reason,
            step,
            screenshot.width,
            screenshot.height,
            len(screenshot.bytes) / 1024,
            screenshot.original_width,
            screenshot.original_height,
            screenshot.scale_x,
            screenshot.scale_y,
        )
        return screenshot

    def _record_sent_screenshot(
        self, ctx: _RunContext, screenshot: Screenshot, call_seconds: float
    ) -> None:
        ctx.last_screenshot = screenshot
        ctx.last_screenshot_action_count = ctx.device_action_count
        self._vision_stats.screenshots_sent += 1
        if ctx.pending_screenshot_reason:
            self._vision_stats.reasons[ctx.pending_screenshot_reason] += 1
        ctx.pending_screenshot_reason = None
        self._vision_stats.extra_seconds += call_seconds
        usage = getattr(self._model, "last_usage", {}) or {}
        prompt_tokens = int(usage.get("input_tokens", 0) or 0)
        if prompt_tokens:
            if self._vision_stats.text_prompt_tokens:
                average = sum(self._vision_stats.text_prompt_tokens) / len(
                    self._vision_stats.text_prompt_tokens
                )
                estimate = max(0, round(prompt_tokens - average))
                self._vision_stats.estimated_extra_tokens += estimate
                estimate_text = str(estimate)
            else:
                estimate_text = "unavailable (no text-only usage baseline)"
            logger.info(
                "Vision request usage: prompt tokens=%d; ESTIMATE of image cost=%s extra tokens",
                prompt_tokens,
                estimate_text,
            )

    def _finish_record(
        self,
        *,
        ctx: _RunContext | None,
        result: RunResult,
        run_type: dict[str, Any] | None = None,
    ) -> None:
        if self._recorder is None:
            return
        should_summarize = (
            self._settings.summary_mode == "every"
            or (self._settings.summary_mode == "failed" and not result.success)
        )
        if run_type and run_type.get("kind") == "shortcut" and run_type.get("handover_step") is None:
            should_summarize = False
        summary: dict[str, Any] | None = None
        if should_summarize:
            summary = self._make_ai_summary(result)
        if summary is None:
            status_text = {
                "completed": "Phil completed the task.",
                "stuck": "Phil stopped because it was stuck.",
                "failed": "Phil stopped after an action or model problem.",
                "max_steps": "Phil reached the step limit.",
                "aborted": "The run was interrupted or stopped.",
            }.get(result.status.value, "Phil stopped before completing the task.")
            summary = {"text": status_text, "ai_written": False}

        why = self._why_recorded(ctx, result)
        last_action = (
            ctx.recorded_steps[-1].get("action", {}).get("summary_line")
            if ctx and ctx.recorded_steps
            else None
        )
        if last_action is None and ctx is not None:
            if ctx.recorded_steps:
                action = ctx.recorded_steps[-1].get("action", {})
                last_action = json.dumps(action, ensure_ascii=False)
            else:
                last_action = "No action was attempted."
        self._recorder.finish(
            status=result.status.value,
            message=result.message,
            steps=result.steps,
            password_type_targeted=ctx.password_type_targeted if ctx else False,
            run_type=run_type,
            summary=summary,
            why_stopped=why,
            last_action=last_action,
        )

    def _make_ai_summary(self, result: RunResult) -> dict[str, Any] | None:
        if self._recorder is None:
            return None
        record_json = json.dumps(self._recorder.record, ensure_ascii=False)
        prompt = (
            "Write a plain-English summary of this run in at most 3 sentences. "
            "Describe only facts in the record. Do not give advice or guesses. "
            "Use the record exactly for the final reason.\n" + record_json
        )
        model = self._settings.summary_model_name or self._settings.model_name
        started = time.perf_counter()
        started_at = datetime.now(timezone.utc).isoformat()
        try:
            if hasattr(self._model, "complete"):
                text = self._model.complete(
                    "Summarize the run factually in at most 3 sentences. Respond with a JSON object.",
                    prompt,
                    model=model,
                )
            else:
                payload = self._model.complete_json(
                    "Summarize the run factually in at most 3 sentences. Respond with a JSON object.",
                    prompt,
                    model=model,
                )
                text = str(payload.get("summary") or "")
            if not text.strip():
                raise RuntimeError("empty summary")
            sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text.strip()) if part.strip()]
            text = " ".join(sentences[:3])
            usage = getattr(self._model, "last_usage", {}) or {}
            self._recorder.model_call(
                model=model,
                seconds=time.perf_counter() - started,
                tokens_in=int(usage.get("input_tokens", 0) or 0),
                tokens_out=int(usage.get("output_tokens", 0) or 0),
            )
            return {"text": text, "ai_written": True}
        except Exception as exc:
            logger.warning("Could not create AI run summary; using fallback: %s", exc)
            return None
        finally:
            logger.info(
                "TIMING model-call purpose=summary started=%s duration=%.3fs",
                started_at,
                time.perf_counter() - started,
            )

    def _why_recorded(self, ctx: _RunContext | None, result: RunResult) -> dict[str, Any]:
        if result.success:
            return {}
        last_action = "No action was attempted."
        if ctx and ctx.recorded_steps:
            action = ctx.recorded_steps[-1].get("action", {})
            last_action = action.get("summary_line") or json.dumps(action, ensure_ascii=False)
        message = result.message
        if result.status is RunStatus.STUCK:
            if "Repeated '" in message:
                sentence = f"The repeat guard stopped Phil: {message}"
            else:
                sentence = f"The model said it was stuck: {message}"
        elif result.status is RunStatus.MAX_STEPS:
            sentence = f"The step limit was reached: {message}"
        elif result.status is RunStatus.ABORTED:
            if "risky" in message.lower():
                sentence = f"You declined a risky action. Phil attempted: {last_action}. "
                sentence += "It was flagged as risky."
            elif "interrupt" in message.lower():
                sentence = "The user interrupted the run."
            else:
                sentence = message
        elif "Could not read the screen" in message:
            sentence = f"Phil could not read the screen: {message}"
        elif "model" in message.lower() or "key" in message.lower() or "api" in message.lower():
            sentence = f"A model or API problem stopped the run: {message}"
        elif "repeated failures" in message.lower() or "action failed" in message.lower():
            sentence = f"Too many failures happened in a row: {message}"
        else:
            sentence = message
        return {"sentence": sentence, "last_action": last_action}

    def _authorize_shortcut_action(self, ctx: _RunContext, action: Action) -> bool:
        if ctx.should_stop():
            return False
        if action.name == "type":
            node = self._tracker.find(action.target)
            if node is not None and node.password:
                ctx.password_type_targeted = True
        reason = self._risk_reason(ctx, action)
        if reason is None:
            return not ctx.should_stop()
        if self._ask_confirmation(
            ctx, f"{reason}\n  Phil wants to run: {action.summary_line()}", action
        ):
            return not ctx.should_stop()
        logger.warning("Action declined by the user.")
        return False

    # ---------------------------------------------------------------- planning

    def _make_plan(self, goal: str) -> list[str]:
        """Ask the planner model for steps; fall back to a one-step plan if its reply is unusable."""
        self._last_success_criteria: list[str] = []
        try:
            payload = self._complete_recorded_json(
                self._planner_prompt,
                build_planner_user_prompt(goal),
                model=self._settings.planner_model,
                purpose="plan",
            )
        except ModelError as exc:
            if exc.fatal:
                raise
            logger.warning("Planner reply was unusable (%s); using the goal as a single step.", exc)
            return [goal]

        raw_plan = payload.get("plan")
        if not isinstance(raw_plan, list):
            logger.warning("Planner returned no plan list; using the goal as a single step.")
            return [goal]
        steps = [str(step).strip() for step in raw_plan if str(step).strip()]
        if not steps:
            logger.warning("Planner returned an empty plan; using the goal as a single step.")
            return [goal]
        raw_criteria = payload.get("success_criteria")
        if isinstance(raw_criteria, list):
            self._last_success_criteria = [
                str(item).strip()
                for item in raw_criteria
                if isinstance(item, str) and item.strip()
            ]
        if not self._last_success_criteria:
            logger.warning(
                "Planner returned no reliable success criteria; "
                "verification will remain conservative."
            )
        return steps[:self._settings.max_plan_steps]

    def _replan(self, ctx: _RunContext, screen: ScreenState, step: int, reason: str) -> RunResult | None:
        """Revise the remaining plan without changing the original goal or success criteria."""
        if ctx.replan_attempts >= self._settings.max_replan_attempts:
            logger.warning(
                "[PLANNER] Replan limit reached (%d/%d).",
                ctx.replan_attempts,
                self._settings.max_replan_attempts,
            )
            return RunResult(
                RunStatus.STUCK,
                step,
                f"Cannot continue reliably after {ctx.replan_attempts} replanning attempts. {reason}",
            )

        if ctx.streaming_plan is not None and not ctx.streaming_detached:
            plan_error = self._sync_streaming_plan(ctx)
            if plan_error is not None:
                return RunResult(
                    RunStatus.FAILED, step, f"Model error while planning: {plan_error}"
                )
            ctx.streaming_detached = True
            self._streaming_prompt_enabled = False
            self._refresh_agent_prompt()
            self._stop_streaming_worker(ctx, cancel=not ctx.streaming_plan.done)

        ctx.replan_attempts += 1
        logger.info(
            "[PLANNER] Revising remaining plan (replan %d/%d): %s",
            ctx.replan_attempts,
            self._settings.max_replan_attempts,
            reason,
        )
        try:
            payload = self._complete_recorded_json(
                build_replan_prompt(),
                build_replan_user_prompt(
                    ctx.goal,
                    ctx.success_criteria,
                    ctx.plan,
                    ctx.plan_index,
                    ctx.history[-HISTORY_WINDOW:],
                    self._tracker.full_tree_text(),
                    reason,
                ),
                model=self._settings.planner_model,
                purpose="replan",
            )
        except ModelError as exc:
            logger.error("[PLANNER] Replanning failed: %s", exc)
            if exc.fatal:
                return RunResult(RunStatus.FAILED, step, f"Model error while replanning: {exc}")
            return RunResult(
                RunStatus.STUCK,
                step,
                f"Could not revise the plan safely: {exc}",
            )

        raw_plan = payload.get("plan")
        if not isinstance(raw_plan, list):
            return RunResult(RunStatus.STUCK, step, "Replanner returned a malformed plan.")
        replacement = [
            str(item).strip()
            for item in raw_plan
            if isinstance(item, str) and item.strip()
        ][:self._settings.max_plan_steps]
        if not replacement:
            return RunResult(RunStatus.STUCK, step, "Replanner returned no usable remaining steps.")

        completed = ctx.plan[:ctx.plan_index]
        ctx.plan = completed + replacement
        ctx.plan_replaced = True
        ctx.plan_incomplete = False
        ctx.fallback_goal_added = False
        ctx.plan_index = len(completed)
        if ctx.plan_index >= len(ctx.plan):
            ctx.plan_index = max(0, len(ctx.plan) - 1)
        logger.info("[PLANNER] Added/revised %d remaining steps.", len(replacement))
        logger.info(
            "[PLANNER] Replans used %d, remaining %d.",
            ctx.replan_attempts,
            max(0, self._settings.max_replan_attempts - ctx.replan_attempts),
        )
        return None

    def _verify_goal(
        self, ctx: _RunContext, screen: ScreenState, step: int
    ) -> RunResult | None:
        """Independently verify the immutable original goal against fresh UI evidence."""
        if ctx.should_stop():
            return RunResult(RunStatus.ABORTED, step, "Stopped by user.")
        logger.info("[VERIFIER] Checking the original user goal.")
        ctx.verification_attempts += 1
        if ctx.verification_attempts > self._settings.max_verification_attempts:
            logger.warning(
                "[VERIFIER] Verification limit reached (%d).",
                ctx.verification_attempts - 1,
            )
            return RunResult(
                RunStatus.STUCK,
                step,
                "Goal could not be verified after the configured verification attempts.",
            )

        try:
            fresh = self._observe(ctx)
        except Exception:
            fresh = None
        if isinstance(fresh, RunResult):
            return fresh
        if fresh is not None:
            screen = fresh

        screenshot = self._capture_screenshot(ctx, "verify_done", step) if self._vision_enabled else None
        try:
            payload = self._complete_recorded_json(
                build_verification_prompt(),
                build_verification_user_prompt(
                    ctx.goal,
                    ctx.success_criteria,
                    ctx.history[-HISTORY_WINDOW:],
                    self._tracker.full_tree_text(),
                ),
                model=self._settings.agent_model,
                purpose="verify",
                images=[screenshot.bytes] if screenshot else None,
            )
        except ModelError as exc:
            logger.error("[VERIFIER] Verification model call failed: %s", exc)
            if exc.fatal:
                return RunResult(RunStatus.FAILED, step, f"Model error during verification: {exc}")
            return RunResult(RunStatus.STUCK, step, f"Goal verification failed: {exc}")

        status = str(payload.get("status", "")).strip().lower()
        evidence = payload.get("evidence")
        remaining = payload.get("remaining_requirements")
        evidence_list = [
            str(item).strip()
            for item in evidence
            if isinstance(item, str) and item.strip()
        ] if isinstance(evidence, list) else []
        remaining_list = [
            str(item).strip()
            for item in remaining
            if isinstance(item, str) and item.strip()
        ] if isinstance(remaining, list) else []
        reason = str(payload.get("reason") or "").strip()

        logger.info("[VERIFIER] Status: %s.", status.upper() or "UNCERTAIN")
        for item in evidence_list:
            logger.info("[VERIFIER] Evidence: %s", item)
        for item in remaining_list:
            logger.info("[VERIFIER] Missing requirement: %s", item)

        if status == "satisfied" and evidence_list and not remaining_list:
            logger.info("[PHIL] Goal completed successfully.")
            answer = "; ".join(evidence_list)
            return RunResult(RunStatus.COMPLETED, step, answer or reason or "Verified: the original goal was achieved.")
        if status == "incomplete":
            missing = "; ".join(remaining_list) or reason or "The original goal remains incomplete."
            replan_result = self._replan(ctx, screen, step, missing)
            if replan_result is not None:
                return replan_result
            ctx.history.append(f"{len(ctx.history) + 1}. verification incomplete -> replanned: {missing}")
            return None
        if status == "uncertain":
            ctx.history.append(
                f"{len(ctx.history) + 1}. verification uncertain -> "
                f"{reason or 'insufficient observable evidence'}"
            )
        else:
            logger.warning("[VERIFIER] Malformed verification response.")
        if ctx.verification_attempts >= self._settings.max_verification_attempts:
            return RunResult(
                RunStatus.STUCK,
                step,
                "Goal remains unverified: observable evidence was insufficient.",
            )
        logger.info("[VERIFIER] Attempting recovery or another observation.")
        return None

    # -------------------------------------------------------------------- loop

    def _loop(self, ctx: _RunContext) -> RunResult:
        max_steps = self._settings.max_steps
        for step in range(ctx.completed_steps + 1, max_steps + 1):
            if ctx.should_stop():
                return RunResult(RunStatus.ABORTED, step - 1, "Stopped by user.")
            plan_error = self._sync_streaming_plan(ctx)
            if plan_error is not None:
                return RunResult(
                    RunStatus.FAILED, step - 1, f"Model error while planning: {plan_error}"
                )
            if (
                ctx.streaming_plan is not None
                and not ctx.streaming_detached
                and not ctx.streaming_plan.is_complete()
            ):
                ctx.plan_steps_started_before_complete += 1
            plan_complete, plan_incomplete = self._plan_prompt_state(ctx)
            plan_count = "?" if not plan_complete or plan_incomplete else str(len(ctx.plan))
            logger.info(
                "Step %d/%d | plan step %d/%s: %s",
                step,
                max_steps,
                ctx.plan_index + 1,
                plan_count,
                ctx.plan[ctx.plan_index],
            )
            self._emit(
                ctx,
                "step_started",
                step=step,
                total=max_steps,
                plan_step=ctx.plan[ctx.plan_index],
            )

            screen = self._observe(ctx)
            if isinstance(screen, RunResult):
                return RunResult(screen.status, step, screen.message)
            if screen is None:
                continue
            if ctx.unchanged_click_signature is not None and screen.changed:
                ctx.unchanged_click_signature = None
            logger.info("Screen: %s", screen.describe())

            action = self._decide(ctx, screen, step)
            if isinstance(action, RunResult):
                return RunResult(action.status, step, action.message)
            if ctx.should_stop():
                return RunResult(RunStatus.ABORTED, step - 1, "Stopped by user.")
            if action is None:
                continue
            if ctx.event_hook is not None:
                node = self._tracker.find(action.target) if action.target else None
                display_target = None
                if node is not None:
                    display_target = node.text or node.desc or node.resource_id or node.short_class
                self._emit(
                    ctx,
                    "action_chosen",
                    name=action.name,
                    target=display_target or action.target,
                    text=action.text,
                    password=bool(node and node.password),
                    package=action.package,
                )
            logger.info(
                "Action: %s%s",
                action.summary_line(),
                f"  ({action.reason})" if action.reason else "",
            )

            outcome = self._handle(ctx, action, screen, step)
            if outcome is not None:
                return outcome

        logger.warning("Reached the step limit (%d) before finishing.", max_steps)
        return RunResult(
            RunStatus.MAX_STEPS,
            max_steps,
            f"Stopped after {max_steps} steps without finishing. Raise MAX_STEPS in .env to allow more.",
        )

    def _fail_or_retry(self, ctx: _RunContext, what: str, exc: Exception) -> RunResult | None:
        """Count a failure; give up after too many in a row."""
        ctx.errors += 1
        logger.error("%s (%d/%d): %s", what, ctx.errors, MAX_CONSECUTIVE_ERRORS, exc)
        if ctx.errors >= MAX_CONSECUTIVE_ERRORS:
            return RunResult(RunStatus.FAILED, 0, f"{what}: {exc}")
        return None

    def _observe(self, ctx: _RunContext) -> ScreenState | RunResult | None:
        """Read the screen. Returns None to retry, or a RunResult to stop."""
        started_at = datetime.now(timezone.utc).isoformat()
        started_perf = time.perf_counter()
        try:
            now = time.monotonic()
            if (
                ctx.settle_raw_dump is not None
                and now - ctx.settle_raw_at <= 1.0
            ):
                raw = ctx.settle_raw_dump
                ctx.settle_raw_dump = None
                ctx.settle_raw_at = 0.0
                return self._tracker.update(raw)
            ctx.settle_raw_dump = None
            ctx.settle_raw_at = 0.0
            return self._tracker.update(self._device.dump_ui())
        except (DeviceError, ScreenError) as exc:
            failure = self._fail_or_retry(ctx, "Could not read the screen", exc)
            if failure is not None:
                return failure
            self._cooperative_sleep(_OBSERVE_RETRY_SECONDS)
            return None
        finally:
            logger.info(
                "TIMING screen-read started=%s duration=%.3fs",
                started_at,
                time.perf_counter() - started_perf,
            )

    def _decide(
        self, ctx: _RunContext, screen: ScreenState, step: int
    ) -> Action | RunResult | None:
        """Ask the model for the next action. Returns None to retry, or a RunResult to stop."""
        plan_error = self._sync_streaming_plan(ctx)
        if plan_error is not None:
            return RunResult(RunStatus.FAILED, step, f"Model error while planning: {plan_error}")
        screenshot: Screenshot | None = None
        reason: str | None = None
        if self._vision_can_capture(ctx):
            if screen.element_count < self._settings.vision_min_elements:
                reason = "empty_tree"
            elif (
                ctx.errors >= self._settings.vision_failure_streak
                and ctx.errors > ctx.error_vision_checkpoint
            ):
                reason = "failure_streak"
                ctx.error_vision_checkpoint = ctx.errors
            elif (
                ctx.repeats >= self._settings.vision_failure_streak
                and ctx.repeats > ctx.repeat_vision_checkpoint
            ):
                reason = "failure_streak"
                ctx.repeat_vision_checkpoint = ctx.repeats
        if reason is not None:
            screenshot = self._capture_screenshot(ctx, reason, step)

        just_confirmed = ctx.just_confirmed
        ctx.just_confirmed = False
        while True:
            plan_complete, plan_incomplete = self._plan_prompt_state(ctx)
            user_prompt = build_agent_user_prompt(
                ctx.goal,
                ctx.plan,
                ctx.plan_index,
                ctx.history[-HISTORY_WINDOW:],
                self._tracker.full_tree_text() if screenshot else screen.prompt_text,
                just_confirmed=just_confirmed,
                success_criteria=ctx.success_criteria,
                plan_complete=plan_complete,
                plan_incomplete=plan_incomplete,
            )
            just_confirmed = False
            started = time.perf_counter()
            image_call = screenshot is not None
            try:
                payload = self._complete_recorded_json(
                    self._agent_prompt,
                    user_prompt,
                    model=self._settings.vision_model if image_call else self._settings.agent_model,
                    images=[screenshot.bytes] if screenshot else None,
                )
            except ModelImageUnsupportedError:
                self._vision_enabled = False
                self._refresh_agent_prompt()
                logger.warning(
                    "The API rejected screenshot input; disabling vision for the rest of this run."
                )
                screenshot = None
                continue
            except ModelError as exc:
                if exc.fatal:
                    logger.error("Model error: %s", exc)
                    return RunResult(RunStatus.FAILED, 0, f"Model error: {exc}")
                return self._fail_or_retry(ctx, "The model call failed", exc)
            plan_error = self._sync_streaming_plan(ctx)
            if plan_error is not None:
                return RunResult(
                    RunStatus.FAILED, step, f"Model error while planning: {plan_error}"
                )
            if image_call:
                self._record_sent_screenshot(ctx, screenshot, time.perf_counter() - started)
                screenshot = None
            try:
                action = Action.from_payload(payload)
            except ActionError as exc:
                ctx.history.append(f"{len(ctx.history) + 1}. invalid reply -> {exc}")
                self._capture_action_step(
                    ctx,
                    Action(name="invalid"),
                    screen,
                    len(ctx.recorded_steps) + ctx.errors + 1,
                    False,
                    str(exc),
                    {"invalid_action": True},
                    None,
                    started,
                )
                return self._fail_or_retry(ctx, "The model returned an invalid action", exc)

            if action.name != "take_screenshot":
                return action

            screenshot = self._capture_screenshot(
                ctx, "model_request", step
            )
            if screenshot is None:
                if not self._vision_enabled:
                    note = "screenshots are disabled"
                elif ctx.screenshot_attempts >= self._settings.vision_max_per_run:
                    note = "screenshot limit reached"
                else:
                    note = "no usable screenshot was available"
                ctx.history.append(f"{len(ctx.history) + 1}. {note}.")
                return None
            ctx.history.append(f"{len(ctx.history) + 1}. screenshot supplied for this step.")

    @staticmethod
    def _plan_prompt_state(ctx: _RunContext) -> tuple[bool, bool]:
        if ctx.streaming_plan is None or ctx.streaming_detached:
            return True, False
        if ctx.plan_incomplete:
            return False, True
        return ctx.streaming_plan.is_complete(), False

    def _handle(
        self, ctx: _RunContext, action: Action, screen: ScreenState, step: int
    ) -> RunResult | None:
        """Carry out one decided action. Returns a RunResult when the run should stop."""
        if ctx.should_stop():
            return RunResult(RunStatus.ABORTED, step - 1, "Stopped by user.")
        step_started = time.perf_counter()
        if action.name == "take_screenshot":
            note = (
                "screenshots are disabled"
                if not self._vision_enabled
                else "screenshot limit reached"
            )
            ctx.history.append(f"{len(ctx.history) + 1}. {note}.")
            return None

        if action.name == "done":
            message = action.summary or "Goal reached."
            logger.info("[EXECUTOR] Done action received; starting independent verification.")
            self._capture_action_step(
                ctx, action, screen, step, True, message, {}, None, step_started
            )
            return self._verify_goal(ctx, screen, step)

        if action.name == "replan":
            reason = (
                action.reason
                or action.summary
                or "The execution agent detected that the plan needs revision."
            )
            logger.info("[EXECUTOR] Unexpected state detected; replanning requested.")
            self._capture_action_step(
                ctx, action, screen, step, True, reason, {"replan": True}, None, step_started
            )
            return self._replan(ctx, screen, step, reason)

        if action.name == "stuck":
            message = action.reason or action.summary or "The model reported it is stuck."
            logger.warning("Stuck: %s", message)
            self._capture_action_step(
                ctx, action, screen, step, False, message, {"model_stuck": True}, None, step_started
            )
            return RunResult(RunStatus.STUCK, step, message)

        if action.name == "confirm":
            return self._handle_confirm(ctx, action, step)

        if action.name == "tap_xy" and self._settings.tap_xy_require_normal_click_fallback:
            try:
                launcher = (
                    callable(getattr(self._device, "is_launcher_screen", None))
                    and self._device.is_launcher_screen()
                )
            except (DeviceError, AttributeError):
                launcher = False
            no_tree_match = screen.element_count < self._settings.vision_min_elements
            ctx.no_normal_tree_match = ctx.no_normal_tree_match or no_tree_match
            allowed, reason = tap_xy_fallback_allowed(
                vision_enabled=self._vision_enabled,
                tree_element_count=screen.element_count,
                vision_min_elements=self._settings.vision_min_elements,
                is_launcher=launcher,
                normal_click_failed=ctx.normal_click_failed,
                no_tree_match=ctx.no_normal_tree_match,
            )
            logger.info("[EXECUTOR] %s.", reason)
            if not allowed:
                detail = reason + ". Use a normal click from the UI tree, launch_app, or go home."
                ctx.history.append(f"{len(ctx.history) + 1}. {action.signature} -> FAILED: {detail}")
                self._capture_action_step(
                    ctx, action, screen, step, False, detail,
                    {"tap_xy_guard": True}, None, step_started,
                )
                failure = self._fail_or_retry(ctx, "The tap_xy fallback was blocked", RuntimeError(detail))
                if failure is not None:
                    return RunResult(failure.status, step, failure.message)
                return None

        if (
            action.name == "click"
            and ctx.unchanged_click_signature is not None
            and action.signature == ctx.unchanged_click_signature
        ):
            ctx.repeats += 1
            ctx.history.append(
                f"{len(ctx.history) + 1}. {action.signature} -> "
                "Already clicked; the UI tree remains unchanged. Inspect the resulting state "
                "without assuming success."
            )
            logger.info("[EXECUTOR] Unchanged click remains ambiguous; action not advanced.")
            self._capture_action_step(
                ctx,
                action,
                screen,
                step,
                False,
                "Repeated unchanged click skipped.",
                {"unchanged_click": True, "duplicate_tap_skipped": True},
                None,
                step_started,
            )
            if ctx.repeats >= self._settings.stuck_threshold:
                return RunResult(
                    RunStatus.STUCK,
                    step,
                    "The same click remains unchanged and the resulting state could not be established.",
                )
            return None

        if self._is_repeating(ctx, action, screen):
            if (
                self._vision_can_capture(ctx)
                and ctx.repeats >= self._settings.vision_failure_streak
            ):
                return None
            message = (
                f"Repeated '{action.summary_line()}' more than {self._settings.stuck_threshold} "
                "times without the screen changing."
            )
            logger.warning("Stuck: %s", message)
            self._capture_action_step(
                ctx,
                action,
                screen,
                step,
                False,
                message,
                {"repeat_guard": True, "stuck_counter": ctx.repeats},
                None,
                step_started,
            )
            return RunResult(RunStatus.STUCK, step, message)

        risky_confirmed = False
        reason = self._risk_reason(ctx, action)
        if reason is not None:
            if not self._ask_confirmation(
                ctx, f"{reason}\n  Phil wants to run: {action.summary_line()}", action
            ):
                logger.warning("Action declined by the user.")
                self._capture_action_step(
                    ctx,
                    action,
                    screen,
                    step,
                    False,
                    "User declined a risky action.",
                    {"risky_declined": True},
                    None,
                    step_started,
                )
                return RunResult(RunStatus.ABORTED, step, "You declined a risky action.")
            if ctx.should_stop():
                return RunResult(RunStatus.ABORTED, step - 1, "Stopped by user.")
            risky_confirmed = True

        if ctx.should_stop():
            return RunResult(RunStatus.ABORTED, step - 1, "Stopped by user.")
        if action.name == "type":
            node = self._tracker.find(action.target)
            if node is not None and node.password:
                ctx.password_type_targeted = True
        captured_step = record_step(action, self._tracker)
        tap_before_package = screen.package
        tap_before_digest = screen.digest
        result = self._executor.execute(action, screenshot=ctx.last_screenshot)
        if ctx.event_hook is not None:
            result_node = self._tracker.find(action.target) if action.target else None
            result_target = (
                result_node.text
                or result_node.desc
                or result_node.resource_id
                or result_node.short_class
                if result_node is not None
                else action.target
            )
            self._emit(
                ctx,
                "action_result",
                name=action.name,
                target=result_target,
                ok=result.ok,
            )
        ctx.device_action_count += 1
        level = logging.INFO if result.ok else logging.WARNING
        logger.log(level, "Result: %s", result.detail)
        verdict = "OK" if result.ok else "FAILED"
        ctx.history.append(
            f"{len(ctx.history) + 1}. {action.signature} -> {verdict}: {result.detail}"
        )

        if action.name != "take_screenshot":
            ctx.last_screenshot = None
            ctx.last_screenshot_action_count = ctx.device_action_count

        if action.name == "click" and not result.ok:
            ctx.normal_click_failed = True
            ctx.no_normal_tree_match = True

        if action.name == "tap_xy" and result.ok and self._settings.post_tap_verify:
            self._cooperative_sleep(0.3)
            try:
                after_xml = self._device.dump_ui()
                after_screen = self._tracker.update(after_xml)
            except (DeviceError, ScreenError) as exc:
                detail = f"Post-tap verification could not read the screen: {exc}"
                ctx.errors += 1
                ctx.history.append(f"{len(ctx.history) + 1}. tap_xy -> FAILED: {detail}")
                logger.warning(detail)
                self._capture_action_step(
                    ctx, action, screen, step, False, detail,
                    {"post_tap_verify": True}, None, step_started,
                )
                return RunResult(RunStatus.FAILED, step, detail)

            unexpected_launcher = False
            try:
                unexpected_launcher = (
                    callable(getattr(self._device, "is_launcher_screen", None))
                    and self._device.is_launcher_screen()
                    and after_screen.package != tap_before_package
                )
            except (DeviceError, AttributeError):
                unexpected_launcher = False
            unexpected_package = bool(
                after_screen.package
                and tap_before_package
                and after_screen.package != tap_before_package
            )
            if unexpected_launcher or unexpected_package:
                detail = (
                    "Post-tap verification found an unexpected app/screen "
                    f"(before={tap_before_package or 'unknown'}, "
                    f"after={after_screen.package or 'unknown'}). "
                    "Going back and counting tap_xy as failed."
                )
                logger.warning(detail)
                try:
                    self._device.press("back")
                except DeviceError as exc:
                    logger.warning("Could not go back after unexpected tap: %s", exc)
                ctx.errors += 1
                ctx.history.append(f"{len(ctx.history) + 1}. tap_xy -> FAILED: {detail}")
                self._capture_action_step(
                    ctx, action, screen, step, False, detail,
                    {
                        "post_tap_verify": True,
                        "before_package": tap_before_package,
                        "after_package": after_screen.package,
                        "before_digest": tap_before_digest,
                        "after_digest": after_screen.digest,
                    },
                    None,
                    step_started,
                )
                return RunResult(RunStatus.FAILED, step, detail)

        guards: dict[str, Any] = {"risky_confirmed": risky_confirmed}

        if result.ok:
            ctx.recorded_steps.append(captured_step)
            ctx.completed_steps += 1
            ctx.errors = 0
            if action.name == "click":
                post_click = self._observe_after_click(ctx, action)
                if post_click is not None and not post_click.changed:
                    self._capture_action_step(
                        ctx, action, screen, step, True, result.detail, guards,
                        {"changed": False, "mode": post_click.mode},
                        step_started,
                    )
                    ctx.unchanged_click_signature = action.signature
                    ctx.repeats = max(ctx.repeats, 1)
                    ctx.history.append(
                        f"{len(ctx.history) + 1}. "
                        "Already clicked; the UI tree doesn't show this change. "
                        "Treat the result as ambiguous and inspect the current state."
                    )
                    logger.warning(
                        "[EXECUTOR] Click produced no visible UI change; state is ambiguous."
                    )
                    if action.plan_step_done:
                        logger.info(
                            "[EXECUTOR] Plan step done ignored after unchanged click; no success assumed."
                        )
                    return None

                ctx.unchanged_click_signature = None
                self._capture_action_step(
                    ctx, action, screen, step, True, result.detail, guards,
                    None if post_click is None else {"changed": post_click.changed, "mode": post_click.mode},
                    step_started,
                )
            else:
                self._capture_action_step(
                    ctx, action, screen, step, True, result.detail, guards,
                    None, step_started,
                )
            if action.name != "click":
                ctx.unchanged_click_signature = None

            if action.plan_step_done:
                return self._advance_plan(ctx, step)
        else:
            self._capture_action_step(
                ctx, action, screen, step, False, result.detail, guards,
                None, step_started,
            )
            failure = self._fail_or_retry(ctx, "The action failed", RuntimeError(result.detail))
            if failure is not None:
                if (
                    self._vision_can_capture(ctx)
                    and ctx.errors >= self._settings.vision_failure_streak
                ):
                    return None
                return RunResult(failure.status, step, failure.message)

        if action.name != "click":
            self._settle_after_action(ctx, action)
        return None

    def _settle_after_action(
        self, ctx: _RunContext, action: Action
    ) -> SettlingResult:
        """Apply fixed or adaptive settling after a successful action."""
        fixed_wait = self._settings.stabilize_delay * _DELAY_MULTIPLIERS.get(action.name, 1.0)
        if self._settings.settle_mode == "fixed" or ctx.settle_adaptive_disabled:
            started = time.perf_counter()
            self._cooperative_sleep(fixed_wait)
            result = SettlingResult(None, max(0.0, time.perf_counter() - started), 0, True, False)
        else:
            backend = getattr(self._device, "backend", "uiautomator2")
            result = settle_adaptive(
                action.name,
                self._settings,
                self._device.dump_ui,
                backend=backend,
                ignored_packages=self._settings.ignored_packages,
                sleep=self._cooperative_sleep,
                should_stop=ctx.should_stop,
            )
            if result.slow_read_disabled and not ctx.settle_slow_warning_logged:
                ctx.settle_adaptive_disabled = True
                logger.info(
                    "Adaptive settle disabled for this run: screen reads are slow (plain ADB)"
                )
                ctx.settle_slow_warning_logged = True

        ctx.settle_action_count += 1
        ctx.settle_seconds += result.seconds
        ctx.settle_fixed_estimate += fixed_wait
        ctx.settle_last = result
        if result.settled:
            ctx.settle_early_count += 1
            ctx.settle_max_streak = 0
        elif result.max_reached:
            ctx.settle_max_count += 1
            ctx.settle_max_streak += 1
            logger.info(
                "Screen did not settle within %.1fs (still changing); continuing",
                self._settings.settle_max_seconds
                * _SETTLE_MAX_MULTIPLIERS.get(action.name, 1.0),
            )
            if ctx.settle_max_streak == 3:
                logger.warning(
                    "Screen did not settle 3 steps in a row; consider lowering "
                    "SETTLE_MAX_SECONDS or use SETTLE_MODE=fixed"
                )

        if result.raw_dump is not None:
            ctx.settle_raw_dump = result.raw_dump
            ctx.settle_raw_at = time.monotonic()

        mode = "adaptive" if self._settings.settle_mode == "adaptive" else "fixed"
        if mode == "adaptive":
            status = "settled" if result.settled else "max reached"
            logger.info(
                "Timing: settle %.2fs (adaptive, %d reads, %s)",
                result.seconds,
                result.reads,
                status,
            )
        return result

    def _observe_after_click(
        self, ctx: _RunContext, action: Action
    ) -> ScreenState | None:
        """Wait for the click to settle and read the resulting UI once."""
        settle = self._settle_after_action(ctx, action)
        if self._settings.settle_mode == "adaptive" and settle is not None and settle.raw_dump is not None:
            ctx.settle_raw_dump = None
            ctx.settle_raw_at = 0.0
            try:
                return self._tracker.update(settle.raw_dump)
            except (DeviceError, ScreenError) as exc:
                logger.warning("Could not verify the screen after click: %s", exc)
                return None
        try:
            return self._tracker.update(self._device.dump_ui())
        except (DeviceError, ScreenError) as exc:
            logger.warning("Could not verify the screen after click: %s", exc)
            return None

    def _advance_plan(self, ctx: _RunContext, step: int) -> RunResult | None:
        """Address the current plan step; verify when it was the final step."""
        if ctx.should_stop():
            return RunResult(RunStatus.ABORTED, step, "Stopped by user.")
        next_index = ctx.plan_index + 1
        stream = ctx.streaming_plan
        if stream is not None and not ctx.streaming_detached:
            plan_error = self._sync_streaming_plan(ctx)
            if plan_error is not None:
                return RunResult(
                    RunStatus.FAILED, step, f"Model error while planning: {plan_error}"
                )
            if (
                next_index >= len(ctx.plan)
                and not stream.is_complete()
                and not ctx.plan_incomplete
            ):
                logger.info("Waiting for plan step %d...", next_index + 1)
                wait_started = time.perf_counter()
                deadline = wait_started + self._settings.plan_step_wait_timeout
                while not ctx.should_stop():
                    remaining = deadline - time.perf_counter()
                    if remaining <= 0:
                        break
                    if stream.wait_for_step(next_index, min(0.1, remaining)) is not None:
                        break
                    _, done, failed = stream.snapshot()
                    if done or failed is not None:
                        break
                waited = time.perf_counter() - wait_started
                ctx.plan_wait_seconds += waited
                logger.info("Plan step %d wait finished after %.1fs", next_index + 1, waited)
                if ctx.should_stop():
                    return RunResult(RunStatus.ABORTED, step, "Stopped by user.")
                plan_error = self._sync_streaming_plan(ctx)
                if plan_error is not None:
                    return RunResult(
                        RunStatus.FAILED, step, f"Model error while planning: {plan_error}"
                    )
                if (
                    next_index >= len(ctx.plan)
                    and not stream.done
                    and not stream.cancelled
                ):
                    ctx.plan_incomplete = True
                    if not ctx.plan_failure_logged:
                        logger.warning(
                            "Timed out waiting for plan step %d; continuing with the goal.",
                            next_index + 1,
                        )
                        ctx.plan_failure_logged = True
                    stream.cancel()
                    self._stop_streaming_worker(ctx, cancel=False)
                    plan_error = self._sync_streaming_plan(ctx)
                    if plan_error is not None:
                        return RunResult(
                            RunStatus.FAILED,
                            step,
                            f"Model error while planning: {plan_error}",
                        )

            if next_index < len(ctx.plan):
                ctx.plan_index = next_index
                logger.info(
                    "Plan step done. Next: %d/%s %s",
                    ctx.plan_index + 1,
                    "?" if ctx.plan_incomplete else len(ctx.plan),
                    ctx.plan[ctx.plan_index],
                )
                return None

            if ctx.plan_incomplete:
                if not ctx.fallback_goal_added:
                    ctx.plan.append(ctx.goal)
                    ctx.fallback_goal_added = True
                    ctx.plan_index = next_index
                    logger.info("Known plan steps are exhausted; continuing with the original goal.")
                else:
                    ctx.plan_index = len(ctx.plan) - 1
                return None

        ctx.plan_index = next_index
        if ctx.plan_index >= len(ctx.plan):
            logger.info("[EXECUTOR] Remaining plan completed.")
            logger.info("[VERIFIER] Plan exhaustion reached; verifying the original goal.")
            try:
                fresh = self._observe(ctx)
            except Exception:
                fresh = None
            if isinstance(fresh, RunResult):
                return fresh
            if fresh is None:
                fresh = self._tracker.update(self._device.dump_ui())
            return self._verify_goal(ctx, fresh, step)
        logger.info(
            "Plan step done. Next: %d/%d %s",
            ctx.plan_index + 1,
            len(ctx.plan),
            ctx.plan[ctx.plan_index],
        )
        return None

    def _handle_confirm(self, ctx: _RunContext, action: Action, step: int) -> RunResult | None:
        summary = action.summary or "Phil needs your confirmation before continuing."
        if self._settings.confirm_risky:
            if not self._ask_confirmation(ctx, f"Phil asks: {summary}"):
                logger.warning("Confirmation declined by the user.")
                return RunResult(RunStatus.ABORTED, step, "You declined to continue.")
            if ctx.should_stop():
                return RunResult(RunStatus.ABORTED, step, "Stopped by user.")
        ctx.user_approved = True
        ctx.just_confirmed = True
        ctx.history.append(f"{len(ctx.history) + 1}. confirm -> user approved")
        return None

    def _verify_done(
        self, ctx: _RunContext, screen: ScreenState, step: int
    ) -> Action | RunResult | None:
        """Ask once, with a screenshot, whether a proposed completion is actually visible."""
        plan_error = self._sync_streaming_plan(ctx)
        if plan_error is not None:
            return RunResult(RunStatus.FAILED, step, f"Model error while planning: {plan_error}")
        ctx.done_verification_attempted = True
        screenshot = self._capture_screenshot(ctx, "verify_done", step)
        if screenshot is None:
            return None
        ctx.history.append(f"{len(ctx.history) + 1}. verifying the reported completion.")
        plan_complete, plan_incomplete = self._plan_prompt_state(ctx)
        prompt = build_agent_user_prompt(
            ctx.goal,
            ctx.plan,
            ctx.plan_index,
            ctx.history[-HISTORY_WINDOW:],
            self._tracker.full_tree_text(),
            plan_complete=plan_complete,
            plan_incomplete=plan_incomplete,
        ) + (
            "\nThe model just reported done. Inspect the screenshot and full UI tree. "
            "Return done only if the goal is visibly complete; otherwise return the next "
            "safe action. This is the one completion verification for this run."
        )
        image = screenshot
        while True:
            started = time.perf_counter()
            image_call = image is not None
            try:
                payload = self._complete_recorded_json(
                    self._agent_prompt,
                    prompt if image_call else build_agent_user_prompt(
                        ctx.goal,
                        ctx.plan,
                        ctx.plan_index,
                        ctx.history[-HISTORY_WINDOW:],
                        screen.prompt_text,
                        plan_complete=plan_complete,
                        plan_incomplete=plan_incomplete,
                    ) + "\nThe model just reported done. Is the goal visibly complete? "
                    "Return done only if it is; otherwise return the next safe action.",
                    model=self._settings.vision_model if image_call else self._settings.agent_model,
                    images=[image.bytes] if image else None,
                )
            except ModelImageUnsupportedError:
                self._vision_enabled = False
                self._refresh_agent_prompt()
                logger.warning(
                    "The API rejected screenshot input; disabling vision for the rest of this run."
                )
                image = None
                continue
            except ModelError as exc:
                logger.error("Could not verify the reported completion: %s", exc)
                failure = self._fail_or_retry(ctx, "Completion verification failed", exc)
                return failure or RunResult(
                    RunStatus.FAILED, step, f"Could not verify completion: {exc}"
                )

            if image_call:
                self._record_sent_screenshot(ctx, image, time.perf_counter() - started)
            try:
                return Action.from_payload(payload)
            except ActionError as exc:
                logger.warning("Completion verification returned an invalid action: %s", exc)
                failure = self._fail_or_retry(ctx, "Completion verification failed", exc)
                return failure or RunResult(
                    RunStatus.FAILED, step, f"Could not verify completion: {exc}"
                )

    def _is_repeating(self, ctx: _RunContext, action: Action, screen: ScreenState) -> bool:
        """True once the same action has been proposed too often with no change on screen."""
        if action.name in CONTROL_ACTIONS:
            return False
        if action.name != "wait" and action.signature == ctx.last_signature and not screen.changed:
            ctx.repeats += 1
        else:
            ctx.repeats = 1
        ctx.last_signature = action.signature
        return ctx.repeats > self._settings.stuck_threshold

    def _risk_reason(self, ctx: _RunContext, action: Action) -> str | None:
        """Why this action needs the user's approval, or None if it can just run."""
        plan_text = (
            ctx.plan[ctx.plan_index]
            if 0 <= ctx.plan_index < len(ctx.plan)
            else ""
        )
        return action_risk_reason(
            self._settings,
            self._tracker,
            action,
            plan_step=plan_text,
            user_approved=ctx.user_approved,
            user_task=ctx.goal,
        )
