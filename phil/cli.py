# SPDX-License-Identifier: MIT
# Phil - Phone Human Interaction Layer
# Copyright (c) 2026 David Aluu
# Licensed under the MIT License. See the LICENSE file in the project root.
"""Non-interactive commands for driving Phil from external agents."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from phil.actions import Action, ActionError, ActionExecutor
from phil.adb import Device, DeviceError, list_devices
from phil.config import ConfigError, Settings, load_settings
from phil.screen import ScreenError, ScreenState, ScreenTracker

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIRMATION = 2
EXIT_STUCK = 3


class _CommandArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        if self.prog == "phil doctor":
            self.print_usage(sys.stderr)
            self.exit(1, f"{self.prog}: error: {message}\n")
        super().error(message)


def build_parser() -> argparse.ArgumentParser:
    """Create the non-interactive command parser."""
    parser = argparse.ArgumentParser(prog="phil")
    parser.add_argument("--serial", help="Phone serial (overrides DEVICE_SERIAL).")
    parser.add_argument("--list-apps", action="store_true", help="List launchable installed apps.")
    parser.add_argument("--json", action="store_true", help="Print a JSON result.")
    commands = parser.add_subparsers(
        dest="command",
        required=False,
        parser_class=_CommandArgumentParser,
    )

    commands.add_parser("devices", help="List connected phones.")
    screen = commands.add_parser("screen", help="Read the pruned phone screen.")
    screen.add_argument("--full", action="store_true", help="Force the full screen tree.")
    act = commands.add_parser("act", help="Execute one JSON action.")
    act.add_argument("action", help="One action object in Phil's JSON action vocabulary.")
    run = commands.add_parser("run", help="Run an autonomous task with Phil's model.")
    run.add_argument("task", nargs="+", help="Task for Phil to complete.")
    commands.add_parser("skill", help="Print the bundled Agent Skill.")
    doctor = commands.add_parser("doctor", help="Check Phil's setup without changing it.")
    doctor.add_argument("--report", action="store_true", help="Print a safe Markdown report.")
    doctor.add_argument(
        "--deep",
        action="store_true",
        help="Also start uiautomator2 and read one screen (may install its helper app).",
    )
    doctor.add_argument(
        "--api", action="store_true", help="Test the configured model API and Telegram bot."
    )
    doctor.add_argument(
        "--strict", action="store_true", help="Return 1 when any check is a warning."
    )

    for command in commands.choices.values():
        command.add_argument("--serial", default=argparse.SUPPRESS)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    return parser


def _response(
    ok: bool,
    result: str,
    error: str | None,
    mode: str = "full",
    screen: str = "",
) -> dict[str, object]:
    return {
        "ok": ok,
        "result": result,
        "error": error,
        "mode": mode,
        "screen": screen,
    }


def _emit_json(response: dict[str, object]) -> None:
    print(json.dumps(response, ensure_ascii=False, separators=(",", ":")))


def _emit_error(args: argparse.Namespace, message: str, code: int) -> int:
    if args.command == "run":
        response = _response(False, message, message)
        response.update(
            status="failed",
            summary=message,
            steps=0,
            seconds=0.0,
            plan_first_step_seconds=None,
            plan_complete_seconds=None,
            settle_seconds=0.0,
            settle_mode="fixed",
            settle_reads=0,
            settled=False,
        )
        _emit_json(response)
    elif args.json:
        _emit_json(_response(False, message, message))
    else:
        print(message, file=sys.stderr)
    return code


def _settings(args: argparse.Namespace, *, require_api_key: bool) -> Settings:
    settings = load_settings(require_api_key=require_api_key)
    if args.serial:
        settings = replace(settings, device_serial=args.serial)
    return settings


def _connect_device(settings: Settings) -> Device:
    device = Device(
        settings.device_serial,
        adb_path=settings.adb_path,
        prefer_uiautomator2=settings.use_uiautomator2,
        known_apps_file=settings.known_apps_file,
        app_cache_dir=settings.app_cache_dir,
        app_cache_days=settings.app_cache_days,
        app_launch_deny_packages=settings.app_launch_deny_packages,
    )
    device.connect()
    return device


def _screen_tracker(settings: Settings) -> ScreenTracker:
    return ScreenTracker(
        ignored_packages=settings.ignored_packages,
        overlap_threshold=settings.overlap_threshold,
        always_send_full=settings.always_send_full_tree,
    )


def _state_path() -> Path:
    return Path.home() / ".phil" / "last_screen.json"


def _load_previous_screen(tracker: ScreenTracker, serial: str | None) -> None:
    path = _state_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except json.JSONDecodeError as exc:
        raise ScreenError(f"Could not parse saved screen state at {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ScreenError(f"Saved screen state at {path} is not a JSON object.")
    if raw.get("serial") != serial:
        return
    snapshot = raw.get("snapshot")
    if not isinstance(snapshot, dict):
        raise ScreenError(f"Saved screen state at {path} has no valid snapshot.")
    tracker.restore_snapshot(snapshot)


def _save_screen(tracker: ScreenTracker, serial: str | None) -> None:
    snapshot = tracker.export_snapshot()
    if snapshot is None:
        return
    path = _state_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".last_screen.",
            delete=False,
        ) as file:
            temporary_path = Path(file.name)
            json.dump(
                {"serial": serial, "snapshot": snapshot},
                file,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            file.write("\n")
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _output_screen(state: ScreenState, tracker: ScreenTracker, *, full: bool) -> tuple[str, str]:
    if full:
        return "full", tracker.full_tree_text()
    return state.mode, state.prompt_text


def _devices(args: argparse.Namespace) -> int:
    settings = _settings(args, require_api_key=False)
    devices = list_devices(settings.adb_path)
    result = (
        "\n".join(f"{serial}\t{state}" for serial, state in devices)
        if devices
        else "No devices found. Run `phil doctor` to check your setup."
    )
    if args.json:
        _emit_json(_response(True, result, None))
    else:
        print(result)
    return EXIT_OK


def _screen(args: argparse.Namespace) -> int:
    settings = _settings(args, require_api_key=False)
    device = _connect_device(settings)
    tracker = _screen_tracker(settings)
    _load_previous_screen(tracker, device.serial)
    state = tracker.update(device.dump_ui())
    _save_screen(tracker, device.serial)
    mode, text = _output_screen(state, tracker, full=args.full)
    if args.json:
        _emit_json(_response(True, "Screen read.", None, mode, text))
    else:
        print(text)
    return EXIT_OK


def _act(args: argparse.Namespace) -> int:
    try:
        from phil.agent import action_risk_reason
    except ImportError:
        return _emit_error(args, "A required package is missing. Run `uv sync` and retry.", EXIT_ERROR)

    try:
        payload = json.loads(args.action)
    except json.JSONDecodeError as exc:
        raise ActionError(f"Action must be one JSON object: {exc}") from exc
    if not isinstance(payload, dict):
        raise ActionError("Action must be one JSON object.")
    action = Action.from_payload(payload)

    settings = _settings(args, require_api_key=False)
    device = _connect_device(settings)
    tracker = _screen_tracker(settings)
    _load_previous_screen(tracker, device.serial)
    before = tracker.update(device.dump_ui())
    risk = action_risk_reason(settings, tracker, action, plan_step=action.reason)
    if action.name == "confirm" and settings.confirm_risky:
        risk = action.summary or "Phil needs your confirmation before continuing."
    if risk is not None:
        _save_screen(tracker, device.serial)
        if args.json:
            _emit_json(_response(False, risk, "needs_confirmation", before.mode, before.prompt_text))
        else:
            print("needs_confirmation", file=sys.stderr)
        return EXIT_CONFIRMATION

    execution = ActionExecutor(device, tracker).execute(action)
    settle_result = None
    if settings.settle_mode == "adaptive":
        from phil.agent import settle_adaptive
        settle_result = settle_adaptive(
            action.name,
            settings,
            device.dump_ui,
            backend=device.backend,
            ignored_packages=settings.ignored_packages,
        )
        if settle_result.slow_read_disabled:
            logging.getLogger("phil").info(
                "Adaptive settle disabled for this run: screen reads are slow (plain ADB)"
            )
        if settle_result.raw_dump is not None:
            state = tracker.update(settle_result.raw_dump)
        else:
            state = tracker.update(device.dump_ui())
    else:
        fixed_wait = settings.stabilize_delay
        time.sleep(fixed_wait)
        state = tracker.update(device.dump_ui())
    _save_screen(tracker, device.serial)
    mode, text = _output_screen(state, tracker, full=False)
    if args.json:
        response = _response(
            execution.ok,
            execution.detail,
            None if execution.ok else execution.detail,
            mode,
            text,
        )
        response.update(
            settle_seconds=round(
                settle_result.seconds
                if settle_result is not None
                else fixed_wait,
                3,
            ),
            settle_mode=settings.settle_mode,
            settle_reads=settle_result.reads if settle_result is not None else 0,
            settled=settle_result.settled if settle_result is not None else True,
        )
        _emit_json(response)
    else:
        print(execution.detail)
        print(text)
    return EXIT_OK if execution.ok else EXIT_ERROR


def _run(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    settings = _settings(args, require_api_key=True)
    try:
        from phil.agent import Agent, RunStatus
        from phil.log import setup_logging
        from phil.model import ModelClient, ModelError
    except ImportError:
        return _emit_error(args, "A required package is missing. Run `uv sync` and retry.", EXIT_ERROR)

    setup_logging(settings.log_level, settings.log_file, secrets=[settings.api_key])
    device = _connect_device(settings)
    confirmation: list[str] = []

    def deny_confirmation(message: str) -> bool:
        confirmation.append(message)
        return False

    agent = Agent(
        device,
        ModelClient(settings),
        settings,
        confirm=deny_confirmation if settings.confirm_risky else None,
    )
    try:
        result = agent.run(" ".join(args.task))
    except ModelError as exc:
        return _emit_error(args, str(exc), EXIT_ERROR)
    seconds = round(time.perf_counter() - started, 2)
    needs_confirmation = bool(confirmation)
    status = "needs_confirmation" if needs_confirmation else result.status.value
    error = "needs_confirmation" if needs_confirmation else (None if result.success else result.message)
    response = _response(result.success and not needs_confirmation, result.message, error)
    response.update(
        status=status,
        summary=confirmation[0] if needs_confirmation else result.message,
        steps=result.steps,
        seconds=seconds,
        settle_seconds=agent.settle_summary["settle_seconds"],
        settle_mode=agent.settle_summary["settle_mode"],
        settle_reads=agent.settle_summary["settle_reads"],
        settled=agent.settle_summary["settled"],
        plan_first_step_seconds=(
            round(agent.last_plan_metrics.first_step_seconds, 3)
            if agent.last_plan_metrics is not None
            and agent.last_plan_metrics.first_step_seconds is not None
            else None
        ),
        plan_complete_seconds=(
            round(agent.last_plan_metrics.complete_seconds, 3)
            if agent.last_plan_metrics is not None
            and agent.last_plan_metrics.complete_seconds is not None
            else None
        ),
    )
    _emit_json(response)
    if needs_confirmation:
        return EXIT_CONFIRMATION
    if result.status is RunStatus.STUCK or result.status is RunStatus.MAX_STEPS:
        return EXIT_STUCK
    return EXIT_OK if result.success else EXIT_ERROR


def _skill(args: argparse.Namespace) -> int:
    content = Path(__file__).with_name("SKILL.md").read_text(encoding="utf-8")
    if args.json:
        _emit_json(_response(True, content, None))
    else:
        print(content, end="")
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """Run one non-interactive Phil command and return its exit code."""
    parser = build_parser()
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        message = f"unrecognized arguments: {' '.join(unknown)}"
        if args.command == "doctor":
            print(f"phil doctor: error: {message}", file=sys.stderr)
            raise SystemExit(1)
        parser.error(message)
    previous_logging_disable = logging.root.manager.disable
    if args.json:
        logging.disable(logging.CRITICAL)
    try:
        if args.list_apps:
            settings = _settings(args, require_api_key=False)
            device = _connect_device(settings)
            for label, package in sorted(
                device.launchable_apps().items(),
                key=lambda item: item[0].casefold(),
            ):
                print(f"{label}\t{package}")
            return EXIT_OK
        if args.command is None:
            parser.print_help()
            return EXIT_ERROR
        if args.command == "devices":
            return _devices(args)
        if args.command == "screen":
            return _screen(args)
        if args.command == "act":
            return _act(args)
        if args.command == "run":
            return _run(args)
        if args.command == "skill":
            return _skill(args)
        if args.command == "doctor":
            from phil.doctor import main as doctor_main

            return doctor_main(args)
        return _emit_error(args, f"Unknown command: {args.command}", EXIT_ERROR)
    except (ActionError, ConfigError, DeviceError, OSError, ScreenError, ValueError) as exc:
        return _emit_error(args, str(exc), EXIT_ERROR)
    finally:
        if args.json:
            logging.disable(previous_logging_disable)


if __name__ == "__main__":
    sys.exit(main())
