# Live Mode Notes

## Official documentation findings

- GPT-Live WebRTC uses `POST /v1/live/sessions` with the session configuration and an SDP offer. For an application, the session API key stays server-side.
- The WebRTC data channel is labeled `oai-events`. Wait for `session.started`; do not send `session.start` for this transport.
- Video and optional microphone audio share the WebRTC connection. A send-only video transceiver is supported; this implementation adds no microphone/audio track.
- Client delegation events arrive as `session.delegation.created` and contain `delegation.id`, `offset_ms`, and `target: "client"`. They do **not** contain user utterance text or a task payload. The application must maintain transcript and task context separately.
- Client delegation results are returned with `session.thinking.append` or `session.commentary.append` using the original delegation ID.
- Extra context uses `session.instructions.append`, `session.thinking.append`, or `session.commentary.append`, each limited to 500 tokens. `session.thinking.append` is used for action results that should influence the model without a guaranteed spoken result.
- GPT-Live-1.2 is priced at `$0.05/minute` for active audio and `$0.07/minute` while sharing video. The documented WebRTC initialization charge is 15 seconds, credited into running duration; it should not be added on top of elapsed running time. This implementation shows an estimate that includes startup once.
- Backend model and tool usage is billed separately.
- Session creation with an SDP offer that has video and data only was rejected with `Offer did not have an audio media section.` The implementation now adds an aiortc `AudioStreamTrack` containing silence alongside the video track.
- The GPT-Live WebRTC API returns `201 Created` with JSON in the POST `/live/sessions` body: `{"session":{"id":"..."}, "transport":{"type":"webrtc","sdp":"..."}}`. The installed OpenAI SDK 3.57.0 typed `LiveCreateResponse` exposes `response.session.id` and `response.transport.sdp`; the SDP is not in a header. No direct HTTP fallback was needed.
- SDP extraction and response diagnostics support the SDK object, nested mapping, flat `sdp`/`session_id` mappings, raw SDP strings, and raw HTTP responses. Logs and errors contain only response shape/content type/body length and identifier presence, never SDP or API key.
- If a successful create response has no usable SDP, Phil closes the peer connection, sends `session.close` when the data channel is available, stops audio capture/blackhole resources, and raises a shape-only diagnostic.
- Incoming assistant audio is discarded with aiortc `MediaBlackhole`. This preserves video-led/text-driven operation without a microphone or playable live speech.
- Live display size is detected through the connected Phil `Device`/uiautomator2 window size first. It falls back to `adb -s SERIAL shell wm size` using the configured ADB path and serial. ADB `Override size` is preferred over `Physical size`.
- Stream dimensions are derived automatically from the detected display and `LIVE_VIDEO_MAX_SIZE=1280` by default. The exact aspect ratio is preserved as closely as even encoder dimensions allow, the longest side is capped, and no upscaling occurs.
- `LIVE_VIDEO_WIDTH` and `LIVE_VIDEO_HEIGHT` are blank/automatic by default and must be supplied together for a manual fixed override. Manual ratios that differ from the phone are logged as warnings.
- Capture rechecks display size every second. A size or rotation change reconfigures the stream dimensions and sends `session.instructions.append` to tell GPT-Live the new stream and real display dimensions. A failed re-detection stops capture with the same method-specific error detail.

## Protocol limitations found

The official client-delegation event is metadata-only. It does not provide an ordinary tool-call arguments object or the user's utterance. Phil therefore uses the startup `session.input` task, input/output transcripts, and application state to recover the action instruction. When `session.delegation.created` arrives, Phil first accepts compatibility payload fields if present, then searches the accumulated output transcript for exactly one JSON action object. If no exact JSON action is available, it rejects the delegation with a diagnostic instead of guessing or treating the task text itself as an action. This is the current verified protocol behavior; a real session must still confirm that the Live model includes exact JSON in transcript context.

Official GPT-Live review: client mode exposes no model-side function/tool argument structure to the application. The Live event is metadata-only. Responses mode can configure backend tools and function calls, but Phil uses client delegation by design, so it has no declared Phil tool with structured arguments. The only applicable action source in client mode is therefore exact text/plain-text JSON in the model output/transcript, matched to the delegation, or an optional compatibility payload field. Phil now prompts for exactly one plain-text JSON object immediately before every delegation and does not guess from ordinary speech.

At startup, Phil sends the task as a `role: "user"` initial text message in `session.input`, adds the operating prompt as a developer message, waits for `session.started`, and sends `response.create` to start the model response. It does not require microphone audio.

## Implemented stages

1. Fixed-size ADB screenshot frames at the configured FPS feed an aiortc video track.
2. WebRTC session creation and SDP exchange use `OpenAI.live.create`.
3. Client delegation events are validated, serialized to Phil's `Action.from_payload(..., live_mode=True)`, and executed one at a time.
4. `tools/live_tap_test.py --phase a` ran the coordinate-mapping harness; no connected phone was available.
5. Full session limits, settling, cost meter, run record fields, repeat/error guards, and clean close are implemented.
6. Debug logging, compact event timelines, startup text/response sequencing, transcript/delegation/action diagnoses, the 30-second inactivity stop, and the 60-second self-test command are implemented.

## Debug and self-test

Use `python main.py --live-self-test --log-level DEBUG` for a harmless 60-second Live protocol session. It prints a compact received/sent timeline, the text transcript fragments, the diagnosis flags, and a one-line result. Use `python main.py "open Settings" --log-level DEBUG` for a normal Live task.

All data-channel sends and peer-connection operations are marshaled onto the
captured aiortc event-loop thread. ADB work runs through `asyncio.to_thread`.
Unexpected delegation-worker exceptions are logged and returned to GPT-Live as
text. Missing action JSON produces a short correction and is retried at most
three times per delegation. Every execution/rejection/failure sends a short
`session.thinking.append` result with the matching delegation ID, followed by
`response.create` when a new model response is requested.

The output transcript is treated as a cumulative ordered buffer. Phil scans
`{"action"` occurrences, validates each candidate, and consumes only the oldest
unused candidate for each delegation. `LIVE_ACTION_WAIT_SECONDS` (default `2.0`)
allows a newly emitted candidate to arrive before Phil reports that no action
was found. Broken reason text is ignored; unterminated candidates before a later
action are abandoned, and malformed candidates are skipped without blocking later
valid actions.

The 30-second inactivity guard starts after the task text is sent and stops when neither a Live event nor an executed action has occurred for 30 seconds. `LIVE_MAX_MINUTES` and `LIVE_MAX_ACTIONS` remain enforced.

## Verification still needed

- A connected Android phone and a working GPT-Live API key/session.
- Real `session.delegation.created` payload behavior.
- Whether GPT-Live text-only output can replace the silent track is not documented/verified in this setup; the silent audio transport is retained for offer compatibility.
- Frame age and model frame sampling on a real stream.
- Actual 40-trial x 3-run tap accuracy across target sizes and regions.
- Telegram live-mode `/stop` integration and confirmation delivery in live sessions.
