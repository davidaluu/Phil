# SPDX-License-Identifier: MIT
# Copyright (c) 2026 David Aluu
import subprocess

from phil import emulator


def test_boot_existing_emulator_reuses_serial_without_launch(monkeypatch):
    launches = []
    monkeypatch.setattr(emulator, "_running_emulator", lambda _adb, _avd: "emulator-5554")
    monkeypatch.setattr(emulator, "_wait_for_boot", lambda _adb, _avd, _timeout: "emulator-5554")
    monkeypatch.setattr(
        emulator.subprocess,
        "Popen",
        lambda *args, **kwargs: launches.append((args, kwargs)),
    )

    serial, started, description = emulator.boot_emulator("adb", "Pixel_API_35", 180)

    assert serial == "emulator-5554"
    assert started is False
    assert "Reusing" in description
    assert launches == []


def test_new_emulator_launches_headless_with_serial_pinned(monkeypatch, tmp_path):
    emulator_file = tmp_path / "emulator"
    emulator_file.write_text("")
    emulator_file.chmod(0o755)
    launches = []
    launched = {"value": False}

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(emulator, "resolve_emulator_path", lambda _configured: str(emulator_file))
    monkeypatch.setattr(
        emulator,
        "_running_emulator",
        lambda _adb, _avd: "emulator-5556" if launched["value"] else None,
    )
    monkeypatch.setattr(emulator, "_list_avds", lambda _path: ["Pixel_API_35"])
    monkeypatch.setattr(emulator, "_wait_for_boot", lambda _adb, _avd, _timeout: "emulator-5556")

    def fake_popen(args, **kwargs):
        launched["value"] = True
        launches.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(emulator.subprocess, "Popen", fake_popen)

    serial, started, description = emulator.boot_emulator("/sdk/platform-tools/adb", "Pixel_API_35", 180)

    assert serial == "emulator-5556"
    assert started is True
    assert "headlessly" in description
    assert launches
    assert "-no-window" in launches[0]
    assert "-no-audio" in launches[0]
    assert "-no-boot-anim" in launches[0]
    assert "-no-snapshot-load" not in launches[0]


def test_boot_timeout_retries_once_with_cold_boot(monkeypatch, tmp_path):
    emulator_file = tmp_path / "emulator"
    emulator_file.write_text("")
    emulator_file.chmod(0o755)
    launches = []
    boot_results = iter(["emulator-5558"])
    launched = {"value": False}

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(emulator, "resolve_emulator_path", lambda _configured: str(emulator_file))
    monkeypatch.setattr(
        emulator,
        "_running_emulator",
        lambda _adb, _avd: "emulator-5558" if launched["value"] else None,
    )
    monkeypatch.setattr(emulator, "_list_avds", lambda _path: ["Pixel_API_35"])

    wait_count = {"count": 0}

    def fake_wait(_adb, _avd, _timeout):
        wait_count["count"] += 1
        return None if wait_count["count"] == 1 else next(boot_results)

    monkeypatch.setattr(emulator, "_wait_for_boot", fake_wait)
    monkeypatch.setattr(emulator, "kill_emulator", lambda _adb, serial: None)

    def fake_popen(args, **kwargs):
        launched["value"] = True
        launches.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(emulator.subprocess, "Popen", fake_popen)

    serial, started, description = emulator.boot_emulator("/sdk/platform-tools/adb", "Pixel_API_35", 30)

    assert serial == "emulator-5558"
    assert started is True
    assert "cold boot" in description
    assert len(launches) == 2
    assert "-no-snapshot-load" in launches[1]


def test_wake_uses_wakeup_not_power_and_dismisses_keyguard(monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="mWakefulness=Awake")

    monkeypatch.setattr(emulator.subprocess, "run", fake_run)

    emulator._wake("/sdk/platform-tools/adb", "emulator-5554")

    assert ["/sdk/platform-tools/adb", "-s", "emulator-5554", "shell", "input", "keyevent", "224"] in calls
    assert ["/sdk/platform-tools/adb", "-s", "emulator-5554", "shell", "wm", "dismiss-keyguard"] in calls
