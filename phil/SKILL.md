# Phil Phone Control

Use Phil when you need an outside agent to inspect or operate the user's connected Android phone. Phil reads the accessibility screen and can execute one action at a time, or run a complete task with its own configured model.

## Agent loop

If a Phil command fails or the setup is uncertain, run `phil doctor --json`
first and use its check details to diagnose the problem. Do not use `--deep`
unless testing uiautomator2 is necessary; it may install a helper app on the phone.

1. Run `phil screen` and inspect the returned screen.
2. Decide on one safe next action.
3. Run `phil act '<JSON action>'`.
4. Run `phil screen` again and verify the result before continuing.

Prefer the default `phil screen` diff. Use `phil screen --full` only when the diff is insufficient.

## Commands

```sh
phil devices
phil screen
phil screen --full
phil act '{"action":"click","target":"Settings"}'
phil act '{"action":"type","target":"Search","text":"Wi-Fi"}'
phil act '{"action":"back"}'
phil run "Open Settings and turn on dark mode"
phil skill
phil doctor --json
```

Use `--serial DEVICE` to select a phone and `--json` for machine-readable output. The JSON response is:

```json
{"ok":true,"result":"...","error":null,"mode":"diff","screen":"..."}
```

`phil run` also returns `status`, `summary`, `steps`, and `seconds`. Exit codes are `0` success, `1` error, `2` human confirmation required, and `3` stuck.

## Safety

- Ask the user before anything irreversible, including sending, paying, or deleting.
- Never ask the user to paste API keys into chat.
- If an action needs confirmation, stop; Phil returns `needs_confirmation` without waiting for input.
- Stop and tell the user when stuck, or when a CAPTCHA or login requires them.
