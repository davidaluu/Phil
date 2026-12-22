# SPDX-License-Identifier: MIT
# Phil - Phone Human Interaction Layer
# Copyright (c) 2026 David Aluu
# Licensed under the MIT License. See the LICENSE file in the project root.
"""Read-only setup diagnostics for Phil."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from phil import __version__
from phil.adb import DeviceError, dump_screen, list_devices
from phil.config import (
    _PLACEHOLDER_KEYS,
    _TELEGRAM_TOKEN_RE,
    PROJECT_ROOT,
    ConfigError,
    Settings,
    load_settings,
)
from phil.screen import ScreenError, ScreenTracker

CheckStatus = Literal["pass", "warn", "fail", "skip"]


class _DoctorArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")


@dataclass(frozen=True)
class Check:
    id: str
    name: str
    status: CheckStatus
    detail: str
    fix: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "fix": self.fix,
        }


@dataclass
class _Context:
    options: argparse.Namespace
    settings: Settings
    settings_error: str | None
    u2_available: bool | None = None
    openai_available: bool | None = None
    telegram_available: bool | None = None
    adb_available: bool = False
    adb_version: str | None = None
    devices: list[tuple[str, str]] = field(default_factory=list)
    devices_read: bool = False
    selected_serial: str | None = None
    selected_state: str | None = None

    def serials(self) -> list[str]:
        values = [serial for serial, _ in self.devices]
        if self.settings.device_serial:
            values.append(self.settings.device_serial)
        return list(dict.fromkeys(values))


def build_parser() -> argparse.ArgumentParser:
    """Create the doctor command parser."""
    parser = _DoctorArgumentParser(prog="phil doctor")
    parser.add_argument("--serial", help="Phone serial (overrides DEVICE_SERIAL).")
    parser.add_argument("--json", action="store_true", help="Print stable JSON output.")
    parser.add_argument("--report", action="store_true", help="Print a safe Markdown report.")
    parser.add_argument(
        "--deep",
        action="store_true",
        help="Also start uiautomator2 and read one screen (may install its helper app).",
    )
    parser.add_argument(
        "--api", action="store_true", help="Test the configured model API and Telegram bot."
    )
    parser.add_argument(
        "--strict", action="store_true", help="Return 1 when any check is a warning."
    )
    return parser


def _fallback_settings(serial: str | None) -> Settings:
    """Keep independent checks usable after another setting fails validation."""
    settings = Settings(
        api_key=os.environ.get("API_KEY", "").strip(),
        api_base_url=os.environ.get("API_BASE_URL") or Settings.api_base_url,
        model_name=os.environ.get("MODEL_NAME") or Settings.model_name,
        device_serial=os.environ.get("DEVICE_SERIAL") or None,
        adb_path=os.environ.get("ADB_PATH") or "adb",
        use_uiautomator2=os.environ.get("USE_UIAUTOMATOR2", "true").strip().lower()
        not in {"0", "false", "no", "off"},
        confirm_risky=os.environ.get("CONFIRM_RISKY", "true").strip().lower()
        not in {"0", "false", "no", "off"},
        max_steps=_positive_int_or_default(os.environ.get("MAX_STEPS"), 30),
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN") or None,
        telegram_state_file=os.environ.get("TELEGRAM_STATE_FILE") or ".phil/telegram.json",
    )
    return dataclasses.replace(settings, device_serial=serial or settings.device_serial)


def _positive_int_or_default(raw: str | None, default: int) -> int:
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _context(options: argparse.Namespace) -> _Context:
    error: str | None = None
    try:
        settings = load_settings(
            require_api_key=False,
            include_telegram_settings=True,
        )
    except Exception as exc:
        error = _safe_settings_error(exc)
        settings = _fallback_settings(options.serial)
    if options.serial and settings.device_serial != options.serial:
        settings = dataclasses.replace(settings, device_serial=options.serial)
    return _Context(options=options, settings=settings, settings_error=error)


def _safe_settings_error(exc: Exception) -> str:
    if isinstance(exc, ConfigError):
        if "python-dotenv" in str(exc).lower():
            return "python-dotenv is unavailable."
        match = re.match(r"([A-Z][A-Z0-9_]*)\b", str(exc))
        if match:
            return f"Invalid setting: {match.group(1)}."
    return "Phil settings could not be loaded."


def _reason(exc: Exception) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        return "timed out"
    if isinstance(exc, FileNotFoundError):
        return "the required file or command was not found"
    if isinstance(exc, PermissionError):
        return "permission was denied"
    if isinstance(exc, json.JSONDecodeError):
        return "the state file is not valid JSON"
    if isinstance(exc, ValueError):
        return "the state file contains invalid data"
    if isinstance(exc, ImportError):
        return "a required package could not be imported"
    if isinstance(exc, DeviceError):
        return "the phone or ADB could not complete the request"
    if isinstance(exc, ScreenError):
        return "the screen hierarchy could not be processed"
    if isinstance(exc, OSError):
        return "an operating-system error occurred"
    return f"an unexpected {type(exc).__name__} occurred"


def _guard(
    check_id: str,
    name: str,
    operation: Callable[[], Check],
    *,
    fix: str = "Check the related setting or dependency and retry `phil doctor`.",
) -> Check:
    try:
        return operation()
    except Exception as exc:
        return Check(
            check_id,
            name,
            "fail",
            f"doctor could not run this check: {_reason(exc)}",
            fix,
        )


def _python_check() -> Check:
    raw = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'requires-python\s*=\s*">=(\d+)\.(\d+)"', raw)
    if match is None:
        raise ValueError("Python minimum is not declared.")
    minimum = (int(match.group(1)), int(match.group(2)))
    current = sys.version_info[:2]
    version = platform.python_version()
    if current < minimum:
        return Check(
            "python",
            "Python",
            "fail",
            f"Python {version}; Phil requires {minimum[0]}.{minimum[1]} or newer.",
            f"Install Python {minimum[0]}.{minimum[1]} or newer and use it to run Phil.",
        )
    return Check("python", "Python", "pass", f"Python {version}.")


def _install_check() -> Check:
    command = shutil.which("phil")
    environment = "virtual environment" if sys.prefix != sys.base_prefix else "system Python"
    if command is None:
        return Check(
            "install",
            "Install",
            "warn",
            f"Phil {__version__} is running under {environment}; the phil command is not on PATH.",
            "Run `uv tool install git+https://github.com/davidaluu/Phil.git`, "
            "or activate the environment where Phil is installed.",
        )
    return Check(
        "install",
        "Install",
        "pass",
        f"Phil {__version__}; phil command found on PATH; running under {environment}.",
    )


def _import_packages() -> tuple[list[str], list[str] | None]:
    modules = ["uiautomator2", "openai", "dotenv", "rich"]
    if (Path(__file__).with_name("telegram_bot.py")).is_file():
        modules.append("telegram")
    script = (
        "import importlib, sys\n"
        "failed = []\n"
        "for name in sys.argv[1:]:\n"
        " try:\n"
        "  importlib.import_module(name)\n"
        "  print('ok:' + name)\n"
        " except Exception as exc:\n"
        "  print('failed:' + name + ':' + type(exc).__name__)\n"
        "  failed.append(name)\n"
        "raise SystemExit(bool(failed))\n"
    )
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        completed = subprocess.run(
            [sys.executable, "-c", script, *modules],
            capture_output=True,
            text=True,
            timeout=10,
            env=environment,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return [], ["timeout"]
    imported = [
        line.removeprefix("ok:")
        for line in completed.stdout.splitlines()
        if line.startswith("ok:")
    ]
    failed = [
        line.split(":", maxsplit=2)[1]
        for line in completed.stdout.splitlines()
        if line.startswith("failed:")
    ]
    if completed.returncode != 0 and not failed:
        failed = ["one or more"]
    return imported, failed or None


def _packages_check(context: _Context) -> Check:
    imported, failure = _import_packages()
    timed_out = failure == ["timeout"]
    context.u2_available = None if timed_out else "uiautomator2" in imported
    context.openai_available = None if timed_out else "openai" in imported
    context.telegram_available = None if timed_out else "telegram" in imported
    if failure is None:
        names = ", ".join(imported)
        return Check("packages", "Packages", "pass", f"Required packages import: {names}.")
    if timed_out:
        return Check(
            "packages",
            "Packages",
            "fail",
            "The package import check timed out after 10 seconds.",
            "Run `uv sync` or `python -m pip install -r requirements.txt`, then retry.",
        )
    failed_modules = ", ".join(failure or ["one or more"])
    return Check(
        "packages",
        "Packages",
        "fail",
        f"Could not import: {failed_modules}.",
        "Run `uv sync` or `python -m pip install -r requirements.txt`, then retry.",
    )


def _adb_fix() -> str:
    if sys.platform == "darwin":
        return "Install ADB with `brew install android-platform-tools`, or set ADB_PATH."
    if sys.platform.startswith("win"):
        return "Download Android Platform-Tools and add its folder to PATH, or set ADB_PATH."
    return "Install ADB with `sudo apt install adb`, or set ADB_PATH."


def _adb_check(context: _Context) -> Check:
    adb_path = context.settings.adb_path
    if shutil.which(adb_path) is None and not (
        Path(adb_path).is_file() and os.access(adb_path, os.X_OK)
    ):
        return Check(
            "adb",
            "ADB",
            "fail",
            "ADB was not found on PATH or at ADB_PATH.",
            _adb_fix(),
        )
    try:
        completed = subprocess.run(
            [adb_path, "version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Check(
            "adb",
            "ADB",
            "fail",
            "ADB version check timed out after 10 seconds.",
            "Restart ADB and check that ADB_PATH points to the Android Platform-Tools executable.",
        )
    if completed.returncode != 0:
        return Check(
            "adb",
            "ADB",
            "fail",
            "ADB was found, but `adb version` failed.",
            _adb_fix(),
        )
    version = re.search(r"\bversion\s+([0-9]+(?:\.[0-9]+)+)\b", completed.stdout)
    context.adb_available = True
    context.adb_version = version.group(1) if version else "unknown"
    if version is None:
        return Check(
            "adb",
            "ADB",
            "warn",
            "ADB responded, but its version could not be parsed.",
            "Check that ADB_PATH points to Android Platform-Tools.",
        )
    return Check("adb", "ADB", "pass", f"ADB found (version {context.adb_version}).")


def _device_selection(context: _Context) -> None:
    requested = context.settings.device_serial
    if requested:
        match = next(
            ((serial, state) for serial, state in context.devices if serial == requested),
            None,
        )
        if match is not None and match[1] == "device":
            context.selected_serial = match[0]
            context.selected_state = match[1]
        elif match is not None:
            context.selected_state = match[1]
        return
    ready = [(serial, state) for serial, state in context.devices if state == "device"]
    if len(ready) == 1:
        context.selected_serial, context.selected_state = ready[0]


def _serial_label(serial: str, index: int, *, report: bool = False) -> str:
    if report:
        return f"device-{index}"
    if len(serial) <= 6:
        return f"device-{index}"
    return f"{serial[:4]}…{serial[-2:]}"


def _device_state_label(state: str) -> str:
    if state in {"device", "unauthorized", "offline", "bootloader", "recovery", "sideload"}:
        return state
    return "other"


def _devices_check(context: _Context) -> Check:
    if not context.adb_available:
        return Check("devices", "Devices", "skip", "skipped: ADB is not available.")
    try:
        context.devices = list_devices(context.settings.adb_path, timeout=10)
        context.devices_read = True
    except Exception as exc:
        return Check(
            "devices",
            "Devices",
            "fail",
            f"doctor could not run this check: {_reason(exc)}",
            "Check ADB installation and run `adb devices` again.",
        )

    _device_selection(context)
    if not context.devices:
        return Check(
            "devices",
            "Devices",
            "fail",
            "ADB reports no connected phones.",
            "Enable USB debugging, unlock and authorize the phone, then try another cable or USB port.",
        )

    labels = {
        serial: _serial_label(serial, index)
        for index, (serial, _) in enumerate(context.devices, start=1)
    }
    descriptions = [
        f"{labels[serial]}: {_device_state_label(state)}"
        for serial, state in context.devices
    ]
    issues: list[str] = []
    for serial, state in context.devices:
        label = labels[serial]
        if state == "unauthorized":
            issues.append(
                f"{label} is unauthorized (the phone has not approved this computer); "
                "unlock it and accept the USB debugging prompt."
            )
        elif state == "offline":
            issues.append(
                f"{label} is offline (ADB sees it but it is not responding); reconnect it "
                "and check the cable or USB port."
            )
        elif state != "device":
            issues.append(f"{label} has state {_device_state_label(state)}.")

    ready = [serial for serial, state in context.devices if state == "device"]
    requested = context.settings.device_serial
    if requested and context.selected_state and context.selected_state != "device":
        issues.append(
            f"The selected phone is {_device_state_label(context.selected_state)}; "
            "unlock it and accept the debugging prompt."
        )
    elif requested and not context.selected_state:
        issues.append("The selected phone was not found in `adb devices`.")
    elif len(ready) > 1 and not requested:
        issues.append(
            "Several phones are ready. Phil refuses to choose one automatically; "
            "pass --serial or set DEVICE_SERIAL."
        )
    detail = f"ADB reports {len(context.devices)} device(s): " + "; ".join(descriptions)
    if issues:
        fix = (
            "Enable USB debugging, unlock and authorize the phone, try another cable or port, "
            "and use `--serial` when more than one phone is ready."
        )
        status: CheckStatus = (
            "fail" if not ready or (requested and not context.selected_serial) else "warn"
        )
        return Check("devices", "Devices", status, detail + " " + " ".join(issues), fix)
    return Check("devices", "Devices", "pass", detail + ".")


def _phone_screen_check(context: _Context) -> Check:
    if not context.adb_available:
        return Check("phone_screen", "Phone screen", "skip", "skipped: ADB is not available.")
    if not context.devices_read:
        return Check("phone_screen", "Phone screen", "skip", "skipped: device list is unavailable.")
    if not context.selected_serial:
        reason = "choose a phone with --serial or DEVICE_SERIAL" if len(
            [1 for _, state in context.devices if state == "device"]
        ) > 1 else "connect and authorize a phone"
        return Check("phone_screen", "Phone screen", "skip", f"skipped: {reason}.")

    started = time.monotonic()
    try:
        xml = dump_screen(
            context.settings.adb_path,
            context.selected_serial,
            timeout=10,
        )
        tracker = ScreenTracker(
            ignored_packages=context.settings.ignored_packages,
            overlap_threshold=context.settings.overlap_threshold,
            always_send_full=context.settings.always_send_full_tree,
        )
        state = tracker.update(xml)
    except Exception as exc:
        return Check(
            "phone_screen",
            "Phone screen",
            "fail",
            f"doctor could not read the screen: {_reason(exc)}.",
            "Unlock the phone, close secure or locked screens, and retry `phil doctor --deep` if needed.",
        )
    elapsed = time.monotonic() - started
    if state.element_count == 0:
        return Check(
            "phone_screen",
            "Phone screen",
            "warn",
            f"Screen read returned 0 pruned elements in {elapsed:.1f}s "
            "(locked or secure screens can be empty).",
            "Unlock the phone and close any secure screen, then run `phil doctor` again.",
        )
    if elapsed > 3:
        return Check(
            "phone_screen",
            "Phone screen",
            "warn",
            f"Screen read returned {state.element_count} pruned elements in {elapsed:.1f}s.",
            "Plain ADB can be slow; run `phil doctor --deep` to test uiautomator2.",
        )
    return Check(
        "phone_screen",
        "Phone screen",
        "pass",
        f"Screen read returned {state.element_count} pruned elements in {elapsed:.1f}s.",
    )


_DEEP_SCRIPT = r"""
import json
import logging
import sys
import time

logging.disable(logging.CRITICAL)
try:
    from phil.adb import Device
    from phil.screen import ScreenTracker

    serial, adb_path, ignored_packages, overlap, always_full = json.loads(sys.argv[1])
    started = time.monotonic()
    device = Device(serial, adb_path=adb_path, prefer_uiautomator2=True)
    device.connect()
    if device.backend != "uiautomator2":
        print(json.dumps({"ok": False, "reason": "uiautomator2 did not start"}))
        raise SystemExit(1)
    state = ScreenTracker(
        ignored_packages=ignored_packages,
        overlap_threshold=overlap,
        always_send_full=always_full,
    ).update(device.dump_ui())
    if device.backend != "uiautomator2":
        print(json.dumps({"ok": False, "reason": "uiautomator2 screen read failed"}))
        raise SystemExit(1)
    print(json.dumps({
        "ok": True,
        "count": state.element_count,
        "seconds": time.monotonic() - started,
    }))
except Exception as exc:
    print(json.dumps({"ok": False, "reason": type(exc).__name__}))
    raise SystemExit(1)
"""


def _run_deep(context: _Context) -> tuple[bool, str, int | None, float | None]:
    if not context.selected_serial:
        return False, "no single authorized phone is selected", None, None
    payload = json.dumps(
        [
            context.selected_serial,
            context.settings.adb_path,
            context.settings.ignored_packages,
            context.settings.overlap_threshold,
            context.settings.always_send_full_tree,
        ]
    )
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            [sys.executable, "-c", _DEEP_SCRIPT, payload],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=environment,
            start_new_session=(os.name == "posix"),
        )
    except OSError:
        return False, "could not start the uiautomator2 check", None, None

    try:
        stdout, _ = process.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            process.kill()
        process.communicate()
        return False, "uiautomator2 check timed out after 10 seconds", None, 10.0
    elapsed = time.monotonic() - started
    try:
        result = json.loads(stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        return False, "uiautomator2 returned no usable result", None, elapsed
    if process.returncode != 0 or not result.get("ok"):
        reason = result.get("reason", "uiautomator2 could not start")
        if reason in {"DeviceError", "FileNotFoundError"}:
            reason = "phone or ADB connection failed"
        elif reason not in {
            "uiautomator2 did not start",
            "uiautomator2 screen read failed",
            "ImportError",
            "TimeoutError",
            "ConnectionError",
        }:
            reason = "uiautomator2 could not start or read the screen"
        return False, str(reason), None, elapsed
    count = result.get("count")
    seconds = result.get("seconds")
    if not isinstance(count, int) or not isinstance(seconds, (int, float)):
        return False, "uiautomator2 returned an invalid screen result", None, elapsed
    return True, "uiautomator2 started and read one screen", count, float(seconds)


def _backend_check(context: _Context) -> Check:
    if context.options.deep:
        if not context.devices_read or not context.selected_serial:
            return Check(
                "backend",
                "Screen backend",
                "skip",
                "skipped: a single authorized phone is required for --deep.",
            )
        ok, reason, count, seconds = _run_deep(context)
        if not ok:
            return Check(
                "backend",
                "Screen backend",
                "fail",
                f"uiautomator2 could not complete the deep screen check: {reason}.",
                "Unlock the phone, check ADB, and run `phil doctor --deep` again.",
            )
        return Check(
            "backend",
            "Screen backend",
            "pass",
            f"uiautomator2 started and read {count} pruned elements in {seconds:.1f}s.",
        )

    if not context.settings.use_uiautomator2:
        return Check(
            "backend",
            "Screen backend",
            "pass",
            "Phil is configured for the slower plain-ADB screen reader.",
        )
    if context.u2_available is False:
        return Check(
            "backend",
            "Screen backend",
            "pass",
            "Phil will use the plain-ADB fallback because uiautomator2 is not importable.",
        )
    return Check(
        "backend",
        "Screen backend",
        "warn",
        "Phil is configured to prefer uiautomator2; it was not started because --deep is off. "
        "The doctor screen probe used plain ADB.",
        "Run `phil doctor --deep` to test uiautomator2; it may install its helper app.",
    )


def _display_path(path: Path) -> str:
    try:
        resolved = str(path.expanduser().resolve())
    except OSError:
        resolved = str(path)
    home = str(Path.home())
    if resolved == home:
        return "~"
    if resolved.startswith(home + os.sep):
        return "~" + resolved[len(home) :]
    return resolved


def _env_check() -> Check:
    try:
        from dotenv import find_dotenv
    except ImportError:
        project_env = PROJECT_ROOT / ".env"
        detail = (
            f"Found .env at {_display_path(project_env)}, but it was not loaded because "
            "python-dotenv is unavailable."
            if project_env.is_file()
            else "python-dotenv is unavailable; no .env file was loaded."
        )
        return Check(
            "env",
            "Environment file",
            "warn",
            detail,
            "Install the required packages with `uv sync` or `pip install -r requirements.txt`.",
        )
    project_env = PROJECT_ROOT / ".env"
    if project_env.is_file():
        path: Path | None = project_env
    else:
        found = find_dotenv()
        path = Path(found) if found else None
    if path is None:
        return Check(
            "env",
            "Environment file",
            "warn",
            "No .env file was found; environment variables may still provide settings.",
            "Copy `.env.example` to `.env` and keep real values out of chat and source control.",
        )
    return Check("env", "Environment file", "pass", f"Loaded .env from {_display_path(path)}.")


def _settings_check(context: _Context) -> Check:
    if context.settings_error:
        fix = (
            "Install required packages with `uv sync` or `pip install -r requirements.txt`."
            if "python-dotenv" in context.settings_error
            else "Correct the named setting in `.env` or the environment; doctor does not show its value."
        )
        return Check(
            "settings",
            "Settings",
            "fail",
            f"Phil could not load settings ({context.settings_error}).",
            fix,
        )
    warnings: list[str] = []
    fixes: list[str] = []
    if not context.settings.confirm_risky:
        warnings.append("CONFIRM_RISKY is off; risky actions will run without asking.")
        fixes.append("Set `CONFIRM_RISKY=true` unless you intentionally want no confirmations.")
    if context.settings.max_steps > 100:
        warnings.append("MAX_STEPS is unusually high.")
        fixes.append("Lower `MAX_STEPS` unless the longer task limit is intentional.")
    if warnings:
        return Check(
            "settings",
            "Settings",
            "warn",
            " ".join(warnings),
            " ".join(fixes),
        )
    return Check(
        "settings",
        "Settings",
        "pass",
        "Phil settings loaded; risky-action confirmations are enabled.",
    )


def _valid_api_key(settings: Settings) -> bool:
    key = settings.api_key.strip()
    return bool(key) and key.lower() not in _PLACEHOLDER_KEYS


def _api_key_check(context: _Context) -> Check:
    if _valid_api_key(context.settings):
        return Check("api_key", "API key", "pass", "API key is set and is not a placeholder.")
    if context.options.api:
        return Check(
            "api_key",
            "API key",
            "fail",
            "API key is missing or is a placeholder.",
            "Copy `.env.example` to `.env` and set API_KEY; it is required for `phil run` and `--api` only.",
        )
    return Check(
        "api_key",
        "API key",
        "warn",
        "API key is missing or is a placeholder; it is needed for `phil run`, "
        "not `phil screen` or `phil act`.",
        "Set API_KEY in `.env` only if you plan to use `phil run`.",
    )


def _model_config_check(context: _Context) -> Check:
    if context.settings_error:
        return Check(
            "model_config",
            "Model configuration",
            "skip",
            "skipped: Phil settings could not be loaded.",
        )
    valid_url = context.settings.api_base_url.lower().startswith(("http://", "https://"))
    model_set = bool(context.settings.model_name.strip())
    if model_set and valid_url:
        return Check(
            "model_config",
            "Model configuration",
            "pass",
            "Model name is set and API base URL uses HTTP or HTTPS.",
        )
    problems = []
    fixes = []
    if not model_set:
        problems.append("model name is not set")
        fixes.append("Set MODEL_NAME in `.env`.")
    if not valid_url:
        problems.append("API base URL must start with http:// or https://")
        fixes.append("Set API_BASE_URL to an HTTP or HTTPS endpoint.")
    return Check(
        "model_config",
        "Model configuration",
        "fail",
        "; ".join(problems) + ".",
        " ".join(fixes),
    )


def _model_error(exc: Exception) -> str:
    message = str(exc).lower()
    if "rejected your key" in message:
        return "The API rejected the key or its permissions."
    if "model or endpoint not found" in message:
        return "The configured model or endpoint was not found."
    if "rate limit" in message:
        return "The API rate limit was reached."
    if "did not answer" in message:
        return "The API timed out."
    if "could not reach the api" in message:
        return "Could not reach the API."
    if "rejected the request" in message:
        return "The API rejected the test request."
    return "The model API request failed."


def _api_call_check(context: _Context) -> Check:
    if not context.options.api:
        return Check("api_call", "Model API call", "skip", "skipped: --api was not requested.")
    if context.settings_error:
        return Check(
            "api_call",
            "Model API call",
            "skip",
            "skipped: Phil settings could not be loaded.",
        )
    if not _valid_api_key(context.settings):
        return Check("api_call", "Model API call", "skip", "skipped: API key is missing or invalid.")
    if context.openai_available is False:
        return Check(
            "api_call",
            "Model API call",
            "skip",
            "skipped: the openai package is not importable.",
        )
    if not context.settings.model_name.strip():
        return Check("api_call", "Model API call", "skip", "skipped: model name is not set.")
    if not context.settings.api_base_url.lower().startswith(("http://", "https://")):
        return Check("api_call", "Model API call", "skip", "skipped: API base URL is invalid.")

    try:
        from phil.model import ModelClient, ModelError, parse_json_object
    except ImportError:
        return Check(
            "api_call",
            "Model API call",
            "fail",
            "The model client package could not be imported.",
            "Run `uv sync` or `python -m pip install -r requirements.txt`, then retry.",
        )

    settings = dataclasses.replace(context.settings, request_timeout=30, max_retries=0)
    prompt = (
        'Reply with the JSON object {"status":"ok"} and no other text.'
        if settings.json_mode
        else "Reply with the single word: ok"
    )
    started = time.monotonic()
    try:
        reply = ModelClient(settings).complete(
            "This is a brief connectivity check. Follow the user's output format exactly.",
            prompt,
            max_completion_tokens=16,
        )
        if settings.json_mode:
            parsed = parse_json_object(reply)
            if parsed.get("status") != "ok":
                raise ValueError("The model reply did not match the test response.")
        elif reply.strip().casefold() != "ok":
            raise ValueError("The model reply did not match the test response.")
    except ModelError as exc:
        return Check(
            "api_call",
            "Model API call",
            "fail",
            _model_error(exc),
            "Check API_KEY, MODEL_NAME, API_BASE_URL, network access, and provider limits.",
        )
    except Exception as exc:
        reason = "The model returned an unexpected response."
        if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
            reason = "The API timed out."
        return Check(
            "api_call",
            "Model API call",
            "fail",
            reason,
            "Check API_KEY, MODEL_NAME, API_BASE_URL, network access, and provider limits.",
        )
    elapsed = time.monotonic() - started
    return Check(
        "api_call",
        "Model API call",
        "pass",
        f"Model API test succeeded in {elapsed:.1f}s.",
    )


async def _telegram_get_me(token: str) -> str | None:
    from telegram import Bot
    from telegram.request import HTTPXRequest

    request = HTTPXRequest(
        connect_timeout=10,
        read_timeout=10,
        write_timeout=10,
        pool_timeout=10,
    )
    bot = Bot(token=token, request=request)
    await bot.initialize()
    try:
        user = await bot.get_me()
        return user.username
    finally:
        await bot.shutdown()


def _telegram_check(context: _Context) -> Check:
    code_installed = (Path(__file__).with_name("telegram_bot.py")).is_file()
    token = context.settings.telegram_bot_token
    token_valid = bool(token and _TELEGRAM_TOKEN_RE.fullmatch(token))
    state_path = Path(context.settings.telegram_state_file).expanduser()
    details: list[str] = []
    warnings: list[str] = []
    fixes: list[str] = []
    state_failure: str | None = None
    api_failure = False
    if token is None:
        details.append("Telegram token is not configured (optional).")
    elif token_valid:
        details.append("Telegram token has a valid shape.")
    else:
        details.append("Telegram token is set but has an invalid shape.")
        warnings.append("token format is invalid")
        fixes.append("Check TELEGRAM_BOT_TOKEN in your local `.env` without sharing it.")

    paired_count = 0
    if not state_path.exists():
        details.append("pairing state file is missing; 0 accounts are paired.")
    else:
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            pairings = raw["pairings"]
            if not isinstance(pairings, list):
                raise ValueError("invalid pairings shape")
            paired_count = len(pairings)
            details.append(f"pairing state file exists; {paired_count} account(s) are paired.")
            if os.name == "nt":
                details.append("file permissions were not checked on Windows.")
            else:
                mode = stat.S_IMODE(state_path.stat().st_mode)
                details.append(f"pairing state file mode is {mode:04o}.")
                if mode & 0o077:
                    warnings.append("pairing state file is readable or writable by other users")
                    fixes.append(
                        "Restrict the Telegram pairing file to its owner (for example, "
                        "`chmod 600` on the configured state file)."
                    )
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            state_failure = _reason(exc)

    if context.options.api:
        if not token_valid:
            details.append("getMe was skipped because a valid Telegram token is not configured.")
            if token is not None:
                api_failure = True
        elif context.telegram_available is False:
            details.append("getMe was skipped because python-telegram-bot is not importable.")
        else:
            try:
                username = asyncio.run(
                    asyncio.wait_for(_telegram_get_me(token or ""), timeout=10)
                )
            except Exception:
                api_failure = True
                fixes.append("Check the local Telegram token and network access.")
            else:
                details.append(f"getMe succeeded for @{username or 'unknown'}.")
    elif code_installed:
        details.append("Telegram network access was not tested; use --api to test it.")

    if state_failure:
        return Check(
            "telegram",
            "Telegram",
            "fail",
            " ".join(details) + f" Pairing state could not be safely read ({state_failure}).",
            "Review or restore the Telegram pairing state file; doctor does not modify it.",
        )
    if api_failure:
        return Check(
            "telegram",
            "Telegram",
            "fail",
            " ".join(details) + " Telegram getMe failed, timed out, or the configured token is invalid.",
            " ".join(fixes) or "Check the local Telegram token and network access.",
        )
    if warnings:
        return Check(
            "telegram",
            "Telegram",
            "warn",
            " ".join(details),
            " ".join(fixes),
        )
    return Check("telegram", "Telegram", "pass", " ".join(details))


def _storage_check() -> Check:
    directory = Path.home() / ".phil"
    screen_file = directory / "last_screen.json"
    if not directory.exists():
        return Check(
            "storage",
            "Storage",
            "pass",
            "No ~/.phil directory exists; no state was read or created.",
        )
    if not directory.is_dir():
        return Check(
            "storage",
            "Storage",
            "fail",
            "~/.phil exists but is not a directory.",
            "Move the conflicting path aside and create a private ~/.phil directory.",
        )
    if os.name == "nt":
        detail = "Windows detected; permission checks were skipped."
        if screen_file.exists():
            detail += " last_screen.json exists; its contents were not read."
        return Check("storage", "Storage", "skip", detail)
    problems: list[str] = []
    fixes: list[str] = []
    directory_mode = stat.S_IMODE(directory.stat().st_mode)
    if directory_mode & 0o077:
        problems.append(f"~/.phil permissions are too open ({directory_mode:04o}).")
        fixes.append("Run `chmod 700 ~/.phil`.")
    if screen_file.exists():
        file_mode = stat.S_IMODE(screen_file.stat().st_mode)
        if file_mode & 0o077:
            problems.append(f"last_screen.json permissions are too open ({file_mode:04o}).")
            fixes.append("Run `chmod 600 ~/.phil/last_screen.json`.")
    if problems:
        return Check(
            "storage",
            "Storage",
            "warn",
            " ".join(problems) + " The file contents were not read.",
            " ".join(fixes),
        )
    detail = f"~/.phil permissions are {directory_mode:04o}."
    if screen_file.exists():
        detail += " last_screen.json permissions are private; its contents were not read."
    else:
        detail += " last_screen.json does not exist."
    return Check("storage", "Storage", "pass", detail)


def _skill_check() -> Check:
    path = Path(__file__).with_name("SKILL.md")
    try:
        path.read_text(encoding="utf-8")
    except OSError:
        return Check(
            "skill",
            "Agent Skill",
            "fail",
            "phil/SKILL.md is missing or unreadable.",
            "Reinstall Phil from the package or restore phil/SKILL.md.",
        )
    return Check("skill", "Agent Skill", "pass", "phil/SKILL.md is present and readable.")


def _git_check(context: _Context) -> Check:
    if shutil.which("git") is None:
        return Check("git_hygiene", "Git hygiene", "skip", "skipped: git is not installed.")
    state_folder = str(Path(context.settings.telegram_state_file).expanduser().parent)
    checks = {".env": ".env", state_folder: "Telegram state folder"}
    paths = list(checks)
    try:
        ignored = subprocess.run(
            ["git", "check-ignore", "--verbose", "--", *paths],
            cwd=Path.cwd(),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Check("git_hygiene", "Git hygiene", "skip", "skipped: git check timed out.")
    if ignored.returncode == 128 and "not a git repository" in ignored.stderr.lower():
        return Check(
            "git_hygiene",
            "Git hygiene",
            "skip",
            "skipped: current folder is not a git repository.",
        )
    if ignored.returncode not in {0, 1}:
        return Check(
            "git_hygiene",
            "Git hygiene",
            "fail",
            "git check-ignore failed.",
            "Check the repository's .gitignore and retry.",
        )
    ignored_paths = {
        line.rsplit("\t", maxsplit=1)[-1]
        for line in ignored.stdout.splitlines()
        if "\t" in line
    }
    missing = [checks[path] for path in paths if path not in ignored_paths]
    if missing:
        return Check(
            "git_hygiene",
            "Git hygiene",
            "warn",
            "Not ignored by git: " + ", ".join(missing) + ".",
            "Add `.env` and the Telegram state folder to `.gitignore`.",
        )
    return Check(
        "git_hygiene",
        "Git hygiene",
        "pass",
        "The .env file and Telegram state folder are ignored by git.",
    )


def _run_checks(context: _Context) -> list[Check]:
    checks: list[Check] = []
    checks.append(_guard("python", "Python", _python_check, fix="Install Python 3.10 or newer."))
    checks.append(_guard("install", "Install", _install_check))
    checks.append(_guard("packages", "Packages", lambda: _packages_check(context)))
    checks.append(_guard("adb", "ADB", lambda: _adb_check(context), fix=_adb_fix()))
    checks.append(_guard("devices", "Devices", lambda: _devices_check(context)))
    checks.append(_guard("phone_screen", "Phone screen", lambda: _phone_screen_check(context)))
    checks.append(_guard("backend", "Screen backend", lambda: _backend_check(context)))
    checks.append(_guard("env", "Environment file", _env_check))
    checks.append(_guard("settings", "Settings", lambda: _settings_check(context)))
    checks.append(_guard("api_key", "API key", lambda: _api_key_check(context)))
    checks.append(_guard("model_config", "Model configuration", lambda: _model_config_check(context)))
    checks.append(_guard("api_call", "Model API call", lambda: _api_call_check(context)))
    checks.append(_guard("telegram", "Telegram", lambda: _telegram_check(context)))
    checks.append(_guard("storage", "Storage", _storage_check))
    checks.append(_guard("skill", "Agent Skill", _skill_check))
    checks.append(_guard("git_hygiene", "Git hygiene", lambda: _git_check(context)))
    return checks


def _counts(checks: list[Check]) -> dict[str, int]:
    return {
        "passed": sum(check.status == "pass" for check in checks),
        "warnings": sum(check.status == "warn" for check in checks),
        "failures": sum(check.status == "fail" for check in checks),
        "skipped": sum(check.status == "skip" for check in checks),
    }


def _exit_code(checks: list[Check], strict: bool) -> int:
    if any(check.status == "fail" for check in checks):
        return 1
    if strict and any(check.status == "warn" for check in checks):
        return 1
    return 0


def _sanitize(
    value: str,
    context: _Context,
    *,
    report: bool = False,
) -> str:
    value = value.replace(str(Path.home()), "~")
    replacements: list[tuple[str, str]] = []
    if context.settings.api_key:
        replacements.append((context.settings.api_key, "[REDACTED]"))
    if context.settings.telegram_bot_token:
        replacements.append((context.settings.telegram_bot_token, "[REDACTED]"))
    for index, serial in enumerate(context.serials(), start=1):
        replacements.append(
            (serial, _serial_label(serial, index, report=report))
        )
        if report:
            replacements.append((_serial_label(serial, index), f"device-{index}"))
    for sensitive, replacement in sorted(replacements, key=lambda item: len(item[0]), reverse=True):
        if sensitive:
            value = value.replace(sensitive, replacement)
    return value


def _json_output(checks: list[Check], context: _Context, code: int) -> str:
    return json.dumps(
        {
            "phil_version": __version__,
            "ok": code == 0,
            "summary": _counts(checks),
            "checks": [
                {
                    **check.as_dict(),
                    "detail": _sanitize(check.detail, context),
                    "fix": _sanitize(check.fix, context),
                }
                for check in checks
            ],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _marker(check: Check, unicode_ok: bool) -> str:
    if not unicode_ok:
        return {
            "pass": "[OK]",
            "fail": "[FAIL]",
            "warn": "[WARN]",
            "skip": "[SKIP]",
        }[check.status]
    return {"pass": "✓", "fail": "✗", "warn": "!", "skip": "-"}[check.status]


def _human_output(checks: list[Check], context: _Context) -> str:
    encoding = getattr(sys.stdout, "encoding", None)
    try:
        if encoding:
            "✓".encode(encoding)
            can_encode_unicode = True
        else:
            can_encode_unicode = False
    except (LookupError, UnicodeEncodeError):
        can_encode_unicode = False
    unicode_ok = sys.stdout.isatty() and "NO_COLOR" not in os.environ and can_encode_unicode
    lines = ["Phil doctor", ""]
    for check in checks:
        detail = _sanitize(check.detail, context)
        lines.append(f"  {_marker(check, unicode_ok)} {detail}")
        if check.status in {"fail", "warn"} and check.fix:
            lines.append(f"      Fix: {_sanitize(check.fix, context)}")
    counts = _counts(checks)
    summary = []
    if counts["failures"]:
        summary.append(f"{counts['failures']} problem(s)")
    else:
        summary.append("No failures")
    if counts["warnings"]:
        summary.append(f"{counts['warnings']} warning(s)")
    if counts["skipped"]:
        summary.append(f"{counts['skipped']} skipped")
    lines.extend(["", "  " + ", ".join(summary)])
    return "\n".join(lines)


def _report_output(checks: list[Check], context: _Context) -> str:
    os_name = f"{platform.system()} {platform.release()}".strip()
    lines = [
        "# Phil doctor report",
        "",
        f"- Phil version: {__version__}",
        f"- Python version: {platform.python_version()}",
        f"- Operating system: {os_name}",
        f"- ADB version: {context.adb_version or 'unavailable'}",
        "",
        "| Check | Status | Detail | Fix |",
        "|---|---|---|---|",
    ]
    for check in checks:
        detail = _sanitize(check.detail, context, report=True).replace("|", "\\|")
        fix = _sanitize(check.fix, context, report=True).replace("|", "\\|")
        lines.append(f"| {check.id} | {check.status} | {detail} | {fix} |")
    lines.extend(["", "No API keys, tokens or personal data are included."])
    report = "\n".join(lines)
    secrets = [
        value
        for value in (context.settings.api_key, context.settings.telegram_bot_token)
        if value
    ]
    for secret in secrets:
        report = report.replace(secret, "[REDACTED]")
    for index, serial in enumerate(context.serials(), start=1):
        if serial:
            report = report.replace(serial, f"device-{index}")
    return report


def main(argv: list[str] | tuple[str, ...] | argparse.Namespace | None = None) -> int:
    """Run doctor and return 0 or 1."""
    if isinstance(argv, argparse.Namespace):
        args = argv
    else:
        args = build_parser().parse_args(argv)
    if args.json and args.report:
        build_parser().error("--json and --report are different output formats; choose one.")

    previous_logging_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        context = _context(args)
        checks = _run_checks(context)
        code = _exit_code(checks, args.strict)
        if args.json:
            print(_json_output(checks, context, code))
        elif args.report:
            print(_report_output(checks, context))
        else:
            print(_human_output(checks, context))
        return code
    except Exception:
        # Doctor is a diagnostic command; its top-level failure must not dump a traceback.
        check = Check(
            "doctor",
            "Doctor",
            "fail",
            "doctor could not run this check: an unexpected internal error occurred.",
            "Check the Phil installation and retry `phil doctor`.",
        )
        if args.json:
            print(
                json.dumps(
                    {
                        "phil_version": __version__,
                        "ok": False,
                        "summary": {"passed": 0, "warnings": 0, "failures": 1, "skipped": 0},
                        "checks": [check.as_dict()],
                    },
                    separators=(",", ":"),
                )
            )
        elif args.report:
            print(
                "# Phil doctor report\n\n"
                f"- Phil version: {__version__}\n"
                f"- Python version: {platform.python_version()}\n"
                f"- Operating system: {platform.system()} {platform.release()}\n"
                "- ADB version: unavailable\n\n"
                "| Check | Status | Detail | Fix |\n|---|---|---|---|\n"
                "| doctor | fail | Doctor encountered an internal error. | Check the Phil installation. |\n\n"
                "No API keys, tokens or personal data are included."
            )
        else:
            print("Phil doctor\n\n  [FAIL] doctor could not run: an unexpected internal error occurred.")
            print("      Fix: Check the Phil installation and retry `phil doctor`.")
        return 1
    finally:
        logging.disable(previous_logging_disable)
