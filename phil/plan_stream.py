# SPDX-License-Identifier: MIT
# Phil - Phone Human Interaction Layer
# Copyright (c) 2026 David Aluu
# Licensed under the MIT License. See the LICENSE file in the project root.
"""Incremental plan parsing and thread-safe state for a streamed planner response."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)


class PlanStreamParser:
    """Release complete string entries from a top-level JSON ``plan`` array."""

    def __init__(self, max_steps: int = 20) -> None:
        self._max_steps = max_steps
        self._buffer = ""
        self._position = 0
        self._root_depth = 0
        self._stage = "root"
        self._candidate_key: str | None = None
        self._in_string = False
        self._escaped = False
        self._string_start = 0
        self._string_depth = 0
        self._array_expects_value = True
        self.unsupported = False
        self.array_complete = False
        self.limit_reached = False
        self.steps: list[str] = []

    def feed(self, chunk: str) -> list[str]:
        """Append text and return only newly closed, decoded plan strings."""
        if self.unsupported or self.array_complete or self.limit_reached:
            return []
        self._buffer += chunk
        emitted: list[str] = []

        while self._position < len(self._buffer):
            char = self._buffer[self._position]
            self._position += 1

            if self._stage in {"root", "await_array"}:
                self._scan_root(char)
            elif self._stage == "array":
                if self._in_string:
                    self._scan_array_string(char, emitted)
                else:
                    self._scan_array(char)

            if self.unsupported or self.array_complete or self.limit_reached:
                break

        return emitted

    def _scan_root(self, char: str) -> None:
        if self._in_string:
            if self._escaped:
                self._escaped = False
            elif char == "\\":
                self._escaped = True
            elif char == '"':
                literal = self._buffer[self._string_start : self._position]
                self._in_string = False
                if self._string_depth == 1:
                    try:
                        decoded = json.loads(literal)
                    except json.JSONDecodeError:
                        decoded = None
                    self._candidate_key = decoded if isinstance(decoded, str) else None
            return

        if self._stage == "await_array":
            if char.isspace():
                return
            if char == "[":
                self._stage = "array"
                self._array_expects_value = True
            else:
                self.unsupported = True
            return

        if self._candidate_key is not None:
            if char.isspace():
                return
            candidate = self._candidate_key
            self._candidate_key = None
            if char == ":":
                if candidate == "plan":
                    self._stage = "await_array"
                return

        if char.isspace() or char == ",":
            return
        if char == "{" and self._root_depth == 0:
            self._root_depth = 1
        elif char in "{[":
            self._root_depth += 1
        elif char in "}]":
            self._root_depth -= 1
            if self._root_depth <= 0:
                self._stage = "done"
        elif char == '"' and self._root_depth > 0:
            self._in_string = True
            self._string_start = self._position - 1
            self._string_depth = self._root_depth

    def _scan_array(self, char: str) -> None:
        if char.isspace():
            return
        if self._array_expects_value:
            if char == "]":
                self.array_complete = True
            elif char == '"':
                self._in_string = True
                self._string_start = self._position - 1
            else:
                self.unsupported = True
            return

        if char == ",":
            self._array_expects_value = True
        elif char == "]":
            self.array_complete = True
        else:
            self.unsupported = True

    def _scan_array_string(self, char: str, emitted: list[str]) -> None:
        if self._escaped:
            self._escaped = False
        elif char == "\\":
            self._escaped = True
        elif char == '"':
            literal = self._buffer[self._string_start : self._position]
            self._in_string = False
            try:
                value = json.loads(literal)
            except json.JSONDecodeError:
                self.unsupported = True
                return
            if not isinstance(value, str):
                self.unsupported = True
                return
            step = value.strip()
            self._array_expects_value = False
            if step:
                self.steps.append(step)
                emitted.append(step)
                if len(self.steps) >= self._max_steps:
                    self.limit_reached = True


class StreamingPlan:
    """Condition-protected plan state shared by the planner worker and agent thread."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._steps: list[str] = []
        self._started = time.perf_counter()
        self._done = False
        self._failed: Exception | None = None
        self._cancelled = False
        self._close_stream: Callable[[], None] | None = None
        self._cancel_event = threading.Event()
        self.first_step_seconds: float | None = None
        self.total_seconds: float | None = None
        self.success_criteria: list[str] = []
        self.input_tokens = 0
        self.output_tokens = 0
        self.model_call_seconds: float | None = None

    @property
    def steps(self) -> list[str]:
        with self._condition:
            return list(self._steps)

    @property
    def done(self) -> bool:
        with self._condition:
            return self._done

    @property
    def failed(self) -> Exception | None:
        with self._condition:
            return self._failed

    @property
    def cancelled(self) -> bool:
        with self._condition:
            return self._cancelled

    @property
    def cancel_event(self) -> threading.Event:
        return self._cancel_event

    def append_step(self, step: str) -> None:
        with self._condition:
            if self._done or self._cancelled:
                return
            if not self._steps:
                self.first_step_seconds = time.perf_counter() - self._started
            self._steps.append(step)
            self._condition.notify_all()

    def set_stream_closer(self, close: Callable[[], None]) -> None:
        with self._condition:
            self._close_stream = close
            cancelled = self._cancelled
        if cancelled:
            self._close(close)

    def finish(
        self,
        *,
        failed: Exception | None = None,
        success_criteria: list[str] | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        model_call_seconds: float | None = None,
    ) -> None:
        with self._condition:
            if self._done:
                return
            self._failed = failed
            if success_criteria is not None:
                self.success_criteria = list(success_criteria)
            self.input_tokens = input_tokens
            self.output_tokens = output_tokens
            self.model_call_seconds = model_call_seconds
            self.total_seconds = time.perf_counter() - self._started
            self._done = True
            self._condition.notify_all()

    def snapshot(self) -> tuple[list[str], bool, Exception | None]:
        with self._condition:
            return list(self._steps), self._done, self._failed

    def metadata_snapshot(
        self,
    ) -> tuple[list[str], float | None, float | None, int, int, float | None]:
        with self._condition:
            return (
                list(self.success_criteria),
                self.first_step_seconds,
                self.total_seconds,
                self.input_tokens,
                self.output_tokens,
                self.model_call_seconds,
            )

    def wait_for_step(self, index: int, timeout: float | None) -> str | None:
        """Wait for one indexed step, returning None on timeout or stream end."""
        if index < 0:
            raise ValueError("Step index must not be negative.")
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            while index >= len(self._steps) and not self._done and not self._cancelled:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return None
                self._condition.wait(remaining)
            return self._steps[index] if index < len(self._steps) else None

    def cancel(self) -> None:
        """Request cancellation and close the active provider response if available."""
        with self._condition:
            if self._done or self._cancelled:
                return
            self._cancelled = True
            self._cancel_event.set()
            close = self._close_stream
            self._condition.notify_all()
        if close is not None:
            self._close(close)

    def is_complete(self) -> bool:
        with self._condition:
            return self._done and self._failed is None

    @staticmethod
    def _close(close: Callable[[], None]) -> None:
        try:
            close()
        except Exception as exc:
            logger.warning("Could not close the planner stream: %s", exc)
