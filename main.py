# SPDX-License-Identifier: MIT
# Phil - Phone Human Interaction Layer
# Copyright (c) 2026 David Aluu
# Licensed under the MIT License. See the LICENSE file in the project root.
"""Phil command-line interface.

Usage::

    python main.py                       # interactive: type a task, Phil does it
    python main.py "turn on dark mode"   # one-shot
    python main.py --list-devices        # show connected phones
    python main.py --list-shortcuts      # show saved shortcuts
    python main.py --run "dark mode"     # replay a saved shortcut
    python main.py --delete "dark mode"  # delete a saved shortcut
    python main.py --telegram            # add Telegram while keeping the terminal
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from phil import __author__, __version__
from phil.adb import Device, DeviceError, list_devices
from phil.config import ConfigError, Settings, load_settings
from phil.report import FRAME_NAMES, select_frame, write_report
from phil.runs import RunStore
from phil.shortcuts import Shortcut, ShortcutError, ShortcutStore

if TYPE_CHECKING:
    from phil.agent import Agent, RunResult

EXIT_OK = 0
EXIT_TASK_FAILED = 1
EXIT_CONFIG = 2
EXIT_DEVICE = 3
EXIT_INTERRUPTED = 130

_EXIT_WORDS = frozenset({"exit", "quit", "q", ":q"})

logger = logging.getLogger("phil.main")


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not a whole number.") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more.")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Create the command-line parser."""
    parser = argparse.ArgumentParser(
        prog="phil",
        description="Phil (Phone Human Interaction Layer): an AI agent that operates your Android phone.",
        epilog="Settings such as the API key live in a .env file. See README.md.",
    )
    parser.add_argument(
        "task",
        nargs="*",
        help="What Phil should do. Leave empty to start interactive mode.",
    )
    parser.add_argument("-s", "--serial", help="Phone serial (overrides DEVICE_SERIAL).")
    parser.add_argument(
        "--max-steps", type=_positive_int, help="Maximum steps per task (overrides MAX_STEPS)."
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Do not ask for confirmation before risky actions or shortcut deletion.",
    )
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Terminal log detail (overrides LOG_LEVEL).",
    )
    parser.add_argument(
        "--list-devices", action="store_true", help="List connected phones and exit."
    )
    parser.add_argument(
        "--list-apps", action="store_true", help="List launchable installed apps and package names."
    )
    shortcut_commands = parser.add_mutually_exclusive_group()
    shortcut_commands.add_argument(
        "--list-shortcuts", action="store_true", help="List saved shortcuts and exit."
    )
    shortcut_commands.add_argument(
        "--run", dest="run_shortcut", metavar="NAME", help="Replay a saved shortcut."
    )
    shortcut_commands.add_argument(
        "--delete", dest="delete_shortcut", metavar="NAME",
        help="Delete a saved shortcut (asks for confirmation unless --yes is used).",
    )
    parser.add_argument(
        "--print-log", dest="print_log", type=int, choices=range(1, 7),
        help="Build and open an HTML report for a time frame (1-6).",
    )
    parser.add_argument("--examples-report", action="store_true", help="Build a report from the included example records.")
    parser.add_argument("--report-output", metavar="DIR", help="Folder for generated HTML reports.")
    parser.add_argument("--no-open", action="store_true", help="Do not open the report in a browser.")
    parser.add_argument("--no-banner", action="store_true", help="Skip the startup banner.")
    parser.add_argument(
        "--live-self-test",
        action="store_true",
        help="Run a harmless 60-second GPT-Live protocol self-test.",
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Run read-only setup diagnostics (also accepts doctor options).",
    )
    telegram_commands = parser.add_mutually_exclusive_group()
    telegram_commands.add_argument(
        "--telegram", action="store_true",
        help="Start Telegram long polling alongside the interactive terminal.",
    )
    telegram_commands.add_argument(
        "--telegram-paired", action="store_true",
        help="List paired Telegram devices and exit (does not need a phone or bot token).",
    )
    telegram_commands.add_argument(
        "--telegram-revoke", metavar="NUMBER|all",
        help="Revoke a paired Telegram device and exit (does not need a phone or bot token).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _apply_overrides(settings: Settings, args: argparse.Namespace) -> Settings:
    """Apply command-line flags on top of the loaded settings."""
    overrides: dict[str, object] = {}
    if args.serial:
        overrides["device_serial"] = args.serial
    if args.max_steps:
        overrides["max_steps"] = args.max_steps
    if args.yes:
        overrides["confirm_risky"] = False
    if args.log_level:
        overrides["log_level"] = args.log_level
    return dataclasses.replace(settings, **overrides) if overrides else settings


def _print_banner() -> bool:
    from rich.console import Console

    tagline = "Phone Human Interaction Layer"
    if not sys.stdout.isatty():
        print("Phil")
        return True
    interval = 1.2 / (2 * len(tagline) + len("Phil"))
    console = Console(file=sys.stdout)
    try:
        sys.stdout.write("\r\x1b[2K\x1b[?25l")
        sys.stdout.flush()
        for character in tagline:
            console.print(character, end="")
            sys.stdout.flush()
            time.sleep(interval)
        time.sleep(0.25)
        for _ in tagline:
            sys.stdout.write("\b \b")
            sys.stdout.flush()
            time.sleep(interval)
        sys.stdout.write("\r\x1b[2K")
        sys.stdout.flush()
        for character in "Phil":
            console.print(character, style="bold blue", end="")
            sys.stdout.flush()
            time.sleep(interval)
    except KeyboardInterrupt:
        sys.stdout.write("\r\x1b[2K")
        sys.stdout.flush()
        print()
        return False
    finally:
        sys.stdout.write("\x1b[?25h")
        sys.stdout.flush()

    print(f" - {tagline}  v{__version__}")
    print(f"Copyright (c) 2026 {__author__}  |  MIT License\n")
    return True


def _ask_confirmation(message: str) -> bool:
    """Ask the user a yes/no question in the terminal. Anything but yes means no."""
    print(f"\n! {message}")
    try:
        answer = input("  Allow this? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer.strip().lower() in {"y", "yes"}


def _show_devices(settings: Settings) -> int:
    try:
        devices = list_devices(settings.adb_path)
    except DeviceError as exc:
        logger.error("%s", exc)
        return EXIT_DEVICE
    if not devices:
        print(
            "No devices found. Enable USB debugging and connect your phone. "
            "Run `phil doctor` to check your setup."
        )
        return EXIT_OK
    print("Connected devices:")
    for serial, state in devices:
        print(f"  {serial}\t{state}")
    return EXIT_OK


def _run_task(
    agent: Agent,
    task: str,
    *,
    shortcut: Shortcut | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> RunResult:
    """Run one task, turning Ctrl+C and unexpected errors into a result instead of a crash."""
    from phil.agent import RunResult, RunStatus

    started = time.perf_counter()
    steps = 0
    success = False
    try:
        try:
            if shortcut:
                result = agent.run_shortcut(shortcut, should_stop=should_stop)
            else:
                result = agent.run(task, should_stop=should_stop)
        except KeyboardInterrupt:
            logger.warning("Interrupted by user.")
            result = RunResult(RunStatus.ABORTED, 0, "Interrupted by user.")
        except Exception as exc:  # noqa: BLE001 - last-resort boundary so interactive mode survives
            logger.exception("Unexpected error while running the task")
            result = RunResult(RunStatus.FAILED, 0, f"Unexpected error: {exc}")
        steps = result.steps
        success = result.success
        print(f"\n[{result.status.value}] {result.message}  ({result.steps} steps)\n")
        return result
    finally:
        status = "✓ Done in" if success else "Stopped after"
        summary = f"{status} {time.perf_counter() - started:.1f} seconds ({steps} steps)"
        metrics = agent.last_plan_metrics
        if metrics is not None:
            first = (
                f"{metrics.first_step_seconds:.1f}s"
                if metrics.first_step_seconds is not None
                else "n/a"
            )
            complete = (
                f"{metrics.complete_seconds:.1f}s"
                if metrics.complete_seconds is not None
                else "n/a"
            )
            summary += (
                f" | plan: first step {first}, complete {complete}, "
                f"{metrics.steps_started_before_complete} steps started before the plan finished; "
                f"plan waits: {metrics.wait_seconds:.1f}s"
            )
        print(summary)


def _show_shortcuts(store: ShortcutStore) -> None:
    shortcuts = store.list_shortcuts()
    if not shortcuts:
        print("No shortcuts saved.")
        return
    print("Saved shortcuts:")
    for number, shortcut in enumerate(shortcuts, 1):
        print(f"  {number}. {shortcut.name}")


def _confirm_delete() -> bool:
    """Ask the exact yes/no question used for shortcut deletion."""
    try:
        answer = input("Delete this shortcut? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer.strip().lower() in {"y", "yes"}


def _delete_shortcut(
    store: ShortcutStore,
    reference: str,
    *,
    skip_confirmation: bool = False,
) -> bool:
    """Confirm and delete a shortcut, returning whether it was removed."""
    try:
        shortcut = store.load(reference)
    except ShortcutError as exc:
        print(f"Shortcut not found: {exc}. Use 'list' to see saved shortcuts.")
        return False

    step_count = len(shortcut.steps)
    step_label = "step" if step_count == 1 else "steps"
    print(f"Shortcut: {shortcut.name} ({step_count} {step_label})")
    if not skip_confirmation and not _confirm_delete():
        print("Shortcut was not deleted.")
        return False

    try:
        store.delete(shortcut.name)
    except ShortcutError as exc:
        print(f"Could not delete shortcut: {exc}")
        return False
    print(f"Deleted shortcut {shortcut.name!r}.")
    _show_shortcuts(store)
    return True


def _find_emulator() -> str | None:
    configured = os.environ.get("EMULATOR_PATH", "").strip()
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured).expanduser())
    for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        sdk = os.environ.get(name, "").strip()
        if sdk:
            candidates.append(Path(sdk).expanduser() / "emulator" / "emulator")
    candidates.append(Path.home() / "Library" / "Android" / "sdk" / "emulator" / "emulator")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _list_avds(emulator: str) -> list[str]:
    try:
        result = subprocess.run(
            [emulator, "-list-avds"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    avds: list[str] = []
    for line in result.stdout.splitlines():
        name = line.strip()
        if name and all(character.isalnum() or character in "._-" for character in name):
            avds.append(name)
    return list(dict.fromkeys(avds))


def _running_emulator(adb_path: str, avd_name: str) -> str | None:
    try:
        devices = list_devices(adb_path)
    except DeviceError:
        return None
    for serial, state in devices:
        if state != "device" or not serial.startswith(("emulator-", "127.0.0.1:")):
            continue
        try:
            result = subprocess.run(
                [adb_path, "-s", serial, "emu", "avd", "name"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            if names and names[0] == avd_name:
                return serial
    return None


def _wait_for_emulator(adb_path: str, avd_name: str, serial_hint: str | None = None) -> str | None:
    print("Booting...")
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            devices = list_devices(adb_path, timeout=5)
        except DeviceError:
            devices = []
        candidates = [
            serial for serial, state in devices
            if state == "device"
            and (serial_hint is None or serial == serial_hint)
        ]
        for serial in candidates:
            try:
                avd_result = subprocess.run(
                    [adb_path, "-s", serial, "emu", "avd", "name"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            avd_output = (
                avd_result.stdout.splitlines()[0].strip()
                if avd_result.returncode == 0 and avd_result.stdout.splitlines()
                else ""
            )
            if avd_output != avd_name:
                continue
            try:
                boot = subprocess.run(
                    [adb_path, "-s", serial, "shell", "getprop", "sys.boot_completed"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if boot.returncode == 0 and boot.stdout.strip() == "1":
                return serial
        time.sleep(1)
    return None


def _choose_avd(emulator: str) -> str | None:
    avds = _list_avds(emulator)
    if not avds:
        print(
            "No virtual devices found. Create one in Android Studio's Device Manager, "
            "then retry 'emulator'."
        )
        return None
    if len(avds) == 1:
        return avds[0]
    print("Available virtual devices:")
    for number, name in enumerate(avds, 1):
        print(f"  {number}. {name}")
    try:
        choice = input("Choose a virtual device> ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if not choice.isdigit():
        print("Cancelled virtual device selection.")
        return None
    number = int(choice)
    if number < 1 or number > len(avds):
        print("Cancelled virtual device selection.")
        return None
    return avds[number - 1]


def _save_shortcut(agent: Agent, store: ShortcutStore, name: str) -> None:
    run = agent.last_run
    if run is None:
        print("Cannot save: there is no last run.")
        return
    if not run.completed:
        print("Cannot save: the last run did not end completed.")
        return
    if run.password_type_targeted:
        print("Cannot save: the run typed into a password field.")
        return
    try:
        overwrite = False
        if store.exists(name):
            if not _ask_confirmation(f"Shortcut {name!r} already exists. Overwrite it?"):
                print("Shortcut was not overwritten.")
                return
            overwrite = True
        store.save(name, run, overwrite=overwrite)
    except ShortcutError as exc:
        print(f"Cannot save shortcut: {exc}")
        return
    print(f"Saved shortcut {name!r}. Typed text is stored in plain text in the shortcut file.")


def _generate_report(settings: Settings, choice: int, *, examples: bool = False, no_open: bool = False) -> int:
    from phil.runs import RunRecordError
    from pathlib import Path

    source = Path("examples/runs") if examples else Path(settings.records_dir)
    store = RunStore(source)
    records = store.list_records()
    if not examples:
        records = select_frame(records, choice)
    if not records:
        print("No runs found in that time frame.")
        return EXIT_OK
    output = settings.report_output_dir or settings.reports_dir
    path = write_report(
        records,
        output,
        time_format=settings.time_format,
        frame_name=FRAME_NAMES.get(choice, "Example records"),
        open_browser=not no_open,
    )
    print(path)
    return EXIT_OK


def _manage_telegram_pairings(
    settings: Settings, reference: str | None = None, *, yes: bool = False
) -> int:
    from phil.telegram_bot import PairingStore, TelegramStateError

    try:
        store = PairingStore(settings.telegram_state_file, settings.telegram_pair_expiry_days)
        pairings = store.list()
    except TelegramStateError as exc:
        print(f"Telegram state error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    if reference is None:
        if not pairings:
            print("No paired Telegram devices.")
            return EXIT_OK
        print("Paired Telegram devices:")
        for number, pairing in enumerate(pairings, 1):
            paired_at = pairing.paired_at[:10]
            print(
                f"{number}. {pairing.display_name} (@{pairing.username or 'unknown'}) — "
                f"paired {paired_at}, last active {pairing.last_seen[:10]}"
            )
        return EXIT_OK

    if reference.lower() == "all":
        selected = pairings
    else:
        try:
            number = int(reference)
        except ValueError:
            print("Usage: --telegram-revoke <number|all>")
            return EXIT_CONFIG
        if number < 1 or number > len(pairings):
            print("No paired device with that number.")
            return EXIT_OK
        selected = [pairings[number - 1]]
    if not selected:
        print("No paired Telegram devices.")
        return EXIT_OK
    if not yes:
        names = ", ".join(pairing.display_name for pairing in selected)
        try:
            answer = input(f"Revoke access for {names}? [y/N] ")
        except (EOFError, KeyboardInterrupt):
            print()
            return EXIT_INTERRUPTED
        if answer.strip().lower() not in {"y", "yes"}:
            print("Revocation cancelled.")
            return EXIT_OK
    try:
        revoked = store.revoke_all() if reference.lower() == "all" else [
            store.revoke_number(int(reference))
        ]
    except TelegramStateError as exc:
        print(f"Telegram state error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    for pairing in revoked:
        if pairing is not None:
            logger.info("Revoked Telegram pairing for user %d.", pairing.user_id)
            print(f"Revoked {pairing.display_name}.")
    return EXIT_OK


def _switch_to_emulator(agent: Agent, adb_path: str, argument: str) -> bool:
    emulator = _find_emulator()
    if emulator is None:
        print(
            "Emulator executable not found. Set EMULATOR_PATH in .env, set "
            "ANDROID_HOME or ANDROID_SDK_ROOT, or install the Android SDK."
        )
        return False
    avds = _list_avds(emulator)
    if not avds:
        print(
            "No virtual devices found. Create one in Android Studio's Device Manager, "
            "then retry 'emulator'."
        )
        return False
    if argument:
        if argument not in avds:
            print(f"Virtual device '{argument}' was not found.")
            return False
        avd_name = argument
    elif len(avds) == 1:
        avd_name = avds[0]
    else:
        avd_name = _choose_avd(emulator)
        if avd_name is None:
            return False

    serial = _running_emulator(adb_path, avd_name)
    if serial is None:
        log_path = Path.home() / ".phil" / "emulator.log"
        log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with log_path.open("ab", buffering=0) as log:
                subprocess.Popen(
                    [emulator, "-avd", avd_name],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
        except OSError as exc:
            print(f"Could not start virtual device '{avd_name}': {exc}")
            return False

    try:
        serial = serial or _wait_for_emulator(adb_path, avd_name)
        if serial is None:
            print(
                f"Virtual device '{avd_name}' did not finish booting within 180 seconds. "
                "Check the emulator window or ~/.phil/emulator.log."
            )
            return False
        agent._device.switch_serial(serial)
    except KeyboardInterrupt:
        print("\nEmulator boot wait cancelled.")
        return False
    except DeviceError as exc:
        print(f"Could not switch to emulator '{avd_name}': {exc}")
        return False

    agent._tracker.reset()
    print(f"Emulator ready: {avd_name}")
    print(f"Active device: emulator '{avd_name}' ({serial})")
    return True


def _interactive(
    agent: Agent,
    store: ShortcutStore,
    telegram_runtime: object | None = None,
    *,
    skip_revoke_confirmation: bool = False,
    real_serial: str | None = None,
) -> int:
    runtime = telegram_runtime
    interrupted_while_stopping = False

    def run_task(task: str, shortcut: Shortcut | None = None) -> None:
        if runtime is None:
            _run_task(agent, task, shortcut=shortcut)
            return
        run, busy = runtime.coordinator.claim("terminal", task, None)
        if run is None:
            print(busy)
            return
        try:
            _run_task(agent, task, shortcut=shortcut, should_stop=run.stop.is_set)
        finally:
            runtime.coordinator.release(run)

    help_text = (
        "Type a task and press Enter. Use 'save <name>', 'list', 'run <name|number>', "
        "or 'delete <name|number>'. "
    )
    if runtime is not None:
        help_text += (
            "Telegram commands: 'telegram status', 'pair', 'paired', "
            "'revoke <number|all>'. "
        )
    print(help_text + "Type 'exit' to quit. Ctrl+C stops a running task.\n")
    while True:
        try:
            task = input("Task> ").strip()
        except (EOFError, KeyboardInterrupt):
            if runtime is not None and runtime.coordinator.current is not None:
                if interrupted_while_stopping:
                    return EXIT_OK
                runtime.stop_task()
                interrupted_while_stopping = True
                print("Stopping the current Telegram task. Press Ctrl+C again to exit.")
                continue
            if interrupted_while_stopping:
                return EXIT_OK
            print()
            return EXIT_OK
        if task:
            interrupted_while_stopping = False
        if not task:
            continue
        if task.lower() in _EXIT_WORDS:
            return EXIT_OK
        command, _, argument = task.partition(" ")
        argument = argument.strip()
        if command.lower() == "emulator":
            _switch_to_emulator(agent, agent._settings.adb_path, argument)
            continue
        if task.lower() == "phone":
            if real_serial:
                try:
                    agent._device.switch_serial(real_serial)
                    agent._tracker.reset()
                    print(f"Active device: real phone ({real_serial})")
                except DeviceError as exc:
                    print(f"Could not switch back to the real phone: {exc}")
            else:
                try:
                    devices = list_devices(agent._settings.adb_path)
                    ready = [serial for serial, state in devices if state == "device"]
                    real = next((serial for serial in ready if not serial.startswith("emulator-")), None)
                    if real is None:
                        print("No real phone is currently connected.")
                    else:
                        agent._device.switch_serial(real)
                        agent._tracker.reset()
                        print(f"Active device: real phone ({real})")
                except DeviceError as exc:
                    print(f"Could not switch back to the real phone: {exc}")
            continue
        if runtime is not None:
            if task.lower() == "telegram status":
                runtime.print_status()
                continue
            if command.lower() == "pair" and not argument:
                runtime.create_pairing_code()
                continue
            if command.lower() == "paired" and not argument:
                runtime.print_pairings()
                continue
            if command.lower() == "revoke":
                if argument:
                    runtime.revoke_terminal(
                        argument, skip_confirmation=skip_revoke_confirmation
                    )
                else:
                    print("Usage: revoke <number|all>")
                continue
            if (
                command.lower() == "stop"
                and runtime.coordinator.current is not None
                and runtime.coordinator.current.source == "telegram"
            ):
                runtime.stop_task()
                print("Stopping the current Telegram task.")
                continue
        if command.lower() == "list" and not argument:
            _show_shortcuts(store)
            continue
        if command.lower() == "save":
            if argument:
                _save_shortcut(agent, store, argument)
            else:
                print("Usage: save <name>")
            continue
        if command.lower() == "run":
            if not argument:
                print("Usage: run <name|number>")
                continue
            try:
                shortcut = store.load(argument)
            except ShortcutError as exc:
                print(f"Shortcut error: {exc}")
                continue
            run_task(shortcut.goal, shortcut=shortcut)
            continue
        if command.lower() == "delete":
            if argument:
                _delete_shortcut(store, argument)
            else:
                print("Usage: delete <name|number>")
            continue
        if task.lower() == "print log":
            print("Choose a time frame:")
            for number, name in FRAME_NAMES.items():
                print(f"  {number}. {name}")
            try:
                choice = input("Time frame> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                continue
            if choice.isdigit() and int(choice) in FRAME_NAMES:
                _generate_report(agent._settings, int(choice))
            else:
                print("Choose a number from 1 to 6.")
            continue
        run_task(task)


def main(argv: Sequence[str] | None = None) -> int:
    """Program entry point. Returns a process exit code."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--doctor" in raw_argv:
        raw_argv.remove("--doctor")
        from phil.doctor import main as doctor_main

        return doctor_main(raw_argv)

    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if args.telegram and (
        args.task
        or args.run_shortcut
        or args.delete_shortcut
        or args.list_devices
        or args.list_apps
        or args.list_shortcuts
        or args.print_log
        or args.examples_report
    ):
        parser.error("--telegram starts interactive mode; do not combine it with a one-shot command.")
    if (args.telegram_paired or args.telegram_revoke) and (
        args.task or args.list_devices or args.list_apps or args.list_shortcuts or args.run_shortcut
        or args.delete_shortcut or args.print_log or args.examples_report
    ):
        parser.error("Telegram pairing management cannot be combined with another command.")
    if (args.run_shortcut or args.delete_shortcut) and args.task:
        parser.error("Use either a task or a shortcut command, not both.")

    try:
        settings = load_settings(
            require_api_key=not (
                args.list_devices
                or args.list_apps
                or args.list_shortcuts
                or args.run_shortcut
                or args.delete_shortcut
                or args.print_log
                or args.examples_report
                or args.telegram_paired
                or args.telegram_revoke
            ),
            require_telegram=args.telegram,
            include_telegram_settings=(
                args.telegram or args.telegram_paired or args.telegram_revoke
            ),
        )
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    settings = _apply_overrides(settings, args)
    from phil.agent import Agent, RunStatus
    from phil.log import setup_logging
    from phil.model import ModelClient

    forced_telegram_confirmations = (
        args.telegram
        and not settings.confirm_risky
        and not settings.telegram_allow_unconfirmed
    )
    if forced_telegram_confirmations:
        settings = dataclasses.replace(settings, confirm_risky=True)
    setup_logging(
        settings.log_level,
        settings.log_file,
        secrets=[settings.api_key, settings.telegram_bot_token or ""],
    )
    if forced_telegram_confirmations:
        logger.warning(
            "CONFIRM_RISKY=false is ignored for Telegram; confirmations remain enabled."
        )

    if args.telegram_paired:
        return _manage_telegram_pairings(settings)
    if args.telegram_revoke:
        return _manage_telegram_pairings(settings, args.telegram_revoke, yes=args.yes)
    if args.list_devices:
        return _show_devices(settings)
    if args.list_apps:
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
        for label, package in sorted(device.launchable_apps().items(), key=lambda item: item[0].casefold()):
            print(f"{label}\t{package}")
        return EXIT_OK
    store = ShortcutStore(settings.shortcuts_dir)
    if args.list_shortcuts:
        _show_shortcuts(store)
        return EXIT_OK
    if args.delete_shortcut:
        _delete_shortcut(store, args.delete_shortcut, skip_confirmation=args.yes)
        return EXIT_OK
    if args.examples_report:
        output_override = args.report_output
        if output_override:
            settings = dataclasses.replace(settings, report_output_dir=output_override)
        return _generate_report(settings, 1, examples=True, no_open=args.no_open)
    if args.print_log:
        if args.report_output:
            settings = dataclasses.replace(settings, report_output_dir=args.report_output)
        return _generate_report(settings, args.print_log, no_open=args.no_open)

    if not args.no_banner and not _print_banner():
        return EXIT_INTERRUPTED

    device = Device(
        settings.device_serial,
        adb_path=settings.adb_path,
        prefer_uiautomator2=settings.use_uiautomator2,
        known_apps_file=settings.known_apps_file,
        app_cache_dir=settings.app_cache_dir,
        app_cache_days=settings.app_cache_days,
        app_launch_deny_packages=settings.app_launch_deny_packages,
    )
    real_serial: str | None = settings.device_serial
    try:
        device.connect()
        real_serial = device.serial
        print(f"Active device: real phone ({device.serial})")
    except DeviceError as exc:
        try:
            connected = list_devices(settings.adb_path)
        except DeviceError:
            connected = []
        ready = [serial for serial, state in connected if state == "device"]
        if not ready:
            print(f"No device connected: {exc}")
            print("Phil is ready. Type 'emulator' to start a virtual device.")
        else:
            print(f"Device unavailable: {exc}")

    agent = Agent(
        device,
        ModelClient(settings),
        settings,
        confirm=_ask_confirmation if settings.confirm_risky else None,
    )

    if args.live_self_test:
        from phil.live import run_live_self_test

        run_live_self_test(
            settings,
            device,
        )
        return EXIT_OK

    if settings.phil_live_mode:
        from phil.live import run_live_session

        if args.telegram:
            print("Telegram execution in Live mode requires session-aware integration; terminal Live mode is running.")
        if args.task:
            run_live_session(
                settings,
                device,
                confirm=_ask_confirmation if settings.confirm_risky else None,
                goal=" ".join(args.task),
            )
            return EXIT_OK
        if not args.task:
            try:
                while True:
                    task = input("Live task> ").strip()
                    if task.lower() in _EXIT_WORDS:
                        return EXIT_OK
                    if task:
                        run_live_session(
                            settings,
                            device,
                            confirm=_ask_confirmation if settings.confirm_risky else None,
                            goal=task,
                        )
            except (EOFError, KeyboardInterrupt):
                return EXIT_OK

    if args.telegram:
        from phil.telegram_bot import TelegramRuntime

        telegram_runtime = TelegramRuntime(settings, device, agent, store)
        telegram_runtime.start()
        try:
            return _interactive(
                agent,
                store,
                telegram_runtime,
                skip_revoke_confirmation=args.yes,
                real_serial=real_serial,
            )
        finally:
            telegram_runtime.stop()

    if args.task:
        result = _run_task(agent, " ".join(args.task))
        if result.status is RunStatus.ABORTED and result.message.startswith("Interrupted"):
            return EXIT_INTERRUPTED
        return EXIT_OK if result.success else EXIT_TASK_FAILED
    if args.run_shortcut:
        try:
            shortcut = store.load(args.run_shortcut)
        except ShortcutError as exc:
            logger.error("%s", exc)
            return EXIT_TASK_FAILED
        result = _run_task(agent, shortcut.goal, shortcut=shortcut)
        return EXIT_OK if result.success else EXIT_TASK_FAILED
    return _interactive(agent, store, real_serial=real_serial)


if __name__ == "__main__":
    sys.exit(main())
