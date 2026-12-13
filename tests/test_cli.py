# SPDX-License-Identifier: MIT
# Copyright (c) 2026 David Aluu
import json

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
