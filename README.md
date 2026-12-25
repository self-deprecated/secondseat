# Second Seat

**Computer use for [niri](https://github.com/YaLTeR/niri) that does not take over your computer.**

Ask for something by voice or text, and an AI agent does it in real windows on your desktop. It has its own keyboard, pointer
and clipboard, so you can keep typing in another window while it works. Wayland calls a keyboard and pointer a *seat*. This gives
your computer a second one.

[![Demo: a spoken request, and typing while the agent works in another window](docs/media/demo.webp)](docs/media/demo.mp4)

*A real model at real speed, in a test desktop with made-up mail and a synthetic voice. [Watch with sound](docs/media/demo.mp4).*

## What it does

- **Works next to you.** It never takes the keyboard from you while you type. Touch its window and it gives way. Several agents
  can work at the same time, each in windows of its own.
- **Starts while you are still talking.** Press a hotkey and say what you want. An app you ask for opens before you finish.
- **Reads what is really there.** It gets text and controls from the application where it can, and recognizes them from pixels
  where it cannot. It also handles file dialogs, lists, dates and PDFs.
- **Asks before it matters.** Sending, buying, deleting, publishing and running risky commands need a yes from you, whatever the
  model decides. Passwords are never typed.
- **Stops at once.** Pause and Stop are always on screen. Locking the screen ends every session.
- **Works with any model and agent.** The hotkey works with any provider that has an OpenAI-compatible API. Claude Code, Codex
  and others connect over MCP.

## Requirements

- Linux with **a patched niri**. The agent's own seat needs changes in the compositor, so stock niri does not work. The patch is
  for [one commit of niri 25.11](https://github.com/YaLTeR/niri/tree/c1146c0befd31358910c78672ee987ee336b889a).
- Nix is the supported way to install it. It is developed and tested on NixOS, x86_64.
- For voice, a transcription service with an OpenAI-compatible API, such as a local Whisper.

This is young software that controls your desktop. It was built for one person's machine first. Expect rough edges.

## Install

Add the flake to your NixOS configuration, with [Home Manager](https://github.com/nix-community/home-manager):

```nix
inputs.secondseat.url = "github:self-deprecated/secondseat";
```

```nix
({ pkgs, ... }: {
  programs.niri.enable = true;
  programs.niri.package = secondseat.packages.${pkgs.stdenv.hostPlatform.system}.niri-with-agent-seat;
  services.gnome.at-spi2-core.enable = true;
  home-manager.users.YOU = {
    imports = [ secondseat.homeManagerModules.default ];
    services.secondseat.enable = true;
    services.secondseat.agent = {
      base_url = "https://api.example.org/v1";
      model = "your-model";
      key_file = "~/.config/secondseat/key";  # the panel asks for the key on first use
      speech = { url = "http://localhost:8080/v1/audio/transcriptions"; model = "whisper-1"; };
    };
  };
})
```

Bind two keys in your niri configuration, switch, and log in again:

```kdl
Mod+Ctrl+Space repeat=false { spawn "secondseat" "ask"; }
Mod+Ctrl+Escape repeat=false { spawn "secondseat" "stop"; }
```

`secondseat doctor` checks the setup. [More about installing](docs/install.md), also without the hotkey agent.

## Use it from your own agent

```sh
claude mcp add --transport stdio --scope user secondseat -- secondseat mcp-stdio   # Claude Code
codex mcp add secondseat -- secondseat mcp-stdio                                   # Codex
```

Then ask for something on your desktop. You choose whether to watch, let it work in the background, or refuse.

## How it works

```mermaid
flowchart LR
  you([You]) -- hotkey, voice --> panel[Panel]
  panel --> agent[Built-in agent]
  other[Claude Code, Codex, ...] -- MCP --> broker
  agent --> broker[Broker: permissions, sessions, approvals]
  broker -- its own seat --> niri[Patched niri]
  niri --> windows[Windows]
```

The model only sees text and pictures of the windows in its session. All input goes through the broker, which checks each action
against what you allowed. This is a safety net and not a sandbox: a terminal can run anything, so approve one as you would approve
a command.

## Documentation

- [Sessions](docs/sessions.md): what agents can do, how they share the desktop with you, and what always needs a yes
- [Hotkey agent](docs/hotkey.md): voice, settings, and recordings for finding out what went wrong
- [Install](docs/install.md) · [Command and MCP reference](docs/reference.md) · [Development](docs/development.md)

## License

[GPL-3.0-or-later](LICENSE), like niri. This is an independent project, not affiliated with niri.
