# SPDX-License-Identifier: MIT
# Phil - Phone Human Interaction Layer
# Copyright (c) 2026 David Aluu
"""Android emulator startup and boot helpers."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Iterable

from phil.adb import DeviceError, list_devices


def resolve_adb_path(configured: str = "") -> str:
    configured = configured.strip()
    candidates: list[Path] = []
    if configured:
        candidate = Path(configured).expanduser()
        candidates.append(candidate if candidate.is_absolute() else Path(candidate))
    shutil_adb = shutil.which("adb")
    if shutil_adb:
        candidates.append(Path(shutil_adb))
    for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        sdk = os.environ.get(name, "").strip()
        if sdk:
            candidates.append(Path(sdk).expanduser() / "platform-tools" / "adb")
    candidates.append(Path.home() / "Library" / "Android" / "sdk" / "platform-tools" / "adb")
    for candidate in candidates:
        if candidate.is_file() or (candidate.parent != Path(".") and shutil.which(str(candidate))):
            return str(candidate.absolute())
    return configured or "adb"


def resolve_emulator_path(configured: str = "") -> str | None:
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured).expanduser())
    for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        sdk = os.environ.get(name, "").strip()
        if sdk:
            candidates.append(Path(sdk).expanduser() / "emulator" / "emulator")
    shutil_emulator = shutil.which("emulator")
    if shutil_emulator:
        candidates.append(Path(shutil_emulator))
    candidates.append(Path.home() / "Library" / "Android" / "sdk" / "emulator" / "emulator")
    candidates.append(Path("/opt/homebrew/share/android-commandlinetools/emulator/emulator"))
    candidates.append(Path("/usr/local/share/android-commandlinetools/emulator/emulator"))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate.absolute())
    return None


def _running_emulator(adb: str, avd_name: str) -> str | None:
    try:
        devices = list_devices(adb, timeout=5)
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
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if result.returncode == 0 and names and names[0] == avd_name:
            return serial
    return None


def _hidden_emulator(avd_name: str) -> bool:
    try:
        result = subprocess.run(
            ["ps", "-ax", "-o", "args="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    for line in result.stdout.splitlines():
        parts = line.strip().split()
        if not parts or not (parts[0] == "emulator" or parts[0].endswith("/emulator")):
            continue
        if "-no-window" not in parts:
            continue
        try:
            avd = parts[parts.index("-avd") + 1]
        except (ValueError, IndexError):
            continue
        if avd == avd_name:
            return True
    return False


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


def _awake(adb: str, serial: str) -> bool:
    try:
        result = subprocess.run(
            [adb, "-s", serial, "shell", "dumpsys", "power"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    output = result.stdout.casefold()
    return (
        "mWakefulness=Awake".casefold() in output
        or "mWakefulness=2".casefold() in output
        or ("mscreenon=true" in output.replace(" ", "") and "mawake=true" in output.replace(" ", ""))
    )


def _wake(adb: str, serial: str) -> None:
    for args in (
        ["shell", "input", "keyevent", "224"],
        ["shell", "wm", "dismiss-keyguard"],
    ):
        try:
            subprocess.run(
                [adb, "-s", serial, *args],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass


def _wait_for_boot(adb: str, avd_name: str, timeout: float) -> str | None:
    deadline = time.monotonic() + timeout
    last_wake = 0.0
    while time.monotonic() < deadline:
        serial = _running_emulator(adb, avd_name)
        if serial:
            try:
                boot = subprocess.run(
                    [adb, "-s", serial, "shell", "getprop", "sys.boot_completed"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if boot.returncode == 0 and boot.stdout.strip() == "1":
                    if not _awake(adb, serial):
                        _wake(adb, serial)
                        if not _awake(adb, serial):
                            time.sleep(1)
                            continue
                    return serial
            except (OSError, subprocess.TimeoutExpired):
                pass
        if time.monotonic() - last_wake >= 10:
            serial = _running_emulator(adb, avd_name)
            if serial:
                _wake(adb, serial)
            last_wake = time.monotonic()
        time.sleep(1)
    return None


def kill_emulator(adb: str, serial: str) -> None:
    try:
        subprocess.run(
            [adb, "-s", serial, "emu", "kill"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def boot_emulator(
    adb: str,
    avd_name: str,
    timeout: float = 180,
    *,
    headless: bool = True,
) -> tuple[str | None, bool, str]:
    emulator = resolve_emulator_path(os.environ.get("EMULATOR_PATH", "").strip())
    if emulator is None:
        return None, False, "The emulator executable was not found."
    existing = _running_emulator(adb, avd_name)
    if existing and not headless and _hidden_emulator(avd_name):
        kill_emulator(adb, existing)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if _running_emulator(adb, avd_name) is None:
                existing = None
                break
            time.sleep(0.2)
        if existing:
            return None, False, f"The hidden emulator '{avd_name}' did not finish shutting down."
    if existing:
        if not _wait_for_boot(adb, avd_name, timeout):
            return None, False, f"The running emulator '{avd_name}' did not finish booting."
        serial = _running_emulator(adb, avd_name)
        return serial, False, f"Reusing already-running emulator '{avd_name}' ({existing})."

    avds = _list_avds(emulator)
    if avd_name not in avds:
        return None, False, f"AVD '{avd_name}' was not found."

    log_path = Path.home() / ".phil" / "emulator.log"
    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with log_path.open("ab", buffering=0) as log:
            subprocess.Popen(
                [
                    emulator, "-avd", avd_name,
                    *(["-no-window"] if headless else []),
                    "-no-audio", "-no-boot-anim",
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError as exc:
        return None, False, f"Could not start emulator '{avd_name}': {exc}"

    serial = _wait_for_boot(adb, avd_name, timeout)
    if serial:
        mode = "headlessly" if headless else "with a visible window"
        return serial, True, f"Booted emulator '{avd_name}' {mode} ({serial})."

    serial = _running_emulator(adb, avd_name)
    if serial:
        kill_emulator(adb, serial)

    try:
        with log_path.open("ab", buffering=0) as log:
            subprocess.Popen(
                [
                    emulator, "-avd", avd_name,
                    *(["-no-window"] if headless else []),
                    "-no-audio", "-no-boot-anim", "-no-snapshot-load",
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError as exc:
        return None, False, f"Cold boot could not start emulator '{avd_name}': {exc}"

    serial = _wait_for_boot(adb, avd_name, timeout)
    if serial:
        mode = "headlessly" if headless else "with a visible window"
        return serial, True, f"Booted emulator '{avd_name}' {mode} with cold boot ({serial})."
    serial = _running_emulator(adb, avd_name)
    if serial:
        kill_emulator(adb, serial)
    return None, False, (
        f"Emulator '{avd_name}' timed out after {timeout:.0f}s and failed a cold-boot retry."
    )
