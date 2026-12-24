# SPDX-License-Identifier: MIT
# Copyright (c) 2026 David Aluu
"""Drives the real Device class against a fake ``adb`` executable (plain-ADB backend)."""

import stat

import pytest
from PIL import Image

from phil.adb import (
    Device,
    DeviceError,
    KnownAppsError,
    list_devices,
    load_known_apps,
    normalize_app_name,
    resolve_app_name,
    resolve_known_app,
)
from phil.screen import ScreenTracker
from tests.helpers import sample_screen

FAKE_ADB = '''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
log = os.environ["FAKE_ADB_LOG"]
with open(log, "a") as handle:
    handle.write(" ".join(args) + "\\n")
if args[:1] == ["devices"]:
    print("* daemon started successfully")
    print("List of devices attached")
    for line in os.environ.get("FAKE_ADB_DEVICES", "ABC123\\tdevice").split(";"):
        print(line)
    sys.exit(0)
if "screencap" in args:
    sys.stdout.buffer.write(open(os.environ["FAKE_ADB_PNG"], "rb").read())
    sys.exit(0)
if "exec-out" in args:
    print(open(os.environ["FAKE_ADB_XML"]).read())
    print("UI hierchary dumped to: /dev/tty")
    sys.exit(0)
if "resolve-activity" in args:
    joined = " ".join(args)
    package = args[-1] if args else ""
    if package and package != "package" and "missing" not in package:
        print(f"{package}/{package.split('.')[-1].title()}Activity")
    sys.exit(0)
if "dumpsys" in args and "package" in args:
    package = args[-1] if args else ""
    if package and package != "package" and "missing" not in package:
        print(f"activity {package}/{package.split('.')[-1].title()}Activity")
    sys.exit(0)
if "pm" in args and "path" in args:
    package = args[-1] if args else ""
    if "missing" not in package:
        print(f"package:{package}")
    sys.exit(0)
if any(a.startswith("monkey") for a in args):
    print("** No activities found to run, monkey aborted." if "missing" in " ".join(args) else "Events injected: 1")
sys.exit(0)
'''


@pytest.fixture
def fake_adb(tmp_path, monkeypatch):
    script = tmp_path / "adb"
    script.write_text(FAKE_ADB)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    xml = tmp_path / "screen.xml"
    xml.write_text(sample_screen())
    log = tmp_path / "calls.log"
    png = tmp_path / "screen.png"
    image = Image.new("RGB", (4, 3), (10, 20, 30))
    with png.open("wb") as file:
        image.save(file, format="PNG")
    monkeypatch.setenv("FAKE_ADB_LOG", str(log))
    monkeypatch.setenv("FAKE_ADB_XML", str(xml))
    monkeypatch.setenv("FAKE_ADB_PNG", str(png))
    return str(script), log


def connected(adb_path):
    device = Device(adb_path=adb_path, prefer_uiautomator2=False)
    device.connect()
    return device


def test_list_devices_skips_daemon_noise(fake_adb):
    assert list_devices(fake_adb[0]) == [("ABC123", "device")]


def test_connect_selects_only_phone_and_reports_backend(fake_adb):
    device = connected(fake_adb[0])
    assert device.serial == "ABC123" and device.backend == "adb"


def test_device_display_size_reuses_uiautomator2_window_size(fake_adb):
    class FakeU2:
        def window_size(self):
            return (720, 1640)

    device = connected(fake_adb[0])
    device._u2 = FakeU2()
    assert device.display_size() == (720, 1640)


def test_dump_ui_extracts_clean_xml_that_the_tracker_can_read(fake_adb):
    xml = connected(fake_adb[0]).dump_ui()
    assert xml.startswith("<?xml") and xml.endswith("</hierarchy>")
    assert ScreenTracker().update(xml).element_count == 5


def test_screenshot_uses_adb_and_validates_png_header(fake_adb, monkeypatch, tmp_path):
    adb_path, log = fake_adb
    device = connected(adb_path)
    data = device.screenshot()
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert "exec-out screencap -p" in log.read_text()

    bad_png = tmp_path / "bad.png"
    bad_png.write_bytes(b"not a png")
    monkeypatch.setenv("FAKE_ADB_PNG", str(bad_png))
    with pytest.raises(DeviceError, match="corrupt"):
        device.screenshot()


def test_uiautomator_screenshot_failure_switches_to_adb(fake_adb):
    class BrokenScreenshot:
        def screenshot(self):
            raise RuntimeError("screenshot unavailable")

    device = connected(fake_adb[0])
    device._u2 = BrokenScreenshot()

    assert device.screenshot().startswith(b"\x89PNG\r\n\x1a\n")
    assert device.backend == "adb"


def test_gestures_become_adb_input_commands(fake_adb):
    adb_path, log = fake_adb
    device = connected(adb_path)
    device.tap(10, 20)
    device.swipe(1, 2, 3, 4, 250)
    device.long_press(5, 6, 700)
    device.press("back")
    device.statusbar("expand-settings")
    calls = log.read_text()
    assert "-s ABC123 shell input tap 10 20" in calls
    assert "shell input swipe 1 2 3 4 250" in calls
    assert "shell input swipe 5 6 5 6 700" in calls
    assert "shell input keyevent 4" in calls
    assert "shell cmd statusbar expand-settings" in calls


def test_type_text_escapes_spaces_and_rejects_unicode(fake_adb):
    adb_path, log = fake_adb
    device = connected(adb_path)
    device.type_text("hello world", clear=False)
    assert "input text hello%sworld" in log.read_text()
    device.type_text("a;b $(x)", clear=False)  # shell metacharacters must stay quoted
    assert "input text 'a;b%s$(x)'" in log.read_text()
    with pytest.raises(DeviceError):
        device.type_text("h\u00e9llo")
    with pytest.raises(DeviceError):
        device.type_text("line1\nline2")


def test_launch_app_validates_package_names(fake_adb):
    device = connected(fake_adb[0])
    device.launch_app("com.android.settings")
    for bad in ("settings", "com.x; rm -rf /", "com.x && reboot", ""):
        with pytest.raises(DeviceError):
            device.launch_app(bad)
    with pytest.raises(DeviceError):
        device.launch_app("com.missing.app")


def test_unsupported_key_and_command_are_rejected(fake_adb):
    device = connected(fake_adb[0])
    with pytest.raises(DeviceError):
        device.press("power")
    with pytest.raises(DeviceError):
        device.statusbar("shutdown")


def test_device_selection_errors(fake_adb, monkeypatch):
    adb_path, _ = fake_adb
    monkeypatch.setenv("FAKE_ADB_DEVICES", "AAA\tdevice;BBB\tdevice")
    with pytest.raises(DeviceError, match="Several phones"):
        Device(adb_path=adb_path, prefer_uiautomator2=False).connect()
    Device("BBB", adb_path=adb_path, prefer_uiautomator2=False).connect()
    monkeypatch.setenv("FAKE_ADB_DEVICES", "AAA\tunauthorized")
    with pytest.raises(DeviceError, match="unauthorized"):
        Device(adb_path=adb_path, prefer_uiautomator2=False).connect()
    monkeypatch.setenv("FAKE_ADB_DEVICES", "")
    with pytest.raises(DeviceError, match="No phone detected"):
        Device(adb_path=adb_path, prefer_uiautomator2=False).connect()


def test_app_resolver_single_normalized_match():
    lookup = {"WhatsApp": "com.whatsapp", "Facebook": "com.facebook.katana"}
    assert resolve_app_name(lookup, "whats app") == "com.whatsapp"
    assert resolve_app_name(lookup, "com.whatsapp") == "com.whatsapp"


def test_app_resolver_multiple_or_none_never_guesses():
    lookup = {"My App": "com.one", "My_App": "com.two"}
    assert resolve_app_name(lookup, "my app") is None
    assert resolve_app_name(lookup, "Unknown") is None
    normalized_collision = {"My App": "com.one", "my-app": "com.two"}
    assert normalize_app_name("My App") == "myapp"
    assert resolve_app_name(normalized_collision, "MY APP") is None


def test_known_app_table_nicknames_and_variants(tmp_path):
    path = tmp_path / "known.json"
    path.write_text(
        '{"apps":[{"name":"Instagram","nicknames":["IG"],"packages":["com.instagram.android","com.instagram.lite"]}]}',
        encoding="utf-8",
    )
    entries = load_known_apps(path)
    assert resolve_known_app(entries, "IG")["packages"] == [
        "com.instagram.android",
        "com.instagram.lite",
    ]
    assert resolve_known_app(entries, "Insta") is None


def test_known_app_bad_file_error_is_clear(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(KnownAppsError, match="not valid JSON"):
        load_known_apps(path)


def test_app_disk_cache_per_serial_and_refresh(fake_adb, tmp_path):
    adb_path, _ = fake_adb
    device = Device(
        adb_path=adb_path,
        prefer_uiautomator2=False,
        app_cache_dir=tmp_path,
        app_cache_days=7,
    )
    device._serial = "ABC123"
    device._installed_apps = {"WhatsApp": "com.whatsapp"}
    device._launcher_activities = {"com.whatsapp": "com.whatsapp/.Main"}
    device._save_app_cache()

    cached = Device(
        adb_path=adb_path,
        prefer_uiautomator2=False,
        app_cache_dir=tmp_path,
        app_cache_days=7,
    )
    cached._serial = "ABC123"
    assert cached._load_app_cache()
    assert cached.installed_app_lookup == {"WhatsApp": "com.whatsapp"}

    cached._serial = "OTHER"
    assert not cached._load_app_cache()


def test_deny_list_requires_exact_name_for_helper(fake_adb):
    adb_path, _ = fake_adb
    device = Device(
        adb_path=adb_path,
        prefer_uiautomator2=False,
        app_launch_deny_packages=("com.miui.contentcenter",),
    )
    device._installed_apps = {"Xiaomi Content Center": "com.miui.contentcenter"}
    assert device.resolve_app("Xiaomi Content Center") == "com.miui.contentcenter"
    assert device.resolve_app("Content") is None


def test_missing_adb_binary_has_helpful_message():
    with pytest.raises(DeviceError, match="platform-tools"):
        list_devices("/definitely/not/adb")
