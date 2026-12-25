# Ask from a hotkey

`secondseat ask` opens a prompt on the panel. Bind it to a key, and one to stop everything:

```kdl
Mod+Ctrl+Space repeat=false { spawn "secondseat" "ask"; }
Mod+Ctrl+Escape repeat=false { spawn "secondseat" "stop"; }
```

- **Speak or type.** It listens right away, and your words appear while you speak. When you pause, they go out after a
  moment, unless you press a key to edit them. Typing or Escape discards the recording. A quiet microphone is fine.
- **Say which window**, as in "what does this page say about returns" or "add that to my notes window", or press **Tab** to attach
  the one you were in. Otherwise it only uses windows it opens.
- **Go to another window with the prompt open**, and the keyboard goes with you. What you have written waits. The hotkey, or
  a click on the prompt, returns to it.
- **Press the key again** to finish speaking at once, to ask a follow-up, or to interrupt a task and redirect it.
  A closed conversation can be continued for 15 minutes. Ctrl+N starts a new one, and the up arrow brings back earlier requests.
- **After a spoken request**, "stop", "wait" and "go on" are understood during the work. The green dot shows that the microphone
  is on, and turns it off.
- **An application you ask for opens while you are still talking**, as in "open the terminal and ...". It closes again if you
  take the request back.
- **Steps run while the model is still writing them**, and the model starts on your words while the countdown runs.
  Most small tasks take four to ten seconds with a fast model.
- `secondseat ask "TEXT"` starts on a request right away, for a launcher or a script.

After it has read a web page, your own words decide what else it may touch, because a page can hold text meant to steer an
agent. It uses a terminal or another window without asking if you mentioned it, and asks otherwise. Commands that could send
something out always ask then.

It works with any provider that has an OpenAI-compatible Chat Completions API with streaming and tools, such as
CLIProxyAPI, OpenAI, OpenRouter, Ollama or vLLM. Speech needs a transcription endpoint of the same family. Set both in
`~/.config/secondseat/agent.json`, or with `services.secondseat.agent` in Home Manager. Changes apply to the next request.
If the key file is missing, the panel asks for the key and saves it there.

```json
{"base_url": "https://proxy.example.net/v1", "model": "claude-sonnet-5-6", "key_file": "~/.config/secondseat/key",
 "speech": {"url": "http://speech.example.net/v1/audio/transcriptions", "model": "whisper-1", "language": "en"}}
```

| Optional setting | Purpose |
|---|---|
| `fallback_models` | A list to try when the model is overloaded or unreachable |
| `extra` | Added to each request, such as `{"reasoning_effort": "low"}` |
| `instructions`, or `~/.config/secondseat/instructions.md` | What the agent should know about you |
| `speech.hands_free` | `auto` listens for the command words after a spoken request, `on` always, `off` never. `all` also takes anything else you say as a new instruction, and so anything your speakers play |
| `voice` | `{"url": ".../v1/audio/speech", "model": "...", "voice": "..."}` reads the answers to spoken requests aloud. `"when": "always"` includes typed ones |

`src/agent.py` holds the conversation, the key and the microphone in a process of its own. It exists only while there is a
conversation, and reaches the desktop only through the broker, within the session you started. Requests contain what you
said, the names of installed and open applications, and text and pictures of windows in the session. Titles of your other
windows are included only when the agent lists them, and speech goes to the speech service.

## Find out what went wrong

`secondseat debug on` keeps a recording of every session from then on, also after a restart, until `secondseat debug off`. The
panel says so while it does. `secondseat debug open` shows them in the browser, newest first.

Each conversation has a folder in `~/.local/state/secondseat/debug`, readable only by you:

| File | Contents |
|---|---|
| `log.jsonl` | The request, each step with its time and error, where it clicked, questions and your answers, focus changes, and when you used its window |
| `*-window.png` | The session's window before each step and at the end |
| `*-voice.wav` | What you said, with the transcript in the log. Also short sounds while it listens for "stop", which can be other people |
| `conversation.json` | Everything the model was sent, without the pictures |

Recordings hold whatever was on screen in those windows, such as mail. They never hold keys for the provider or what you type in
your own windows. They stay on this computer, and are removed after 14 days or beyond 1 GB.
