# Development

## Where things are

| Path | Purpose |
|---|---|
| `niri-patch/` | The change to niri: the agent's seat, capture of single windows, overlays and the requests for them |
| `src/daemon.py`, `src/act.c`, `src/broker.c` | The broker: grants, input, audit log. A standby takes over if it is killed |
| `src/live.py`, `src/steps.py` | Sessions: what a step does, sharing the desktop with the person, and approvals |
| `src/page.py`, `src/semantic.py`, `src/a11y.py` | Text and controls from applications, through AT-SPI |
| `src/ocr.py`, `src/ocr.c` | Text from pixels, by comparing with the installed fonts |
| `src/agent.py` | The agent behind the hotkey: microphone, transcription and model |
| `src/panel.py`, `src/panel/shell.qml` | The panel, a Quickshell process that only draws and reports |
| `src/debug.py` | Recordings for debugging |
| `src/client.c`, `src/mcp.c` | The `secondseat` command and the MCP server |
| `src/tasks.py`, `src/grounding.py`, `src/overlay.py` | Scripted tasks, numbered targets and guidance |
| `deploy/` | The Nix package and the Home Manager module |

The broker holds all state. The panel and the agent can be restarted at any time. Losing the panel ends the sessions, because
that also loses Stop.

## Tests

| What | How |
|---|---|
| Rules that need no desktop | `python3 tests/test_steps.py`, `python3 tests/test_debug.py` |
| Sessions, in a private desktop with a simulated person, several agents and real browsers | [`tests/live`](../tests/live/README.md) |
| The compositor and the command line, in a prepared VM | [`tests/vm`](../tests/vm/README.md) |
| The patch, with niri's own tests | `nix build .#niri-with-agent-seat` |

`tests/live` is the one to run for most changes. It needs only Nix and a GPU, and never touches your own session.

Changes to niri itself go into `niri-patch/agent.rs` and `overlay.rs` where possible, to keep `secondseat.patch` small.
