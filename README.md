<p align="center">
  <img src="assets/phil-banner.webp" alt="Phil" width="600">
</p>

<p align="center">
  <b>Video calling on WhatsApp</b><br>
  <img src="assets/demo-whatsapp-video-call.gif" alt="Video calling on WhatsApp" width="600">
</p>

# Phil — Phone Human Interaction Layer

**Phil is an AI agent that operates your Android phone from your computer.** You type a goal in the terminal ("turn on dark mode", "message David that I'm on my way"), and Phil reads the screen, decides what to tap, type or swipe, and does it — one step at a time — until the job is done.

Built by **David Aluu**. Released under the [MIT License](LICENSE).

> This is the pure-Python, ADB-based edition of Phil. The original ran as an Android app plus a Node server. Here, a single Python program on your computer does both jobs and talks to the phone over USB or Wi-Fi.

## Quick start

1. Install Python 3.10+ and Android Platform-Tools. Enable **USB debugging** on your Android phone, connect it, then check `adb devices` shows it as `device`.
2. Clone Phil and enter the project folder:
   ```bash
   git clone https://github.com/davidaluu/Phil.git
   cd Phil
   ```
3. Create a virtual environment with `python -m venv .venv` (Windows) or `python3 -m venv .venv` (macOS/Linux). Activate it with `.venv\Scripts\Activate.ps1` (PowerShell), `.venv\Scripts\activate.bat` (Windows cmd), or `source .venv/bin/activate` (macOS/Linux), then run `python -m pip install -r requirements.txt`.
4. Copy `.env.example` to `.env` (`cp .env.example .env`, or `Copy-Item .env.example .env` in PowerShell) and set `API_KEY`. The `.env` file is git-ignored.
5. Run a task with `python main.py "open Settings and turn on dark mode"`, or start interactive mode with `python main.py`.

On Xiaomi, Redmi, and POCO phones, also enable **USB debugging (Security settings)**. For wireless setup and platform-specific ADB installation, see [device setup](#device-setup).

---

## Table of contents

1. [Quick start](#quick-start)
2. [How it works](#how-it-works)
3. [Requirements and device setup](#requirements)
4. [Operating Phil](#operating-phil)
5. [Use Phil from Claude Code, Codex and other agents](#use-phil-from-claude-code-codex-and-other-agents)
6. [Doctor](#doctor)
7. [Writing good tasks](#writing-good-tasks)
8. [Logging and reports](#logging-and-reports)
9. [Settings](#settings)
10. [Telegram](#telegram)
11. [Safety and privacy](#safety-and-privacy)
12. [Troubleshooting](#troubleshooting)
13. [Limitations](#limitations-and-differences-from-the-android-app)
14. [Under the hood](#under-the-hood)
15. [Development and tests](#development-and-tests)
16. [License](#license)
17. [Experimental Live mode](#experimental-live-mode)

---

## How it works

```
 you type a task
       │
       ▼
 ┌───────────┐   goal    ┌────────────┐
 │  main.py  │ ────────► │  agent.py  │  ◄── the loop
 └───────────┘           └─────┬──────┘
                               │ 1. plan   (model: break the goal into steps)
                               │ 2. look   (read + prune + diff the screen)
                               │ 3. decide (model: pick ONE next action)
                               │ 4. act    (tap / type / scroll / key)
                               │ 5. wait   (let animations finish) → back to 2
              ┌────────────────┼─────────────────┐
              ▼                ▼                 ▼
        phil/screen.py    phil/model.py     phil/adb.py
        prune, hash,      any OpenAI-       uiautomator2 (fast)
        diff the UI       compatible API    or plain ADB (fallback)
```

1. **Plan.** The model turns your goal into at most 20 steps by default (`MAX_PLAN_STEPS` can change the limit).
2. **Look.** Phil reads the phone's accessibility tree, strips the noise (status bar, keyboard keys, decorative images, empty layouts), and fingerprints it with an MD5 hash.
3. **Send the screen.** Phil sends a full tree on the first step, app or major screen changes, and unchanged screens. Otherwise it sends an ADDED / REMOVED / CHANGED diff. Set `ALWAYS_SEND_FULL_TREE=true` to send the full tree every step.
4. **Decide.** The model returns one JSON action, such as `{"action": "click", "target": "com.whatsapp:id/send"}`.
5. **Act.** Phil performs it on the phone, waits for the screen to settle, and repeats until the model says it is done, gets stuck, or the step limit is reached.

---

## Requirements

| What | Details |
|------|---------|
| Computer | Windows, macOS or Linux |
| Python | 3.10 or newer |
| ADB | Android Platform-Tools |
| Phone | Android with USB debugging. Android 11+ recommended |
| Cable or Wi-Fi | USB cable, or Wi-Fi on the same network for wireless debugging |
| API access | A key for any OpenAI-compatible API (OpenAI, a local server such as Ollama, etc.) |

### Device setup

Enable Developer options by tapping **Build number** seven times in **Settings → About phone**, then turn on **USB debugging** in Developer options. Connect the phone and accept its *Allow USB debugging?* prompt.

Install ADB if it is not already available:

| System | Command |
|--------|---------|
| **Windows** | Download [SDK Platform-Tools](https://developer.android.com/tools/releases/platform-tools), unzip it, and add the folder to `PATH` (or set `ADB_PATH` to the full path of `adb.exe`) |
| **macOS** | `brew install android-platform-tools` |
| **Linux (Debian/Ubuntu)** | `sudo apt update && sudo apt install adb` |

For wireless debugging on Android 11+, enable **Wireless debugging**, pair using `adb pair <ip>:<pairing-port>`, then connect with `adb connect <ip>:<port>`. Set `DEVICE_SERIAL=<ip>:<port>` in `.env` if multiple devices are connected.

```bash
adb devices
```

If ADB reports `unauthorized`, unlock the phone and accept the debugging prompt. If no device appears, check the cable, port, or wireless connection.

---

## Operating Phil

### Interactive mode

```bash
python main.py
```

Type a task and press Enter. When it finishes, you get a new `Task>` prompt. Type `exit` (or press Ctrl+D) to quit.

At the `Task>` prompt, type `emulator` to start and switch to an Android virtual device. Use `emulator <name>` to select a specific AVD directly; type `phone` to switch back to the real phone. Set `EMULATOR_PATH` in `.env` when the emulator executable is outside your Android SDK.

When Phil starts an emulator, it always launches headlessly with `-no-window
-no-audio -no-boot-anim` and pins every ADB command to that emulator serial.
Set `EMULATOR_BOOT_TIMEOUT` in `.env` to change the boot wait (default: 180
seconds). If booting fails, Phil wakes the device, retries once with
`-no-snapshot-load`, and shuts down only an emulator that Phil started.

### One-shot mode

```bash
python main.py "open Chrome and search for lo-fi music"
```

Runs a single task, then exits. The exit code is `0` on success, so you can script it.

### Stopping a task

Press **Ctrl+C**. Phil stops the run and, in interactive mode, returns to the prompt.

### Shortcuts

After a task completes in interactive mode, save its successful actions with `save <name>`.
Phil refuses to save an incomplete run or any run that typed into a password field. If the
name already exists, Phil asks before replacing it. `list` shows saved shortcuts, and
`run <number>` or `run <name>` replays one. `delete <number>` or `delete <name>` shows
the shortcut name and step count before asking for confirmation; answering anything other
than `y` or `yes` cancels. A successful deletion prints the updated list.

From the command line, use `python main.py --list-shortcuts`, `python main.py --run "dark
mode"`, or `python main.py --delete "dark mode"`. Deletion asks the same confirmation;
pass `--yes` to skip it.

Replay does not call the model while each screen check and action succeeds. Before every
recorded action, Phil reads the current screen and checks how many of that step's recorded
element keys remain present. The minimum matching fraction is `SHORTCUT_OVERLAP` (default
`0.75`). If the screen differs too much or an action fails, Phil warns and continues from
that step with the stored goal and plan using the normal AI loop. Risky-action confirmations
still apply during replay.

Adaptive settling is optional. Set `SETTLE_MODE=adaptive` to stop waiting after consecutive
identical reads of the pruned, rendered screen. `SETTLE_MODE=fixed` (the default) preserves
the existing `STABILIZE_DELAY` behavior. The adaptive minimum, poll interval, hard maximum,
and required stable reads are controlled by `SETTLE_MIN_SECONDS`, `SETTLE_POLL_SECONDS`,
`SETTLE_MAX_SECONDS`, and `SETTLE_STABLE_READS`.

Shortcuts are individual JSON files in `SHORTCUTS_DIR` (default `shortcuts/`), which is
git-ignored. Each file stores its name, goal, plan, creation time, and action steps with
screen keys. Phil does not add the device serial or API key, but goals, targets, and typed
text can contain personal details. **Typed text is included in the action data as plain
text**, so keep shortcut files private. A hand-written format example is in
[`examples/shortcuts/`](examples/shortcuts/).

### Command-line options

| Option | Meaning |
|--------|---------|
| `-s`, `--serial SERIAL` | Use a specific phone (overrides `DEVICE_SERIAL`) |
| `--max-steps N` | Step limit for each task (overrides `MAX_STEPS`) |
| `-y`, `--yes` | Skip confirmations for risky actions and shortcut deletion |
| `--log-level LEVEL` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `--list-devices` | Show connected phones and exit |
| `--list-apps` | Show installed launchable apps and exact Android package names |
| `--list-shortcuts` | List saved shortcuts and exit |
| `--run NAME` | Replay a saved shortcut |
| `--delete NAME` | Delete a saved shortcut |
| `--version` | Print the version |

### App launching

Phil first checks `known_apps.json` for canonical names and nicknames, then checks
which package variants are installed and verifies the foreground package. If that
fails, it resolves an exact installed-app label and finally opens the home screen
and clicks the requested text. Phone-maker apps such as Camera, Gallery, Phone,
Messages, Calendar, and Clock intentionally are not in the table because package
names vary by manufacturer.

Run `python main.py --list-apps` to print launchable labels and package names.
Edit `known_apps.json` to add your own entries; mistakes produce a clear error
rather than silently guessing:

```json
{
  "apps": [
    {
      "name": "My App",
      "nicknames": ["MA"],
      "packages": ["com.example.app", "com.example.app.variant"]
    }
  ]
}
```

Set `KNOWN_APPS_FILE` to use another table. `APP_CACHE_DIR` stores a per-device
disk cache, refreshed after misses or after `APP_CACHE_DAYS` (7 by default).

## Use Phil from Claude Code, Codex and other agents

Install Phil and enable USB debugging on your phone, then check the connection:

```bash
uv tool install git+https://github.com/davidaluu/Phil.git
phil devices
```

Register the bundled skill with Claude Code or Codex:

```bash
mkdir -p ~/.claude/skills/phil && phil skill > ~/.claude/skills/phil/SKILL.md
mkdir -p "${CODEX_HOME:-$HOME/.codex}/skills/phil" && phil skill > "${CODEX_HOME:-$HOME/.codex}/skills/phil/SKILL.md"
```

An agent session looks like `phil screen`, decide on one action, `phil act '{"action":"click","target":"Settings"}'`, then `phil screen` to verify. Or use `phil run "Open Settings and turn on dark mode"` for Phil's own model.

Prompt to give your agent:

```text
Install Phil from https://github.com/davidaluu/Phil with uv, register its skill with `phil skill`, check my phone with `phil devices`, and ask before any consequential action.
```

## Doctor

Run `phil doctor` for a read-only setup check. It checks Python and package
installation, ADB and connected phones, a pruned screen read, the configured
screen backend, `.env` and Phil settings, the optional API key and model
configuration, Telegram state, local storage permissions, the bundled skill,
and Git ignore rules. It does not tap, type, change settings, or read screen
text into its output. It never prints API keys, bot tokens, pairing codes, or
full phone serials or `.env` values. `--deep` starts uiautomator2 and reads one
screen; the first start may install uiautomator2's helper app on the phone.

```text
Phil doctor

  ✓ Python 3.12.3.
  ✓ ADB found (version 1.0.41).
  ✓ Screen read returned 42 pruned elements in 0.8s.
  ! Phil is configured to prefer uiautomator2; it was not started because --deep is off.
      Fix: Run `phil doctor --deep` to test uiautomator2.
  ! API key is missing or is a placeholder; it is needed for `phil run`, not `phil screen` or `phil act`.
      Fix: Set API_KEY in `.env` only if you plan to use `phil run`.
  ...

  No failures, 2 warning(s)
```

Options: `--serial SERIAL` selects a phone; `--json` prints machine-readable
output; `--report` prints a pasteable Markdown report; `--deep` tests
uiautomator2; `--api` makes one model test call and checks Telegram with
`getMe`; `--strict` makes warnings return a failure exit code. The normal
doctor run does not contact the model or Telegram.

Exit codes are `0` for no failures, `1` for one or more failures, and also `1`
for warnings when `--strict` is used. Warnings otherwise still return `0`.
`--json` has stable top-level fields `phil_version`, `ok`, `summary`, and
`checks`. The summary fields are `passed`, `warnings`, `failures`, and
`skipped`. Each check contains `id`, `name`, `status`, `detail`, and `fix`.
Check IDs, in order, are `python`, `install`, `packages`, `adb`, `devices`,
`phone_screen`, `backend`, `env`, `settings`, `api_key`, `model_config`,
`api_call`, `telegram`, `storage`, `skill`, and `git_hygiene`. The `api_call`
check is skipped unless `--api` is requested. `--report` replaces phone serials
with aliases, shortens home paths, and includes the line
“No API keys, tokens or personal data are included.”

```bash
phil doctor
phil doctor --serial R58M123ABC --json
phil doctor --deep
phil doctor --api --report
python main.py --doctor --json
```

### Exit codes

`0` success · `1` task failed or stuck · `2` configuration error · `3` phone or ADB error · `130` interrupted.

### Confirmations

By default (`CONFIRM_RISKY=true`) Phil asks before it does something hard to undo:

```
! This looks like a 'send' control and may be hard to undo.
  Phil wants to run: click target='com.whatsapp:id/send'
  Allow this? [y/N]
```

It also asks whenever the model itself returns a `confirm` action before a final, irreversible step. Anything other than `y` or `yes` counts as **no**, and the run stops. Once you approve one of the model's own `confirm` questions, Phil stops asking about risky buttons for the rest of that task (approving a single risky button does not do this). Use `--yes` or `CONFIRM_RISKY=false` for fully hands-off runs.

---

## Writing good tasks

Be specific, name the app, and say what "done" looks like.

| Instead of | Try |
|------------|-----|
| "Do something with WhatsApp" | "Open WhatsApp and send David the message: I'm on my way" |
| "Fix my settings" | "Open Settings and turn on dark mode" |
| "Find a video" | "Open YouTube, search for lo-fi music, and play the first result" |

Tips:

- One goal per task. Chain goals by running tasks one after another.
- Include exact text you want typed, in the task itself.
- Phil can only use what is on screen. Make sure the app is installed and you are signed in.
- For anything involving money or messages to other people, leave confirmations on.

---

## Reading the terminal output

```
20:41:02 INFO     Goal: turn on dark mode in Settings
20:41:05 INFO     Plan:
                    1. Open Settings
                    2. Scroll down and tap Display
                    3. Find the Dark mode toggle and turn it on
20:41:05 INFO     Step 1/30 | plan step 1/3: Open Settings
20:41:06 INFO     Screen: changed; sending full (first step); 24 elements; hash 3fa91c2e
20:41:08 INFO     Action: launch_app package=com.android.settings  (Open Settings app)
20:41:08 INFO     Result: Launched com.android.settings.
20:41:11 INFO     Plan step done. Next: 2/3 Scroll down and tap Display
```

| Line | Meaning |
|------|---------|
| `Step n/N` | Current step out of the step limit, and which plan step you are on |
| `Screen:` | Whether the screen changed since the last action (from the MD5 hash), whether Phil sent the **full** tree or only a **diff**, why, the overlap with the previous screen, the element count and a short hash |
| `Action:` | What the model chose, with its short reason |
| `Result:` | What happened on the phone; `FAILED` results are shown as warnings |
| `[completed]` etc. | Final status: `completed`, `stuck`, `failed`, `max_steps` or `aborted` |

---

## Logging and reports

Everything Phil does is logged to the terminal. Set the detail level with `LOG_LEVEL` in `.env` or `--log-level` on the command line:

| Level | Shows |
|-------|-------|
| `ERROR` | Only failures |
| `WARNING` | Failures plus recoverable problems (a failed tap, backend fallback, an unusable plan) |
| `INFO` *(default)* | The story above: plan, steps, screen decisions, actions, results |
| `DEBUG` | Everything, including each ADB command, the model name, a truncated model reply and full tracebacks |

To keep a permanent record, set `LOG_FILE=phil.log`. The file rotates automatically (about 1 MB, 3 backups) and is ignored by git.

**What errors look like.** Phil reports problems in plain language with a hint on how to fix them:

- **Phone/ADB:** ADB not found · no phone detected · several phones connected · device `unauthorized` · `uiautomator dump` failed · uiautomator2 helper could not start (Phil falls back to plain ADB and says so)
- **Model/API:** rejected API key · wrong model name or endpoint · rate limited · timeout · cannot reach the API · reply was not valid JSON
- **Actions:** element not found · invalid action returned by the model · app not installed · text the fallback cannot type

Transient problems are retried. After four failures in a row Phil stops with `failed` instead of looping forever.

API keys of at least eight characters are redacted from Phil's logs. Action summaries can include the first 30 characters of typed text, regardless of device backend; `DEBUG` logs also include a truncated model reply. See [Safety and privacy](#safety-and-privacy) before enabling file logging or sharing logs.

Every task is recorded as one private JSON file in `RECORDS_DIR` (default
`records/`). Generated reports go in `REPORTS_DIR` (default `reports/`). Both
folders are git-ignored. Run records are not automatically deleted; `RETENTION_DAYS`
is currently read from configuration but is not applied. The cleanup helper preserves
records marked `"keep": true`, but Phil does not currently call it automatically.
Password-field text is omitted from recorded action data. `HIDE_PRIVATE_TEXT=true`
also hides typed and on-screen text in new records.

In interactive mode, type `print log` and choose 1–6 for the requested time
frame. The same choices are available from the command line:

```bash
python main.py --print-log 1
python main.py --print-log 6 --report-output my-reports --no-open
python main.py --examples-report
```

The generated HTML report is standalone: it needs no internet connection,
external fonts or libraries, and can be saved, printed or opened directly.
Records and reports can contain on-screen text, goals and typed text. Set
`HIDE_PRIVATE_TEXT=true` before creating records you plan to share, inspect
records and reports before sharing, and delete private files with your file
manager when no longer needed. Example reports use separate sample data.

Preview the harmless illustrative report with `python main.py --examples-report`.
The format and fields are explained in
[`examples/runs/README.md`](examples/runs/README.md).

---

## Experimental Live mode

Live mode uses OpenAI GPT-Live-1.2 for visual interpretation and client delegation. Phil captures one fixed-size ADB video stream, opens a WebRTC video connection, validates delegated JSON actions, and executes coordinate actions through ADB. It does not read or prune the accessibility/UI tree.

Enable it with one setting:

```dotenv
PHIL_LIVE_MODE=true
```

Set `false` (the default) to restore today's normal accessibility-based Phil unchanged. Switching modes requires no code or command change.

Recommended requirements: Python 3.10+, ADB, an Android device, `uv sync`, and an OpenAI API key with GPT-Live access. Live mode is video-led and sends no microphone input: it uses a silent `aiortc.AudioStreamTrack` because GPT-Live currently rejected offers without an audio media section. Incoming model audio is discarded with `MediaBlackhole`.

Phil detects the phone display every Live session, preferably through uiautomator2 and then via `adb -s SERIAL shell wm size`. Override size is preferred over Physical size. It preserves aspect ratio, limits the longest stream side to `LIVE_VIDEO_MAX_SIZE` (default `1280`, never upscale), and rounds both dimensions to even values. The exact dimensions are included in the Live prompt. Leave `LIVE_VIDEO_WIDTH` and `LIVE_VIDEO_HEIGHT` blank for automatic sizing. If both are set, they form a fixed manual override; Phil warns when that ratio differs from the detected phone. Rotation and display-size changes reconfigure capture and tell the model the new stream and real display sizes.

Run it normally:

```bash
python main.py "open Settings"
# or: python main.py
```

Limits and estimates:

- `LIVE_MAX_MINUTES` defaults to `15`
- `LIVE_MAX_ACTIONS` defaults to `100`
- `LIVE_SETTLE_SECONDS` defaults to `0.4` and is used instead of the normal UI settle delay
- `LIVE_ACTION_WAIT_SECONDS` defaults to `2.0` and controls how long Phil waits for the next exact transcript action
- `LIVE_RATE_PER_MINUTE_USD` defaults to `0.07`
- The terminal prints elapsed minutes and an estimated live-session cost as it runs.
- OpenAI documented WebRTC initialization credits 15 seconds toward session duration; the estimate includes that startup time once.
- Backend model/tool usage is billed separately and is not included.

Risky actions still require confirmation. Live mode uses the action reason and goal for a risk check because it has no UI tree.

Run the tap harness:

```bash
python tools/live_tap_test.py --phase a
python tools/live_tap_test.py --phase all
```

Run the 60-second harmless protocol self-test:

```bash
python main.py --live-self-test --log-level DEBUG
```

The Live session sends the typed task as initial `role: "user"` text, waits for
`session.started`, sends `response.create`, and records received/sent event
timelines at `DEBUG`. Client delegation events are metadata-only; Phil derives
the exact action from compatibility payload fields or JSON found in the output
transcript and rejects it rather than guessing if neither exists. A missing
action is corrected to GPT-Live up to three times. All data-channel sends stay
on the aiortc event-loop thread; blocking ADB work runs in a worker thread.

The harness serves a fixed button grid at `http://127.0.0.1:8765`, reverses it through ADB, and saves JSON/Markdown reports under `reports/`.

Privacy: Live video exposes everything visible on the phone, including passwords, notifications, private text, and full app screens. Normal Phil masks and prunes the accessibility tree instead.

## Settings

Set options in `.env`; real environment variables take precedence. See the
[complete settings reference](docs/settings.md).

## Streaming plans

With `PLAN_STREAMING=true`, Phil starts acting as soon as the planner has
finished generating the first complete plan step, while the remaining steps
continue arriving in the background. This can overlap planning with the first
screen read and action. If streaming is unsupported or fails before step 1,
Phil automatically falls back to the normal planner. If it fails after steps
have arrived, Phil keeps those steps and continues against the original goal.

| Setting | Default | Meaning |
|---------|---------|---------|
| `PLAN_STREAMING` | `true` | Set to `false` to use the original wait-for-the-full-plan behavior |
| `PLAN_STEP_WAIT_TIMEOUT` | `30` | Maximum seconds to wait for a missing next step (1–300) |
| `PLAN_PREFETCH_SCREEN` | `true` | Read the first screen while step 1 is being generated |

The tradeoff is that Phil may begin with step 1 before the rest of the plan
exists, so a poorly planned task can start slightly worse than with a complete
plan. Reasoning models may also think before producing their first token; where
your provider supports it, a lower reasoning-effort setting can reduce that
initial delay.

## Telegram

Telegram is an optional remote front-end for the Python/ADB version of Phil. It
uses Telegram long polling (no webhook, server, URL or open port) in a background
thread while the usual interactive terminal remains available.

### Create a bot

1. In Telegram, open **@BotFather**, send `/newbot`, choose a display name and
   then a unique username ending in `bot`.
2. Copy the token BotFather returns. Treat it like a password; do not share it.
3. In BotFather, open the bot's settings and turn **Allow Groups** off. Phil
   ignores group and channel updates regardless, but disabling group access is
   an additional safeguard.
4. Put the token and desired options in `.env`:

   ```dotenv
   TELEGRAM_BOT_TOKEN=123456789:replace-with-your-real-token
   TELEGRAM_PROGRESS=steps
   TELEGRAM_CONFIRM_TIMEOUT=120
   TELEGRAM_MAX_TASK_CHARS=1000
   TELEGRAM_MAX_PAIRED=1
   TELEGRAM_PAIR_TTL=600
   TELEGRAM_PAIR_MAX_ATTEMPTS=5
   TELEGRAM_PAIR_EXPIRY_DAYS=30
   TELEGRAM_STATE_FILE=.phil/telegram.json
   TELEGRAM_NOTIFY_ON_START=true
   TELEGRAM_ALLOW_SCREENSHOT=false
   TELEGRAM_ALLOW_UNCONFIRMED=false
   ```

   These settings are optional except for the token when Telegram is started.
   The token is validated, redacted from Phil's logs, and never printed.

### Start and pair

Start the bot and terminal together:

```bash
uv run python main.py --telegram
# or, in an activated environment:
python main.py --telegram
```

Phil connects to the phone first. If no phone is available, startup exits with
code `3`. Once the bot connects, Phil prints its username and phone status and
shows a one-time pairing code **in the terminal only**. In Telegram, find that
bot and send the code as plain text or `/pair <code>`. The code expires after
10 minutes by default, works once, and the message containing it is deleted
after successful pairing when Telegram permits. Do not copy the code into
logs, screenshots or a shared chat.

Only paired users in private chats can control Phil. Pairings are kept in the
ignored `.phil/telegram.json` file with owner-only permissions. By default, an
account is removed after 30 days without activity. You can change the limits
in the settings below; use `TELEGRAM_PAIR_EXPIRY_DAYS=0` to disable inactivity
expiry. If nobody is paired at startup, Phil prints a code automatically. If
accounts are already paired, use the terminal `pair` command to add another
one, subject to `TELEGRAM_MAX_PAIRED`.

### Telegram commands

| Command | What it does |
|---------|--------------|
| Plain text | Start a task on the phone |
| `/start`, `/help` | Show the command list |
| `/status` | Show phone, screen backend, current task and paired-device count |
| `/devices` | List paired Telegram accounts and identify this device |
| `/stop` | Cooperatively stop the current task and deny its pending confirmation |
| `/list` | List saved shortcuts |
| `/run <number\|name>` | Replay a saved shortcut |
| `/save <name>` | Save the last completed run |
| `/delete <number\|name>` | Ask before deleting a shortcut |
| `/revoke <number\|all>` | Ask before revoking one or all paired devices |
| `/unpair` | Ask before revoking this Telegram account |
| `/screenshot` | Send a phone screenshot only when explicitly enabled |

Risky actions require **Allow** or **Deny** buttons by default. If no answer
arrives within `TELEGRAM_CONFIRM_TIMEOUT`, Phil denies the action. Only one task
can run at a time across Telegram and the terminal. The bot edits one short
status message as the task progresses; `TELEGRAM_PROGRESS=summary` shows only
the plan and final result, while `off` disables progress edits. The result is
also sent as a separate message.

### Terminal pairing and control

While `--telegram` is running, these commands work at the `Task>` prompt:

| Terminal command | What it does |
|------------------|--------------|
| `telegram status` | Show bot, phone, current task and paired-device status |
| `pair` | Generate a new terminal-only, one-use pairing code |
| `paired` | List paired accounts and their last activity |
| `revoke <number\|all>` | Confirm and revoke paired access |
| `stop` | Stop a Telegram-started task |

Typing a new task while another is running is refused. The command-line
management options work without a bot or connected phone:

```bash
python main.py --telegram-paired
python main.py --telegram-revoke 1
python main.py --telegram-revoke all --yes
```

The normal terminal task confirmations remain in the terminal. With
`--telegram`, `CONFIRM_RISKY=false` is overridden to keep confirmations on
unless `TELEGRAM_ALLOW_UNCONFIRMED=true` is explicitly set.

### Security and privacy

- The bot token is a password. If it leaks, revoke it in BotFather with
  `/revoke` and update `.env`.
- Pairing codes are single-use, expire, and are shown only in the terminal.
  Revoke an account promptly if a device is lost or access should end.
- Keep the computer on, connected to the internet, and connected to the phone.
- Telegram messages travel through Telegram's servers and are **not
  end-to-end encrypted**. Do not send private details or credentials as tasks.
- Keep confirmations enabled, especially for messages, payments and deletions.
- Screenshots can show private content. `/screenshot` is disabled unless
  `TELEGRAM_ALLOW_SCREENSHOT=true`.
- Pairing state contains Telegram account identifiers, but never stores the
  bot token, pairing code, messages or task text. Run logs and records have
  their existing privacy behavior.

### Telegram troubleshooting

| Symptom | Likely cause and fix |
|---------|----------------------|
| Bot is silent | No active pairing code is available, or this Telegram account is not paired. Type `pair` in the terminal or check `paired`. |
| Invalid token / bot cannot connect | Check `TELEGRAM_BOT_TOKEN` in `.env`; make sure the token is current and the computer has internet access. |
| `409 Conflict` | Another Phil process is polling this bot. Stop the other copy; only one copy can poll at a time. |
| Pairing code expired or locked out | Type `pair` in the terminal to invalidate the old code and print a fresh one. |
| Phone not connected | Connect and unlock the phone, accept its USB-debugging prompt, and check `adb devices`. |

## Screenshots (optional)

Phil remains text-first: accessibility-tree actions and UI diffs stay the normal path.
When `VISION_ENABLED=true`, it can request a screenshot when the pruned tree has fewer
than `VISION_MIN_ELEMENTS` elements, after `VISION_FAILURE_STREAK` consecutive failed
or repeated/no-effect actions, or when the model explicitly returns `take_screenshot`.
`VISION_MAX_PER_RUN` caps captures, including blank screens.
Today a model can choose `tap_xy` only after a screenshot is available: the automatic
screenshot conditions are `VISION_ENABLED=true` plus a sparse tree
(`element_count < VISION_MIN_ELEMENTS`) or a failure/repeat streak at least
`VISION_FAILURE_STREAK`; `take_screenshot` can also supply one. Automatic captures
stop at `VISION_MAX_PER_RUN`. Phil now blocks coordinate taps on the launcher and
requires a failed/no-match normal click fallback by default.
Screenshots are resized and sent with that model request, which can add API cost and
latency. See [Safety and privacy](#safety-and-privacy) before enabling screenshots.
`VISION_VERIFY_DONE` is accepted in configuration but currently has no effect.

---

## Safety and privacy

Phil taps, types and swipes on a **real phone** using real accounts. Treat it accordingly.

- **Screen content is sent to your configured model endpoint.** This may include messages, names, contacts, balances, or anything else visible on screen. A remote provider receives that content; with a local endpoint, it is handled by that service. Use a provider you trust, and do not run Phil while sensitive screens are open.
- **Passwords need extra care.** Text read from password fields is masked before it is sent, and password-field text is omitted from run records. But asking Phil to type a password sends it as an action, and action summaries can show up to its first 30 characters in `INFO` logs. Do not ask Phil to type secrets.
- **Keep confirmations on** for sending messages, payments, deletions and posting.
- **Prompt injection is real.** A message or web page could contain text that tries to give Phil new orders. The agent prompt tells the model to treat on-screen text as content, never instructions, but no model is perfect. Watch the terminal.
- **Logs may contain sensitive text.** At `INFO`, logs include the goal, targets, and the first 30 characters of anything Phil types. At `DEBUG` they also include truncated model replies. Treat `LOG_FILE` accordingly, and never share logs without reading them first.
- **Run records and reports are private.** They contain on-screen text and goals by default and are ignored by git. Set `HIDE_PRIVATE_TEXT=true` to hide typed text and on-screen text in future records. Check reports before sharing.
- **Your API key** should live in `.env`, which is git-ignored. Never paste it into code or screenshots.
- Phil is provided **as is**, with no warranty (see the license). You are responsible for what it does on your device.

---

## Troubleshooting

| Symptom | Likely cause and fix |
|---------|----------------------|
| `Configuration error: API_KEY is missing` | You have not created `.env`, or it still has the placeholder. See [Quick start](#quick-start). |
| `ADB executable 'adb' was not found` | ADB is not installed or not on `PATH`. See [device setup](#device-setup), or set `ADB_PATH`. |
| `No phone detected` | Cable or port problem, USB debugging off, or the phone is locked. Run `adb devices`. |
| Device shows `unauthorized` | Unlock the phone and accept the *Allow USB debugging* prompt. If it never appears: `adb kill-server`, unplug, replug. |
| `Several phones are connected` | Use `--serial`, `DEVICE_SERIAL`, or run `python main.py --list-devices` to find the serial. |
| Taps or typing do nothing (Xiaomi/Redmi/POCO) | Enable **USB debugging (Security settings)** in Developer options. |
| Warning: `Could not start uiautomator2 … falling back to plain ADB` | Phil still works, just slower. Check the phone is unlocked, then retry; allow the helper app to install. |
| `The plain-ADB fallback can only type ASCII text` | Plain ADB cannot type accents, emoji or new lines. Fix uiautomator2 (above) for full text support. |
| `The API rejected your key` | Wrong or expired key, or the key belongs to a different provider than `API_BASE_URL`. |
| `Model or endpoint not found` | Check `MODEL_NAME` and `API_BASE_URL` for typos. |
| `The API rejected the request … JSON mode` | Set `JSON_MODE=false` in `.env`. |
| `rate limit` / timeouts | Wait and retry, raise `REQUEST_TIMEOUT`, or choose a faster model. |
| `The model returned an invalid action` repeatedly | Use a stronger `AGENT_MODEL_NAME`, or set `ALWAYS_SEND_FULL_TREE=true`. |
| `Element not found: '…'` | The model guessed an id that is not on screen. Usually self-corrects; if not, try a stronger model or run with `--log-level DEBUG`. |
| `Cannot use tap_xy on the launcher/home screen` | Phil is preventing coordinate taps on the launcher. Use `launch_app` with an installed app name or click the icon by text. |
| `App '…' is not uniquely installed/resolvable` | The app name is unknown or ambiguous. Use a name shown in the installed-app prompt or the exact Android package name. |
| Wrong app opens during `launch_app` | Enable `DEBUG` logging and check requested name, label, package, exact component command, and foreground package. Phil treats MAIN/LAUNCHER entries only as launch candidates and rejects foreground mismatch. |
| Run ends `stuck` | The same action repeated with no change. Rephrase the task, make it more specific, or complete the blocking step by hand and rerun. |
| Run ends `max_steps` | The task needs more steps. Raise `MAX_STEPS`, or split the task. |
| Phil cannot see the notification shade | By default system UI is hidden from the model. Set `IGNORED_PACKAGES=none` (this also shows the status bar). |
| After an update something broke | Versions are unpinned. Run `pip list`, then pin the package that changed. |
| `pip` says *externally-managed-environment* | Create and activate a virtual environment first (see [Quick start](#quick-start)). |

For anything else, run `python main.py --log-level DEBUG` and read the last lines before the failure.

---

## Limitations and differences from the Android app

- **Slower reads.** The original Android service sensed changes instantly. Phil polls: uiautomator2 is fast; plain ADB `uiautomator dump` takes 1–3 seconds per step.
- **No reactive events.** Phil waits for the screen to settle when adaptive settling is enabled, or uses the fixed `STABILIZE_DELAY` in the default mode.
- **System UI is hidden by default**, including the notification shade and system dialogs, and animating overlays can be missed.
- **Keyboard:** typing uses uiautomator2's input method, so the on-screen keyboard is usually not visible. Use the `enter` action to submit. The soft keyboard's action keys (Enter/Search/Go/Done) are kept in the tree when a keyboard is visible.
- **Taps are coordinate taps.** The Android service tried a virtual click first and fell back to a coordinate gesture; over ADB, Phil always taps the centre of the element (climbing to the nearest clickable ancestor for plain text).
- **Fewer actions.** `copy`, `cut`, `set_selection` and `clear_focus` need Accessibility-service internals and are not available. `expand`, `collapse`, `focus` and `dismiss` are emulated with taps and swipes.
- **The model sees only changes after step one.** Unchanged elements are not repeated, so weaker models can lose track of IDs. Set `ALWAYS_SEND_FULL_TREE=true` if that happens.
- **No chat server.** The original `/chat` and `/start` endpoints (notification chat, goal extraction) are replaced by typing the task in the terminal.
- Some apps block accessibility reading (banking apps, secure screens) and appear blank to Phil.

---

## Under the hood

```
phil/
├── README.md
├── LICENSE
├── .env.example          # fake values, safe to share
├── .gitignore            # keeps your real .env off GitHub
├── requirements.txt      # runtime dependencies (unpinned)
├── requirements-dev.txt  # + pytest
├── pytest.ini
├── ruff.toml             # optional lint settings
├── main.py               # command-line entry point
├── phil/
│   ├── __init__.py
│   ├── config.py         # loads .env into a typed Settings object
│   ├── log.py            # terminal + file logging, secret redaction
│   ├── adb.py            # the phone: uiautomator2 first, plain ADB fallback
│   ├── screen.py         # parse, prune, hash, diff, overlap, target lookup
│   ├── vision.py         # optional screenshot preparation and coordinate scaling
│   ├── actions.py        # action vocabulary, validation, execution
│   ├── prompts.py        # planner and agent prompts, app hints
│   ├── model.py          # swappable OpenAI-compatible model call
│   └── agent.py          # the loop
└── tests/
```

### The screen pipeline (`phil/screen.py`)

**Pruning rules**

- Drop anything with no visible area, and anything from ignored packages (system UI by default).
- A leaf that is not clickable, focusable or scrollable is deleted — *unless it carries text or a content description*, so the model can still read labels and messages. (This is one deliberate relaxation of the original rule.)
- Empty layout containers are deleted; plain wrapper layouts are flattened.
- Images are deleted unless clickable.
- All keyboard keys are removed except the action keys (Enter, Search, Go, Done).
- Password text is masked.

**Hashing.** The pruned tree is rendered to text and hashed with MD5. A matching hash means the last action changed nothing.

**Full tree vs. diff.** Elements are identified by key: resource id, else content description, else class and text, else class and position. Duplicates are numbered `#2`, `#3`. Then:

| Situation | What the model receives |
|-----------|-------------------------|
| First step | Full tree |
| Foreground app changed | Full tree |
| Fewer than 40% of the previous elements remain (the **overlap** rule) | Full tree |
| Nothing visibly changed | Full tree, "for safety" |
| Same screen, some changes | `ADDED` / `REMOVED` / `CHANGED` diff only |

Example diff:

```
UI Changes since last action (42 elements unchanged):
ADDED elements:
  + [id:com.whatsapp:id/send] [ImageButton] "" id:com.whatsapp:id/send (clickable)
CHANGED elements:
  ~ [id:com.whatsapp:id/entry] text: "" → "Hello David"
```

### Two backends, one interface (`phil/adb.py`)

`Device` hides the reader behind one interface. uiautomator2 is the default; if it is missing or fails, Phil logs a warning and permanently switches to plain `adb` commands for the session. The two are never used at the same moment.

### App hints (`phil/prompts.py`)

`APP_HINTS` holds short, concrete lessons for specific apps (for example the WhatsApp resource ids). They are appended to both prompts. Add your own there.

---

## Slash commands and scheduled tasks

The interactive terminal and Telegram use slash commands. Plain text is always a
phone task, even when it begins with a command-like word. Available terminal
commands include `/save`, `/list`, `/run`, `/delete`, `/emulator`, `/phone`,
`/schedule`, `/help`, `/print-log`, and `/exit`; Telegram uses `/help`,
`/status`, `/devices`, `/stop`, `/list`, `/run`, `/save`, `/delete`, `/schedule`,
`/pair`, `/paired`, `/revoke`, `/unpair`, and `/screenshot`.

`/schedule` asks for the task, AM/PM time, frequency, and Phone or Emulator,
then confirms the first and last run before saving it. Use `/schedule list` and
`/schedule delete <number> [number ...]` to delete several tasks, or
`/schedule delete all` to delete every task after confirmation. On macOS, the first scheduled task
also installs a private `launchd` LaunchAgent in `~/Library/LaunchAgents` that
checks for due work every 60 seconds. Scheduled state is stored in
`~/.phil/scheduled_tasks.json`, and LaunchAgent logs are in `~/.phil/scheduled-launchd.log`.

Scheduled emulator runs use the same headless boot, serial pinning, wake, cold-
boot retry, timeout report, and cleanup behavior. To test it manually:

```bash
EMULATOR_BOOT_TIMEOUT=180 python main.py "open Chrome"
# At the interactive prompt:
emulator
```

Then verify `adb devices` shows the emulator serial as `device`, and stop only
the emulator started by Phil with `adb -s <serial> emu kill` if needed.

## Development and tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

The suite covers pruning, diffing, target resolution, action parsing and execution, config validation, model-reply parsing, the whole agent loop (with a fake phone and a scripted model), and the ADB layer (against a fake `adb` executable). No phone or API key is needed to run it.

Contributions are welcome. Please keep the existing style: type hints, docstrings, small focused functions, and a test for every behaviour you add or change.

---

## License

Phil is released under the [MIT License](LICENSE).

Copyright © 2026 David Aluu
