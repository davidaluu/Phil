# SPDX-License-Identifier: MIT
# Copyright (c) 2026 David Aluu
from threading import Event
from types import SimpleNamespace

import httpx
import openai
import pytest

from phil.config import Settings
from phil.model import (
    ModelClient,
    ModelImageUnsupportedError,
    ModelResponseError,
    parse_json_object,
)
from phil.plan_stream import PlanStreamParser


def test_parse_plain_fenced_and_chatty_json():
    assert parse_json_object('{"a": 1}') == {"a": 1}
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object('Sure! Here you go: {"a": {"b": "}"}} hope that helps') == {"a": {"b": "}"}}


@pytest.mark.parametrize("raw", ["", "no json here", "[1, 2]", '{"a": '])
def test_parse_rejects_non_objects(raw):
    with pytest.raises(ModelResponseError):
        parse_json_object(raw)


def make_client(content, settings=None, calls=None):
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    def create(**kwargs):
        if calls is not None:
            calls.append(kwargs)
        return response

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return ModelClient(settings or Settings(api_key="k"), client=fake)


def test_complete_json_round_trip_and_request_shape():
    calls = []
    client = make_client('{"plan": ["x"]}', calls=calls)
    assert client.complete_json("sys", "user", model="m1") == {"plan": ["x"]}
    request = calls[0]
    assert request["model"] == "m1"
    assert request["response_format"] == {"type": "json_object"}
    assert "temperature" not in request


def test_json_mode_and_temperature_are_configurable():
    calls = []
    client = make_client("{}", Settings(api_key="k", json_mode=False, temperature=0.2), calls)
    client.complete("s", "u")
    assert "response_format" not in calls[0]
    assert calls[0]["temperature"] == 0.2


def test_complete_can_bound_completion_tokens():
    calls = []
    client = make_client("ok", calls=calls)

    client.complete("sys", "user", max_completion_tokens=16)

    assert calls[0]["max_completion_tokens"] == 16


def test_empty_reply_raises():
    with pytest.raises(ModelResponseError):
        make_client("   ").complete("s", "u")


def test_images_use_openai_compatible_content_parts_without_usage():
    calls = []
    client = make_client("{}", calls=calls)

    client.complete_json("sys", "look", images=[b"jpeg-bytes"])

    content = calls[0]["messages"][1]["content"]
    assert content[0] == {"type": "text", "text": "look"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert client.last_usage == {"input_tokens": 0, "output_tokens": 0}


def test_image_capability_rejection_has_specific_nonfatal_error():
    response = httpx.Response(
        400,
        request=httpx.Request("POST", "https://example.test/v1/chat/completions"),
    )
    error = openai.BadRequestError(
        "Image input is not supported",
        response=response,
        body={"error": "Image input is not supported"},
    )

    def create(**_kwargs):
        raise error

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    client = ModelClient(Settings(api_key="k"), client=fake)

    with pytest.raises(ModelImageUnsupportedError) as raised:
        client.complete("sys", "look", images=[b"secret image bytes"])

    assert raised.value.fatal is False
    assert "secret image bytes" not in str(raised.value)


def test_plan_stream_parser_releases_only_closed_decoded_strings():
    parser = PlanStreamParser()
    first = (
        'preamble {"other":{"plan":["ignore"]}, "plan":'
        '["first \\"quoted\\" \\\\ path", "line\\nbreak", "par'
    )

    assert parser.feed(first) == ['first "quoted" \\ path', "line\nbreak"]
    assert parser.feed('tial"]}') == ["partial"]
    assert parser.array_complete


def test_plan_stream_parser_stops_on_non_string_array_item():
    parser = PlanStreamParser()

    assert parser.feed('{"plan":["ready",{"not":"a step"},"later"]}') == ["ready"]
    assert parser.unsupported


def test_stream_complete_uses_json_mode_temperature_and_usage():
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content='{"plan":["one"]}'))],
            usage=None,
        ),
        SimpleNamespace(
            choices=[],
            usage=SimpleNamespace(prompt_tokens=12, completion_tokens=5),
        ),
    ]
    calls = []

    class FakeStream:
        closed = False

        def __iter__(self):
            return iter(chunks)

        def close(self):
            self.closed = True

    stream = FakeStream()

    def create(**kwargs):
        calls.append(kwargs)
        return stream

    client = ModelClient(
        Settings(api_key="k", temperature=0.25),
        client=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    received = []
    closers = []
    result = client.stream_complete(
        "system",
        "user",
        model="planner",
        on_content=received.append,
        cancelled=Event(),
        set_stream_closer=closers.append,
    )

    assert received == ['{"plan":["one"]}']
    assert result.input_tokens == 12 and result.output_tokens == 5
    assert calls[0]["stream"] is True
    assert calls[0]["stream_options"] == {"include_usage": True}
    assert calls[0]["response_format"] == {"type": "json_object"}
    assert calls[0]["temperature"] == 0.25
    assert stream.closed and closers
