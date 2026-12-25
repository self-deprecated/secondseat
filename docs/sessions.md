# Sessions

This is the way for an agent to do work a person can follow, or that goes on next to the person's own. It takes three MCP
tools and no grant ID.

1. `session_start` shows a card with the goal and the applications. The person picks **Watch**,
   **In background** or **Not now**. Applications go by everyday names such as `terminal` or `firefox`.
2. `session_do` runs up to 40 steps in one call. Each step has a `say` line that the panel shows while
   it runs. The reply holds the text on screen and the controls with their positions, and a screenshot after `look` or a failure.
3. `session_end` gives up access and leaves the windows open.

```json
[{"open": "terminal", "say": "Opening a terminal"},
 {"type": "git status", "enter": true, "say": "Checking for changes"},
 {"read": true},
 {"open": "firefox", "args": ["https://example.org"], "say": "Opening the site"},
 {"type": "Ada", "into": "Name", "say": "Filling in the name"},
 {"ask": "Send the form?"},
 {"click": "Send"}]
```

| Step | What it does |
|---|---|
| `open`, `use`, `list` | A new window of an application, a window that is already open, or a list of them |
| `type` (`into`, `clear`, `enter`), `key` (`times`) | Text, into a named field if given, and key chords or a list of them |
| `click` (`button`, `count`, `hold`), `drag` (`to_window`), `hover` | By visible name, or by position as in results and pictures |
| `type` into a list or a date | Chooses an entry of a drop-down list by its name. Dates and times go in as `2027-03-14` and `14:00`, whatever the order of the fields |
| `file` | Chooses a path in the file dialog that is open, to open or to save. Also when the desktop uses a file manager in a terminal for that |
| `scroll` (`at`), `scroll_to`, `wait_for` (`gone`) | Click, type and `scroll_to` find things by name that are out of view in a page |
| `point`, `ask`, `hand_over` | Show something, ask first, or let the person sign in and press **Done** |
| `arrange` | `close`, `maximize`, `half`, `fullscreen`, `float`, `workspace 2` and more |
| `read`, `look` | The text of the window, or a picture |

## Next to the person

- **Watch** opens windows on the current workspace, brings each one forward and shows the pointer and typing.
  **In background** uses the `agent` workspace, and is faster because nothing has to be followed. **Show me** changes to watching.
- **It never takes the focus from a person who is typing.** When you turn to another window or workspace, the session
  continues in the background. Going back to its window resumes watching. If you begin to type just as its window comes
  forward, you get yours back after two or three keys. Leaving with a key binding always wins.
- **A window never opens under what you are typing**, also when a browser of yours that is running already opens it for the agent.
- **Using the agent's window** interrupts it. After mouse movement it waits until you have been still for 1.5 seconds and
  goes on. If you typed or changed something, it stops there, and the agent has to look before it continues.
- **Pause** and **Stop** are on the panel, for each session. `secondseat stop` stops everything, for a key binding. Pausing
  also holds back a click that is already on its way. Locking the screen ends every session.
- **Several agents** can have a session at the same time, up to six. One at most is on stage. Every window belongs to one
  session, approvals are asked one after the other, and agents cannot reach each other's windows or your own.
- **Kitty, Chromium and Electron** share your own keyboard and mouse with the agent. While you watch it use one, the
  screen edge glow also holds your input. Any movement or key gives you control back, and Escape stops the session.
  The agent's keyboard stays with such a window between steps, so that command palettes and lists do not close. It leaves
  before yours arrives, at Stop, and after 20 seconds without use.
- A session covers the windows it opened and the dialogs that come from them. `use` asks you for one more, and
  `use_open_windows` adds all those of the approved applications. It ends after 15 minutes, or after 5 minutes without a call.

## What always needs a yes

The agent is told to ask before it sends, buys, publishes or deletes. These are also checked here, whatever the agent does:
pressing a button such as **Send** or **Place order** in any way, pressing Enter in a chat, running a command that destroys,
publishes or needs root, and closing one of your windows. The words are known in English, German, the Scandinavian
languages, French and Spanish. A command too long to show in full is refused. Passwords are never typed. This is a safety net, not a sandbox:
an application such as a terminal can run any command, so approve one as you would approve a command.

For your own requests, a card about a command also offers **Allow all for this task**. That covers listing, copying, moving,
making and reading files, without hidden ones and never over a file that exists. After a web page has been read it no longer
covers what is in files. Everything else still asks. `file` asks when it is about to use a file that you did not mention.

When an approval card is up, the hotkey gives it the keyboard: arrows and Enter to choose, Escape for no. If you type
something instead, that becomes a new request, never a yes.

## What it can read

Web pages are read from the browser itself, so the text is exact and includes what is further down. Electron applications such
as Slack work the same way when a session has started them. One that you started yourself only tells its contents if it runs
with `--force-renderer-accessibility`. Without it, and in other applications without accessibility, the text is recognized
from pixels. Kitty windows that a session opens tell their text exactly. PDFs in a browser are read like pages.

If a dialog such as a cookie wall covers a page, the result says so (`covered_by`), and what is behind it is not clicked.
Dialogs of the browser itself come first in the text. VS Code and Cursor show "Screen Reader Optimized" when a session has
started them, because they notice that they are being read. `"editor.accessibilitySupport": "off"` in their settings turns that off.
