# SPDX-License-Identifier: MIT
# Phil - Phone Human Interaction Layer
# Copyright (c) 2026 David Aluu
# Licensed under the MIT License. See the LICENSE file in the project root.
"""Private scheduled-task storage and launchd runner for Phil on macOS."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import plistlib
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator, Mapping, Any

from phil.adb import Device, DeviceError, list_devices
from phil.config import Settings
from phil.log import setup_logging
from phil.emulator import boot_emulator, resolve_adb_path, resolve_emulator_path
try:
    from telegram import Bot
except ImportError:
    Bot = None  # type: ignore[assignment]

STATE_DIR = Path.home() / ".phil"
TASKS_FILE = STATE_DIR / "scheduled_tasks.json"
REPORTS_FILE = STATE_DIR / "scheduled_reports.json"
CONFIRM_REQUEST_FILE = STATE_DIR / "scheduled_confirmation_request.json"
CONFIRM_ANSWER_FILE = STATE_DIR / "scheduled_confirmation_answer.json"
GLOBAL_LOCK_FILE = STATE_DIR / "phil-run.lock"
LAUNCH_AGENT_LABEL = "com.davidaluu.Phil.scheduled"
LAUNCH_AGENT_DIR = Path.home() / "Library" / "LaunchAgents"
LAUNCH_AGENT_FILE = LAUNCH_AGENT_DIR / f"{LAUNCH_AGENT_LABEL}.plist"
HEARTBEAT_FILE = STATE_DIR / "scheduled_heartbeat.json"
SCHEDULED_RUN_LIMIT_SECONDS = 600
logger = logging.getLogger("phil.scheduled")


class ScheduledRunTimeout(TimeoutError):
    pass

TIME_RE = re.compile(
    r"^\s*(\d{1,2})(?:\s*:\s*(\d{2}))?\s*(am|pm)?\s*$",
    re.IGNORECASE,
)


class ScheduleError(ValueError):
    pass


def _secure_directory() -> None:
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(STATE_DIR, 0o700)


def _atomic_write(path: Path, payload: Mapping[str, Any]) -> None:
    _secure_directory()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.stem}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary = Path(file.name)
            json.dump(payload, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.chmod(temporary, 0o600)
        temporary.replace(path)
        os.chmod(path, 0o600)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_tasks() -> list[dict[str, Any]]:
    try:
        raw = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        raise ScheduleError(f"Could not read scheduled tasks: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("tasks"), list):
        raise ScheduleError("Scheduled-task file is invalid.")
    return [task for task in raw["tasks"] if isinstance(task, dict)]


def save_tasks(tasks: list[dict[str, Any]]) -> None:
    _atomic_write(TASKS_FILE, {"version": 1, "tasks": tasks})


def format_time(raw: str) -> str:
    hour, minute = (int(part) for part in raw.split(":", 1))
    suffix = "AM" if hour < 12 else "PM"
    display_hour = hour % 12 or 12
    return f"{display_hour}:{minute:02d} {suffix}"


def parse_time(raw: str, now: datetime | None = None) -> tuple[datetime, str]:
    """Parse an AM/PM time. Missing AM/PM is reported by needing_ampm."""
    match = TIME_RE.match(raw)
    if not match:
        raise ScheduleError("Use a time such as 8am, 8:20am, or 8:50 PM.")
    hour = int(match.group(1))
    minute = int(match.group(2) or "0")
    ampm = (match.group(3) or "").lower()
    if hour < 1 or hour > 12 or minute < 0 or minute > 59:
        raise ScheduleError("Use a valid minute from :00 to :59 with AM or PM.")
    if not ampm:
        raise ScheduleError("AMPM_REQUIRED")
    if ampm == "pm" and hour != 12:
        hour += 12
    if ampm == "am" and hour == 12:
        hour = 0
    current = now or datetime.now().astimezone()
    scheduled = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if scheduled <= current:
        scheduled += timedelta(days=1)
    return scheduled, scheduled.strftime("%H:%M")


def parse_time_ampm(raw_time: str, ampm: str, now: datetime | None = None) -> tuple[datetime, str]:
    return parse_time(f"{raw_time}{ampm}", now)


def next_after(current: datetime, frequency: str) -> datetime | None:
    if frequency == "once":
        return None
    if frequency == "daily":
        return current + timedelta(days=1)
    if frequency.startswith("days:"):
        try:
            remaining = int(frequency.split(":", 1)[1])
        except ValueError:
            return None
        if remaining <= 1:
            return None
        return current + timedelta(days=1)
    return None


def add_task(task: str, first_run: datetime, last_run: datetime | None,
             frequency: str, device: str, avd: str | None = None) -> dict[str, Any]:
    task_id = secrets.token_hex(8)
    item = {
        "id": task_id,
        "task": task.strip(),
        "device": device,
        "avd": avd,
        "frequency": frequency,
        "time": first_run.strftime("%H:%M"),
        "first_run": first_run.isoformat(),
        "last_run": last_run.isoformat() if last_run is not None else None,
        "next_run": first_run.isoformat(),
        "created_at": datetime.now().astimezone().isoformat(),
        "runs": {},
        "status": "active",
    }
    tasks = load_tasks()
    tasks.append(item)
    save_tasks(tasks)
    return item


def list_summary() -> str:
    tasks = load_tasks()
    if not tasks:
        return "No scheduled tasks."
    lines = ["Scheduled tasks:"]
    for number, item in enumerate(tasks, 1):
        try:
            next_run = datetime.fromisoformat(str(item["next_run"]))
            next_text = next_run.strftime("%a %b %d, %I:%M %p")
        except (KeyError, TypeError, ValueError):
            next_text = "invalid time"
        device_text = str(item.get("device", "phone"))
        if "avd" in item:
            avd_name = item.get("avd")
        else:
            avd_name = os.environ.get("DEFAULT_AVD", "").strip() or None
        if avd_name:
            device_text += f" (AVD: {avd_name})"
        elif item.get("device") == "emulator":
            device_text += " (AVD: not saved)"
        lines.append(f"{number}. {item['task']} — {next_text} — {device_text}")
    return "\n".join(lines)


def delete_task(reference: str) -> str:
    tasks = load_tasks()
    words = str(reference).strip().split()
    if not words:
        raise ScheduleError("Usage: /schedule delete <number> [number ...] | all")
    if len(words) == 1 and words[0].lower() == "all":
        if not tasks:
            raise ScheduleError("No scheduled tasks.")
        count = len(tasks)
        save_tasks([])
        return f"Deleted all {count} scheduled tasks."
    numbers: list[int] = []
    for word in words:
        try:
            number = int(word)
        except ValueError:
            raise ScheduleError("Usage: /schedule delete <number> [number ...] | all")
        if number < 1 or number > len(tasks):
            raise ScheduleError("No scheduled task with that number.")
        if number not in numbers:
            numbers.append(number)
    removed: list[str] = []
    for number in sorted(numbers, reverse=True):
        removed.append(tasks.pop(number - 1)["task"])
    save_tasks(tasks)
    if len(numbers) == 1:
        number = numbers[0]
        return f"Deleted scheduled task {number}: {removed[0]}"
    return f"Deleted {len(numbers)} scheduled tasks."


@contextmanager
def run_process_lock() -> Iterator[bool]:
    """Acquire the global Phil run lock for the life of one task."""
    _secure_directory()
    try:
        file = open(GLOBAL_LOCK_FILE, "a+", encoding="utf-8")
    except OSError:
        yield True
        return
    try:
        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield True
    except BlockingIOError:
        yield False
    finally:
        try:
            fcntl.flock(file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        file.close()


def absolute_adb(settings: Settings) -> str:
    return resolve_adb_path(settings.adb_path)


def ensure_launchagent_from_settings(settings: Settings | None = None) -> bool:
    if settings is None:
        try:
            from phil.config import load_settings
            settings = load_settings(require_api_key=False)
        except Exception:
            return False
    if sys.platform != "darwin":
        return False

    project = Path(__file__).absolute().parent.parent
    python = project / ".venv" / "bin" / "python"
    if not python.is_file():
        return False
    adb = absolute_adb(settings)
    env_path = project / ".env"
    plist = {
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": [str(python), str(project / "main.py"), "--scheduled-run"],
        "WorkingDirectory": str(project),
        "RunAtLoad": True,
        "StartInterval": 60,
        "EnvironmentVariables": {
            "PATH": os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(Path.home()),
            "PHIL_PROJECT": str(project),
            "PHIL_ENV": str(env_path),
            "PHIL_ABSOLUTE_ADB": adb,
            "PYTHONUNBUFFERED": "1",
        },
        "StandardOutPath": str(STATE_DIR / "scheduled-launchd.log"),
        "StandardErrorPath": str(STATE_DIR / "scheduled-launchd.log"),
    }
    try:
        LAUNCH_AGENT_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        _secure_directory()
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=LAUNCH_AGENT_DIR, prefix=".Phil.", suffix=".plist", delete=False
        ) as file:
            temporary = Path(file.name)
            plistlib.dump(plist, file)
        os.chmod(temporary, 0o600)
        temporary.replace(LAUNCH_AGENT_FILE)
        uid = os.getuid()
        subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}", str(LAUNCH_AGENT_FILE)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        boot = subprocess.run(
            ["launchctl", "bootstrap", f"gui/{uid}", str(LAUNCH_AGENT_FILE)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if boot.returncode != 0:
            subprocess.run(
                ["launchctl", "load", "-w", str(LAUNCH_AGENT_FILE)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def enqueue_report(report: dict[str, Any]) -> None:
    reports: list[dict[str, Any]] = []
    try:
        raw = json.loads(REPORTS_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("reports"), list):
            reports = [item for item in raw["reports"] if isinstance(item, dict)]
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    reports.append(report)
    _atomic_write(REPORTS_FILE, {"reports": reports[-100:]})


def _pairings(settings: Settings) -> list[Any]:
    if not settings.telegram_bot_token:
        return []
    try:
        from phil.telegram_bot import PairingStore, TelegramStateError
        return PairingStore(settings.telegram_state_file, settings.telegram_pair_expiry_days).list()
    except Exception:
        return []


def report_text(report: Mapping[str, Any]) -> str:
    device = str(report.get("device", "phone"))
    avd = report.get("avd")
    if isinstance(avd, str) and avd.strip():
        device += f" (AVD: {avd.strip()})"
    text = (
        f"Scheduled task report\n"
        f"Task: {report.get('task', '')}\n"
        f"Time: {format_time(str(report.get('time', '12:00')))}\n"
        f"Device: {device}\n"
        f"Result: {report.get('status', 'failed')}\n"
        f"Why: {report.get('why', 'Unknown reason')}"
    )
    return text[:4096]


async def _send_reports_async(settings: Settings, reports: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if Bot is None or not settings.telegram_bot_token:
        return reports, []
    pairings = _pairings(settings)
    if not pairings:
        return reports, []
    sent: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    bot = Bot(token=settings.telegram_bot_token)
    for report in reports:
        delivered = False
        for pairing in pairings:
            try:
                await bot.send_message(chat_id=pairing.chat_id, text=report_text(report))
                delivered = True
            except Exception:
                pass
        (sent if delivered else remaining).append(report)
    return remaining, sent


def drain_reports(settings: Settings) -> None:
    try:
        raw = json.loads(REPORTS_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return
    if not isinstance(raw, dict) or not isinstance(raw.get("reports"), list):
        return
    reports = [item for item in raw["reports"] if isinstance(item, dict)]
    if not reports:
        return
    remaining, _ = asyncio.run(_send_reports_async(settings, reports))
    _atomic_write(REPORTS_FILE, {"reports": remaining})


def request_confirmation(task: str, timeout_seconds: float = 300.0) -> bool:
    """Use Telegram if its runtime is running; otherwise deny after a short notice."""
    _secure_directory()
    try:
        if CONFIRM_REQUEST_FILE.exists():
            try:
                existing = json.loads(CONFIRM_REQUEST_FILE.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                existing = None
            if isinstance(existing, dict) and existing.get("answered") is False:
                return False
    except OSError:
        pass
    request_id = secrets.token_hex(8)
    request = {
        "id": request_id,
        "task": task[:500],
        "created_at": datetime.now().astimezone().isoformat(),
        "answered": False,
    }
    _atomic_write(CONFIRM_REQUEST_FILE, request)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            raw = json.loads(CONFIRM_ANSWER_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("id") == request_id:
                allowed = raw.get("allowed") is True
                CONFIRM_ANSWER_FILE.unlink(missing_ok=True)
                CONFIRM_REQUEST_FILE.unlink(missing_ok=True)
                return allowed
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass
        time.sleep(0.25)
    CONFIRM_REQUEST_FILE.unlink(missing_ok=True)
    return False


def _find_emulator() -> str | None:
    return resolve_emulator_path(os.environ.get("EMULATOR_PATH", "").strip())


def available_avds() -> list[str]:
    emulator = _find_emulator()
    return _list_avds(emulator) if emulator else []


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
    return list(dict.fromkeys(
        line.strip() for line in result.stdout.splitlines()
        if line.strip() and all(ch.isalnum() or ch in "._-" for ch in line.strip())
    ))


def _running_emulator(adb: str, avd_name: str) -> str | None:
    try:
        devices = list_devices(adb)
    except DeviceError:
        return None
    for serial, state in devices:
        if state != "device" or not serial.startswith(("emulator-", "127.0.0.1:")):
            continue
        try:
            result = subprocess.run(
                [adb, "-s", serial, "emu", "avd", "name"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if result.returncode == 0 and names and names[0] == avd_name:
            return serial
    return None


def _wait_for_emulator(adb: str, avd_name: str, serial_hint: str | None = None) -> str | None:
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            devices = list_devices(adb, timeout=5)
        except DeviceError:
            devices = []
        for serial, state in devices:
            if state != "device" or (serial_hint and serial != serial_hint):
                continue
            try:
                avd = subprocess.run(
                    [adb, "-s", serial, "emu", "avd", "name"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                boot = subprocess.run(
                    [adb, "-s", serial, "shell", "getprop", "sys.boot_completed"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            avd_names = [line.strip() for line in avd.stdout.splitlines() if line.strip()]
            if (
                avd.returncode == 0
                and avd_names
                and avd_names[0] == avd_name
                and boot.returncode == 0
                and boot.stdout.strip() == "1"
            ):
                return serial
        time.sleep(1)
    return None


def _wait_for_device_ready(adb: str, serial: str, timeout_seconds: float = 60) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            devices = list_devices(adb, timeout=5)
        except DeviceError:
            devices = []
        if any(found == serial and state == "device" for found, state in devices):
            try:
                result = subprocess.run(
                    [adb, "-s", serial, "shell", "pm", "list", "packages", "-e"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if result.returncode == 0:
                    return True
            except (OSError, subprocess.TimeoutExpired):
                pass
        time.sleep(1)
    return False


def _wait_for_screen_read(device: Device, timeout_seconds: float = 120) -> tuple[bool, str]:
    from phil.screen import parse_hierarchy

    deadline = time.monotonic() + timeout_seconds
    last_error = "no screen read yet"
    while time.monotonic() < deadline:
        try:
            if device.backend == "adb":
                logger.info("Retrying uiautomator2 before the scheduled screen-read attempt.")
                device.retry_uiautomator2()
            xml = device.dump_ui()
            parse_hierarchy(xml)
            logger.info(
                "Scheduled run stage=screen-ready backend=%s",
                device.backend,
            )
            return True, "Screen read succeeded"
        except Exception as exc:  # noqa: BLE001 - third-party and XML read failures vary
            last_error = str(exc)
            logger.info("Waiting for a valid screen read: %s", last_error)
        time.sleep(1)
    return False, f"Emulator did not produce a valid screen read after {timeout_seconds:.0f}s: {last_error}"


def _start_emulator(adb: str, avd_name: str, boot_timeout: float = 180) -> tuple[Device | None, str | None, str]:
    emulator = _find_emulator()
    if emulator is None:
        return None, None, "The emulator executable was not found."
    serial, started, boot_desc = boot_emulator(adb, avd_name, boot_timeout)
    if serial is None:
        return None, None, boot_desc
    if not _wait_for_device_ready(adb, serial):
        if started:
            subprocess.run(
                [adb, "-s", serial, "emu", "kill"],
                capture_output=True,
                timeout=10,
                check=False,
            )
        return None, None, f"The emulator '{avd_name}' did not become ready."
    device = Device(
        serial,
        adb_path=adb,
        prefer_uiautomator2=True,
        known_apps_file="known_apps.json",
    )
    try:
        device.connect()
    except DeviceError as exc:
        if started:
            subprocess.run([adb, "-s", serial, "emu", "kill"], capture_output=True, timeout=10, check=False)
        return None, None, f"Could not connect to emulator '{avd_name}': {exc}"
    screen_ready, screen_error = _wait_for_screen_read(device)
    if not screen_ready:
        if started:
            subprocess.run([adb, "-s", serial, "emu", "kill"], capture_output=True, timeout=10, check=False)
        return None, None, screen_error
    return device, serial if started else None, boot_desc


def _resolve_avd(item: Mapping[str, Any], settings: Settings) -> tuple[str | None, str | None]:
    if "avd" in item:
        avd_name = item.get("avd")
        if isinstance(avd_name, str) and avd_name.strip():
            return avd_name.strip(), None
        return None, "No AVD was saved with this scheduled task."
    default_avd = settings.default_avd
    if isinstance(default_avd, str) and default_avd.strip():
        return default_avd.strip(), None
    return None, "This old scheduled task has no saved AVD. Set DEFAULT_AVD in .env."


def _phone_is_ready(adb: str) -> tuple[str | None, str | None]:
    try:
        devices = list_devices(adb)
    except DeviceError as exc:
        return None, str(exc)
    ready = [
        serial for serial, state in devices
        if state == "device" and not serial.startswith(("emulator-", "127.0.0.1:"))
    ]
    if not ready:
        return None, "No connected phone was found."
    serial = ready[0]
    device = Device(
        serial,
        adb_path=adb,
        prefer_uiautomator2=True,
        known_apps_file="known_apps.json",
    )
    try:
        device.connect()
        if not device.is_screen_unlocked():
            return None, "The phone is locked."
    except DeviceError as exc:
        return None, str(exc)
    return serial, None


def _advance_task(item: dict[str, Any], scheduled: datetime) -> None:
    frequency = str(item.get("frequency", "once"))
    if frequency == "once":
        item["status"] = "completed"
        item["next_run"] = None
        return
    last_raw = item.get("last_run")
    next_run = scheduled + timedelta(days=1)
    if frequency != "daily" and last_raw:
        try:
            last_run = datetime.fromisoformat(str(last_raw))
        except ValueError:
            last_run = None
        if last_run is not None and next_run > last_run:
            item["status"] = "completed"
            item["next_run"] = None
            return
    item["next_run"] = next_run.isoformat()


def _app_check(settings: Settings, device: Device, task: str) -> str | None:
    try:
        import json as json_module
        entries = json_module.loads(Path(settings.known_apps_file).read_text(encoding="utf-8"))
        apps = entries.get("apps", entries) if isinstance(entries, dict) else entries
    except (OSError, json.JSONDecodeError, AttributeError):
        return None
    if not isinstance(apps, list):
        return None
    task_words = task.casefold()
    if not task_words:
        return None
    try:
        device.refresh_installed_apps(force=True)
    except Exception:
        return None
    for entry in apps:
        if not isinstance(entry, dict):
            continue
        names = [str(entry.get("name") or ""), *[
            str(name) for name in entry.get("nicknames", [])
            if isinstance(name, str)
        ]]
        matched = False
        for name in names:
            name = name.strip().casefold()
            if len(name) < 3:
                continue
            if re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", task_words):
                matched = True
                break
        if not matched:
            continue
        packages = entry.get("packages", [])
        if isinstance(packages, str):
            packages = [packages]
        if not isinstance(packages, list):
            continue
        for package in packages:
            if isinstance(package, str) and device.is_package_installed(package):
                return None
        canonical = str(entry.get("name") or "that app")
        return f"The required app '{canonical}' is not installed."
    return None


def _downtime_since_last_run() -> timedelta:
    try:
        raw = json.loads(HEARTBEAT_FILE.read_text(encoding="utf-8"))
        previous = datetime.fromisoformat(str(raw.get("at")))
    except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError, ValueError):
        return timedelta(0)
    gap = datetime.now().astimezone() - previous.astimezone()
    return gap if gap.total_seconds() >= 0 else timedelta(0)


def _touch_scheduled_heartbeat() -> None:
    _atomic_write(HEARTBEAT_FILE, {"at": datetime.now().astimezone().isoformat()})


def run_due_tasks(settings: Settings) -> int:
    """launchd entry point: inspect due tasks, run at most once per scheduled time."""
    setup_logging(settings.log_level, settings.log_file, secrets=[settings.api_key, settings.telegram_bot_token or ""])
    logger.info("Scheduled run stage=start")
    drain_reports(settings)
    tasks: list[dict[str, Any]] = []
    changed = False
    adb = absolute_adb(settings)
    downtime = _downtime_since_last_run()
    started_emulator_serial: str | None = None
    current_item: dict[str, Any] | None = None
    current_run_key: str | None = None

    def timeout_handler(_signum: int, _frame: Any) -> None:
        raise ScheduledRunTimeout(
            f"Scheduled run exceeded {SCHEDULED_RUN_LIMIT_SECONDS // 60} minutes"
        )

    previous_alarm_handler = signal.signal(signal.SIGALRM, timeout_handler)
    signal.alarm(SCHEDULED_RUN_LIMIT_SECONDS)
    try:
        logger.info("Scheduled run stage=load-tasks")
        tasks = load_tasks()
        now = datetime.now().astimezone()
        for item in tasks:
            if item.get("status") != "active":
                continue
            next_raw = item.get("next_run")
            if not next_raw:
                continue
            try:
                scheduled = datetime.fromisoformat(str(next_raw)).astimezone()
            except (TypeError, ValueError):
                item["status"] = "completed"
                changed = True
                continue
            run_key = scheduled.isoformat()
            runs = item.setdefault("runs", {})
            if not isinstance(runs, dict):
                runs = {}
                item["runs"] = runs
            if now < scheduled:
                continue
            if run_key in runs and runs[run_key] != "deferred":
                continue
            current_item = item
            current_run_key = run_key
            logger.info("Scheduled run stage=due-task task=%r", str(item["task"])[:80])

            if downtime > timedelta(seconds=300) and (now - scheduled).total_seconds() > 300:
                runs[run_key] = "missed"
                enqueue_report({
                    "task": item["task"],
                    "time": item["time"],
                    "device": item["device"],
                    "status": "missed",
                    "why": "More than 5 minutes late after the Mac was asleep or off.",
                })
                _advance_task(item, scheduled)
                changed = True
                continue

            runs[run_key] = "running"
            changed = True

            from phil.model import ModelClient
            from phil.agent import Agent

            fallback = False
            why = ""
            started_emulator_serial = None
            device: Device | None = None
            try:
                if item["device"] == "phone":
                    logger.info("Scheduled run stage=phone-check")
                    serial, error = _phone_is_ready(adb)
                    if serial is None:
                        fallback = True
                        why = error or "The phone is unavailable."
                        logger.info("Scheduled run stage=start-emulator fallback")
                        avd_name, avd_error = _resolve_avd(item, settings)
                        if avd_error:
                            result_status = "failed"
                            result_why = f"{why} Emulator fallback failed: {avd_error}"
                            runs[run_key] = "failed"
                            enqueue_report({
                                "task": item["task"], "time": item["time"],
                                "device": "emulator", "avd": None,
                                "status": result_status, "why": result_why,
                            })
                            _advance_task(item, scheduled)
                            continue
                        device, started_emulator_serial, emulator_desc = _start_emulator(
                            adb, avd_name, settings.emulator_boot_timeout
                        )
                        if device is None:
                            result_status = "failed"
                            result_why = f"{why} Emulator fallback failed: {emulator_desc}"
                            runs[run_key] = "failed"
                            enqueue_report({
                                "task": item["task"],
                                "time": item["time"],
                                "device": "emulator",
                                "avd": avd_name,
                                "status": result_status,
                                "why": result_why,
                            })
                            _advance_task(item, scheduled)
                            continue
                    else:
                        device = Device(
                            serial,
                            adb_path=adb,
                            prefer_uiautomator2=settings.use_uiautomator2,
                            known_apps_file=settings.known_apps_file,
                            app_cache_dir=settings.app_cache_dir,
                            app_cache_days=settings.app_cache_days,
                            app_launch_deny_packages=settings.app_launch_deny_packages,
                        )
                        logger.info("Scheduled run stage=device-connect")
                        device.connect()
                else:
                    logger.info("Scheduled run stage=start-emulator")
                    avd_name, avd_error = _resolve_avd(item, settings)
                    if avd_error:
                        runs[run_key] = "failed"
                        enqueue_report({
                            "task": item["task"], "time": item["time"],
                            "device": "emulator", "avd": None,
                            "status": "failed", "why": avd_error,
                        })
                        _advance_task(item, scheduled)
                        continue
                    device, started_emulator_serial, emulator_desc = _start_emulator(
                        adb, avd_name, settings.emulator_boot_timeout
                    )
                    if device is None:
                        runs[run_key] = "failed"
                        enqueue_report({
                            "task": item["task"],
                            "time": item["time"],
                            "device": "emulator",
                            "avd": avd_name,
                            "status": "failed",
                            "why": emulator_desc,
                        })
                        _advance_task(item, scheduled)
                        continue

                logger.info("Scheduled run stage=app-check")
                app_error = _app_check(settings, device, item["task"])
                if app_error is not None:
                    runs[run_key] = "failed"
                    enqueue_report({
                        "task": item["task"],
                        "time": item["time"],
                        "device": "emulator" if item["device"] == "emulator" or fallback else "phone",
                        "avd": avd_name if item["device"] == "emulator" or fallback else None,
                        "status": "failed",
                        "why": app_error,
                    })
                    _advance_task(item, scheduled)
                    continue

                device_name = "emulator" if item["device"] == "emulator" or fallback else "phone"
                report_avd = avd_name if item["device"] == "emulator" or fallback else None
                result_status = "failed"
                result_why = "The Phil run could not complete."
                logger.info("Scheduled run stage=process-lock")
                with run_process_lock() as acquired:
                    if not acquired:
                        runs[run_key] = "deferred"
                        logger.info("Scheduled run stage=queued-busy")
                        continue
                    logger.info("Scheduled run stage=agent-run")
                    confirm = lambda _message: request_confirmation(item["task"])
                    agent = Agent(
                        device,
                        ModelClient(settings),
                        settings,
                        confirm=confirm,
                    )
                    try:
                        result = agent.run(
                            item["task"],
                            should_stop=lambda: False,
                            confirm=confirm,
                            confirm_action=lambda _message, _action, _password: request_confirmation(item["task"]),
                        )
                        result_status = "success" if result.success else "failed"
                        result_why = result.message or ("Completed" if result.success else "Unknown failure")
                        runs[run_key] = result_status
                    except Exception as exc:
                        result_status = "failed"
                        result_why = f"Unexpected error: {type(exc).__name__}: {exc}"
                        runs[run_key] = "failed"

                if fallback:
                    result_why = f"Phone unavailable ({why}); ran on emulator. {result_why}"
                logger.info("Scheduled run stage=report status=%s", result_status)
                enqueue_report({
                    "task": item["task"],
                    "time": item["time"],
                    "device": device_name,
                    "avd": report_avd,
                    "status": result_status,
                    "why": result_why[:500],
                })
                if result_status != "skipped":
                    _advance_task(item, scheduled)
            finally:
                if started_emulator_serial:
                    logger.info("Scheduled run stage=close-emulator serial=%s", started_emulator_serial)
                    subprocess.run(
                        [adb, "-s", started_emulator_serial, "emu", "kill"],
                        capture_output=True,
                        timeout=10,
                        check=False,
                    )
                    started_emulator_serial = None
        logger.info("Scheduled run stage=complete")
    except BaseException as exc:
        if isinstance(exc, ScheduledRunTimeout):
            failure = "Scheduled run timed out after 10 minutes"
        else:
            failure = f"Unexpected scheduled-run crash: {type(exc).__name__}: {exc}"
        logger.error("Scheduled run stage=crash error=%s", failure)
        if current_item is not None:
            if current_run_key:
                current_item.setdefault("runs", {})[current_run_key] = "failed"
            enqueue_report({
                "task": current_item["task"],
                "time": current_item["time"],
                "device": current_item["device"],
                "avd": current_item.get("avd"),
                "status": "failed",
                "why": failure,
            })
            if current_run_key:
                try:
                    _advance_task(current_item, datetime.fromisoformat(current_run_key))
                except ValueError:
                    pass
        if started_emulator_serial:
            subprocess.run(
                [adb, "-s", started_emulator_serial, "emu", "kill"],
                capture_output=True,
                timeout=10,
                check=False,
            )
        changed = True
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_alarm_handler)
        if changed:
            save_tasks(tasks)
        _touch_scheduled_heartbeat()
        drain_reports(settings)
    return 0
