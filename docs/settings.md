# Phil settings

Set these values in `.env` or as environment variables. When both are set,
environment variables take precedence. Defaults and validation limits below
match the settings loader in `phil/config.py`.

| Setting | Default | Meaning |
|---------|---------|---------|
| `API_KEY` | *(required)* | API key for the configured provider |
| `API_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible API endpoint |
| `MODEL_NAME` | `gpt-4o-mini` | Fallback model for planning, actions, summaries, and vision |
| `PLANNER_MODEL_NAME` | *(= `MODEL_NAME`)* | Model used to create and revise plans |
| `AGENT_MODEL_NAME` | *(= `MODEL_NAME`)* | Model used to choose actions |
| `JSON_MODE` | `true` | Request JSON-only model responses |
| `TEMPERATURE` | *(provider default)* | Optional model temperature (0–2) |
| `REQUEST_TIMEOUT` | `60` | API request timeout in seconds (minimum 1) |
| `MAX_RETRIES` | `2` | API client retries (0–10) |
| `DEVICE_SERIAL` | *(auto)* | Device serial; required when multiple phones are connected |
| `ADB_PATH` | `adb` | Path or command name for the ADB executable |
| `USE_UIAUTOMATOR2` | `true` | Prefer uiautomator2; `false` uses plain ADB |
| `IGNORED_PACKAGES` | `com.android.systemui` | Comma-separated packages omitted from the screen tree; `none` omits none |
| `MAX_STEPS` | `30` | Maximum actions per task (1–500) |
| `MAX_PLAN_STEPS` | `20` | Maximum entries in a plan (1–100) |
| `MAX_REPLAN_ATTEMPTS` | `3` | Maximum replans per task (0–20) |
| `MAX_VERIFICATION_ATTEMPTS` | `3` | Maximum completion-verification attempts (1–20) |
| `PLAN_STREAMING` | `true` | Start the task after the first complete planner step arrives; `false` uses the original wait-for-full-plan behavior |
| `PLAN_STEP_WAIT_TIMEOUT` | `30` | Maximum seconds to wait for a missing next plan step (1–300) |
| `PLAN_PREFETCH_SCREEN` | `true` | Read the first screen while the planner generates its first step |
| `STABILIZE_DELAY` | `1.0` | Base delay after actions, in seconds (0–10) |
| `SETTLE_MODE` | `fixed` | Fixed preserves the existing delay; adaptive stops after consecutive identical pruned-screen reads |
| `SETTLE_MIN_SECONDS` | `0.2` | Adaptive minimum wait before the first screen read (0–5) |
| `SETTLE_POLL_SECONDS` | `0.15` | Pause between adaptive screen reads (0.05–2) |
| `SETTLE_MAX_SECONDS` | `3.0` | Adaptive hard cap; volatile screens continue after this time (0.5–30) |
| `SETTLE_STABLE_READS` | `2` | Consecutive identical reads required to count as settled (2–5) |
| `SHORTCUTS_DIR` | `shortcuts` | Folder for saved shortcut JSON files |
| `SHORTCUT_OVERLAP` | `0.75` | Minimum matching screen-key fraction to replay a shortcut step (0–1) |
| `CONFIRM_RISKY` | `true` | Ask before risky actions and model-requested confirmations |
| `ALWAYS_SEND_FULL_TREE` | `false` | Send the full screen tree on every model step |
| `OVERLAP_THRESHOLD` | `0.4` | Below this shared-element fraction, treat the screen as new (0–1) |
| `STUCK_THRESHOLD` | `4` | Repeated actions without a screen change before stopping (1–50) |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR` |
| `LOG_FILE` | *(none)* | Optional rotating log file |
| `RECORDS_DIR` | `records` | Folder for local run-record JSON files |
| `REPORTS_DIR` | `reports` | Default folder for generated HTML reports |
| `RUN_SUMMARY` | `failed` | AI summaries for `failed`, `every`, or `never` runs |
| `SUMMARY_MODEL_NAME` | *(= `MODEL_NAME`)* | Optional model for AI run summaries |
| `HIDE_PRIVATE_TEXT` | `false` | Hide typed and on-screen text in new run records |
| `RETENTION_DAYS` | `7` | Read by configuration, but automatic run-record cleanup is not currently applied |
| `TIME_FORMAT` | `24` | Clock format in reports: `24` or `12` |
| `REPORT_OUTPUT_DIR` | *(uses `REPORTS_DIR`)* | Optional report destination override |
| `VISION_ENABLED` | `false` | Enable optional screenshot input to model requests |
| `VISION_MODEL_NAME` | *(= `AGENT_MODEL_NAME`, then `MODEL_NAME`)* | Model used for requests that include an image |
| `VISION_MAX_SIZE` | `1024` | Maximum screenshot side in pixels (256–2048) |
| `VISION_JPEG_QUALITY` | `70` | JPEG quality (30–95) |
| `VISION_MIN_ELEMENTS` | `3` | Request a screenshot when the pruned tree has fewer elements (0–1000) |
| `VISION_FAILURE_STREAK` | `2` | Request a screenshot after consecutive failures or repeated actions (1–50) |
| `VISION_MAX_PER_RUN` | `3` | Screenshot-attempt limit per task (0–20) |
| `VISION_VERIFY_DONE` | `false` | Currently parsed but unused; changing it does not affect completion verification |
| `VISION_SAVE_DIR` | *(none)* | Save prepared screenshots here when set; otherwise they are not saved |
| `APP_RESOLVER_ENABLED` | `true` | Resolve launch_app package names and app display names through the session app lookup |
| `KNOWN_APPS_FILE` | `known_apps.json` | Editable known-app table for fast direct launch; entries contain canonical name, nicknames, and package variants |
| `APP_CACHE_DIR` | `.phil/app-cache` | Directory for per-device installed launchable-app caches |
| `APP_CACHE_DAYS` | `7` | Maximum age of a disk app cache before refresh (1–365) |
| `APP_LAUNCH_DENY_PACKAGES` | Xiaomi/MIUI helper packages | Comma-separated system helper packages excluded from name lookup; `none` disables the list |
| `TAP_XY_BLOCK_ON_LAUNCHER` | `true` | Reject tap_xy while the default launcher is foreground; use launch_app or click by text |
| `TAP_XY_REQUIRE_NORMAL_CLICK_FALLBACK` | `true` | Require vision, a sparse tree, non-launcher state, and a failed/no-match normal click before tap_xy |
| `POST_TAP_VERIFY` | `true` | Verify foreground app and screen after tap_xy; return to the prior screen on unexpected state |
| `TELEGRAM_BOT_TOKEN` | *(required with `--telegram`)* | Secret token from @BotFather; validated but never printed |
| `TELEGRAM_PROGRESS` | `steps` | Telegram progress detail: `steps`, `summary` or `off` |
| `TELEGRAM_CONFIRM_TIMEOUT` | `120` | Seconds to wait for Telegram confirmation before denying (1–3600) |
| `TELEGRAM_MAX_TASK_CHARS` | `1000` | Maximum task length accepted from Telegram (1–4096) |
| `TELEGRAM_MAX_PAIRED` | `1` | Maximum paired Telegram accounts (1–100) |
| `TELEGRAM_PAIR_TTL` | `600` | Pairing-code lifetime in seconds (1–86400) |
| `TELEGRAM_PAIR_MAX_ATTEMPTS` | `5` | Wrong pairing-code attempts allowed before invalidation (1–100) |
| `TELEGRAM_PAIR_EXPIRY_DAYS` | `30` | Remove pairings after this many inactive days; `0` disables expiry |
| `TELEGRAM_STATE_FILE` | `.phil/telegram.json` | Private pairing state file; parent folder and file are restricted to owner access |
| `TELEGRAM_NOTIFY_ON_START` | `true` | Send “Phil is online” to paired private chats at startup |
| `TELEGRAM_ALLOW_SCREENSHOT` | `false` | Allow paired users to request a phone screenshot with `/screenshot` |
| `TELEGRAM_ALLOW_UNCONFIRMED` | `false` | Permit `CONFIRM_RISKY=false` while Telegram is enabled |
| `PHIL_LIVE_MODE` | `false` | Switch to GPT-Live video/client-delegation mode; `false` preserves the existing UI-tree pipeline |
| `LIVE_MODEL_NAME` | `gpt-live-1.2` | GPT-Live model identifier |
| `LIVE_MAX_MINUTES` | `15` | Hard live-session duration limit (0.1–1440 minutes) |
| `LIVE_MAX_ACTIONS` | `100` | Maximum delegated actions per live session (1–10000) |
| `LIVE_VIDEO_WIDTH` | *(blank)* | Optional fixed live stream width; must be set together with `LIVE_VIDEO_HEIGHT` (160–7680) |
| `LIVE_VIDEO_HEIGHT` | *(blank)* | Optional fixed live stream height; must be set together with `LIVE_VIDEO_WIDTH` (160–7680) |
| `LIVE_VIDEO_MAX_SIZE` | `1280` | Automatic longest-stream-side limit; never upscales (160–7680) |
| `LIVE_FPS` | `10` | Fixed capture/frame rate (1–30 FPS) |
| `LIVE_SETTLE_SECONDS` | `0.4` | Short delay after a live phone action before Phil reports it and GPT-Live examines the new video (0–10 seconds) |
| `LIVE_ACTION_WAIT_SECONDS` | `2.0` | Seconds to wait for a new transcript action after a delegation (0–30) |
| `LIVE_RATE_PER_MINUTE_USD` | `0.07` | Estimated active Live video session rate in dollars per minute; backend usage is separate |
