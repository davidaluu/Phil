# SPDX-License-Identifier: MIT
# Copyright (c) 2026 David Aluu
import io

from threading import Event

import pytest
from PIL import Image

from phil.agent import Agent, RunStatus, settle_adaptive, tap_xy_fallback_allowed
from phil.config import Settings
from phil.adb import DeviceError
from phil.model import (
    ModelError,
    ModelImageUnsupportedError,
    ModelStreamResult,
    PlanStreamingUnsupportedError,
)
from tests.helpers import APP, FakeDevice, FakeModel, hierarchy, node, sample_screen

SEND = f"{APP}:id/send"


def make_agent(responses, *, confirm=None, screens=None, **overrides):
    settings = Settings(api_key="k", confirm_risky=confirm is not None, **overrides)
    device = FakeDevice(screens)
    model = FakeModel(responses)
    agent = Agent(device, model, settings, confirm=confirm, sleep=lambda _s: None)
    return agent, device, model


def test_completes_when_last_plan_step_is_done():
    agent, device, model = make_agent(
        [
            {"plan": ["Tap send"], "success_criteria": ["Message is visibly sent"]},
            {"action": "click", "target": SEND, "planStepDone": True},
            {"status": "satisfied", "evidence": ["Sent message is visible"], "remaining_requirements": [], "reason": "The message is visibly sent."},
        ],
        screens=[sample_screen(), hierarchy(node("android.widget.TextView", text="Sent"))],
    )
    result = agent.run("send it")
    assert result.status is RunStatus.COMPLETED and result.steps == 1
    assert device.taps == [(990, 2300)]
    assert "\u2192 1. Tap send" in model.prompts[1]
    assert "Current Step (1/1): Tap send" in model.prompts[1]
    assert "Current UI Tree (full \u2014 first step)" in model.prompts[1]


def test_done_action_ends_the_run():
    agent, device, _ = make_agent(
        [
            {"plan": ["Look"], "success_criteria": ["The requested view is visible"]},
            {"action": "done", "summary": "All good"},
            {"status": "satisfied", "evidence": ["Requested view is visible"], "remaining_requirements": [], "reason": "Verified"},
        ]
    )
    result = agent.run("look around")
    assert result.success and "Verified" in result.message and device.taps == []


def test_unusable_plan_falls_back_to_goal():
    agent, _, model = make_agent(
        [
            {"plan": "not a list"},
            {"action": "done", "summary": "ok"},
            {"status": "satisfied", "evidence": ["Goal state visible"], "remaining_requirements": [], "reason": "Verified"},
        ]
    )
    assert agent.run("do the thing").success
    assert "Current Step (1/1): do the thing" in model.prompts[1]


def test_unchanged_click_is_treated_as_completed():
    click = {"action": "click", "target": SEND}
    agent, device, _ = make_agent([{"plan": ["x"]}] + [click] * 10, stuck_threshold=2)
    result = agent.run("goal")
    assert result.status is RunStatus.STUCK
    assert len(device.taps) == 1


def test_unchanged_toggle_click_is_not_repeated_and_advances_plan():
    toggle_screen = hierarchy(
        node(
            "android.widget.Switch",
            rid=f"{APP}:id/dark_mode_toggle",
            text="Dark mode",
            clickable=True,
            bounds="[100,100][300,200]",
        )
    )
    click_toggle = {"action": "click", "target": "dark_mode_toggle"}
    agent, device, model = make_agent(
        [
            {"plan": ["Turn on dark mode", "Continue"]},
            click_toggle,
            click_toggle,
            {"action": "wait"},
        ],
        screens=[toggle_screen],
        max_steps=3,
    )

    result = agent.run("turn on dark mode")

    assert result.status is RunStatus.MAX_STEPS
    assert device.taps == [(200, 150)]


def test_model_reported_stuck_is_returned():
    agent, _, _ = make_agent([{"plan": ["x"]}, {"action": "stuck", "reason": "blocked"}])
    result = agent.run("goal")
    assert result.status is RunStatus.STUCK and result.message == "blocked"


def test_step_limit():
    agent, _, _ = make_agent([{"plan": ["x"]}, {"action": "wait"}, {"action": "wait"}], max_steps=2)
    assert agent.run("goal").status is RunStatus.MAX_STEPS


def test_fatal_model_error_fails_immediately():
    agent, _, _ = make_agent(
        [{"plan": ["x"]}, ModelError("bad key", fatal=True)]
    )
    result = agent.run("goal")
    assert result.status is RunStatus.FAILED and "bad key" in result.message


def test_fatal_planner_error_fails():
    agent, _, _ = make_agent([ModelError("no such model", fatal=True)])
    result = agent.run("goal")
    assert result.status is RunStatus.FAILED and result.steps == 0


def test_repeated_failures_give_up():
    bad = {"action": "click", "target": "missing"}
    agent, _, _ = make_agent([{"plan": ["x"]}] + [bad] * 10, stuck_threshold=50)
    result = agent.run("goal")
    assert result.status is RunStatus.FAILED and "not found" in result.message


def test_invalid_actions_are_retried_then_recover():
    agent, _, model = make_agent(
        [
            {"plan": ["x"]},
            {"action": "teleport"},
            {"action": "done", "summary": "ok"},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "Verified"},
        ]
    )
    assert agent.run("goal").success
    assert "invalid reply" in model.prompts[2]


def test_risky_click_needs_approval_and_decline_aborts():
    asked = []
    agent, device, _ = make_agent(
        [{"plan": ["x"]}, {"action": "click", "target": SEND}],
        confirm=lambda message: asked.append(message) or False,
    )
    result = agent.run("goal")
    assert result.status is RunStatus.ABORTED
    assert device.taps == [] and "send" in asked[0]


def test_risky_click_runs_when_approved():
    agent, device, _ = make_agent(
        [
            {"plan": ["x"]},
            {"action": "click", "target": SEND, "planStepDone": True},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "Verified"},
        ],
        confirm=lambda _m: True,
        screens=[sample_screen(extra="Before"), sample_screen(extra="Sent")],
    )
    assert agent.run("goal").success and len(device.taps) == 1


def test_confirm_action_then_proceed_without_second_prompt():
    asked = []
    agent, device, model = make_agent(
        [
            {"plan": ["x"]},
            {"action": "confirm", "summary": "Send the message?"},
            {"action": "click", "target": SEND, "planStepDone": True},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "Verified"},
        ],
        confirm=lambda message: asked.append(message) or True,
        screens=[sample_screen(), sample_screen(), hierarchy(node("android.widget.TextView", text="Sent"))],
    )
    assert agent.run("goal").success
    assert len(asked) == 1 and "Send the message?" in asked[0]
    assert "The user has confirmed. Proceed with the final steps." in model.prompts[2]
    assert len(device.taps) == 1


def test_yes_mode_auto_approves_everything():
    agent, device, _ = make_agent(
        [
            {"plan": ["x"]},
            {"action": "confirm", "summary": "ok?"},
            {"action": "click", "target": SEND, "planStepDone": True},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "Verified"},
        ],
        screens=[sample_screen(), sample_screen(), hierarchy(node("android.widget.TextView", text="Sent"))],
    )
    assert agent.run("goal").success and len(device.taps) == 1


def test_confirm_callback_required_when_enabled():
    with pytest.raises(ValueError):
        Agent(FakeDevice(), FakeModel([]), Settings(api_key="k", confirm_risky=True))


def test_empty_goal_is_rejected():
    agent, _, _ = make_agent([])
    with pytest.raises(ValueError):
        agent.run("   ")


def test_vision_disabled_takes_no_screenshots_or_sends_images():
    agent, device, model = make_agent(
        [
            {"plan": ["Look"]},
            {"action": "done", "summary": "ok"},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "Verified"},
        ]
    )

    assert agent.run("look").success
    assert device.screenshot_calls == 0
    assert model.images[0] is None
    assert model.images[1] is None
    assert model.images[2] is None
    assert all("OPTIONAL SCREENSHOTS" not in prompt for prompt in model.system_prompts)


def test_missing_pillow_disables_enabled_vision_without_breaking_startup(monkeypatch, caplog):
    monkeypatch.setattr("phil.agent.pillow_available", lambda: False)
    agent, device, model = make_agent(
        [
            {"plan": ["Look"]},
            {"action": "done", "summary": "ok"},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "Verified"},
        ],
        vision_enabled=True,
    )

    assert agent.run("look").success
    assert "Pillow is not installed" in caplog.text
    assert device.screenshot_calls == 0
    assert model.images == [None, None, None]


def test_empty_tree_triggers_image_with_full_tree():
    empty_screen = "<?xml version='1.0'?><hierarchy rotation='0'></hierarchy>"
    agent, device, model = make_agent(
        [
            {"plan": ["Look"]},
            {"action": "done", "summary": "ok"},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "Verified"},
        ],
        screens=[empty_screen],
        vision_enabled=True,
    )

    assert agent.run("look").success
    assert device.screenshot_calls == 2
    assert model.images[1] and "Current UI Tree (full)" in model.prompts[1]
    assert "(no elements detected)" in model.prompts[1]


def test_image_request_replaces_a_normal_diff_with_the_full_tree():
    agent, device, model = make_agent(
        [
            {"plan": ["Wait"]},
            {"action": "wait"},
            {"action": "take_screenshot"},
            {"action": "done", "summary": "ok"},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "Verified"},
        ],
        screens=[
            hierarchy(node("android.widget.TextView", rid="com.example:id/label", text="First")),
            hierarchy(node("android.widget.TextView", rid="com.example:id/label", text="Second")),
        ],
        vision_enabled=True,
        vision_min_elements=0,
    )

    assert agent.run("wait").success
    assert device.screenshot_calls == 2
    assert "UI Changes since last action" in model.prompts[2]
    assert "Current UI Tree (full)" in model.prompts[3]
    assert "UI Changes since last action" not in model.prompts[3]
    assert model.images[3]


def test_blank_screenshot_is_not_sent():
    output = io.BytesIO()
    Image.new("RGB", (40, 30), (0, 0, 0)).save(output, format="PNG")
    empty_screen = "<?xml version='1.0'?><hierarchy rotation='0'></hierarchy>"
    agent, device, model = make_agent(
        [
            {"plan": ["Look"]},
            {"action": "done", "summary": "ok"},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "Verified"},
        ],
        screens=[empty_screen],
        vision_enabled=True,
    )
    device.screenshots = [output.getvalue()]

    assert agent.run("look").success
    assert device.screenshot_calls == 2
    assert model.images[0] is None
    assert model.images[1] is None
    assert model.images[2]


def test_failure_streak_triggers_vision_before_repeat_stuck_threshold():
    bad = {"action": "click", "target": "missing"}
    agent, device, model = make_agent(
        [
            {"plan": ["Try"]},
            bad,
            bad,
            {"action": "done", "summary": "ok"},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "Verified"},
        ],
        vision_enabled=True,
        vision_min_elements=0,
        vision_failure_streak=2,
        stuck_threshold=1,
    )

    assert agent.run("try").success
    assert device.screenshot_calls == 2
    assert model.images[3]


def test_model_image_rejection_disables_vision_and_retries_text_only():
    agent, device, model = make_agent(
        [
            {"plan": ["Look"]},
            ModelImageUnsupportedError("unsupported"),
            {"action": "done", "summary": "ok"},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "Verified"},
        ],
        screens=["<?xml version='1.0'?><hierarchy rotation='0'></hierarchy>"],
        vision_enabled=True,
        vision_model_name="vision-model",
    )

    assert agent.run("look").success
    assert device.screenshot_calls == 1
    assert model.images[1] and model.images[2] is None
    assert model.models[1] == "vision-model"


def test_take_screenshot_works_and_respects_per_run_cap():
    agent, device, model = make_agent(
        [
            {"plan": ["Look"]},
            {"action": "take_screenshot"},
            {"action": "take_screenshot"},
            {"action": "done", "summary": "ok"},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "Verified"},
        ],
        vision_enabled=True,
        vision_min_elements=0,
        vision_max_per_run=1,
    )

    assert agent.run("look").success
    assert device.screenshot_calls == 1
    assert model.images[0] is None and model.images[1] is None
    assert model.images[2] and model.images[3] is None
    assert "screenshot limit reached" in model.prompts[3]
    assert agent.last_run is not None and agent.last_run.steps == []


def test_verify_done_asks_once_after_device_action():
    agent, device, model = make_agent(
        [
            {"plan": ["Wait"]},
            {"action": "wait"},
            {"action": "done"},
            {"status": "satisfied", "evidence": ["Goal visible"], "remaining_requirements": [], "reason": "verified"},
        ],
        vision_enabled=True,
        vision_min_elements=0,
        vision_verify_done=True,
    )

    result = agent.run("wait")

    assert result.success and result.message == "verified"
    assert device.screenshot_calls == 1
    assert model.images[3]


def test_tighter_tap_xy_fallback_conditions():
    allowed, reason = tap_xy_fallback_allowed(
        vision_enabled=True,
        tree_element_count=2,
        vision_min_elements=3,
        is_launcher=False,
        normal_click_failed=True,
        no_tree_match=False,
    )
    assert allowed and "failed click" in reason
    assert not tap_xy_fallback_allowed(
        vision_enabled=False,
        tree_element_count=0,
        vision_min_elements=3,
        is_launcher=False,
        normal_click_failed=True,
        no_tree_match=True,
    )[0]
    assert not tap_xy_fallback_allowed(
        vision_enabled=True,
        tree_element_count=2,
        vision_min_elements=3,
        is_launcher=True,
        normal_click_failed=True,
        no_tree_match=True,
    )[0]
    assert not tap_xy_fallback_allowed(
        vision_enabled=True,
        tree_element_count=2,
        vision_min_elements=3,
        is_launcher=False,
        normal_click_failed=False,
        no_tree_match=False,
    )[0]


def test_tap_xy_uses_reason_and_plan_text_for_risky_confirmation():
    asked = []
    agent, device, _ = make_agent(
        [
            {"plan": ["Send the message"]},
            {"action": "tap_xy", "x": 20, "y": 30, "reason": "Tap send"},
        ],
        confirm=lambda message: asked.append(message) or False,
        vision_enabled=True,
        vision_min_elements=100,
    )

    result = agent.run("send a message")

    assert result.status is RunStatus.ABORTED
    assert asked and "send" in asked[0].lower()
    assert device.taps == []


def test_streaming_starts_agent_before_remaining_plan_arrives(tmp_path):
    class StreamingModel(FakeModel):
        def __init__(self):
            super().__init__(
                [
                    {"action": "wait", "planStepDone": True},
                    {"action": "done", "summary": "ok"},
                    {
                        "status": "satisfied",
                        "evidence": ["The task is done"],
                        "remaining_requirements": [],
                        "reason": "Verified",
                    },
                ]
            )
            self.first_decision = Event()

        def complete_json(self, system_prompt, user_prompt, *, model=None, images=None):
            payload = super().complete_json(
                system_prompt, user_prompt, model=model, images=images
            )
            if "Current Step (" in user_prompt:
                self.first_decision.set()
            return payload

        def stream_complete(
            self,
            system_prompt,
            user_prompt,
            *,
            model=None,
            on_content,
            cancelled,
            set_stream_closer,
        ):
            first = '{"plan":["Open the app"'
            rest = ',"Tap the result"],"success_criteria":["The task is done"]}'
            on_content(first)
            assert self.first_decision.wait(2)
            on_content(rest)
            return ModelStreamResult(first + rest, 10, 4)

    model = StreamingModel()
    events = []
    agent = Agent(
        FakeDevice(),
        model,
        Settings(
            api_key="k",
            confirm_risky=False,
            plan_prefetch_screen=False,
            records_dir=str(tmp_path / "records"),
        ),
        sleep=lambda _seconds: None,
    )

    result = agent.run("complete the task", event_hook=events.append)

    assert result.success
    assert "Plan so far (more steps are still being generated):" in model.prompts[0]
    assert "Current Step (1/?)" in model.prompts[0]
    assert "Current Step (2/2)" in model.prompts[1]
    assert [event["step"] for event in events if event["event"] == "plan_step_added"] == [
        "Open the app",
        "Tap the result",
    ]
    assert agent.last_plan_metrics is not None
    assert agent.last_plan_metrics.steps_started_before_complete >= 1


def test_failed_partial_stream_continues_using_goal_and_saves_received_plan(tmp_path):
    class PartialFailureModel(FakeModel):
        def __init__(self):
            super().__init__(
                [
                    {"action": "wait", "planStepDone": True},
                    {"action": "done", "summary": "ok"},
                    {
                        "status": "satisfied",
                        "evidence": ["The goal is done"],
                        "remaining_requirements": [],
                        "reason": "Verified",
                    },
                ]
            )

        def stream_complete(
            self,
            system_prompt,
            user_prompt,
            *,
            model=None,
            on_content,
            cancelled,
            set_stream_closer,
        ):
            on_content('{"plan":["Known step"')
            raise PlanStreamingUnsupportedError("stream ended early")

    model = PartialFailureModel()
    agent = Agent(
        FakeDevice(),
        model,
        Settings(
            api_key="k",
            confirm_risky=False,
            plan_prefetch_screen=False,
            records_dir=str(tmp_path / "records"),
        ),
        sleep=lambda _seconds: None,
    )

    result = agent.run("finish the goal")

    assert result.success
    assert "Plan (incomplete):" in model.prompts[1]
    assert "Current Step (2/?)" in model.prompts[1]
    assert agent.last_run is not None
    assert agent.last_run.plan == ["Known step"]


def test_streaming_failure_before_first_step_uses_legacy_planner(tmp_path):
    class UnsupportedModel(FakeModel):
        def __init__(self):
            super().__init__(
                [
                    {"plan": ["Legacy plan"], "success_criteria": ["Goal is achieved"]},
                    {"action": "done"},
                    {
                        "status": "satisfied",
                        "evidence": ["Goal is achieved"],
                        "remaining_requirements": [],
                        "reason": "Verified",
                    },
                ]
            )

        def stream_complete(
            self,
            system_prompt,
            user_prompt,
            *,
            model=None,
            on_content,
            cancelled,
            set_stream_closer,
        ):
            raise PlanStreamingUnsupportedError("streaming is unsupported")

    model = UnsupportedModel()
    agent = Agent(
        FakeDevice(),
        model,
        Settings(
            api_key="k",
            confirm_risky=False,
            plan_prefetch_screen=False,
            records_dir=str(tmp_path / "records"),
        ),
        sleep=lambda _seconds: None,
    )

    assert agent.run("finish the goal").success
    assert "Plan so far" not in model.prompts[0]
    assert any("Legacy plan" in prompt for prompt in model.prompts)


class _FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_adaptive_settle_reads_two_identical_screens():
    clock = _FakeClock()
    settings = Settings(
        api_key="k",
        settle_mode="adaptive",
        settle_min_seconds=0.2,
        settle_poll_seconds=0.15,
        settle_max_seconds=3.0,
        settle_stable_reads=2,
    )
    screens = [sample_screen(), sample_screen()]

    result = settle_adaptive(
        "tap",
        settings,
        lambda: screens.pop(0),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result.settled
    assert result.reads == 2
    assert result.raw_dump == sample_screen()


def test_adaptive_settle_polls_differences_then_settles():
    clock = _FakeClock()
    settings = Settings(
        api_key="k",
        settle_mode="adaptive",
        settle_min_seconds=0.1,
        settle_poll_seconds=0.1,
        settle_max_seconds=2.0,
        settle_stable_reads=2,
    )
    screens = [
        sample_screen(extra="A"),
        sample_screen(extra="B"),
        sample_screen(extra="C"),
        sample_screen(extra="C"),
    ]

    result = settle_adaptive(
        "tap",
        settings,
        lambda: screens.pop(0),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result.settled and result.reads == 4


def test_adaptive_settle_hits_max_and_failed_reads_never_match():
    clock = _FakeClock()
    settings = Settings(
        api_key="k",
        settle_mode="adaptive",
        settle_min_seconds=0.1,
        settle_poll_seconds=0.1,
        settle_max_seconds=0.5,
        settle_stable_reads=2,
    )
    count = {"value": 0}

    def failing_reader():
        count["value"] += 1
        raise DeviceError("not readable")

    result = settle_adaptive(
        "tap",
        settings,
        failing_reader,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result.max_reached
    assert not result.settled
    assert result.raw_dump is None
    assert count["value"] >= 1


def test_adaptive_settle_plain_adb_reads_once():
    clock = _FakeClock()
    settings = Settings(
        api_key="k",
        settle_mode="adaptive",
        settle_min_seconds=0.2,
        settle_poll_seconds=0.15,
        settle_max_seconds=3.0,
    )
    calls = {"value": 0}

    def reader():
        calls["value"] += 1
        return sample_screen()

    result = settle_adaptive(
        "tap",
        settings,
        reader,
        backend="adb",
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result.slow_read_disabled
    assert result.reads == 1
    assert calls["value"] == 1
