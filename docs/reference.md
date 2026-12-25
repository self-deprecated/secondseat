# Reference

The `secondseat` command and all MCP tools. For everyday use, [sessions](sessions.md) are simpler.

## Command line

Use `secondseat --help` for the command list. Every command and subcommand
accepts `-h` and `--help`, including `grant create` and `overlay status`.
Help works offline and exits successfully. Arguments after the `spawn`
separator `--` belong to the launched program.

One-shot commands print one line of JSON with an `ok` field and exit with a nonzero status on failure.
The `watch` and `mcp-stdio` commands keep the connection open.

```sh
secondseat doctor
secondseat health
secondseat windows
secondseat jump-agent                                 # switch to agent, repeat to return
secondseat capture --window-id 12 --out shot.png      # or --output DP-1, or neither for the active output
secondseat stream --frames 30 --out-dir frames --window-id 12
secondseat record --window-id 12 --out demo.mp4 --seconds 5 --include-overlay --stop-on-takeover
secondseat a11y --window-id 12                        # controls with names, states and bounds
secondseat find-text --window-id 12 --text "Deploy"   # by sight: matches with bounds and a center to click
secondseat ocr --window-id 12                         # by sight: all lines of text
secondseat wait --window-id 12 --mode stable          # or change
secondseat watch --window-id 12                       # events, one JSON line each, until interrupted
```

Acting takes a grant. `app_ids` and `paths` are optional limits; `allow` can hold `observe` and `act`.

```sh
secondseat grant create --ttl 600 --scope '{"app_ids": ["org.xfce.mousepad"], "paths": ["/home/me/a.txt"]}'
secondseat act --grant ID --json '{"type": "click", "window_id": 12, "x": 80, "y": 40}'
secondseat act --grant ID --json '{"type": "set_value", "window_id": 12, "name": "Title", "text": "Hello"}'
secondseat run-task --grant ID --spec task.json
secondseat audit --grant ID                           # what was done, without contents
secondseat grant revoke --id ID
```

Actions are `focus`, `click`, `click_mark`, `move`, `drag`, `scroll`, `type`, `key`, `click_element` and `set_value`.
Only `focus` changes the user's focus. Observing commands accept `--grant ID` to apply its limits and to
appear in its audit log. Without it, any process that can reach the broker's socket can observe.

Tasks act, check the result and recover or stop: `edit_note`, `terminal_cmd`, `web_form`,
`cross_app_transfer`, `bgseat_task`, `save_dialog` and `scroll_and_click`. A result has `status` `done`
only if the outcome was confirmed. Otherwise `reason` says why it stopped.

`watch` starts with `ready` and reports `frame_damaged`, `focus_changed`, `window_opened`,
`window_closed`, `human_takeover`, `session_locked` and `session_unlocked`. Without `--window-id` it covers all windows and
the active output. With a grant it only covers what is in scope, and ends with `grant_revoked` or
`grant_expired`. Subscribers to the same target share one damage check. Each has its own scope
and lifetime. A slow reader can lose its stream without blocking the others. Reconnect and capture a
new baseline after a disconnect.

When physical input reaches a watched window, the broker emits a line like this one.

```json
{"ok":true,"kind":"human_takeover","t_ms":1797932031228.017,"window_id":12,"device":"keyboard"}
```

The device is `keyboard`, `pointer` or `pause`. Pause also sets
`"reason":"user_paused"`. Niri uses the receiving surface after pointer motion
and follows popups back to their toplevel. Events omit keys, buttons, text
and coordinates. Niri cancels an active visual gesture and removes its
cursor, ripple and trail before reporting takeover. Even during the final
control lookup the interrupted gesture can no longer click or type. The
request returns `human_takeover`. Repeated motion can be coalesced for 75 ms.
Agent input cannot trigger takeover. Ordinary physical activity leaves the
grant valid. Stop submitting queued actions when you get this event. MCP
hosts can keep a `watch` subprocess alongside their JSON-RPC session.

### See activity on every workspace

Both the CLI and MCP include `workspace_id`, `workspace_name` and `output` on
each window in `windows` and each target in `status`. Use the ID for identity.
The name is null on unnamed workspaces and the output can be null when
detached. The additional `workspace` display label in `status` falls back to
the workspace index. A running MCP session sees workspace renames without
reconnecting.

```sh
secondseat status
secondseat status --watch
```

An unused grant is `idle`, as is a grant whose last target has closed.
A live launched, observed or driven window counts as `running` until it
closes or the grant ends. A waiting pill or confirmation raises the state
to `waiting`. A pause takes precedence over both. The summary includes
inactive workspaces and shows an unnamed workspace by index. The watch
stream samples every 100 ms and emits only changes after its first line.
The stream hides grant details while locked.

```json
{"ok":true,"text":"Running · agent","class":"running","grants":[{"id":"19e6aed5","state":"running","windows":[{"window_id":12,"app_id":"foot","workspace":"agent","workspace_id":3,"workspace_name":"agent","output":"DP-1","state":"running"}]}]}
```

Use `secondseat status --waybar` for one Waybar JSON object, or append
`--watch` for a continuous module. Add `"custom/secondseat"` to your
`modules-right` array and put this entry alongside your other modules.
Keep any existing modules when merging the example.

```json
{
  "modules-right": ["custom/secondseat", "clock"],
  "custom/secondseat": {
    "exec": "secondseat status --waybar --watch",
    "return-type": "json",
    "restart-interval": 2,
    "on-click": "secondseat jump-agent",
    "on-click-right": "secondseat grant revoke-all",
    "exec-on-event": false
  }
}
```

After reloading Waybar, launch a test window with the example below. The
module stays blank until a grant exists. Compare its text with
`secondseat status --waybar` if it does not appear.

Left-click to visit the named `agent` workspace. Click again to return to
the workspace you left. If that workspace is gone or you entered `agent`
another way, Niri can fall back to its previous workspace. `jump-agent`
returns `no_agent_workspace` until the workspace exists. The default
`spawn` command creates it.

**Right-click revokes every live grant**, including grants on other
workspaces. This stops further actions and leaves applications open.
Use the in-window Pause and Resume buttons for a temporary interruption.
Both `jump-agent` and `grant revoke-all` are operator commands outside the
MCP tool list.

The bar shows e.g. **Running · foot @ agent · 2 grants** on every workspace.
The tooltip lists each grant's eight-character prefix, state and targets.
Style it with selectors such as
`#custom-secondseat.paused` and `#custom-secondseat.waiting`. App and workspace
names are escaped for Pango. No window titles or full grant IDs appear.

### Launch an application

**Give an `act` grant only to a caller you trust to run commands as your desktop user.**
The broker executes the argument vector in the caller's working directory, with its own
session environment and no implicit shell. A program can run before it opens a window,
and it can choose its own app ID. The grant's app and path filters cannot sandbox that
program. For a read-only agent, issue a grant with `"allow":["observe"]`.

Create a grant and substitute its returned ID for `ID` below. Use the actual app IDs
on your system. These examples set them explicitly.

```sh
secondseat grant create --ttl 300 --scope '{"app_ids":["lab-kitty","lab-foot"],"allow":["act","observe"]}'
secondseat spawn --grant ID -- kitty --class lab-kitty -o linux_display_server=wayland
secondseat spawn --grant ID --wait-window-ms 8000 -- foot --app-id lab-foot
secondseat jump-agent                     # optional, to watch the windows
secondseat spawn --grant ID --workspace current --foreground -- foot --app-id lab-foot
```

By default Niri creates or reuses the named `agent` workspace. It places each matching
window there **before its first layout insertion**, without requesting focus. Choose
`--workspace NAME` for another named workspace, or `--workspace current` to tile the app
where you're working. A workspace already on screen shows the new tile. Bare
`--foreground` defaults to `current` and explicitly focuses the first window.

The result includes the launcher's `pid`, first `window_id`, `app_id`, `workspace_id`,
requested `workspace` and `foreground`. Use the window ID for subsequent actions.
The wait defaults to 5,000 ms and accepts 1–60,000 ms. `exec_failed` indicates an
exec failure or launcher exit 127. `window_timeout` means no matching window arrived in
time. Revoking the grant cancels the wait. Neither cancellation nor timeout kills a
running program. Niri checks restricted app IDs at map time and requests closure of a
mismatched window on `agent`. The broker checks again before reporting success and
audits the result without the argument vector.

Use a new native Wayland instance. The broker registers a new process session with
Niri before releasing the executable. Niri matches the Wayland connection's kernel
credentials to that session for 90 seconds, including forked children. A D-Bus singleton,
a client that starts a different session, an existing X11 bridge or a much later window
can bypass this placement rule. Use a private instance or a separate profile where needed.

### Input delivery and offscreen drawing

Niri checks the target client's pointer and keyboard bindings independently. Input
returns `delivery: "agent-seat"` when the toolkit binds the needed device on `niri-agent`.
A single-seat client such as Kitty can receive `delivery: "seat0-fallback"`. Only that
Wayland client's bound device gets the protocol events. The physical pointer, keyboard
focus, active window and clipboard owner stay in place. The compositor restores the
keyboard map after each batch and ends synthetic pointer grabs on takeover.

Non-ASCII typing uses temporary XKB symbols on keys recognized by Chromium
Ozone. UTF-8 input such as `grüße-åøé` does not use a clipboard paste.
Window actions and marks use logical coordinates relative to the window.
A negative strip position or a second column needs no offset correction.
Chromium may report its browser frame in logical units and page contents
in device pixels. The broker aligns adjacent document panels as a group
when they span the window. WebKitGTK includes scroll offsets in its
accessibility tree. The broker checks iframe and host bounds before adding
the GTK host origin. Partly clipped iframe controls require scrolling
into view before using a mark. Firefox can publish controls before its page is ready.
Wait for the intended page control before acting.

With Kitty 0.45.0, you can type in one OS window while the agent sends
keyboard batches to another OS window in the same `kitty --single-instance`
process. Move the second window to `agent` first and address it by window ID.
A launcher that hands off to an existing process cannot rely on `spawn`
placement. Two tabs in one OS window share a single Wayland target.

The compositor brackets each shared keyboard batch with Wayland leave and
enter events. It restores the previous receiver, keymap and modifiers
before processing the next physical event. Applications can observe these
protocol events and may share internal state such as a private paste buffer.
Use separate processes for independent trust boundaries.

Fallback refuses the physical keyboard target with `human_active`. While
that client has keyboard focus the exception for a second mapped window
covers keyboard input only, with no keyboard grab or agent popup. Pointer
fallback also refuses the human's pointer client. Missing devices on both
seats return `no_pointer` or `no_keyboard`. Drag selection within one window
works with fallback. A cross-window data transfer requires native agent-seat
pointers and can return `unsupported_drag`.

Hidden windows on `agent` and those covered by a live observation or action grant
receive regular frame callbacks while unlocked. Niri leaves the XDG suspended state
unset for them. An unrestricted grant can therefore keep all hidden applications
drawing. Use narrow scopes and revoke unused grants to limit background work.

### Drag between applications

Use one grant with `act` permission for both app IDs. Both points are in logical pixels relative
to the top left of their own window. The same action object works with the MCP `act` tool.

```sh
secondseat act --grant ID --json '{"type":"drag","window_id":12,"x1":140,"y1":96,"target_window_id":13,"x2":80,"y2":120,"visual":true,"animate_ms":900,"steps":36}'
```

Omit `target_window_id` for a drag within one window, such as selecting text. For distinct
windows the broker claims both, and Niri checks both apps before the press and again on
destination input. The source must start a Wayland data-device drag. The pointer travels
to the edge of the source and enters the destination without sending motion to intervening
windows. The optional trail follows both segments. Niri accounts for each workspace's
output origin, including negative positions, and renders each trail at the local scale.
The agent drag has no desktop drag icon and leaves the human's workspace and focus alone.

`drag_not_started` means the source did not begin a data transfer. `drop_rejected` means
the destination did not negotiate an accepted offer before release. Success means the
compositor delivered an accepted drop. Verify the resulting application state separately
if the operation can take time, such as importing a file. Revocation, session lock or lost
broker connection cancels a held drag by leaving the destination before releasing the button.
The audit includes a `drag_target` entry for the claimed destination.

### Private copy and paste

Select text in the source application and use its ordinary copy shortcut. Send the paste
shortcut to the destination window while the source still owns the selection. For example,
with two separate Wayland editors open on a hidden workspace, select the entire first document
and paste it at the insertion point in the second.

```sh
secondseat act --grant ID --json '{"type":"key","combo":"ctrl+a","window_id":12,"background":true}'
secondseat act --grant ID --json '{"type":"key","combo":"ctrl+c","window_id":12,"background":true}'
secondseat act --grant ID --json '{"type":"key","combo":"ctrl+v","window_id":13,"background":true}'
```

The selection belongs to the Wayland seat `niri-agent`. Niri checks the requested MIME type
and passes a pipe between the two clients. During agent input Niri withdraws the target's
existing human clipboard and primary selection offers, and keeps copy requests off `seat0`.
Toolkits that use their default device receive a client-local offer backed by the same
agent source. The same commands work with GTK 3, GTK 4 and Qt 6. In Kitty and Foot use
`ctrl+shift+c` on selected terminal text and `ctrl+shift+v` to paste. The compositor waits up to 50 ms
for Ctrl+C, Ctrl+Shift+C, Ctrl+X, Ctrl+Insert or Shift+Delete to publish a live source.
Clearing a previous selection during a copy does not end this wait. An application can also interpret
a shortcut differently, such as interrupting a process in a terminal.

For an image or rich text, select the content in the source app and send the same shortcuts.
The recipient can request `image/png`, `text/html` or another MIME type advertised by the source.
The compositor checks the requested type against the current offer and forwards the file descriptor.
The broker never decodes, re-encodes or logs the payload. The source must stay alive until the
recipient finishes reading. Either application may convert the data itself.

With xwayland-satellite, enable xterm's `insert-selection(CLIPBOARD)` binding for
`Ctrl+Shift+V`. The broker focuses the agent keyboard first and gives the bridge a frame
to install the X11 selection before sending the chord. X11 clients sharing one X server also
share its selection and trust boundary. Use native Wayland clients for per-client isolation.

Physical input restores the human offers. Each grant uses a separate input connection.
Niri remembers the copying window's actual app ID and the connection that supplied the copy.
A paste can use that source under the same grant, a grant covering both apps, or an unrestricted
app scope. A grant covering only the destination gets no offer. Both the agent device and the
toolkit's default device enforce this rule again when the client requests data, even when the
keyboard stayed on the same window. Revoking the grant closes its connection. Expired and
disconnected sources cannot supply new transfers. Locking clears the selection.

The seat keeps one current source, so a newer copy can replace an older one. Closing the source
can end a transfer. A pipe already passed to an application, internal application clipboard
history and privileged Wayland data-control clients are outside this boundary.

### Visual guidance

All coordinates are logical pixels from the top left of the window, including on fractional-scale
outputs. Use the window ID from `windows`. A rectangle is `[x,y,width,height]`.

```sh
secondseat point-out --window-id 12 --target "Deploy" --note "Publishes the current build"
secondseat point-out --window-id 12 --target "Export" --spotlight --note "Create a PDF"
secondseat explain --window-id 12 --targets '["Preview",{"target":"Export","note":"Download a PDF"}]'
secondseat act --grant ID --json '{"type":"scroll","window_id":12,"x":180,"y":96,"dy":3,"visual":true}'
secondseat overlay cursor --window-id 12 --x 160 --y 92 --animate-ms 240 --ripple --label "Here"
secondseat overlay highlight --window-id 12 --bounds '[40,60,240,64]' --color '#806bff' --label "Build"
secondseat overlay spotlight --window-id 12 --bounds '[40,60,240,64]' --note "Select a branch" --color '#936bff'
secondseat overlay callout --window-id 12 --x 160 --y 92 --text "Select a branch" --ttl-ms 6000
secondseat overlay highlight --window-id 12 --id step1 --label 1 --bounds '[40,260,160,52]'
secondseat overlay highlight --window-id 12 --id step2 --label 2 --bounds '[330,260,160,52]'
secondseat overlay callout --window-id 12 --id step1 --x 120 --y 210 --text "Preview"
secondseat overlay callout --window-id 12 --id step2 --x 410 --y 210 --text "Publish"
secondseat overlay status --window-id 12 --text "Reviewing changes" --state running --pause-on-takeover --ttl-ms 8000 --grant ID
secondseat capture --window-id 12 --include-overlay --out annotated.png
secondseat stream --output DP-1 --include-overlay --frames 30 --out-dir demo
secondseat overlay clear --window-id 12

secondseat act --grant ID --json '{"type":"click","window_id":12,"x":160,"y":92,"visual":true,"animate_ms":240,"label":"Deploy"}'
secondseat act --grant ID --json '{"type":"drag","window_id":12,"x1":50,"y1":70,"x2":210,"y2":70,"visual":true,"animate_ms":450}'
```

- `point-out` looks for an accessible name, then searches clean window pixels. It reports the source
  (`a11y` or `ocr`), bounds and center. It prefers a named control over its own label. When text
  is centered on a flat button, matching edges can supply the button bounds. With no `--note`,
  the card repeats the target. The command waits for the glide and sends no input. The standalone
  `overlay cursor` starts the glide and returns immediately. The arrow follows a smooth arc with
  a tapered trail. A pressed drag follows the actual straight gesture. The ripple is purely visual.
- `point-out --spotlight` adds the dimmed background, glowing outline, speech card
  and a pointer aimed at an outside corner in one update. Its artwork is clipped
  out of the selected rectangle. The returned center stays at the actual control.
  A subsequent plain point-out removes this guided spotlight.
- `explain` resolves one to eight names in a window using a single accessibility
  snapshot and, if needed, one OCR result. Supply strings or objects with `target`
  and an optional `note`. The result lists numbered steps, sources and bounds.
  The scene changes only if all targets resolve. A new explanation replaces the
  previous numbered group, keeping independently named marks. Neither command
  sends input. Both accept `--ttl-ms` and an observation grant.
- `overlay spotlight` dims the rest of the window by about 40%. The glow, outline and
  optional speech card are clipped outside the rectangle. Choose bounds with room for
  the card above or below. A window has one spotlight, independent of the other marks.
  Repeating the command moves it. Use `--color` for the outline and `--note` for the card.
- Each window has one cursor, one unnamed outline and one unnamed card. `point-out` updates all
  three together. `--id TAG` adds a named highlight or callout. Reusing the same ID replaces only
  that kind of mark in that window. Choose up to 16 IDs per kind, each 1–64 UTF-8 bytes with
  no control characters. Use `--label 1` for a visible numbered badge. The ID is an update handle.
- `overlay status` anchors the pill to the top right of the **visible part
  of the window**. On a scrolling strip, Pause, Resume and Stop follow the
  output edge without focusing or scrolling the column. Narrow strips use
  icons and then stack the buttons. If less than 16 logical pixels of
  width remain, scroll to reveal the controls. You can also revoke all
  grants with the Waybar right-click binding above. Use `--state running` for mint,
  `--state waiting` for amber or `--state paused` for rose. Each pulses at a different pace.
  In the CLI, omitting `--text` uses the state name. A plain text label stays still.
  Override the indicator with `--color '#69e'` or six hex
  digits. With `--pause-on-takeover`, physical input changes the pill to
  “Paused · Human control”. An explicit running status replaces that indication.
- Grant-bound visual actions and guidance automatically show **Pause** and
  **Stop** when the window has no explicit status. Attach `--grant ID` to an
  explicit status to keep the controls. Plain, unbound labels have no buttons.
  The automatic pill follows the guidance lifetime and clears with it. Only
  requested layers count toward `cleared`.
- **Pause** interrupts the current gesture and blocks further input from this
  grant on this window. A subsequent `act` or routine running update fails
  with `user_paused`. A targeted `run-task` stops with that reason before
  task setup. Both ends of a cross-window drag must be available.
  Wait for a physical **Resume** click or explicitly acknowledge the pause
  with `secondseat overlay status --window-id 12 --grant ID --state running --resume`.
  Clearing the overlay or locking the session preserves the input block.
  Send a grant-bound `--state paused` label to restore the Resume button.
  A paused label alone is informational. **Stop** closes the input gate, clears that grant's
  overlays across all windows and revokes the grant. Its `grant_revoked`
  event includes the broker's `halt_ms`. Both press and release of these
  buttons are consumed. Only physical libinput events can operate them.
- Numbered SOM badges and callout cards avoid the rendered status pill.
  Cards slide or flip to avoid earlier cards when space permits.
  Place the most important cards first. Updating a card preserves its placement priority.
- The display and `--include-overlay` share Niri's render
  elements. Only decision and status buttons intercept physical clicks.
  A hidden window still shows its annotations in its
  own requested image. Ordinary captures, streams, pixel searches and waits stay clean.
- Use `--animate-ms` from 0 to 10000 (default 180) for a cursor or point-out, and `--ttl-ms`
  from 1 to 600000 (default 4000, including animation) for any mark. Notes wrap to fit, with
  an ellipsis for overflow. Labels, status and notes accept up to 2048 bytes of UTF-8.
- Add `--grant ID` to scope and audit guidance with observation permission. The grant's lifetime
  caps the mark's lifetime. Revocation removes its marks. `overlay clear` filters by either
  `--window-id` or `--grant`, both together, or neither to clear everything. Locking the session
  or losing the broker removes all marks. The audit log omits labels, targets and notes.
- On pointer actions, `"visual":true` enables an eased glide before dispatch, a click pulse and
  a trail during drags. Scroll shows two chevrons pointing along the wheel vector,
  including diagonal motion. Use `animate_ms` and `label` inside the action JSON. A visual action
  still requires permission to act. A drag uses the first third of the animation to approach
  its start point. A visual `click_element` or `set_value` checks the control again after the
  glide and stops if it moved or changed. To explain a control without using it, use `point-out`.

### Record a guided action

The following example assumes a 900 × 420 window with an Export button near the bottom right.
These commands send no input to the application. Adjust the window ID and logical coordinates for your app.

```sh
secondseat overlay status --window-id 12 --text "Reviewing" --state running --pause-on-takeover
secondseat overlay spotlight --window-id 12 --bounds '[621,300,218,56]' --note "Export a PDF"
secondseat overlay cursor --window-id 12 --x 65 --y 65 --animate-ms 0
secondseat overlay cursor --window-id 12 --x 740 --y 321 --animate-ms 750 --ripple
secondseat record --window-id 12 --include-overlay --frames 75 --out demo --stop-on-takeover
```

To record a cross-window action on a display, run the recorder in parallel with the gesture.

```sh
secondseat record --output DP-1 --include-overlay --seconds 5 --out desktop.mp4 &
recorder=$!
secondseat act --grant ID --json '{"type":"drag","window_id":12,"x1":140,"y1":96,"target_window_id":13,"x2":80,"y2":120,"visual":true,"animate_ms":900}'
wait "$recorder"
```

`record` requires `--out` and exactly one of `--window-id` and `--output`.
An output recording uses the named connector's physical resolution and refresh rate.
It can include every visible window, so an app-limited grant cannot authorize it.
Use `--stop-on-takeover` only with a window target.
Choose `--frames` (1–10000) or `--seconds`
(up to 600, default 5). Capture is clean unless you pass `--include-overlay`. Add
`--grant ID` to enforce observation scope at every frame and audit the recording.
`--stop-on-takeover` stops on physical keyboard or pointer activity on this window.
A lock, closed target, expiry or revocation always stops capture. Read `reason` in the
reply to distinguish a completed recording from an interruption. Takeover is an expected
stop. Other interruptions report an error and retain completed frames.

Choose a new or empty directory for `frame_000.png`, subsequent numbered frames and
`meta.json`. A new `.mp4` path uses ffmpeg with libx264 if ffmpeg is on the broker's
PATH. Without ffmpeg, the broker writes PNGs and metadata to `<path>.frames` and returns
that directory in `out` with `fallback` set to `ffmpeg_unavailable`. Existing recordings
are never overwritten.

Recordings and annotated streams follow the output refresh interval, even when the
application is idle. Niri schedules each sample from the previous deadline, so PNG encoding
time does not accumulate between frames. If the refresh interval is unknown it uses 60 Hz.
The result includes `fps` and `p95_frame_ms`. Slow storage and rendering can still delay a frame.
MP4 playback uses the initial output rate, even if the window moves to another display or
encoding falls behind. Clean window streams keep waiting for client commits.

For a recording that stops on physical input, run the example in the Niri session with
a fresh output directory. It creates a temporary observation grant for the target application,
watches for takeover, lock or close, and revokes its grant on exit. This clears the guidance.
The directory retains any frames already written.

```sh
python3 examples/guide.py --window-id 12 --bounds '[621,300,218,56]' \
  --note "Export a PDF" --frames 120 --out-dir export-guide
```

### Observation freshness

- `a11y` reports `snapshot_age_ms`. Plain reads of a single application window can reuse a snapshot for
  up to 16 ms. Toolkit signals, changes to the window list and compositor notifications invalidate it.
  A toolkit that changes state silently can lag by that interval. Use `a11y --window-id 12 --fresh`
  or pass `fresh: true` over MCP to force a new read. Semantic actions always locate controls again.
- For up to 60 seconds after an unscoped `windows` request, the broker can prepare one
  clean frame and its contrast mask when a small window gains focus. It can refresh
  that frame once as the window moves into the background. It looks up AT-SPI
  bus addresses for newly opened applications. For a focused application the broker can also warm up to 24 local accessible
  nodes by asking for roles and child references. This reads no names or editable text.
  For 30 seconds after an unscoped visual lookup, the broker can also recognize text on a
  retained preview as a compact window goes into the background. This requires a live pixel
  guard and a local accessibility tree with no controls or labels. Recognition stays in memory.
  An unscoped `point-out` can use a unique exact full line in those pixels. Partial matches
  and ordinary controls still go through a fresh toolkit lookup. Niri checks the captured
  revision when publishing a pixel-grounded point-out. If it returns `stale_frame`, look again.
- After input, the first window capture waits up to 24 ms for a repaint. A shortcut
  can finish without drawing anything. Later reads of that active window still check
  live damage and avoid repeating the same wait. The next input starts a new wait.
  A scheduled redraw is no guarantee that the application has finished processing
  the action. Verify the expected result in the new frame or application state.
- A window capture can reuse an encoded PNG for up to 350 ms while Niri guarantees the same
  pixels. Niri installs a watch during capture on a single output with no pending input and
  enough remaining frame callbacks. Commits, input, display changes, closing the window and
  session lock invalidate the watch. Otherwise the broker asks Niri for live damage. A GLES 3.1
  compute shader compares changed textures against retained RGBA pixels and transfers changed
  tiles. Large changes and unsupported renderers use ordinary readback.
- `find-text` and `ocr` share results for the same clean pixels. The broker pre-renders common
  font sizes and verifies glyphs against the image. An observation grant can start recognition on
  a guarded image up to one megapixel if the toolkit reports no accessible labels or controls.
- Grant-scoped requests always check permissions and record an audit event. Output captures,
  annotated captures, scoped screenshots and waits check the compositor directly.

### Temporary profiles

A task that launches an application gives it a private temporary directory. The broker records
the process group in `.secondseat-pgid` so a replacement broker can remove abandoned profiles after
a crash. Startup cleanup skips unmarked directories, other owners, nonprivate directories and
live process groups. This leaves older unmarked profiles for manual inspection.

## Numbered targets and approval

On a busy desktop, start with `windows` and keep the window ID and workspace ID.
Several applications can have the same title. A hidden target can be observed,
annotated or clicked without switching workspaces. Only a **focused** window can
request human approval.

```sh
secondseat som --window-id 12 --out marks.png --max-marks 48 --ttl-ms 30000 --grant ID
secondseat confirm --window-id 12 --target "Save draft" --prompt "Save a private draft?" --timeout-s 15 --grant ID
```

`som` numbers enabled, visible AT-SPI controls in lavender. It skips static
headings and labels when controls are available. For a scrolled WebKit
document it uses the visible page viewport, excluding browser chrome and
partially clipped controls. A visible web dialog or alert limits the set to
that subtree, even if the page still exposes enabled buttons behind it.
Ambiguous dialogs return no marks. An empty dialog stays empty.

For a frozen toolkit, a D-Bus reply has at most 400 ms and the entire
accessibility lookup shares a 750 ms budget. On timeout, `som` and
`point-out` discard partial results and use the last clean frame Niri can
capture. The next request can use accessibility again. Timers bound the
queries. Capture and OCR take additional time. A frozen app may still
show outdated content.

If the surface lacks usable accessibility information, OCR marks use
clean pixels and can include ordinary text. OCR cannot establish whether a
control is enabled or covered. A CSS backdrop without accessible dialog
semantics can also evade detection. Inspect the annotated image before
choosing a target. The PNG and JSON share 1-based IDs. Each mark has a role,
name, source, logical bounds and center. The default limit is 48, maximum 96.
A set expires after 15 seconds by default, or at the supplied lifetime in
milliseconds.

`confirm` spotlights a target without clicking it. For accessible controls,
the name must match a single live target. Left-click **Allow** or **Deny**
with the physical mouse, or press Enter or Y to allow and Esc or N to deny.
The question and both buttons fit inside the window's intersection with
its output, even at fractional scale. The highlighted control stays at its
actual window coordinates. On a very narrow strip the buttons stack.
A card needs at least 80 logical pixels of width and enough height for
the full question and both buttons. If it cannot fit, the request cancels.
Scroll the column into view and ask again. A fully hidden window has no
clickable controls.
Niri highlights the button under the pointer from the first frame and consumes
both edges of a decision click. Pointer motion on the target while the card
is visible and clicks on its buttons do not signal takeover. An Allow click gives you 1.25 seconds to move the
pointer away within the approved window without triggering `human_takeover`.
Ordinary clicks, scrolling, typing and movement into another application can
still trigger takeover immediately. Clicks outside both buttons reach the desktop.
Niri checks the active layout's key symbol first, then the physical US key
positions. On a German layout both the mapped Y and the physical US Y
position can approve. The first 500 ms after rendering cannot approve
anything. Early pill clicks and decision keys are swallowed. Only physical
mouse presses or unmodified decision keys on the focused seat count.
The agent seat cannot answer. Focus loss, lock, close, caller disconnect, timeout
and revocation cancel the request. The broker rechecks an approved target
before returning. The optional `--color '#835cff'` sets the outline. Check both
`ok` and `approved` before proceeding. The result also includes the equivalent
`allowed` field for existing clients, `decision` (`allow` or `deny`) and
`by` (`click` or `keyboard`). A decision grants no additional authority.
The caller must enforce its approval policy and send a separate action.

For example, after approval of mark 2, substitute the returned `som_id` below.

```sh
secondseat act --grant ID --json '{"type":"click_mark","window_id":12,"mark":2,"som_id":"SET_ID","visual":true}'
```

Use the same grant with observe and act permission. A null or omitted `som_id`
uses the latest set for the window. An explicit ID avoids accidentally using
a replacement set. The broker keeps at most 32 sets and checks app identity,
workspace, geometry, lifetime and lock continuity. It reads the target again
after the pointer glide. A dialog opening over a marked button invalidates
the old target. The broker compares role, full name, bounds and accessible
node identity. Niri rejects intervening commits or input before dispatch.
Only an explicit pre-input rejection permits a fresh validation and retry.
On `stale_som` or `stale_mark`, inspect a new set and repeat any
approval needed for the new target.

The runnable example below checks that the approved bounds and source match
the selected mark before dispatching. It refuses duplicate labels and never
switches workspaces. Supply an existing grant and a focused window.

```sh
python3 examples/review.py --window-id 12 --grant ID --out review.png \
  --target "Save draft" --prompt "Save a private draft?"
```

## Incremental screenshots

```sh
secondseat capture --window-id 12 --frame-hash --out initial.png
secondseat capture --window-id 12 --since-hash SHA256_FROM_PREVIOUS_REPLY --out delta.png
```

The hash covers the full frame dimensions and raw RGBA pixels, using the
same format as `wait`. Hashing is opt-in. Use the latest returned `frame_hash`
for the next call. If `changed` is false, `path` and `diff_bounds` are null
and the destination is untouched. Otherwise place the PNG at the top left
of `diff_bounds` (x, y, width, height in **physical pixels**). `width` and
`height` in the reply describe the full frame. `changed_ratio` counts changed
pixels divided by total pixels. An unknown base, resized frame or history
miss sends the full image with ratio 1. History holds up to 24 compressed
frames within 8 MiB of broker memory. Clean and annotated histories are
separate. Use the same target and overlay setting throughout.

## MCP server

`secondseat mcp-stdio` serves the Model Context Protocol (2024-11-05) over
standard input and output. Run your client as the desktop user with
`secondseat` on its PATH and `XDG_RUNTIME_DIR` pointing to the broker's
runtime directory. Pick one registration method per client. If a GUI
client cannot find the executable, use the absolute path printed by
`command -v secondseat` in the same environment as the broker.

**Claude Code** can register the server for your user account.

```sh
claude mcp add --transport stdio --scope user secondseat -- secondseat mcp-stdio
claude mcp get secondseat
```

For a project instead, merge this into `.mcp.json`.

```json
{"mcpServers": {"secondseat": {"command": "secondseat", "args": ["mcp-stdio"]}}}
```

**Codex** can register it with `codex mcp add secondseat -- secondseat mcp-stdio`.
Check with `codex mcp get secondseat`. To configure it by hand instead, add this
entry to `~/.codex/config.toml`.

```toml
[mcp_servers.secondseat]
command = "secondseat"
args = ["mcp-stdio"]
```

**T3 Code** can register the server in the environment where the broker
runs. Ask an agent there to call `t3_mcp_server_update` with the following
input. Include `projectId` for a project-specific registration.

```json
{"name":"secondseat","server":{"command":"secondseat","args":["mcp-stdio"],"enabled":true}}
```

Open a fresh agent session. Ask it to call `doctor` and `windows` before
giving it an action grant. Use a single registration when the host already
supplies this server to the underlying CLI.

The server exposes `doctor`, `record`, `spawn`, `status`, `grant_revoke`, `windows`, `screenshot`, `a11y`, `find_text`, `ocr`, `act`, `wait`, `audit`,
`overlay_cursor`, `overlay_highlight`, `overlay_spotlight`, `overlay_callout`, `overlay_status`, `overlay_clear`, `point_out`, `explain`, `som` and `confirm`. Use `act` with `click_mark` for a numbered target.
The `screenshot` tool accepts `frame_hash: true` or a `since_hash` string. Set `spotlight: true` on `point_out` or
pass an array as `targets` to `explain`. `overlay_status` accepts `state`, `color` and
`pause_on_takeover` alongside the required `window_id` and `text`. To
acknowledge `user_paused`, send `"resume":true` with `"state":"running"`
and the same `grant_id` and `window_id`. Omit `resume` on routine updates. Use
`window_id`, `id`, `grant_id`, `ttl_ms` and `animate_ms` for the corresponding CLI options. Pass
`include_overlay: true` to `screenshot` to include annotations.

By default, create grants on the command line and pass the full ID to
the client. `status` takes no arguments and returns a snapshot of active
grants, their short IDs, windows, workspaces and states. Use the full
`grant_id` for `grant_revoke`.

**Only for trusted clients**, start `secondseat mcp-stdio --allow-grants` to
advertise and enable `grant_create`. This lets the client issue its own
grants, including permission to execute programs as the desktop user.
App IDs restrict which mapped windows it may drive. They do not sandbox a
program. Specify a TTL of 1–600 seconds and nonempty `app_ids` and `allow`
arrays. The optional `paths` array has the same meaning as on the CLI.

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"grant_create","arguments":{"ttl":90,"scope":{"app_ids":["org.gnome.Epiphany","lab-kitty"],"allow":["observe","act"]}}}}
```

The MCP `spawn` tool uses the [same launch policy](#launch-an-application) as the CLI.
Pass an array of arguments, including the executable. Only `grant_id` and `argv` are required.

```json
{"grant_id":"ID","argv":["foot","--app-id","lab-foot"],"workspace":"agent","foreground":false,"wait_window_ms":5000}
```

With `include_image: true`, `screenshot` and `som` return JSON metadata in a text
block followed by a base64 PNG image block with MIME type `image/png`. You may
omit `out` for an in-memory capture. The default `include_image` is false and
requires `out`. With inline images enabled, set `max_width` to a positive
integer to downscale wide images proportionally. Smaller images pass through
unchanged. Omitting the limit keeps the original lossless PNG bytes.

`width` and `height` describe the returned PNG in pixels, including for a diff
crop. `image_bytes` counts PNG bytes before base64 encoding. An unchanged diff
has `image_bytes: 0` and no image block. A width limit reduces payload size
but cannot guarantee a byte budget. The optional file always receives the
full-resolution PNG. Hashes, diff bounds and window-local mark centers retain
their original coordinate systems. Use the mark ID for a subsequent click.

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"som","arguments":{"window_id":12,"include_image":true,"max_width":1280}}}
```

`doctor` takes no arguments and can report a broker outage. `record` accepts
`out`, either `window_id` or `output`, and an optional `frames` or `seconds`
limit. It also accepts `include_overlay`, `grant_id` and, for windows,
`stop_on_takeover`. The response describes the saved recording. Closing
the MCP response pipe stops an ongoing recording and cancels a pending
confirmation. A client can still send a single request and close stdin.

An MCP session can subscribe to the window list at initialization. Before reusing it the server
checks both the broker connection for window changes and a separate Niri connection for session
lock. When either watch ends it gets a new list from the broker.

## Limits

- Text recognition covers printable ASCII and a few dashes and dots, in upright regular and bold styles
  of the installed fonts. Icons, handwriting, italics and other scripts are not read. Check `confidence`.
- A grant is an ID that whoever knows it can use. It ends with the broker that issued it.
- Forms and dialogs in tasks need accessible controls. Native browser prompts are not handled.
