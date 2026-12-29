# SPDX-License-Identifier: MIT
# Phil - Phone Human Interaction Layer
# Copyright (c) 2026 David Aluu
# Licensed under the MIT License. See the LICENSE file in the project root.
"""Optional Telegram front-end for the interactive Phil runtime."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.error import BadRequest, Conflict, InvalidToken, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from phil.actions import Action
from phil.adb import Device, DeviceError, list_devices
from phil.agent import Agent, RunResult, RunStatus
from phil.config import Settings
from phil.log import LOGGER_NAME
from phil.shortcuts import Shortcut, ShortcutError, ShortcutStore

logger = logging.getLogger(LOGGER_NAME)

_PAIR_LETTERS = "ABCDEFGHJKMNPQRTUVWXY"
_TOKEN_PATTERN = re.compile(r"^[0-9]+:[A-Za-z0-9_-]{35}$")
_MAX_TELEGRAM_TEXT = 4096


class TelegramStateError(RuntimeError):
    """Raised when the private Telegram pairing file cannot be used."""


@dataclass
class Pairing:
    pairing_id: str
    user_id: int
    chat_id: int
    display_name: str
    username: str
    paired_at: str
    last_seen: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "pairing_id": self.pairing_id,
            "user_id": self.user_id,
            "chat_id": self.chat_id,
            "display_name": self.display_name,
            "username": self.username,
            "paired_at": self.paired_at,
            "last_seen": self.last_seen,
        }


class PairingStore:
    """Private, atomic JSON storage for authorized Telegram accounts."""

    def __init__(self, path: str | Path, expiry_days: int) -> None:
        self.path = Path(path)
        self.expiry_days = expiry_days
        self._lock = threading.RLock()

    def list(self) -> list[Pairing]:
        with self._lock:
            return self._read()

    def _ensure_directory(self) -> None:
        try:
            existed = self.path.parent.exists()
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if os.name == "posix" and not existed:
                os.chmod(self.path.parent, 0o700)
        except OSError as exc:
            raise TelegramStateError(f"Cannot secure the pairing folder: {exc}") from exc

    def _read(self) -> list[Pairing]:
        self._ensure_directory()
        if not self.path.exists():
            return []
        try:
            if os.name == "posix":
                os.chmod(self.path, 0o600)
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            entries = raw["pairings"]
            if not isinstance(entries, list):
                raise ValueError("pairings must be a list")
            pairings = [
                Pairing(
                    pairing_id=str(item["pairing_id"]),
                    user_id=int(item["user_id"]),
                    chat_id=int(item["chat_id"]),
                    display_name=str(item["display_name"]),
                    username=str(item["username"]),
                    paired_at=str(item["paired_at"]),
                    last_seen=str(item["last_seen"]),
                )
                for item in entries
            ]
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise TelegramStateError(f"Cannot read pairing state file {self.path}: {exc}") from exc
        if self.expiry_days == 0:
            return pairings
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.expiry_days)
        active: list[Pairing] = []
        expired: list[Pairing] = []
        for pairing in pairings:
            try:
                last_seen = datetime.fromisoformat(pairing.last_seen)
                if last_seen.tzinfo is None:
                    last_seen = last_seen.replace(tzinfo=timezone.utc)
            except ValueError as exc:
                raise TelegramStateError("Pairing state contains an invalid last_seen value.") from exc
            (expired if last_seen < cutoff else active).append(pairing)
        if expired:
            self._write(active)
            for pairing in expired:
                logger.info("Expired Telegram pairing for user %d.", pairing.user_id)
        return active

    def _write(self, pairings: list[Pairing]) -> None:
        self._ensure_directory()
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=".telegram.",
                suffix=".tmp",
                delete=False,
            ) as file:
                os.chmod(file.name, 0o600)
                json.dump({"pairings": [item.as_dict() for item in pairings]}, file, indent=2)
                file.write("\n")
                temporary_path = Path(file.name)
            temporary_path.replace(self.path)
            os.chmod(self.path, 0o600)
        except OSError as exc:
            raise TelegramStateError(f"Cannot write pairing state file {self.path}: {exc}") from exc
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink(missing_ok=True)

    def add(self, user_id: int, chat_id: int, display_name: str, username: str) -> Pairing:
        with self._lock:
            pairings = self._read()
            if any(item.user_id == user_id for item in pairings):
                return next(item for item in pairings if item.user_id == user_id)
            now = datetime.now(timezone.utc).isoformat()
            pairing = Pairing(
                pairing_id=secrets.token_hex(4),
                user_id=user_id,
                chat_id=chat_id,
                display_name=display_name,
                username=username,
                paired_at=now,
                last_seen=now,
            )
            pairings.append(pairing)
            self._write(pairings)
            return pairing

    def authorize_and_touch(self, user_id: int, chat_id: int) -> Pairing | None:
        with self._lock:
            pairings = self._read()
            for index, pairing in enumerate(pairings):
                if pairing.user_id == user_id and pairing.chat_id == chat_id:
                    touched = Pairing(
                        **{**pairing.as_dict(), "last_seen": datetime.now(timezone.utc).isoformat()}
                    )
                    pairings[index] = touched
                    self._write(pairings)
                    return touched
            return None

    def revoke_number(self, number: int) -> Pairing | None:
        with self._lock:
            pairings = self._read()
            if number < 1 or number > len(pairings):
                return None
            removed = pairings.pop(number - 1)
            self._write(pairings)
            return removed

    def revoke_user(self, user_id: int) -> Pairing | None:
        with self._lock:
            pairings = self._read()
            for index, pairing in enumerate(pairings):
                if pairing.user_id == user_id:
                    removed = pairings.pop(index)
                    self._write(pairings)
                    return removed
            return None

    def revoke_all(self) -> list[Pairing]:
        with self._lock:
            pairings = self._read()
            self._write([])
            return pairings


@dataclass
class _Run:
    source: str
    goal: str
    user_id: int | None
    stop: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)


@dataclass
class _PendingConfirmation:
    request_id: str
    user_id: int
    chat_id: int
    event: threading.Event = field(default_factory=threading.Event)
    allowed: bool = False
    message_id: int | None = None


@dataclass
class _PendingButtonAction:
    request_id: str
    user_id: int
    chat_id: int
    message_id: int
    callback: Callable[[], str]


class TaskCoordinator:
    """Enforces one active task shared by terminal and Telegram."""

    def __init__(self, agent: Agent) -> None:
        self.agent = agent
        self._state_lock = threading.Lock()
        self._current: _Run | None = None

    @property
    def current(self) -> _Run | None:
        with self._state_lock:
            return self._current

    def claim(self, source: str, goal: str, user_id: int | None) -> tuple[_Run | None, str | None]:
        with self._state_lock:
            if self._current is not None:
                current = self._current
                return None, (
                    f"A task is already running: {current.goal[:100]}. Send /stop first."
                )
            run = _Run(source, goal, user_id)
            self._current = run
            return run, None

    def release(self, run: _Run) -> None:
        with self._state_lock:
            if self._current is run:
                self._current = None
            run.done.set()

    def stop(self, user_id: int | None = None) -> bool:
        run = self.current
        if run is None or (user_id is not None and run.user_id != user_id):
            return False
        run.stop.set()
        return True

    def revoke_user(self, user_id: int) -> None:
        run = self.current
        if run is not None and run.user_id == user_id:
            run.stop.set()

    def run_terminal(
        self,
        goal: str,
        shortcut: Shortcut | None = None,
    ) -> RunResult | None:
        run, busy = self.claim("terminal", goal, None)
        if run is None:
            print(busy)
            return None
        try:
            if shortcut is None:
                return self.agent.run(goal, should_stop=run.stop.is_set)
            return self.agent.run_shortcut(shortcut, should_stop=run.stop.is_set)
        finally:
            self.release(run)


class ProgressReporter:
    """Coalesces safe, short progress updates into one editable Telegram message."""

    def __init__(
        self,
        runtime: TelegramRuntime,
        chat_id: int,
        goal: str,
        progress_mode: str,
    ) -> None:
        self.runtime = runtime
        self.chat_id = chat_id
        self.goal = goal
        self.progress_mode = progress_mode
        self.message_id: int | None = None
        self.lines: list[str] = []
        self.plan: list[str] = []
        self._last_edit = 0.0
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        message = await self.runtime._send_message(
            self.chat_id,
            "Phil is working…" if self.progress_mode != "off" else "Phil is working on your task.",
        )
        if message is not None:
            self.message_id = message.message_id

    def publish(self, event: dict[str, Any]) -> None:
        loop = self.runtime.loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._accept, event)

    def _accept(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        if kind == "plan":
            steps = event.get("steps")
            self.plan = [str(step) for step in steps] if isinstance(steps, list) else []
            if self.progress_mode in {"steps", "summary"} and self.plan:
                self.lines = ["Plan: " + "  ".join(
                    f"{index}. {step[:100]}" for index, step in enumerate(self.plan[:5], 1)
                )]
        elif kind == "plan_step_added":
            step = str(event.get("step", "")).strip()
            if step:
                index = event.get("index")
                if isinstance(index, int) and index == len(self.plan) + 1:
                    self.plan.append(step)
                elif isinstance(index, int) and 1 <= index <= len(self.plan):
                    self.plan[index - 1] = step
                elif not isinstance(index, int):
                    self.plan.append(step)
                if self.progress_mode in {"steps", "summary"}:
                    plan_line = "Plan: " + "  ".join(
                        f"{number}. {item[:100]}"
                        for number, item in enumerate(self.plan[:5], 1)
                    )
                    if self.lines and self.lines[0].startswith("Plan:"):
                        self.lines[0] = plan_line
                    else:
                        self.lines.insert(0, plan_line)
        elif kind == "step_started" and self.progress_mode == "steps":
            step = str(event.get("plan_step", "")).strip()
            if step:
                self.lines.append(f"▸ {step[:130]}")
        elif kind == "action_chosen" and self.progress_mode == "steps":
            text = self._friendly_action(event)
            if text:
                self.lines.append(f"▸ {text[:150]}")
        elif kind == "action_result" and self.progress_mode == "steps" and not event.get("ok"):
            target = self._short_target(event.get("target"))
            action = str(event.get("name", "action"))
            verb = {"click": "tap", "long_click": "hold", "type": "type"}.get(action, action)
            failure = (
                f'✗ Couldn\'t {verb} "{target}" — trying another way'
                if target
                else "✗ Couldn't complete that action — trying another way"
            )
            self.lines.append(failure)
        elif kind == "finished" and self.progress_mode in {"steps", "summary"}:
            final = self._final_line(event.get("status"), event.get("message"))
            self.lines.append(final[:180])
        self.lines = self.lines[-8:]
        if self.progress_mode == "off" or self.message_id is None:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._flush())

    async def _flush(self) -> None:
        wait = 1.5 - (time.monotonic() - self._last_edit)
        if wait > 0:
            await asyncio.sleep(wait)
        if self.message_id is None:
            return
        text = "\n".join(self.lines[-8:]) or "Phil is working…"
        await self.runtime._edit_message(self.chat_id, self.message_id, text)
        self._last_edit = time.monotonic()

    async def finish(self, result: RunResult, elapsed: float) -> None:
        if self._task is not None and not self._task.done():
            await asyncio.gather(self._task, return_exceptions=True)
        final = self._result_line(result, elapsed)
        if self.message_id is not None and self.progress_mode != "off":
            wait = 1.5 - (time.monotonic() - self._last_edit)
            if wait > 0:
                await asyncio.sleep(wait)
            self.lines = [*self.lines[-7:], final[:180]]
            await self.runtime._edit_message(
                self.chat_id, self.message_id, "\n".join(self.lines[-8:])
            )
            self._last_edit = time.monotonic()
        await self.runtime._send_message(self.chat_id, final[:_MAX_TELEGRAM_TEXT])

    @staticmethod
    def _short_target(value: Any) -> str:
        target = str(value or "").strip()
        if len(target) > 40:
            return target[:37] + "…"
        return target

    def _friendly_action(self, event: dict[str, Any]) -> str:
        name = str(event.get("name", ""))
        target = self._short_target(event.get("target"))
        text = str(event.get("text") or "")
        if event.get("password"):
            return "Typing (hidden)"
        if name == "click":
            return f'Tapping "{target}"' if target else "Tapping"
        if name == "long_click":
            return f'Holding "{target}"' if target else "Holding"
        if name == "type":
            sample = text[:30]
            return f'Typing "{sample}" into "{target}"' if target else f'Typing "{sample}"'
        if name == "scroll_forward":
            return "Scrolling down"
        if name == "scroll_backward":
            return "Scrolling up"
        if name in {"home", "back", "recents", "enter"}:
            return {
                "home": "Going home",
                "back": "Going back",
                "recents": "Opening recent apps",
                "enter": "Pressing Enter",
            }[name]
        if name == "launch_app":
            return f"Opening {event.get('package') or 'app'}"
        if name == "wait":
            return "Waiting"
        if name in {"notifications", "quick_settings"}:
            return "Opening notifications" if name == "notifications" else "Opening quick settings"
        return f"Working on {target}" if target else "Working"

    @staticmethod
    def _final_line(status: Any, message: Any) -> str:
        cleaned = str(message or "").strip().replace("\n", " ")
        if len(cleaned) > 140:
            cleaned = cleaned[:137] + "…"
        if status == RunStatus.COMPLETED.value:
            return f"✓ Done: {cleaned}"
        if status == RunStatus.ABORTED.value:
            return "■ Stopped"
        if status == RunStatus.STUCK.value:
            return f"✗ Stuck: {cleaned}"
        return f"✗ Failed: {cleaned}"

    @classmethod
    def _result_line(cls, result: RunResult, elapsed: float) -> str:
        if result.status is RunStatus.COMPLETED:
            text = f"✓ Completed: {result.message} ({result.steps} steps, {elapsed:.1f}s)"
        elif result.status is RunStatus.ABORTED:
            text = "■ Stopped"
        elif result.status is RunStatus.STUCK:
            text = f"✗ Stuck: {result.message}"
        else:
            text = f"✗ Failed: {result.message}"
        return text[:_MAX_TELEGRAM_TEXT]


class TelegramRuntime:
    """Runs PTB polling on its own event loop and thread."""

    def __init__(
        self,
        settings: Settings,
        device: Device,
        agent: Agent,
        shortcut_store: ShortcutStore,
    ) -> None:
        if not settings.telegram_bot_token or not _TOKEN_PATTERN.fullmatch(
            settings.telegram_bot_token
        ):
            raise ValueError("A valid TELEGRAM_BOT_TOKEN is required.")
        self.settings = settings
        self.device = device
        self.agent = agent
        self.shortcut_store = shortcut_store
        self.coordinator = TaskCoordinator(agent)
        self.pairings = PairingStore(
            settings.telegram_state_file, settings.telegram_pair_expiry_days
        )
        self.loop: asyncio.AbstractEventLoop | None = None
        self.application: Application | None = None
        self.username: str | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop_event = threading.Event()
        self._announce_lock = threading.Lock()
        self._announced = False
        self._last_startup_warning = 0.0
        self._startup_error: str | None = None
        self._pending_code: str | None = None
        self._code_expires = 0.0
        self._wrong_attempts = 0
        self._cooldowns: dict[int, float] = {}
        self._unauthorized_logs: dict[tuple[int, int], float] = {}
        self._runtime_lock = threading.RLock()
        self._confirmations: dict[str, _PendingConfirmation] = {}
        self._buttons: dict[str, _PendingButtonAction] = {}
        self._schedule_setup: dict[int, dict[str, Any]] = {}
        self._scheduled_seen: set[str] = set()

    def start(self) -> bool:
        self._thread = threading.Thread(
            target=self._thread_main, name="phil-telegram", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(20):
            logger.warning("Telegram bot connection is taking too long; terminal remains available.")
            return False
        if self._startup_error:
            logger.warning(
                "Telegram bot could not connect (%s); terminal remains available.",
                self._startup_error,
            )
            return False
        return self._announce_online()

    def _announce_online(self) -> bool:
        with self._announce_lock:
            if self._announced:
                return True
            try:
                pairings = self.pairings.list()
            except TelegramStateError as exc:
                logger.warning("Telegram pairing state is unavailable: %s", exc)
                return False
            self._announced = True
            print(
                f"Telegram bot online: @{self.username} | phone: {self.device.serial} "
                f"| paired devices: {len(pairings)}"
            )
            if not pairings:
                self.create_pairing_code()
            else:
                print(
                    f"{len(pairings)} paired device(s). Type 'pair' to add one, "
                    "'paired' to list, 'revoke' to remove."
                )
            if self.settings.telegram_notify_on_start and self.loop is not None:
                asyncio.run_coroutine_threadsafe(self._notify_paired(), self.loop)
            return True

    def _thread_main(self) -> None:
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        while not self._stop_event.is_set():
            try:
                self.loop.run_until_complete(self._start_application())
            except Exception as exc:
                self._startup_error = type(exc).__name__
                if self.application is not None:
                    try:
                        self.loop.run_until_complete(self._shutdown_application())
                    except Exception:
                        logger.warning("Telegram startup cleanup did not complete cleanly.")
                    self.application = None
                self._ready.set()
                now = time.monotonic()
                if now - self._last_startup_warning >= 60:
                    logger.warning(
                        "Telegram startup failed (%s).", self._startup_error
                    )
                    self._last_startup_warning = now
                if isinstance(exc, InvalidToken):
                    self.loop.close()
                    return
                self._stop_event.wait(5)
                continue
            self._startup_error = None
            self._ready.set()
            self._announce_online()
            break
        if self._stop_event.is_set():
            self.loop.close()
            return
        try:
            self.loop.run_forever()
        finally:
            try:
                self.loop.run_until_complete(self._shutdown_application())
            except Exception:
                logger.warning("Telegram bot shutdown did not complete cleanly.")
            self.loop.close()

    async def _start_application(self) -> None:
        assert self.settings.telegram_bot_token
        self.application = ApplicationBuilder().token(self.settings.telegram_bot_token).build()
        self.application.add_handler(MessageHandler(filters.ALL, self._on_message))
        self.application.add_handler(CallbackQueryHandler(self._handle_callback))
        self.application.add_error_handler(self._on_error)
        await self.application.initialize()
        me = await self.application.bot.get_me()
        self.username = me.username or "unknown"
        await self.application.start()
        assert self.application.updater is not None
        await self.application.updater.start_polling(
            bootstrap_retries=-1,
            drop_pending_updates=True,
        )
        self.loop.create_task(self._scheduled_confirmation_loop())
        if me.can_join_groups:
            logger.warning("Allow Groups is enabled for this bot; turn it off in BotFather.")

    async def _shutdown_application(self) -> None:
        if self.application is None:
            return
        updater = self.application.updater
        if updater is not None and updater.running:
            await updater.stop()
        if self.application.running:
            await self.application.stop()
        await self.application.shutdown()

    async def _scheduled_confirmation_loop(self) -> None:
        from phil.scheduled_tasks import (
            CONFIRM_REQUEST_FILE,
            _atomic_write,
        )
        while not self._stop_event.is_set():
            try:
                raw = json.loads(CONFIRM_REQUEST_FILE.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError, OSError):
                await asyncio.sleep(0.25)
                continue
            request_id = str(raw.get("id") or "")
            task = str(raw.get("task") or "").strip()
            if request_id and request_id not in self._scheduled_seen and task:
                self._scheduled_seen.add(request_id)
                keyboard = InlineKeyboardMarkup([[
                    InlineKeyboardButton(
                        "Allow",
                        callback_data=f"scheduled:{request_id}:allow",
                    ),
                    InlineKeyboardButton(
                        "Deny",
                        callback_data=f"scheduled:{request_id}:deny",
                    ),
                ]])
                for pairing in self.pairings.list():
                    await self._send_message(
                        pairing.chat_id,
                        f"Scheduled task confirmation\nTask: {task}\nAllow?",
                        reply_markup=keyboard,
                    )
            await asyncio.sleep(0.25)

    async def _on_error(self, _update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        error = context.error
        if isinstance(error, Conflict):
            logger.warning(
                "Telegram polling conflict (409); stop the other bot instance."
            )
            return
        if isinstance(error, TelegramStateError):
            logger.error("Telegram pairing state error: %s", error)
            return
        logger.warning("Telegram polling/handler problem (%s).", type(error).__name__)

    def stop(self) -> None:
        self._stop_event.set()
        run = self.coordinator.current
        if run is not None:
            run.stop.set()
            self._deny_confirmations(run.user_id)
            run.done.wait(5)
        if self.loop is not None and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=10)

    def stop_task(self) -> bool:
        run = self.coordinator.current
        if run is None:
            return False
        run.stop.set()
        self._deny_confirmations(run.user_id)
        return True

    def create_pairing_code(self) -> bool:
        if self.username is None:
            print("Telegram bot is offline; it cannot accept pairing codes.")
            return False
        pairings = self._terminal_pairings()
        if pairings is None:
            return False
        if len(pairings) >= self.settings.telegram_max_paired:
            print(
                f"Pairing limit reached ({self.settings.telegram_max_paired}); "
                "revoke a device before pairing another."
            )
            return False
        code = (
            "".join(secrets.choice("0123456789") for _ in range(6))
            + "-"
            + "".join(secrets.choice(_PAIR_LETTERS) for _ in range(2))
        )
        with self._runtime_lock:
            self._pending_code = code
            self._code_expires = time.monotonic() + self.settings.telegram_pair_ttl
            self._wrong_attempts = 0
            self._cooldowns.clear()
        ttl = self.settings.telegram_pair_ttl
        minutes = ttl // 60
        validity = (
            f"{minutes} minute{'s' if minutes != 1 else ''}"
            if ttl >= 60
            else f"{ttl} seconds"
        )
        print(
            "\n"
            "================ TELEGRAM PAIRING CODE ================\n"
            f"  {code}\n"
            f"  Send this in a private chat with @{self.username}.\n"
            f"  Expires in {validity}; one use.\n"
            "=======================================================\n"
        )
        return True

    def revoke_terminal(self, reference: str, *, skip_confirmation: bool = False) -> bool:
        pairings = self._terminal_pairings()
        if pairings is None:
            return False
        if reference.lower() == "all":
            selected = pairings
        else:
            try:
                number = int(reference)
            except ValueError:
                print("Usage: revoke <number|all>")
                return False
            if number < 1 or number > len(pairings):
                print("No paired device with that number.")
                return False
            selected = [pairings[number - 1]]
        if not selected:
            print("No paired devices.")
            return False
        if not skip_confirmation:
            names = ", ".join(item.display_name for item in selected)
            try:
                answer = input(f"Revoke access for {names}? [y/N] ")
            except (EOFError, KeyboardInterrupt):
                print()
                return False
            if answer.strip().lower() not in {"y", "yes"}:
                print("Revocation cancelled.")
                return False
        try:
            revoked = self.pairings.revoke_all() if reference.lower() == "all" else [
                self.pairings.revoke_number(int(reference))
            ]
        except TelegramStateError as exc:
            self._show_state_error(exc)
            return False
        for pairing in revoked:
            if pairing is not None:
                self._revoke_effects(pairing)
                logger.info("Revoked Telegram pairing for user %d.", pairing.user_id)
                print(f"Revoked {pairing.display_name}.")
        return bool(revoked)

    def print_pairings(self) -> None:
        pairings = self._terminal_pairings()
        if pairings is None:
            return
        if not pairings:
            print("No paired Telegram devices.")
            return
        print("Paired Telegram devices:")
        for number, pairing in enumerate(pairings, 1):
            print(
                f"{number}. {pairing.display_name} (@{pairing.username or 'unknown'}) — "
                f"paired {self._date(pairing.paired_at)}, last active "
                f"{self._relative(pairing.last_seen)}"
            )

    def print_status(self) -> None:
        current = self.coordinator.current
        if current is None:
            task = "idle"
        else:
            task = f"running: {current.goal}"
        pairings = self._terminal_pairings()
        if pairings is None:
            return
        print(
            f"Telegram {'online' if self.username else 'offline'} | phone: {self.device.serial} "
            f"| screen backend: {self.device.backend} | task: {task} "
            f"| paired devices: {len(pairings)}"
        )

    def _terminal_pairings(self) -> list[Pairing] | None:
        try:
            return self.pairings.list()
        except TelegramStateError as exc:
            self._show_state_error(exc)
            return None

    @staticmethod
    def _show_state_error(error: TelegramStateError) -> None:
        logger.error("Telegram pairing state error: %s", error)
        print(f"Telegram pairing state error: {error}")

    async def _notify_paired(self) -> None:
        for pairing in self.pairings.list():
            await self._send_message(pairing.chat_id, "Phil is online")

    async def _send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        if self.application is None:
            return None
        try:
            return await self.application.bot.send_message(
                chat_id=chat_id, text=text[:_MAX_TELEGRAM_TEXT], **kwargs
            )
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.1)
            try:
                return await self.application.bot.send_message(
                    chat_id=chat_id, text=text[:_MAX_TELEGRAM_TEXT], **kwargs
                )
            except TelegramError as retry_exc:
                logger.warning("Telegram delivery failed (%s).", type(retry_exc).__name__)
        except TelegramError as exc:
            logger.warning("Telegram delivery failed (%s).", type(exc).__name__)
        return None

    async def _edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        if self.application is None:
            return
        try:
            await self.application.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text[:_MAX_TELEGRAM_TEXT],
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                logger.warning("Telegram message edit failed (%s).", type(exc).__name__)
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.1)
            try:
                await self.application.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text[:_MAX_TELEGRAM_TEXT],
                )
            except TelegramError as retry_exc:
                logger.warning("Telegram message edit failed (%s).", type(retry_exc).__name__)
        except TelegramError as exc:
            logger.warning("Telegram message edit failed (%s).", type(exc).__name__)

    async def _on_message(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.effective_message
        user = update.effective_user
        chat = update.effective_chat
        if message is None or user is None or chat is None:
            return
        if chat.type != "private":
            return

        text = message.text
        if text is not None and text.startswith("/"):
            command, _, argument = text.partition(" ")
            command = command.split("@", 1)[0].lower()
            argument = argument.strip()
            if command == "/pair":
                await self._try_pair(update, argument)
                return

        pairing = self.pairings.authorize_and_touch(user.id, chat.id)
        if pairing is None:
            if text and text.startswith("/start") and self._code_is_active():
                await self._send_message(
                    chat.id,
                    "Send the one-time pairing code printed in the terminal using /pair <code>.",
                )
            elif text is not None:
                await self._try_pair(update, "")
            else:
                self._log_unauthorized(user.id, chat.id)
            return

        if text is None:
            await self._send_message(chat.id, "I only understand text for now.")
            return
        if user.id in self._schedule_setup:
            await self._schedule_wizard_step(user.id, chat.id, text.strip())
            return
        if text.startswith("/"):
            command, _, argument = text.partition(" ")
            command = command.split("@", 1)[0].lower()
            await self._command(command, argument.strip(), update, pairing)
            return
        if not text.strip():
            return
        if len(text) > self.settings.telegram_max_task_chars:
            await self._send_message(
                chat.id,
                f"That task is too long. Keep it under {self.settings.telegram_max_task_chars} characters.",
            )
            return
        await self._start_task(text.strip(), update, pairing)

    async def _try_pair(self, update: Update, argument: str) -> None:
        user = update.effective_user
        chat = update.effective_chat
        message = update.effective_message
        assert user is not None and chat is not None and message is not None
        if self.pairings.authorize_and_touch(user.id, chat.id) is not None:
            await self._send_message(chat.id, "This account is already paired.")
            return
        with self._runtime_lock:
            expected = self._pending_code
            if expected is None or time.monotonic() >= self._code_expires:
                self._pending_code = None
                self._log_unauthorized(user.id, chat.id)
                return
            now = time.monotonic()
            if now < self._cooldowns.get(chat.id, 0):
                return
            candidate = argument if argument else (message.text or "")
            if candidate.lstrip().lower().startswith("/pair"):
                candidate = candidate.lstrip()[5:]
            normalized_expected = "".join(expected.split()).replace("-", "").upper()
            normalized_candidate = "".join(candidate.split()).replace("-", "").upper()
            valid = hmac.compare_digest(
                normalized_expected.encode("utf-8"), normalized_candidate.encode("utf-8")
            )
            if not valid:
                self._wrong_attempts += 1
                self._cooldowns[chat.id] = now + 1.5
                locked = self._wrong_attempts >= self.settings.telegram_pair_max_attempts
                if locked:
                    self._pending_code = None
                else:
                    locked = False
        if not valid:
            if locked:
                logger.warning(
                    "Telegram pairing code locked after %d wrong attempts.",
                    self.settings.telegram_pair_max_attempts,
                )
                print(
                    "Pairing code cancelled after too many wrong attempts; "
                    "type 'pair' for a new one"
                )
            await self._send_message(chat.id, "That pairing code is not valid.")
            return
        if len(self.pairings.list()) >= self.settings.telegram_max_paired:
            await self._send_message(
                chat.id, "Phil's pairing limit is full. Ask the owner to revoke a device first."
            )
            return
        try:
            pairing = self.pairings.add(
                user.id,
                chat.id,
                user.full_name or user.first_name or "Telegram user",
                user.username or "",
            )
        except TelegramStateError as exc:
            logger.error("Telegram pairing state error: %s", exc)
            await self._send_message(chat.id, "Pairing is unavailable. Check Phil's terminal.")
            return
        with self._runtime_lock:
            self._pending_code = None
        logger.info("Paired Telegram user %d.", user.id)
        print(f"Paired: {pairing.display_name} (@{pairing.username or 'unknown'})")
        await self._send_message(chat.id, "Connected. Send me a task, or /help.")
        try:
            await message.delete()
        except TelegramError:
            pass

    def _code_is_active(self) -> bool:
        with self._runtime_lock:
            if self._pending_code is not None and time.monotonic() >= self._code_expires:
                self._pending_code = None
            return self._pending_code is not None

    def _log_unauthorized(self, user_id: int, chat_id: int) -> None:
        now = time.monotonic()
        key = (user_id, chat_id)
        previous = self._unauthorized_logs.get(key, 0.0)
        if now - previous >= 60:
            logger.warning("Ignored unpaired Telegram account user_id=%d chat_id=%d.", user_id, chat_id)
            self._unauthorized_logs[key] = now

    async def _command(
        self, command: str, argument: str, update: Update, pairing: Pairing
    ) -> None:
        chat = update.effective_chat
        user = update.effective_user
        message = update.effective_message
        assert chat is not None and user is not None and message is not None
        logger.info("Telegram command %s from user %d.", command, user.id)
        if command in {"/start", "/help"}:
            await self._send_message(chat.id, self._help_text())
        elif command == "/status":
            await self._send_message(chat.id, await self._status_text())
        elif command == "/schedule":
            if argument.lower() == "list":
                from phil.scheduled_tasks import list_summary
                await self._send_message(chat.id, list_summary())
            elif argument.lower().startswith("delete"):
                from phil.scheduled_tasks import ScheduleError, delete_task
                reference = argument.partition(" ")[2].strip()
                try:
                    if not reference:
                        raise ScheduleError(
                            "Usage: /schedule delete <number> [number ...] | all"
                        )
                    from phil.scheduled_tasks import load_tasks
                    tasks = load_tasks()
                    words = reference.split()
                    if len(words) == 1 and words[0].lower() == "all":
                        count = len(tasks)
                        if count == 0:
                            raise ScheduleError("No scheduled tasks.")
                        text = f"Delete all {count} scheduled tasks? (y/n)"
                    else:
                        numbers = []
                        for word in words:
                            try:
                                number = int(word)
                            except ValueError:
                                raise ScheduleError(
                                    "Usage: /schedule delete <number> [number ...] | all"
                                )
                            if number < 1 or number > len(tasks):
                                raise ScheduleError("No scheduled task with that number.")
                            if number not in numbers:
                                numbers.append(number)
                        text = (
                            f"Delete {len(numbers)} scheduled task"
                            f"{'s' if len(numbers) != 1 else ''}? (y/n)"
                        )
                    await self._ask_inline_action(
                        chat.id,
                        user.id,
                        text,
                        lambda: delete_task(reference),
                        yes_label="Allow",
                        no_label="Deny",
                    )
                except ScheduleError as exc:
                    await self._send_message(chat.id, str(exc))
            else:
                self._schedule_setup[user.id] = {"step": "task"}
                if not self.pairings.list():
                    await self._send_message(chat.id, "Warning: no Telegram devices are paired.")
                await self._send_message(chat.id, "Task?")
        elif command == "/paired":
            await self._send_message(chat.id, self._devices_text(user.id))
        elif command == "/pair":
            await self._send_message(chat.id, "Pairing is managed with the one-time code printed in the terminal.")
        elif command == "/devices":
            await self._send_message(chat.id, self._devices_text(user.id))
        elif command == "/stop":
            stopped = self.coordinator.stop()
            if stopped:
                self._deny_confirmations(None)
                await self._send_message(chat.id, "Stopping the current task.")
            else:
                await self._send_message(chat.id, "No task is running.")
        elif command == "/list":
            await self._send_message(chat.id, self._shortcuts_text())
        elif command == "/run":
            if not argument:
                await self._send_message(chat.id, "Usage: /run <number|name>")
            else:
                try:
                    shortcut = self.shortcut_store.load(argument)
                except ShortcutError as exc:
                    await self._send_message(chat.id, f"Shortcut not found: {exc}")
                else:
                    await self._start_task(
                        shortcut.goal, update, pairing, shortcut=shortcut
                    )
        elif command == "/save":
            await self._save_shortcut(argument, update)
        elif command == "/delete":
            await self._delete_shortcut(argument, update)
        elif command in {"/revoke", "/unpair"}:
            await self._revoke_command(command, argument, update, pairing)
        elif command == "/screenshot":
            if not self.settings.telegram_allow_screenshot:
                await self._send_message(chat.id, "Screenshots are disabled.")
                return
            try:
                image = await asyncio.to_thread(self.device.screenshot_via_adb)
                await self.application.bot.send_photo(
                    chat_id=chat.id, photo=InputFile(BytesIO(image), filename="phone.png")
                )
            except TelegramError as exc:
                logger.warning("Telegram screenshot delivery failed (%s).", type(exc).__name__)
            except Exception as exc:
                logger.warning("Phone screenshot failed (%s).", type(exc).__name__)
                await self._send_message(chat.id, "Could not capture a phone screenshot.")
        else:
            await self._send_message(chat.id, "Unknown slash command.\n" + self._help_text())

    async def _schedule_wizard_step(self, user_id: int, chat_id: int, text: str) -> None:
        from phil.scheduled_tasks import (
            ScheduleError,
            add_task,
            ensure_launchagent_from_settings,
            format_time,
            list_summary,
            parse_time,
            parse_time_ampm,
            available_avds,
        )
        state = self._schedule_setup[user_id]
        step = state.get("step")
        if text.lower() in {"cancel", "/cancel"}:
            self._schedule_setup.pop(user_id, None)
            await self._send_message(chat_id, "Schedule cancelled.")
            return
        if step == "task":
            if not text:
                await self._send_message(chat_id, "Task?")
                return
            state["task"] = text
            state["step"] = "time"
            await self._send_message(chat_id, "Time? (for example 8am or 8:20am)")
        elif step == "time":
            try:
                scheduled, time_code = parse_time(text)
            except ScheduleError as exc:
                if str(exc) != "AMPM_REQUIRED":
                    await self._send_message(chat_id, f"Use a valid time. {exc}")
                    return
                state["time_raw"] = text
                state["step"] = "ampm"
                await self._send_message(chat_id, "AM or PM?")
                return
            state["scheduled"] = scheduled
            state["time_code"] = time_code
            state["step"] = "frequency"
            await self._send_message(
                chat_id,
                "How often?\n1 Once\n2 Every day\n3 For 7 days\n4 For 30 days\n5 Number of days I choose",
            )
        elif step == "ampm":
            lowered = text.lower()
            if lowered not in {"am", "pm", "a.m.", "p.m."}:
                await self._send_message(chat_id, "AM or PM?")
                return
            ampm = "pm" if lowered.startswith("p") else "am"
            try:
                scheduled, time_code = parse_time_ampm(state["time_raw"], ampm)
            except ScheduleError as exc:
                await self._send_message(chat_id, f"Use a valid time. {exc}")
                return
            state["scheduled"] = scheduled
            state["time_code"] = time_code
            state["step"] = "frequency"
            await self._send_message(
                chat_id,
                "How often?\n1 Once\n2 Every day\n3 For 7 days\n4 For 30 days\n5 Number of days I choose",
            )
        elif step == "frequency":
            if text == "5":
                state["step"] = "frequency_days"
                await self._send_message(chat_id, "How many days? (1-365)")
                return
            if text not in {"1", "2", "3", "4"}:
                await self._send_message(chat_id, "Choose 1, 2, 3, 4, or 5.")
                return
            scheduled = state["scheduled"]
            if text == "1":
                state["frequency"] = "once"
                state["last_run"] = scheduled
            elif text == "2":
                state["frequency"] = "daily"
                state["last_run"] = None
            elif text == "3":
                state["frequency"] = "days:7"
                state["last_run"] = scheduled + timedelta(days=6)
            else:
                state["frequency"] = "days:30"
                state["last_run"] = scheduled + timedelta(days=29)
            state["step"] = "device"
            await self._send_message(chat_id, "Device?\n1 Phone\n2 Emulator")
        elif step == "frequency_days":
            try:
                count = int(text)
            except ValueError:
                await self._send_message(chat_id, "How many days? (1-365)")
                return
            if count < 1 or count > 365:
                await self._send_message(chat_id, "Choose from 1 to 365 days.")
                return
            scheduled = state["scheduled"]
            state["frequency"] = f"days:{count}"
            state["last_run"] = scheduled + timedelta(days=count - 1)
            state["step"] = "device"
            await self._send_message(chat_id, "Device?\n1 Phone\n2 Emulator")
        elif step == "device":
            if text not in {"1", "2"}:
                await self._send_message(chat_id, "Device?\n1 Phone\n2 Emulator")
                return
            state["device"] = "phone" if text == "1" else "emulator"
            avds = available_avds()
            if len(avds) > 1:
                state["avds"] = avds
                state["step"] = "avd"
                choices = "\n".join(f"{n} {name}" for n, name in enumerate(avds, 1))
                await self._send_message(chat_id, f"Which AVD?\n{choices}")
                return
            state["avd"] = avds[0] if len(avds) == 1 else None
            state["step"] = "confirm"
            scheduled = state["scheduled"]
            last_run = state["last_run"]
            frequency = state["frequency"]
            frequency_text = (
                "Once" if frequency == "once"
                else "Every day" if frequency == "daily"
                else f"For {frequency.replace('days:', '')} days"
            )
            last_text = (
                "no end date"
                if last_run is None
                else last_run.strftime("%a %b %d, %Y at %I:%M %p")
            )
            await self._send_message(
                chat_id,
                f"Summary\n"
                f"Task: {state['task']}\n"
                f"Time: {format_time(state['time_code'])}\n"
                f"Frequency: {frequency_text}\n"
                f"Device: {'Phone' if state['device'] == 'phone' else 'Emulator'}\n"
                f"First run: {scheduled.strftime('%a %b %d, %Y at %I:%M %p')}\n"
                f"Last run: {last_text}\n"
                "Confirm? Reply yes or no.",
            )
        elif step == "avd":
            try:
                avd_index = int(text)
            except ValueError:
                await self._send_message(chat_id, "Choose an AVD by number.")
                return
            avds = state.get("avds", [])
            if avd_index < 1 or avd_index > len(avds):
                await self._send_message(chat_id, "Choose an AVD by number.")
                return
            state["avd"] = avds[avd_index - 1]
            state["step"] = "confirm"
            scheduled = state["scheduled"]
            last_run = state["last_run"]
            frequency = state["frequency"]
            frequency_text = (
                "Once" if frequency == "once"
                else "Every day" if frequency == "daily"
                else f"For {frequency.replace('days:', '')} days"
            )
            last_text = "no end date" if last_run is None else last_run.strftime("%a %b %d, %Y at %I:%M %p")
            await self._send_message(
                chat_id,
                f"Summary\nTask: {state['task']}\nTime: {format_time(state['time_code'])}\n"
                f"Frequency: {frequency_text}\n"
                f"Device: {'Phone' if state['device'] == 'phone' else 'Emulator'}\n"
                f"AVD: {state['avd']}\n"
                f"First run: {scheduled.strftime('%a %b %d, %Y at %I:%M %p')}\n"
                f"Last run: {last_text}\nConfirm? Reply yes or no.",
            )
        elif step == "confirm":
            if text.lower() not in {"y", "yes", "n", "no"}:
                await self._send_message(chat_id, "Confirm? Reply yes or no.")
                return
            if text.lower() in {"n", "no"}:
                self._schedule_setup.pop(user_id, None)
                await self._send_message(chat_id, "Schedule cancelled.")
                return
            item = add_task(
                state["task"],
                state["scheduled"],
                state["last_run"],
                state["frequency"],
                state["device"],
                state.get("avd"),
            )
            if ensure_launchagent_from_settings(self.settings):
                await self._send_message(chat_id, f"Scheduled: {item['task']}")
            else:
                await self._send_message(
                    chat_id,
                    "Task saved, but automatic launchd installation failed.",
                )
            self._schedule_setup.pop(user_id, None)

    async def _start_task(
        self,
        goal: str,
        update: Update,
        pairing: Pairing,
        *,
        shortcut: Shortcut | None = None,
    ) -> None:
        chat = update.effective_chat
        assert chat is not None
        run, busy = self.coordinator.claim("telegram", goal, pairing.user_id)
        if run is None:
            await self._send_message(chat.id, busy or "A task is already running.")
            return
        reporter = ProgressReporter(
            self, chat.id, goal, self.settings.telegram_progress
        )
        await reporter.start()
        worker = threading.Thread(
            target=self._telegram_worker,
            args=(run, reporter, shortcut),
            name=f"phil-task-{pairing.user_id}",
            daemon=True,
        )
        worker.start()

    def _telegram_worker(
        self, run: _Run, reporter: ProgressReporter, shortcut: Shortcut | None
    ) -> None:
        started = time.monotonic()
        from phil.scheduled_tasks import run_process_lock

        def confirm(message: str) -> bool:
            return self._telegram_confirm(run, reporter.chat_id, message)

        def confirm_action(message: str, action: Action, password: bool) -> bool:
            return self._telegram_confirm_action(
                run,
                reporter.chat_id,
                message,
                action.name,
                action.target,
                action.text,
                password,
            )

        try:
            with run_process_lock() as acquired:
                if not acquired:
                    from phil.agent import RunResult, RunStatus
                    result = RunResult(RunStatus.FAILED, 0, "Another Phil task is already controlling the device.")
                elif shortcut is None:
                    result = self.agent.run(
                        run.goal,
                        should_stop=run.stop.is_set,
                        event_hook=reporter.publish,
                        confirm=confirm,
                        confirm_action=confirm_action,
                    )
                else:
                    result = self.agent.run_shortcut(
                        shortcut,
                        should_stop=run.stop.is_set,
                        event_hook=reporter.publish,
                        confirm=confirm,
                        confirm_action=confirm_action,
                    )
            if self.loop is not None and self.loop.is_running():
                future = asyncio.run_coroutine_threadsafe(
                    reporter.finish(result, time.monotonic() - started), self.loop
                )
                try:
                    future.result(timeout=10)
                except Exception:
                    logger.warning("Telegram task result could not be delivered.")
        except Exception:
            logger.exception("Unexpected error in Telegram task.")
            if self.loop is not None and self.loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    self._send_message(reporter.chat_id, "✗ Failed: Phil could not complete the task."),
                    self.loop,
                )
        finally:
            self._deny_confirmations(run.user_id)
            self.coordinator.release(run)

    def _telegram_confirm(
        self, run: _Run, chat_id: int, _message: str
    ) -> bool:
        return self._wait_for_confirmation(
            run, chat_id, "Phil needs confirmation before continuing."
        )

    def _telegram_confirm_action(
        self,
        run: _Run,
        chat_id: int,
        _message: str,
        name: str,
        target: str | None,
        text: str | None,
        password: bool,
    ) -> bool:
        phrase = ProgressReporter(
            self, chat_id, "", "steps"
        )._friendly_action(
            {"name": name, "target": target, "text": text, "password": password}
        )
        return self._wait_for_confirmation(
            run, chat_id, f"Phil wants to: {phrase}. This may be hard to undo."
        )

    def _wait_for_confirmation(
        self,
        run: _Run,
        chat_id: int,
        message: str,
    ) -> bool:
        if not self.settings.confirm_risky and self.settings.telegram_allow_unconfirmed:
            return True
        if run.stop.is_set():
            return False
        request_id = secrets.token_urlsafe(9)
        pending = _PendingConfirmation(request_id, run.user_id or 0, chat_id)
        with self._runtime_lock:
            self._confirmations[request_id] = pending
        if self.loop is None or not self.loop.is_running():
            with self._runtime_lock:
                self._confirmations.pop(request_id, None)
            return False
        future = asyncio.run_coroutine_threadsafe(
            self._send_confirmation(pending, message), self.loop
        )
        try:
            sent = future.result(timeout=10)
        except Exception:
            sent = False
        if not sent:
            with self._runtime_lock:
                self._confirmations.pop(request_id, None)
            return False
        deadline = time.monotonic() + self.settings.telegram_confirm_timeout
        while time.monotonic() < deadline and not run.stop.is_set():
            if pending.event.wait(0.1):
                return pending.allowed
        with self._runtime_lock:
            self._confirmations.pop(request_id, None)
        status = "Denied" if run.stop.is_set() else "Timed out"
        if pending.message_id is not None:
            asyncio.run_coroutine_threadsafe(
                self._edit_confirmation(chat_id, pending.message_id, status), self.loop
            )
        return False

    async def _send_confirmation(
        self, pending: _PendingConfirmation, text: str
    ) -> bool:
        keyboard = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("Allow", callback_data=f"confirm:{pending.request_id}:allow"),
                InlineKeyboardButton("Deny", callback_data=f"confirm:{pending.request_id}:deny"),
            ]]
        )
        message = await self._send_message(pending.chat_id, text, reply_markup=keyboard)
        if message is None:
            return False
        pending.message_id = message.message_id
        return True

    async def _edit_confirmation(
        self, chat_id: int, message_id: int, status: str
    ) -> None:
        await self._edit_message(chat_id, message_id, status)

    def _deny_confirmations(self, user_id: int | None) -> None:
        with self._runtime_lock:
            pending = [
                item for item in self._confirmations.values()
                if user_id is None or item.user_id == user_id
            ]
            for item in pending:
                item.allowed = False
                item.event.set()
                self._confirmations.pop(item.request_id, None)
                if (
                    item.message_id is not None
                    and self.loop is not None
                    and self.loop.is_running()
                ):
                    asyncio.run_coroutine_threadsafe(
                        self._edit_confirmation(item.chat_id, item.message_id, "Denied"),
                        self.loop,
                    )

    async def _handle_callback(self, update: Update) -> None:
        query = update.callback_query
        user = update.effective_user
        chat = update.effective_chat
        if query is None or user is None or chat is None or chat.type != "private":
            return
        if self.pairings.authorize_and_touch(user.id, chat.id) is None:
            return
        data = query.data or ""
        parts = data.split(":")
        if len(parts) != 3:
            return
        kind, request_id, answer = parts
        if kind == "scheduled":
            from phil.scheduled_tasks import CONFIRM_ANSWER_FILE, _atomic_write
            if self.pairings.authorize_and_touch(user.id, chat.id) is None:
                return
            _atomic_write(
                CONFIRM_ANSWER_FILE,
                {
                    "id": request_id,
                    "allowed": answer == "allow",
                    "answered_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            await query.answer()
            message = getattr(query, "message", None)
            if message is not None:
                await self._edit_confirmation(
                    chat.id,
                    message.message_id,
                    "Allowed" if answer == "allow" else "Denied",
                )
            return
        if kind == "confirm":
            with self._runtime_lock:
                pending = self._confirmations.get(request_id)
                if pending is None or pending.user_id != user.id or pending.chat_id != chat.id:
                    return
                self._confirmations.pop(request_id, None)
            pending.allowed = answer == "allow"
            pending.event.set()
            await query.answer()
            if pending.message_id is not None:
                await self._edit_confirmation(
                    chat.id, pending.message_id, "Allowed" if pending.allowed else "Denied"
                )
            return
        if kind == "button":
            with self._runtime_lock:
                pending_action = self._buttons.get(request_id)
                if (
                    pending_action is None
                    or pending_action.user_id != user.id
                    or pending_action.chat_id != chat.id
                ):
                    return
                self._buttons.pop(request_id, None)
            await query.answer()
            if answer != "yes":
                await self._edit_message(chat.id, pending_action.message_id, "Denied")
                return
            result = pending_action.callback()
            await self._edit_message(chat.id, pending_action.message_id, result)

    async def _ask_inline_action(
        self,
        chat_id: int,
        user_id: int,
        text: str,
        callback: Callable[[], str],
        *,
        yes_label: str = "Yes",
        no_label: str = "Cancel",
    ) -> None:
        request_id = secrets.token_urlsafe(9)
        markup = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton(yes_label, callback_data=f"button:{request_id}:yes"),
                InlineKeyboardButton(no_label, callback_data=f"button:{request_id}:no"),
            ]]
        )
        message = await self._send_message(chat_id, text, reply_markup=markup)
        if message is not None:
            with self._runtime_lock:
                self._buttons[request_id] = _PendingButtonAction(
                    request_id, user_id, chat_id, message.message_id, callback
                )

    async def _revoke_command(
        self, command: str, argument: str, update: Update, current: Pairing
    ) -> None:
        chat = update.effective_chat
        user = update.effective_user
        assert chat is not None and user is not None
        pairings = self.pairings.list()
        if command == "/unpair":
            selected = [current]
            label = "your Telegram device"
        elif argument.lower() == "all":
            selected = pairings
            label = "all paired Telegram devices"
        else:
            try:
                number = int(argument)
            except ValueError:
                await self._send_message(chat.id, "Usage: /revoke <number|all> or /unpair")
                return
            if number < 1 or number > len(pairings):
                await self._send_message(chat.id, "No paired device with that number.")
                return
            selected = [pairings[number - 1]]
            label = f"{selected[0].display_name}'s Telegram device"
        if not selected:
            await self._send_message(chat.id, "No paired devices.")
            return

        def revoke() -> str:
            try:
                if argument.lower() == "all" and command == "/revoke":
                    removed = self.pairings.revoke_all()
                elif command == "/unpair":
                    removed_one = self.pairings.revoke_user(current.user_id)
                    removed = [removed_one] if removed_one is not None else []
                else:
                    removed_one = self.pairings.revoke_number(int(argument))
                    removed = [removed_one] if removed_one is not None else []
            except TelegramStateError as exc:
                logger.error("Telegram pairing state error: %s", exc)
                return "Could not update pairing state. Check Phil's terminal."
            for pairing in removed:
                if pairing is not None:
                    self._revoke_effects(pairing)
                    logger.info("Revoked Telegram pairing for user %d.", pairing.user_id)
            return f"Revoked {len(removed)} device(s)." if removed else "Device was already removed."

        await self._ask_inline_action(
            chat.id, user.id, f"Revoke access for {label}?", revoke
        )

    async def _save_shortcut(self, name: str, update: Update) -> None:
        chat = update.effective_chat
        user = update.effective_user
        assert chat is not None and user is not None
        if not name:
            await self._send_message(chat.id, "Usage: /save <name>")
            return
        run = self.agent.last_run
        if run is None or not run.completed:
            await self._send_message(chat.id, "Cannot save: there is no completed run.")
            return
        if run.password_type_targeted:
            await self._send_message(chat.id, "Cannot save: the run typed into a password field.")
            return

        def save(overwrite: bool) -> str:
            try:
                self.shortcut_store.save(name, run, overwrite=overwrite)
            except ShortcutError as exc:
                return f"Cannot save shortcut: {exc}"
            return f"Saved shortcut {name!r}. Typed text is stored in plain text in the shortcut file."

        try:
            exists = self.shortcut_store.exists(name)
        except ShortcutError as exc:
            await self._send_message(chat.id, f"Cannot save shortcut: {exc}")
            return
        if exists:
            await self._ask_inline_action(
                chat.id,
                user.id,
                f"Shortcut {name!r} exists. Overwrite it?",
                lambda: save(True),
            )
        else:
            await self._send_message(chat.id, save(False))

    async def _delete_shortcut(self, reference: str, update: Update) -> None:
        chat = update.effective_chat
        user = update.effective_user
        assert chat is not None and user is not None
        if not reference:
            await self._send_message(chat.id, "Usage: /delete <number|name>")
            return
        try:
            shortcut = self.shortcut_store.load(reference)
        except ShortcutError as exc:
            await self._send_message(chat.id, f"Shortcut not found: {exc}")
            return

        def delete() -> str:
            try:
                self.shortcut_store.delete(shortcut.name)
            except ShortcutError as exc:
                return f"Could not delete shortcut: {exc}"
            return f"Deleted shortcut {shortcut.name!r}."

        await self._ask_inline_action(
            chat.id,
            user.id,
            f"Delete shortcut {shortcut.name!r} ({len(shortcut.steps)} steps)?",
            delete,
        )

    def _revoke_effects(self, pairing: Pairing) -> None:
        self.coordinator.revoke_user(pairing.user_id)
        self._deny_confirmations(pairing.user_id)
        with self._runtime_lock:
            button_actions = [
                action for action in self._buttons.values()
                if action.user_id == pairing.user_id
            ]
            for action in button_actions:
                self._buttons.pop(action.request_id, None)
                if self.loop is not None and self.loop.is_running():
                    asyncio.run_coroutine_threadsafe(
                        self._edit_message(
                            action.chat_id, action.message_id, "Denied"
                        ),
                        self.loop,
                    )
        if self.loop is not None and self.loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._send_message(pairing.chat_id, "Your access to Phil was revoked."),
                self.loop,
            )

    async def _status_text(self) -> str:
        current = self.coordinator.current
        task = f"running: {current.goal[:100]}" if current else "idle"
        serial = self.device.serial or "disconnected"
        try:
            connected = any(
                item_serial == self.device.serial and state == "device"
                for item_serial, state in await asyncio.to_thread(
                    list_devices, self.settings.adb_path
                )
            )
        except DeviceError:
            connected = False
        masked_serial = "…" + serial[-4:] if serial != "disconnected" else serial
        return (
            f"Phone: {'connected' if connected else 'not connected'} ({masked_serial})\n"
            f"Screen backend: {self.device.backend}\n"
            f"Task: {task}\n"
            f"Paired devices: {len(self.pairings.list())}"
        )

    def _devices_text(self, user_id: int) -> str:
        pairings = self.pairings.list()
        if not pairings:
            return "No paired Telegram devices."
        return "\n".join(
            f"{index}. {item.display_name} (@{item.username or 'unknown'})"
            f"{' — this device' if item.user_id == user_id else ''}"
            for index, item in enumerate(pairings, 1)
        )

    def _shortcuts_text(self) -> str:
        shortcuts = self.shortcut_store.list_shortcuts()
        if not shortcuts:
            return "No shortcuts saved."
        return "Saved shortcuts:\n" + "\n".join(
            f"{number}. {item.name}" for number, item in enumerate(shortcuts, 1)
        )

    @staticmethod
    def _help_text() -> str:
        return (
            "Phil on Telegram\n"
            "Send plain text to start a phone task.\n"
            "/help — show commands\n"
            "/pair — pair this account using the terminal code\n"
            "/paired — paired Telegram accounts\n"
            "/status — phone and task status\n"
            "/devices — paired Telegram accounts\n"
            "/stop — stop the current task\n"
            "/list — list saved shortcuts\n"
            "/run <number|name> — replay a shortcut\n"
            "/save <name> — save the last completed run\n"
            "/delete <number|name> — delete a shortcut\n"
            "/schedule [list|delete <number> [number ...]|delete all] — schedule a task\n"
            "/revoke <number|all> — revoke a paired device\n"
            "/unpair — revoke this device\n"
            "/screenshot — take a screenshot (if enabled)"
        )

    def _date(self, raw: str) -> str:
        try:
            return datetime.fromisoformat(raw).date().isoformat()
        except ValueError:
            return raw[:10]

    def _relative(self, raw: str) -> str:
        try:
            stamp = datetime.fromisoformat(raw)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
        except ValueError:
            return "unknown"
        seconds = max(0, int((datetime.now(timezone.utc) - stamp).total_seconds()))
        if seconds < 60:
            return "just now"
        if seconds < 3600:
            return f"{seconds // 60} min ago"
        if seconds < 86400:
            return f"{seconds // 3600} hr ago"
        return f"{seconds // 86400} days ago"
