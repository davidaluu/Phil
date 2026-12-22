# SPDX-License-Identifier: MIT
# Copyright (c) 2026 David Aluu
import json

import pytest

from phil import cli
from phil.config import Settings
from tests.helpers import APP, FakeDevice, sample_screen


class _ConnectedFakeDevice(FakeDevice):
    def __init__(self, screen: str) -> None:
        super().__init__([screen])

    @property
    def serial(self) -> None:
        return None


def _fake_device(screen: str = sample_screen()) -> FakeDevice:
    return _ConnectedFakeDevice(screen)


def test_screen_json_uses_stable_shape(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda **_kwargs: Settings(api_key=""))
    monkeypatch.setattr(cli, "_connect_device", lambda _settings: _fake_device())
    monkeypatch.setattr(cli, "_state_path", lambda: tmp_path / "last_screen.json")

    assert cli.main(["screen", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"ok", "result", "error", "mode", "screen"}
    assert payload["ok"] is True
    assert payload["mode"] == "full"
    assert "Chat with David" in payload["screen"]


def test_risky_action_returns_confirmation_exit_code(monkeypatch, tmp_path, capsys):
    device = _fake_device()
    monkeypatch.setattr(cli, "load_settings", lambda **_kwargs: Settings(api_key=""))
    monkeypatch.setattr(cli, "_connect_device", lambda _settings: device)
    monkeypatch.setattr(cli, "_state_path", lambda: tmp_path / "last_screen.json")

    code = cli.main(
        [
            "act",
            json.dumps({"action": "click", "target": f"{APP}:id/send"}),
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["ok"] is False
    assert payload["error"] == "needs_confirmation"
    assert device.taps == []


def test_screen_persists_pruned_diff_between_calls(monkeypatch, tmp_path, capsys):
    screens = iter([sample_screen(), sample_screen(extra="Delivered")])
    monkeypatch.setattr(cli, "load_settings", lambda **_kwargs: Settings(api_key=""))
    monkeypatch.setattr(cli, "_connect_device", lambda _settings: _fake_device(next(screens)))
    monkeypatch.setattr(cli, "_state_path", lambda: tmp_path / "last_screen.json")

    assert cli.main(["screen", "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["screen", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "diff"
    assert "Delivered" in payload["screen"]


def test_doctor_json_uses_stable_schema(monkeypatch, capsys):
    from phil import doctor

    monkeypatch.setattr(
        doctor,
        "_context",
        lambda options: doctor._Context(options, Settings(api_key=""), None),
    )
    monkeypatch.setattr(
        doctor,
        "_run_checks",
        lambda _context: [
            doctor.Check("python", "Python", "pass", "Python is supported.")
        ],
    )

    assert cli.main(["doctor", "--json"]) == 0

    output = capsys.readouterr().out
    payload = json.loads(output)
    assert output.count("\n") == 1
    assert set(payload) == {"phil_version", "ok", "summary", "checks"}
    assert payload["summary"] == {
        "passed": 1,
        "warnings": 0,
        "failures": 0,
        "skipped": 0,
    }
    assert payload["checks"][0] == {
        "id": "python",
        "name": "Python",
        "status": "pass",
        "detail": "Python is supported.",
        "fix": "",
    }


def test_doctor_strict_warning_returns_failure_code(monkeypatch, capsys):
    from phil import doctor

    monkeypatch.setattr(
        doctor,
        "_context",
        lambda options: doctor._Context(options, Settings(api_key=""), None),
    )
    monkeypatch.setattr(
        doctor,
        "_run_checks",
        lambda _context: [
            doctor.Check("install", "Install", "warn", "phil is not on PATH.", "Install Phil.")
        ],
    )

    assert cli.main(["doctor", "--strict", "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["summary"]["warnings"] == 1


def test_doctor_invalid_options_use_exit_code_one(capsys):
    with pytest.raises(SystemExit) as raised:
        cli.main(["doctor", "--unknown-option"])

    assert raised.value.code == 1
    assert "error:" in capsys.readouterr().err


def test_legacy_doctor_flag_dispatches_without_starting_runtime(monkeypatch):
    import main as legacy_main
    from phil import doctor

    monkeypatch.setattr(doctor, "main", lambda argv: 23 if argv == ["--json"] else 1)

    assert legacy_main.main(["--doctor", "--json"]) == 23


def test_doctor_report_redacts_secrets_and_serials():
    from argparse import Namespace

    from phil import doctor

    secret = "sample-api-secret"
    token = "123456789:" + "a" * 35
    serial = "R58M123ABC"
    context = doctor._Context(
        Namespace(),
        Settings(api_key=secret, telegram_bot_token=token),
        None,
        devices=[(serial, "device")],
    )
    report = doctor._report_output(
        [
            doctor.Check(
                "devices",
                "Devices",
                "pass",
                f"Serial {serial}, key {secret}, Telegram token {token}.",
            )
        ],
        context,
    )

    assert secret not in report
    assert token not in report
    assert serial not in report
    assert "R58M…BC" not in report
    assert "device-1" in report
    assert "No API keys, tokens or personal data are included." in report
