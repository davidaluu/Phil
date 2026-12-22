# SPDX-License-Identifier: MIT
# Phil - Phone Human Interaction Layer
# Copyright (c) 2026 David Aluu
# Licensed under the MIT License. See the LICENSE file in the project root.
"""The model call. Works with any OpenAI-compatible API; address, key and model come from settings."""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from threading import Event
from typing import Any

import openai
from openai import OpenAI

from phil.config import Settings

logger = logging.getLogger(__name__)

_DEBUG_REPLY_CHARS = 1_000


class ModelError(RuntimeError):
    """A failed model call. ``fatal`` errors will not fix themselves, so retrying is pointless."""

    def __init__(self, message: str, *, fatal: bool = False) -> None:
        super().__init__(message)
        self.fatal = fatal


class ModelResponseError(ModelError):
    """The model answered, but the answer was empty or not usable JSON."""


class ModelImageUnsupportedError(ModelError):
    """The API rejected an image request; the caller can retry with text only."""


class PlanStreamingUnsupportedError(ModelError):
    """The provider does not support a usable streaming planner response."""


@dataclass(frozen=True)
class ModelStreamResult:
    """A completed or cancelled text stream and its reported token usage."""

    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    cancelled: bool = False


def _extract_json_object(text: str) -> str | None:
    """Return the first balanced ``{...}`` in ``text``, ignoring braces inside strings."""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def parse_json_object(raw: str) -> dict[str, Any]:
    """Decode a JSON object from model output, tolerating fences and surrounding prose.

    Raises:
        ModelResponseError: if no JSON object can be decoded.
    """
    text = raw.strip()
    candidates = [text]
    extracted = _extract_json_object(text)
    if extracted is not None and extracted != text:
        candidates.append(extracted)
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ModelResponseError("The model did not return a valid JSON object.")


class ModelClient:
    """Thin wrapper around an OpenAI-compatible chat completions endpoint."""

    def __init__(self, settings: Settings, client: Any | None = None) -> None:
        self._settings = settings
        self.last_usage: dict[str, int] = {"input_tokens": 0, "output_tokens": 0}
        self._client = client or OpenAI(
            api_key=settings.api_key,
            base_url=settings.api_base_url,
            timeout=settings.request_timeout,
            max_retries=settings.max_retries,
        )

    def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str | None = None,
        images: Sequence[bytes] | None = None,
        max_completion_tokens: int | None = None,
    ) -> str:
        """Send one chat request and return the reply text.

        Raises:
            ModelError: on any API failure or empty reply.
        """
        model_name = model or self._settings.model_name
        user_content: str | list[dict[str, Any]] = user_prompt
        if images:
            user_content = [{"type": "text", "text": user_prompt}]
            user_content.extend(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": "data:image/jpeg;base64,"
                        + base64.b64encode(image).decode("ascii")
                    },
                }
                for image in images
            )
        request = self._request_payload(
            system_prompt, user_content, model_name=model_name
        )
        if max_completion_tokens is not None:
            request["max_completion_tokens"] = max_completion_tokens

        logger.debug("Calling model %s", model_name)
        self.last_usage = {"input_tokens": 0, "output_tokens": 0}
        try:
            response = self._client.chat.completions.create(**request)
        except openai.OpenAIError as exc:
            if images and self._images_unsupported(exc):
                raise ModelImageUnsupportedError(
                    "The API does not accept image input for this model or endpoint."
                ) from exc
            raise self._translate(exc, model_name) from exc

        usage = getattr(response, "usage", None)
        self.last_usage = {
            "input_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
            "output_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
        }

        choices = getattr(response, "choices", None)
        content = choices[0].message.content if choices else None
        if not content or not content.strip():
            raise ModelResponseError("The model returned an empty reply.")
        logger.debug("Model reply: %s", content[:_DEBUG_REPLY_CHARS])
        return content

    def stream_complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str | None = None,
        on_content: Callable[[str], None],
        cancelled: Event,
        set_stream_closer: Callable[[Callable[[], None]], None],
    ) -> ModelStreamResult:
        """Stream text from the same chat-completions request used by ``complete``."""
        model_name = model or self._settings.model_name
        request = self._request_payload(
            system_prompt, user_prompt, model_name=model_name
        )
        request["stream"] = True
        collected: list[str] = []
        token_usage = {"input_tokens": 0, "output_tokens": 0}
        emitted_content = False
        include_usage = True

        while True:
            stream: Any | None = None
            try:
                options = {"include_usage": True} if include_usage else None
                if options is not None:
                    stream = self._client.chat.completions.create(
                        **request, stream_options=options
                    )
                else:
                    stream = self._client.chat.completions.create(**request)
                close = getattr(stream, "close", None)
                if callable(close):
                    set_stream_closer(close)
                try:
                    iterator = iter(stream)
                except TypeError as exc:
                    raise PlanStreamingUnsupportedError(
                        "The model endpoint did not return a usable streaming response."
                    ) from exc

                for chunk in iterator:
                    if cancelled.is_set():
                        break
                    usage = getattr(chunk, "usage", None)
                    if usage is not None:
                        token_usage = {
                            "input_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
                            "output_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
                        }
                    choices = getattr(chunk, "choices", None)
                    if not choices:
                        continue
                    delta = getattr(choices[0], "delta", None)
                    content = getattr(delta, "content", None)
                    if isinstance(content, str) and content:
                        emitted_content = True
                        collected.append(content)
                        on_content(content)

                if cancelled.is_set():
                    return ModelStreamResult(
                        "".join(collected),
                        token_usage["input_tokens"],
                        token_usage["output_tokens"],
                        cancelled=True,
                    )
                text = "".join(collected)
                if not text.strip():
                    raise PlanStreamingUnsupportedError(
                        "The model endpoint returned no content in its streaming response."
                    )
                return ModelStreamResult(
                    text,
                    token_usage["input_tokens"],
                    token_usage["output_tokens"],
                )
            except openai.OpenAIError as exc:
                if cancelled.is_set():
                    return ModelStreamResult("".join(collected), cancelled=True)
                if include_usage and not emitted_content and self._stream_options_unsupported(exc):
                    include_usage = False
                    collected.clear()
                    token_usage = {"input_tokens": 0, "output_tokens": 0}
                    continue
                if self._streaming_unsupported(exc):
                    raise PlanStreamingUnsupportedError(
                        "The model endpoint does not support streaming planner requests."
                    ) from exc
                raise self._translate(exc, model_name) from exc
            except TypeError as exc:
                if cancelled.is_set():
                    return ModelStreamResult("".join(collected), cancelled=True)
                if include_usage and not emitted_content and "stream_options" in str(exc):
                    include_usage = False
                    continue
                raise PlanStreamingUnsupportedError(
                    "The model client does not support streaming planner requests."
                ) from exc
            finally:
                if stream is not None:
                    close = getattr(stream, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception as exc:
                            logger.debug("Closing model stream failed: %s", exc)

    def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str | None = None,
        images: Sequence[bytes] | None = None,
    ) -> dict[str, Any]:
        """Like ``complete`` but decodes the reply as a JSON object."""
        return parse_json_object(
            self.complete(system_prompt, user_prompt, model=model, images=images)
        )

    def _request_payload(
        self, system_prompt: str, user_content: str | list[dict[str, Any]], *, model_name: str
    ) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        if self._settings.json_mode:
            request["response_format"] = {"type": "json_object"}
        if self._settings.temperature is not None:
            request["temperature"] = self._settings.temperature
        return request

    @staticmethod
    def _stream_options_unsupported(exc: openai.OpenAIError) -> bool:
        message = str(exc).lower()
        return "stream_options" in message or "include_usage" in message

    @staticmethod
    def _streaming_unsupported(exc: openai.OpenAIError) -> bool:
        message = str(exc).lower()
        return "stream" in message and any(
            term in message
            for term in ("unsupported", "not support", "unrecognized", "unknown parameter")
        )

    @staticmethod
    def _images_unsupported(exc: openai.OpenAIError) -> bool:
        """Recognize common image-capability rejection responses without exposing payloads."""
        message = str(exc).lower()
        image_terms = ("image", "vision", "multimodal", "image_url", "image input")
        status = getattr(exc, "status_code", None)
        return any(term in message for term in image_terms) and status in {400, 415, None}

    def _translate(self, exc: openai.OpenAIError, model_name: str) -> ModelError:
        base_url = self._settings.api_base_url
        if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
            return ModelError(
                "The API rejected your key. Check API_KEY in .env (and that it matches "
                "the provider at API_BASE_URL).",
                fatal=True,
            )
        if isinstance(exc, openai.NotFoundError):
            return ModelError(
                f"Model or endpoint not found. Check MODEL_NAME ('{model_name}') and "
                f"API_BASE_URL ('{base_url}').",
                fatal=True,
            )
        if isinstance(exc, openai.BadRequestError):
            return ModelError(
                f"The API rejected the request: {exc}. If your provider does not support "
                "JSON mode, set JSON_MODE=false in .env.",
                fatal=True,
            )
        if isinstance(exc, openai.RateLimitError):
            return ModelError("The API rate limit was hit. Wait a moment or slow down.")
        if isinstance(exc, openai.APITimeoutError):
            return ModelError(
                f"The API did not answer in {self._settings.request_timeout:.0f}s. "
                "Try raising REQUEST_TIMEOUT in .env."
            )
        if isinstance(exc, openai.APIConnectionError):
            return ModelError(f"Could not reach the API at {base_url}. Check your internet connection.")
        if isinstance(exc, openai.APIStatusError):
            return ModelError(
                f"The API returned an error (HTTP {exc.status_code}): {exc.message}",
                fatal=exc.status_code < 500,
            )
        return ModelError(f"Model request failed: {exc}")
