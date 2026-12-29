# SPDX-License-Identifier: MIT
# Phil - Phone Human Interaction Layer
# Copyright (c) 2026 David Aluu
# Licensed under the MIT License. See the LICENSE file in the project root.
"""Phone access layer.

Phil reads the screen and performs gestures through one ``Device`` object.
Underneath, it prefers uiautomator2 (fast, supports any text) and silently
degrades to plain ``adb`` commands if uiautomator2 is missing or fails. The
two backends are never used at the same moment: the backend is chosen at
connect time and only switches (once, permanently) after a failure.
"""

from __future__ import annotations

import logging
import re
import shlex
import subprocess
import time
import json
import queue
import threading
from pathlib import Path
from datetime import datetime, timezone
import hashlib
from collections.abc import Callable, Sequence
from io import BytesIO
from typing import Any

logger = logging.getLogger(__name__)

KEYCODES: dict[str, int] = {"home": 3, "back": 4, "enter": 66, "recents": 187}
STATUSBAR_COMMANDS = frozenset({"expand-notifications", "expand-settings", "collapse"})

_KEYCODE_DEL = 67
_KEYCODE_MOVE_END = 123
_CLEAR_KEY_PRESSES = 60
_PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")
_COMMAND_TIMEOUT = 30.0
_DUMP_TIMEOUT = 25.0
_DUMP_ATTEMPTS = 3
_DUMP_RETRY_DELAY = 0.5
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_DEVICE_CALL_TIMEOUT = 10.0
_DEVICE_DUMP_TIMEOUT = 30.0
_UIAUTOMATOR2_START_TIMEOUT = 90.0


def _call_with_timeout(call: Callable[[], Any], timeout: float = _DEVICE_CALL_TIMEOUT) -> Any:
    result: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

    def invoke() -> None:
        try:
            result.put((True, call()))
        except BaseException as exc:
            result.put((False, exc))

    thread = threading.Thread(target=invoke, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError(f"Device call timed out after {timeout:.0f}s")
    ok, value = result.get_nowait()
    if not ok:
        raise value
    return value


class DeviceError(RuntimeError):
    """Raised when the phone cannot be reached or a command fails."""


def _loggable(args: Sequence[str]) -> str:
    """Return an ADB argument list as text, hiding anything the user typed."""
    joined = " ".join(args)
    if "input text" in joined:
        return "shell input text <redacted>"
    return joined


def _run_adb(adb_path: str, args: Sequence[str], timeout: float) -> str:
    """Run one adb command and return stdout, raising ``DeviceError`` on any failure."""
    logger.debug("adb %s", _loggable(args))
    try:
        completed = subprocess.run(
            [adb_path, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DeviceError(
            f"ADB executable '{adb_path}' was not found. Install Android platform-tools "
            "and make sure 'adb' is on your PATH (or set ADB_PATH in .env). "
            "Run `phil doctor` to check your setup."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise DeviceError(
            f"ADB command timed out after {timeout:.0f}s: adb {_loggable(args)}"
        ) from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise DeviceError(f"ADB command failed (adb {_loggable(args)}): {detail}")
    return completed.stdout


def list_devices(adb_path: str = "adb", timeout: float = 10.0) -> list[tuple[str, str]]:
    """Return ``(serial, state)`` pairs reported by ``adb devices``."""
    output = _run_adb(adb_path, ["devices"], timeout)
    devices: list[tuple[str, str]] = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("List of devices", "*")):
            continue
        parts = stripped.split()
        if len(parts) >= 2:
            devices.append((parts[0], parts[1]))
    return devices


def _extract_hierarchy(output: str) -> str | None:
    start = output.find("<?xml")
    if start == -1:
        start = output.find("<hierarchy")
    end = output.rfind("</hierarchy>")
    if start == -1 or end == -1:
        return None
    return output[start : end + len("</hierarchy>")]


def dump_screen(adb_path: str, serial: str | None, timeout: float = 10.0) -> str:
    """Read one accessibility hierarchy through the plain-ADB screen path."""
    prefix = ["-s", serial] if serial else []
    output = _run_adb(
        adb_path,
        [*prefix, "exec-out", "uiautomator", "dump", "/dev/tty"],
        timeout,
    )
    xml = _extract_hierarchy(output)
    if xml is None:
        raise DeviceError("ADB screen dump contained no hierarchy XML.")
    return xml


def normalize_app_name(name: str) -> str:
    """Normalize an app label for matching without changing package values."""
    return "".join(character for character in name.casefold() if character.isalnum())


def resolve_app_name(
    lookup: dict[str, str],
    requested: str,
) -> str | None:
    """Resolve only an exact display label or an explicit package name."""
    stripped = requested.strip()
    if not stripped:
        return None
    if stripped in lookup.values():
        return stripped
    normalized = normalize_app_name(stripped)
    if not normalized:
        return None
    matches = {
        package
        for label, package in lookup.items()
        if normalize_app_name(label) == normalized
    }
    return next(iter(matches)) if len(matches) == 1 else None


class KnownAppsError(ValueError):
    """Raised when an editable known-app table cannot be read safely."""


def load_known_apps(path: str | Path) -> list[dict[str, Any]]:
    """Load and lightly validate known_apps.json, returning tolerant normalized entries."""
    source = Path(path)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise KnownAppsError(f"Known apps file '{source}' does not exist.") from exc
    except json.JSONDecodeError as exc:
        raise KnownAppsError(f"Known apps file '{source}' is not valid JSON: {exc}") from exc
    entries = raw.get("apps", raw) if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        raise KnownAppsError(f"Known apps file '{source}' must contain a JSON list or an object with an 'apps' list.")

    result: list[dict[str, Any]] = []
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise KnownAppsError(f"Known apps entry {index} in '{source}' must be a JSON object.")
        name = str(entry.get("name") or entry.get("canonical") or "").strip()
        packages = entry.get("packages")
        if isinstance(packages, str):
            packages = [packages]
        nicknames = entry.get("nicknames", [])
        if not name:
            raise KnownAppsError(f"Known apps entry {index} in '{source}' has no canonical name.")
        if not isinstance(packages, list) or not packages:
            raise KnownAppsError(f"Known apps entry '{name}' in '{source}' has no package names.")
        if not isinstance(nicknames, list):
            nicknames = [str(nicknames)] if nicknames else []
        clean_packages = [str(package).strip() for package in packages if str(package).strip()]
        if not all(_PACKAGE_RE.fullmatch(package) for package in clean_packages):
            raise KnownAppsError(f"Known apps entry '{name}' in '{source}' has an invalid package name.")
        clean_nicknames = [str(nickname).strip() for nickname in nicknames if str(nickname).strip()]
        result.append({"name": name, "nicknames": clean_nicknames, "packages": clean_packages})
    return result


def resolve_known_app(entries: list[dict[str, Any]], requested: str) -> dict[str, Any] | None:
    """Resolve a canonical name or nickname with exact normalized matching only."""
    normalized = normalize_app_name(requested)
    if not normalized:
        return None
    matches: list[dict[str, Any]] = []
    for entry in entries:
        names = [entry["name"], *entry["nicknames"]]
        if any(normalize_app_name(name) == normalized for name in names):
            matches.append(entry)
    if len(matches) != 1:
        return None
    return matches[0]


class Device:
    """A connected Android phone."""

    def __init__(
        self,
        serial: str | None = None,
        *,
        adb_path: str = "adb",
        prefer_uiautomator2: bool = True,
        known_apps_file: str | Path = "known_apps.json",
        app_cache_dir: str | Path = ".phil/app-cache",
        app_cache_days: int = 7,
        app_launch_deny_packages: Sequence[str] = (),
    ) -> None:
        self._requested_serial = serial
        self._serial: str | None = None
        self._adb_path = adb_path
        self._prefer_u2 = prefer_uiautomator2
        self._u2: Any | None = None
        self._installed_apps: dict[str, str] = {}
        self._launcher_activities: dict[str, str] = {}
        self._known_apps_file = Path(known_apps_file)
        self._app_cache_dir = Path(app_cache_dir)
        self._app_cache_days = app_cache_days
        self._app_launch_deny_packages = frozenset(
            package.strip() for package in app_launch_deny_packages if package.strip()
        )

    # ------------------------------------------------------------------ setup

    @property
    def serial(self) -> str | None:
        """Serial of the connected phone (None before ``connect``)."""
        return self._serial

    @property
    def backend(self) -> str:
        """Name of the backend currently in use."""
        return "uiautomator2" if self._u2 is not None else "adb"

    def switch_serial(self, serial: str) -> None:
        """Switch this existing Device instance to another connected ADB serial."""
        self._requested_serial = serial
        self._u2 = None
        self._installed_apps = {}
        self._launcher_activities = {}
        self._serial = self._select_serial()
        logger.info("Using device %s", self._serial)
        if self._prefer_u2:
            self._connect_uiautomator2()
        else:
            logger.info("uiautomator2 is disabled; using plain ADB (slower screen reads).")
        logger.info("Screen backend: %s", self.backend)

    def connect(self) -> None:
        """Pick a phone and set up the best available backend.

        Raises:
            DeviceError: if ADB is missing or no usable phone is found.
        """
        self._serial = self._select_serial()
        logger.info("Using device %s", self._serial)
        if self._prefer_u2:
            self._connect_uiautomator2()
        else:
            logger.info("uiautomator2 is disabled; using plain ADB (slower screen reads).")
        logger.info("Screen backend: %s", self.backend)
        self.refresh_installed_apps()

    def _select_serial(self) -> str:
        devices = list_devices(self._adb_path)
        if self._requested_serial:
            for serial, state in devices:
                if serial == self._requested_serial:
                    if state != "device":
                        raise DeviceError(
                            f"Device {serial} is '{state}'. Unlock the phone and accept the "
                            "USB debugging prompt, then try again. "
                            "Run `phil doctor` to check your setup."
                        )
                    return serial
            raise DeviceError(
                f"Device {self._requested_serial} was not found. "
                "Run 'python main.py --list-devices' to see what is connected."
            )

        ready = [serial for serial, state in devices if state == "device"]
        if len(ready) == 1:
            return ready[0]
        if not ready:
            hint = ""
            if devices:
                states = ", ".join(f"{s} ({st})" for s, st in devices)
                hint = f" ADB sees: {states}. 'unauthorized' means you must accept the prompt on the phone."
            raise DeviceError(
                "No phone detected. Connect it with USB debugging enabled, then check "
                f"'adb devices'.{hint} Run `phil doctor` to check your setup."
            )
        raise DeviceError(
            f"Several phones are connected ({', '.join(ready)}). "
            "Choose one with --serial or DEVICE_SERIAL in .env."
        )

    def _connect_uiautomator2(self) -> None:
        try:
            import uiautomator2 as u2
        except ImportError:
            logger.warning(
                "uiautomator2 is not installed (pip install -r requirements.txt); "
                "falling back to plain ADB, which is slower. "
                "Run `phil doctor` to check your setup."
            )
            return
        last_error: Exception | None = None
        for attempt in (1, 2):
            try:
                handle = _call_with_timeout(
                    lambda: u2.connect(self._serial),
                    _UIAUTOMATOR2_START_TIMEOUT,
                )
                _ = _call_with_timeout(
                    lambda: getattr(handle, "info"),
                    _UIAUTOMATOR2_START_TIMEOUT,
                )
            except Exception as exc:  # noqa: BLE001 - uiautomator2 raises many unrelated types
                last_error = exc
                logger.warning(
                    "Could not start uiautomator2 (attempt %d/2): %s",
                    attempt,
                    exc,
                )
                if attempt == 1:
                    try:
                        self._stop_uiautomator2_on_device()
                    except DeviceError as stop_exc:
                        logger.warning("Could not stop uiautomator2 before startup retry: %s", stop_exc)
                    time.sleep(1)
                    continue
            else:
                self._u2 = handle
                return

        try:
            self._stop_uiautomator2_on_device()
        except DeviceError as stop_exc:
            logger.warning("Could not stop uiautomator2 before plain-ADB fallback: %s", stop_exc)
        logger.warning(
            "Could not start uiautomator2 after 2 attempts (%s); falling back to plain ADB, "
            "which is slower. Run `phil doctor` to check your setup.",
            last_error,
        )

    def retry_uiautomator2(self) -> bool:
        """Retry uiautomator2 startup after a failed or settling-device connection."""
        self._u2 = None
        try:
            self._stop_uiautomator2_on_device()
        except DeviceError as exc:
            logger.warning("Could not clean uiautomator2 server before retry: %s", exc)
        self._connect_uiautomator2()
        return self._u2 is not None

    def _via_u2(
        self,
        label: str,
        call: Callable[[Any], Any],
        *,
        timeout: float = _DEVICE_CALL_TIMEOUT,
        restart_on_failure: bool = True,
    ) -> tuple[bool, Any]:
        """Run ``call`` on uiautomator2 if it is active; optionally restart it once."""
        if self._u2 is None:
            if self._prefer_u2:
                self.retry_uiautomator2()
            if self._u2 is None:
                return False, None
        try:
            return True, _call_with_timeout(lambda: call(self._u2), timeout)
        except Exception as exc:  # noqa: BLE001 - uiautomator2 raises many unrelated types
            logger.warning(
                "uiautomator2 %s failed (%s)%s",
                label,
                exc,
                "; restarting service" if restart_on_failure else "; switching to plain ADB",
            )
            if restart_on_failure:
                try:
                    logger.info("Restarting uiautomator2 service after %s failure.", label)
                    reset = getattr(self._u2, "reset_uiautomator", None)
                    if callable(reset):
                        _call_with_timeout(reset, timeout)
                    else:
                        stop = getattr(self._u2, "stop_uiautomator", None)
                        start = getattr(self._u2, "start_uiautomator", None)
                        if callable(stop):
                            _call_with_timeout(stop, timeout)
                        if callable(start):
                            _call_with_timeout(start, timeout)
                        else:
                            raise RuntimeError("uiautomator2 has no service restart method")
                    return True, _call_with_timeout(lambda: call(self._u2), timeout)
                except Exception as retry_exc:  # noqa: BLE001 - uiautomator2 raises many unrelated types
                    logger.warning(
                        "uiautomator2 %s retry after restart failed (%s); switching to plain ADB.",
                        label,
                        retry_exc,
                    )
            try:
                stop = getattr(self._u2, "stop_uiautomator", None)
                if callable(stop):
                    _call_with_timeout(stop, timeout)
            except Exception as stop_exc:  # noqa: BLE001 - uiautomator2 raises many unrelated types
                logger.warning("Could not stop uiautomator2 before ADB fallback: %s", stop_exc)
            try:
                self._stop_uiautomator2_on_device()
            except DeviceError as stop_exc:
                logger.warning("Could not confirm uiautomator2 stopped before ADB fallback: %s", stop_exc)
            self._u2 = None
            return False, None

    def _adb(self, *args: str, timeout: float = _COMMAND_TIMEOUT) -> str:
        prefix = ["-s", self._serial] if self._serial else []
        return _run_adb(self._adb_path, [*prefix, *args], timeout)

    def _stop_uiautomator2_on_device(self) -> None:
        """Stop the device uiautomator2 server and verify it is no longer running."""
        for attempt in range(1, 4):
            for package in (
                "com.github.uiautomator",
                "com.github.uiautomator.test",
            ):
                try:
                    self._adb("shell", "am", "force-stop", package)
                except DeviceError as exc:
                    logger.warning(
                        "Could not force-stop %s (attempt %d/3): %s",
                        package,
                        attempt,
                        exc,
                    )
            time.sleep(0.5)
            try:
                processes = self._adb("shell", "ps", "-A")
            except DeviceError as exc:
                logger.warning("Could not confirm uiautomator2 stopped: %s", exc)
                continue
            lowered = processes.casefold()
            running = [
                marker
                for marker in (
                    "com.github.uiautomator",
                    "atx-agent",
                )
                if marker in lowered
            ]
            if not running:
                logger.info("Confirmed uiautomator2 server process is gone.")
                return
            logger.info(
                "uiautomator2 server is still running (attempt %d/3): %s",
                attempt,
                ", ".join(running),
            )
        raise DeviceError("uiautomator2 server process is still running after 3 stop attempts")

    # ---------------------------------------------------------------- sensing

    def dump_ui(self) -> str:
        """Return the current accessibility hierarchy as XML.

        Raises:
            DeviceError: if the screen cannot be read.
        """
        ok, xml = self._via_u2(
            "dump",
            lambda d: d.dump_hierarchy(),
            timeout=_DEVICE_DUMP_TIMEOUT,
            restart_on_failure=True,
        )
        if ok and isinstance(xml, str) and xml.strip():
            return xml
        return self._dump_via_adb()

    def display_size(self) -> tuple[int, int] | None:
        """Return the connected device's current window/display size.

        This prefers uiautomator2's live window size and is used by screen
        consumers before falling back to ADB commands.
        """
        if self._u2 is not None:
            try:
                window_size = getattr(self._u2, "window_size", None)
                if callable(window_size):
                    size = _call_with_timeout(window_size, _DEVICE_CALL_TIMEOUT)
                    if isinstance(size, (tuple, list)) and len(size) == 2:
                        width, height = int(size[0]), int(size[1])
                        if width > 0 and height > 0:
                            return width, height
                info = getattr(self._u2, "info", None)
                if callable(info):
                    info = _call_with_timeout(info, _DEVICE_CALL_TIMEOUT)
                if isinstance(info, dict):
                    width = int(info.get("displayWidth", 0))
                    height = int(info.get("displayHeight", 0))
                    if width > 0 and height > 0:
                        return width, height
            except (AttributeError, TypeError, ValueError, RuntimeError):
                pass
        return None

    def screenshot(self) -> bytes:
        """Return the current display as PNG bytes, switching to ADB on uiautomator2 failure."""
        def capture_u2(device: Any) -> bytes:
            image = device.screenshot()
            if isinstance(image, bytes):
                data = image
            else:
                output = BytesIO()
                image.save(output, format="PNG")
                data = output.getvalue()
            if not data.startswith(_PNG_SIGNATURE):
                raise DeviceError("uiautomator2 returned corrupt screenshot data.")
            return data

        ok, data = self._via_u2("screenshot", capture_u2)
        if ok:
            return data

        return self.screenshot_via_adb()

    @property
    def installed_app_names(self) -> tuple[str, ...]:
        """Session-cached launchable app display labels."""
        return tuple(sorted(self._installed_apps, key=str.casefold))

    @property
    def installed_app_lookup(self) -> dict[str, str]:
        """Copy of the session-cached display-label to package lookup."""
        return dict(self._installed_apps)

    def resolve_app(self, requested: str) -> str | None:
        resolved = resolve_app_name(self._installed_apps, requested)
        if resolved in self._app_launch_deny_packages:
            normalized = normalize_app_name(requested)
            exact_label = any(
                normalize_app_name(label) == normalized
                and package == resolved
                for label, package in self._installed_apps.items()
            )
            if not exact_label:
                return None
        return resolved

    def resolve_known_app(self, requested: str) -> dict[str, Any] | None:
        try:
            entries = load_known_apps(self._known_apps_file)
        except KnownAppsError as exc:
            logger.error("%s", exc)
            return None
        return resolve_known_app(entries, requested)

    def is_package_installed(self, package: str) -> bool:
        """Check one package through pm; variants that are absent are skipped quickly."""
        if not _PACKAGE_RE.fullmatch(package):
            return False
        try:
            output = self._adb("shell", "pm", "path", package)
        except DeviceError:
            return False
        return "package:" in output

    def launchable_apps(self) -> dict[str, str]:
        """Return launchable display labels and packages for CLI/list output."""
        return dict(self._installed_apps)

    def launcher_activity(self, package: str) -> str | None:
        """Resolve and return a real MAIN/LAUNCHER component, or None."""
        if package in self._launcher_activities:
            return self._launcher_activities[package]
        if not _PACKAGE_RE.fullmatch(package):
            return None
        try:
            output = self._adb(
                "shell",
                "cmd",
                "package",
                "resolve-activity",
                "--brief",
                "-a",
                "android.intent.action.MAIN",
                "-c",
                "android.intent.category.LAUNCHER",
                package,
            )
        except DeviceError:
            output = ""
        match = re.search(
            r"([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]*)+)/([A-Za-z0-9_.$]+)",
            output,
        )
        if not match:
            try:
                output = self._adb("shell", "dumpsys", "package", package)
            except DeviceError:
                return None
            match = re.search(
                r"([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]*)+)/([A-Za-z0-9_.$]+).*?"
                r"(?:MAIN|LAUNCHER)",
                output,
                re.DOTALL,
            )
        if match:
            component = f"{match.group(1)}"
            activity = match.group(2)
            resolved = f"{component}/{activity}"
            self._launcher_activities[package] = resolved
            return resolved
        return None

    def _app_cache_path(self) -> Path:
        digest = hashlib.sha256((self._serial or "unknown").encode("utf-8")).hexdigest()[:16]
        return self._app_cache_dir / f"{digest}.json"

    def _load_app_cache(self) -> bool:
        path = self._app_cache_path()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return False
        if not isinstance(raw, dict) or raw.get("serial") != self._serial:
            return False
        try:
            built_at = datetime.fromisoformat(str(raw["built_at"]))
        except (KeyError, TypeError, ValueError):
            return False
        age = datetime.now(timezone.utc) - built_at
        if age.total_seconds() < 0 or age.total_seconds() > self._app_cache_days * 86400:
            return False
        apps = raw.get("apps")
        if not isinstance(apps, list) or not apps:
            return False
        lookup: dict[str, str] = {}
        activities: dict[str, str] = {}
        for app in apps:
            if not isinstance(app, dict):
                continue
            label = str(app.get("label") or "").strip()
            package = str(app.get("package") or "").strip()
            activity = str(app.get("activity") or "").strip()
            if label and _PACKAGE_RE.fullmatch(package):
                lookup[label] = package
                if activity:
                    activities[package] = activity
        self._installed_apps = lookup
        self._launcher_activities = activities
        logger.info("Loaded %d launchable apps from disk cache %s.", len(lookup), path)
        return bool(lookup)

    def _save_app_cache(self) -> None:
        if not self._installed_apps:
            return
        path = self._app_cache_path()
        apps = [
            {
                "label": label,
                "package": package,
                "activity": self._launcher_activities.get(package, ""),
            }
            for label, package in sorted(self._installed_apps.items())
        ]
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(
                    {"serial": self._serial, "built_at": datetime.now(timezone.utc).isoformat(), "apps": apps},
                    ensure_ascii=False,
                    indent=2,
                ) + "\n",
                encoding="utf-8",
            )
            temporary.chmod(0o600)
            temporary.replace(path)
        except OSError as exc:
            logger.warning("Could not write app cache %s: %s", path, exc)

    def refresh_installed_apps(self, *, force: bool = False) -> None:
        """Build the launchable-app lookup once per connection, preferring uiautomator2."""
        if not force and self._load_app_cache():
            return
        if self._u2 is not None:
            try:
                packages: list[str] = []
                app_list = getattr(self._u2, "app_list", None)
                if callable(app_list):
                    result = _call_with_timeout(lambda: app_list("user"), _DEVICE_CALL_TIMEOUT)
                    if isinstance(result, dict):
                        packages = [str(package) for package in result]
                    elif isinstance(result, (list, tuple, set)):
                        packages = [str(package) for package in result]
                if not packages:
                    result = _call_with_timeout(app_list, _DEVICE_CALL_TIMEOUT) if callable(app_list) else None
                    if isinstance(result, dict):
                        packages = [str(package) for package in result]
                    elif isinstance(result, (list, tuple, set)):
                        packages = [str(package) for package in result]
                lookup: dict[str, str] = {}
                app_info = getattr(self._u2, "app_info", None)
                for package in packages:
                    activity = self.launcher_activity(package)
                    if not activity:
                        continue
                    label = ""
                    if callable(app_info):
                        try:
                            info = _call_with_timeout(lambda: app_info(package), _DEVICE_CALL_TIMEOUT)
                            if isinstance(info, dict):
                                label = str(info.get("name") or info.get("label") or "")
                        except Exception:  # noqa: BLE001
                            pass
                    lookup[label.strip() or package.rsplit(".", 1)[-1].replace("_", " ").title()] = package
                if lookup:
                    self._installed_apps = lookup
                    self._save_app_cache()
                    logger.info("Resolved %d launchable apps through uiautomator2.", len(lookup))
                    return
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not enumerate apps with uiautomator2: %s", exc)

        packages: list[str] = []
        for pm_args in (
            ("shell", "pm", "list", "packages", "-3"),
            ("shell", "pm", "list", "packages", "-e"),
        ):
            try:
                output = self._adb(*pm_args)
            except DeviceError:
                continue
            for line in output.splitlines():
                if line.startswith("package:"):
                    package = line.split(":", 1)[1].strip()
                    if package:
                        packages.append(package)
        lookup: dict[str, str] = {}
        for package in sorted(set(packages)):
            activity = self.launcher_activity(package)
            if not activity:
                continue
            label = package.rsplit(".", 1)[-1].replace("_", " ").title()
            output = self._adb("shell", "dumpsys", "package", package)
            label_match = re.search(r"application-label(?:-[^:]+)?='([^']+)'", output)
            if label_match:
                label = label_match.group(1)
            lookup[label] = package
        self._installed_apps = lookup
        self._save_app_cache()
        logger.info("Resolved %d launchable-app candidates through ADB.", len(lookup))

    def foreground_package(self) -> str:
        """Return the foreground app package using uiautomator2 or ADB."""
        if self._u2 is not None:
            try:
                app_current = getattr(self._u2, "app_current", None)
                if callable(app_current):
                    current = _call_with_timeout(app_current, _DEVICE_CALL_TIMEOUT)
                    if isinstance(current, dict):
                        package = str(current.get("package") or "")
                        if package:
                            return package
            except Exception:  # noqa: BLE001
                pass
        try:
            output = self._adb(
                "shell", "dumpsys", "window", "windows",
            )
        except DeviceError:
            return ""
        match = re.search(r"mCurrentFocus=.*?\b([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)/", output)
        if match:
            return match.group(1)
        match = re.search(r"mResumedActivity:.*?\b([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)/", output)
        return match.group(1) if match else ""

    def default_home_package(self) -> str:
        """Query Android for the package of the default launcher/home activity."""
        try:
            output = self._adb(
                "shell",
                "cmd",
                "package",
                "resolve-activity",
                "--brief",
                "-a",
                "android.intent.action.MAIN",
                "-c",
                "android.intent.category.HOME",
            )
        except DeviceError:
            return ""
        for line in output.splitlines():
            match = re.search(r"([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)/", line)
            if match:
                return match.group(1)
        return ""

    def is_launcher_screen(self) -> bool:
        """Return true only when the foreground package matches the default home activity."""
        foreground = self.foreground_package()
        home = self.default_home_package()
        return bool(foreground and home and foreground == home)

    def is_screen_unlocked(self) -> bool:
        """Return whether the Android keyguard is unlocked and the screen is awake."""
        try:
            output = self._adb(
                "shell",
                "dumpsys",
                "window",
            )
        except DeviceError:
            return False
        lower = output.casefold()
        lock_indicators = (
            "mshowinglockscreen=true",
            "mdreaminglockscreen=true",
            "minputrestricted=true",
            "isstatusbarkeyguard=true",
        )
        if any(indicator in lower.replace(" ", "") for indicator in lock_indicators):
            return False
        compact = lower.replace(" ", "")
        if "mscreenonfully=false" in compact or "mawake=false" in compact:
            return False
        return True

    def screenshot_via_adb(self) -> bytes:
        """Capture a PNG directly from ADB, without using the optional screen backend."""
        args = ["exec-out", "screencap", "-p"]
        prefix = ["-s", self._serial] if self._serial else []
        logger.debug("adb %s", " ".join([*prefix, *args]))
        try:
            completed = subprocess.run(
                [self._adb_path, *prefix, *args],
                capture_output=True,
                timeout=_COMMAND_TIMEOUT,
                check=False,
            )
        except FileNotFoundError as exc:
            raise DeviceError(
                f"ADB executable '{self._adb_path}' was not found. Install Android platform-tools "
                "and make sure 'adb' is on your PATH (or set ADB_PATH in .env). "
                "Run `phil doctor` to check your setup."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise DeviceError("ADB screenshot command timed out.") from exc
        if completed.returncode != 0:
            detail = completed.stderr.decode("utf-8", errors="replace").strip()
            raise DeviceError(f"ADB screenshot command failed: {detail}")
        if not completed.stdout.startswith(_PNG_SIGNATURE):
            raise DeviceError("ADB returned corrupt screenshot data.")
        return completed.stdout

    def _dump_via_adb(self) -> str:
        self._stop_uiautomator2_on_device()
        last_error = "no output"
        for attempt in range(1, _DUMP_ATTEMPTS + 1):
            try:
                output = self._adb(
                    "exec-out", "uiautomator", "dump", "/dev/tty", timeout=_DUMP_TIMEOUT
                )
            except DeviceError as exc:
                last_error = str(exc)
            else:
                xml = _extract_hierarchy(output)
                if xml is not None:
                    return xml
                last_error = output.strip()[:200] or "empty output"
            if attempt < _DUMP_ATTEMPTS:
                time.sleep(_DUMP_RETRY_DELAY)
        raise DeviceError(
            f"Could not read the screen with 'uiautomator dump' after {_DUMP_ATTEMPTS} "
            f"attempts: {last_error}"
        )

    # -------------------------------------------------------------- actuating

    def tap(self, x: int, y: int) -> None:
        """Tap at pixel coordinates."""
        x, y = int(x), int(y)
        ok, _ = self._via_u2("tap", lambda d: d.click(x, y))
        if not ok:
            self._adb("shell", f"input tap {x} {y}")

    def long_press(self, x: int, y: int, duration_ms: int = 800) -> None:
        """Press and hold at pixel coordinates."""
        x, y = int(x), int(y)
        ok, _ = self._via_u2(
            "long press", lambda d: d.long_click(x, y, duration=duration_ms / 1000)
        )
        if not ok:
            self._adb("shell", f"input swipe {x} {y} {x} {y} {int(duration_ms)}")

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        """Swipe between two pixel coordinates."""
        x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)
        ok, _ = self._via_u2(
            "swipe", lambda d: d.swipe(x1, y1, x2, y2, duration=duration_ms / 1000)
        )
        if not ok:
            self._adb("shell", f"input swipe {x1} {y1} {x2} {y2} {int(duration_ms)}")

    def press(self, key: str) -> None:
        """Press a hardware/navigation key: home, back, enter or recents."""
        code = KEYCODES.get(key)
        if code is None:
            raise DeviceError(f"Unsupported key '{key}'. Supported: {', '.join(KEYCODES)}.")
        ok, _ = self._via_u2(f"press {key}", lambda d: d.press(code))
        if not ok:
            self._adb("shell", f"input keyevent {code}")

    def open_url(self, url: str) -> None:
        """Open one URL through Android's VIEW intent."""
        command = (
            "am start -a android.intent.action.VIEW "
            f"-d {shlex.quote(url)}"
        )
        self._adb("shell", command)

    def type_text(self, text: str, clear: bool = True) -> None:
        """Type into the focused field, replacing its content when ``clear`` is true.

        Plain-ADB typing supports ASCII without newlines only; uiautomator2 supports any text.
        """
        ok, _ = self._via_u2("type", lambda d: d.send_keys(text, clear=clear))
        if ok:
            return
        if not text.isascii() or "\n" in text or "\r" in text:
            raise DeviceError(
                "The plain-ADB fallback can only type ASCII text without line breaks. "
                "Install uiautomator2 (pip install -r requirements.txt) for full text support."
            )
        if clear:
            presses = " ".join([str(_KEYCODE_DEL)] * _CLEAR_KEY_PRESSES)
            self._adb("shell", f"input keyevent {_KEYCODE_MOVE_END} {presses}")
        escaped = text.replace(" ", "%s")
        self._adb("shell", f"input text {shlex.quote(escaped)}")

    def launch_app(self, package: str) -> None:
        """Start a package through its resolved MAIN/LAUNCHER activity."""
        if not _PACKAGE_RE.match(package):
            raise DeviceError(f"'{package}' is not a valid Android package name.")
        activity = self.launcher_activity(package)
        if not activity:
            raise DeviceError(f"Could not launch '{package}': no MAIN/LAUNCHER activity was found.")
        command = f"am start -n {activity}"
        logger.debug(
            "App launch: package=%s launcher_activity=%s exact_command=%s",
            package,
            activity,
            command,
        )
        output = self._adb("shell", "am", "start", "-n", activity)
        if "Error" in output or "does not exist" in output:
            raise DeviceError(f"Could not launch '{activity}': {output.strip()}")

    def statusbar(self, command: str) -> None:
        """Open or close the notification shade / quick settings."""
        if command not in STATUSBAR_COMMANDS:
            raise DeviceError(f"Unsupported status bar command '{command}'.")
        self._adb("shell", f"cmd statusbar {command}")
