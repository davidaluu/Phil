# SPDX-License-Identifier: MIT
# Copyright (c) 2026 David Aluu
import pytest

from phil.actions import Action, ActionError, ActionExecutor
from phil.screen import ScreenTracker
from phil.vision import Screenshot
from tests.helpers import APP, FakeDevice, hierarchy, node, sample_screen


def make_executor():
    tracker = ScreenTracker()
    tracker.update(sample_screen())
    device = FakeDevice()
    return ActionExecutor(device, tracker, sleep=lambda _s: None), device


def test_from_payload_parses_fields():
    action = Action.from_payload(
        {"action": "scroll_forward", "target": " list ", "amount": "0.5", "planStepDone": "true"}
    )
    assert action.name == "scroll_forward"
    assert action.target == "list"
    assert action.amount == 0.5
    assert action.plan_step_done is True


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "teleport"},
        {"action": "click"},
        {"action": "type", "target": "x"},
        {"action": "launch_app"},
        {"action": "click", "target": 5},
        {"action": "scroll_forward", "amount": "lots"},
    ],
)
def test_from_payload_rejects_invalid_actions(payload):
    with pytest.raises(ActionError):
        Action.from_payload(payload)


def test_from_payload_tolerates_dict_target():
    action = Action.from_payload({"action": "click", "target": {"id": "x:id/y", "text": "Y"}})
    assert action.target == "x:id/y"


def test_click_taps_center_of_target():
    executor, device = make_executor()
    result = executor.execute(Action(name="click", target=f"{APP}:id/send"))
    assert result.ok
    assert device.taps == [(990, 2300)]


def test_click_missing_element_fails_cleanly():
    executor, device = make_executor()
    result = executor.execute(Action(name="click", target="nope"))
    assert not result.ok and "not found" in result.detail
    assert device.taps == []


def test_type_focuses_then_types():
    executor, device = make_executor()
    result = executor.execute(Action(name="type", target=f"{APP}:id/entry", text="Hello"))
    assert result.ok
    assert device.taps == [(450, 2300)]
    assert device.typed == ["Hello"]


def test_scroll_forward_swipes_upward_and_backward_downward():
    executor, device = make_executor()
    executor.execute(Action(name="scroll_forward"))
    executor.execute(Action(name="scroll_backward"))
    (fx1, fy1, fx2, fy2), (bx1, by1, bx2, by2) = device.swipes
    assert fy1 > fy2        # finger moves up
    assert by1 < by2        # finger moves down
    assert fx1 == fx2 == bx1 == bx2 == 540


def test_global_and_statusbar_actions():
    executor, device = make_executor()
    executor.execute(Action(name="home"))
    executor.execute(Action(name="enter"))
    executor.execute(Action(name="notifications"))
    assert device.pressed == ["home", "enter"]
    assert device.statusbar_calls == ["expand-notifications"]


def test_launch_app_and_long_click():
    executor, device = make_executor()
    executor.execute(Action(name="launch_app", package="com.android.settings"))
    executor.execute(Action(name="long_click", target=f"{APP}:id/send"))
    assert device.launched == ["com.android.settings"]
    assert device.long_presses == [(990, 2300)]


def test_set_progress_taps_proportionally():
    executor, device = make_executor()
    executor.execute(Action(name="set_progress", target=f"{APP}:id/entry", value=0.5))
    assert device.taps == [(450, 2300)]


def _small_executor():
    tracker = ScreenTracker()
    tracker.update(
        hierarchy(node("android.widget.FrameLayout", bounds="[0,0][200,400]"))
    )
    device = FakeDevice()
    return ActionExecutor(device, tracker), device


def test_tap_xy_maps_sent_coordinates_to_real_pixels():
    executor, device = _small_executor()
    screenshot = Screenshot(
        b"jpeg",
        "image/jpeg",
        100,
        200,
        200,
        400,
        2,
        2,
    )

    result = executor.execute(Action(name="tap_xy", x=30, y=40), screenshot=screenshot)

    assert result.ok
    assert device.taps == [(60, 80)]


def test_tap_xy_rejects_missing_screenshot_and_out_of_bounds():
    executor, device = _small_executor()

    assert not executor.execute(Action(name="tap_xy", x=1, y=1)).ok
    screenshot = Screenshot(b"jpeg", "image/jpeg", 100, 200, 200, 400, 2, 2)
    result = executor.execute(Action(name="tap_xy", x=100, y=1), screenshot=screenshot)

    assert not result.ok and "outside" in result.detail
    assert device.taps == []


def test_launcher_guard_rejects_tap_xy():
    executor, device = make_executor()
    executor._tap_xy_block_on_launcher = True
    device.is_launcher_screen = lambda: True
    screenshot = Screenshot(b"jpeg", "image/jpeg", 100, 200, 200, 400, 2, 2)

    result = executor.execute(Action(name="tap_xy", x=10, y=10), screenshot=screenshot)

    assert not result.ok
    assert "launcher" in result.detail.lower()
    assert "launch_app" in result.detail
    assert device.taps == []


def test_launch_app_resolves_name_and_verifies_foreground():
    executor, device = make_executor()
    device.installed_app_lookup = {"WhatsApp": "com.whatsapp"}
    device.resolve_app = lambda name: "com.whatsapp" if name in {"WhatsApp", "whats app"} else None
    device.foreground_package = lambda: "com.whatsapp"

    result = executor.execute(Action(name="launch_app", package="WhatsApp"))

    assert result.ok
    assert device.launched == ["com.whatsapp"]


def test_launch_app_rejects_ambiguous_or_unknown_name():
    executor, device = make_executor()
    device.installed_app_lookup = {"App": "com.one", "App ": "com.two"}
    device.resolve_app = lambda _name: None

    result = executor.execute(Action(name="launch_app", package="App"))

    assert not result.ok
    assert "not uniquely" in result.detail
    assert device.launched == []


def test_launch_app_known_variant_fallback_after_verification_failure():
    executor, device = make_executor()
    device.resolve_known_app = lambda _name: {
        "name": "Instagram",
        "nicknames": ["IG"],
        "packages": ["com.instagram.android", "com.instagram.lite"],
    }
    device.is_package_installed = lambda package: True
    device.foreground = "com.instagram.android"

    def foreground():
        return device.foreground

    def launch(package):
        device.launched.append(package)
        if package == "com.instagram.android":
            device.foreground = "com.wrong.app"
        if package == "com.instagram.lite":
            device.foreground = package

    device.launch_app = launch
    device.foreground_package = foreground

    result = executor.execute(Action(name="launch_app", package="IG"))

    assert result.ok
    assert device.launched == ["com.instagram.android", "com.instagram.lite"]
    assert "known-app" in result.detail


def test_launch_app_verification_failure_uses_lookup_then_icon():
    executor, device = make_executor()
    device.resolve_known_app = lambda _name: None
    device.resolve_app = lambda name: "com.lookup.app" if name == "My App" else None
    device.refresh_installed_apps = lambda **_kwargs: None
    device.foreground_package = lambda: "com.wrong.app"
    device.pressed = []

    result = executor.execute(Action(name="launch_app", package="My App"))

    assert not result.ok
    assert "com.lookup.app" in device.launched


def test_tap_xy_rejects_screen_size_change():
    executor, device = make_executor()
    screenshot = Screenshot(b"jpeg", "image/jpeg", 100, 200, 200, 400, 2, 2)

    result = executor.execute(Action(name="tap_xy", x=10, y=10), screenshot=screenshot)

    assert not result.ok and "screen size changed" in result.detail
    assert device.taps == []
