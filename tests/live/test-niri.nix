# Test only. A nested Niri whose host window counts as the person's physical keyboard and mouse, as libinput
# does on a real login. Typing and clicking in the host compositor is then the person using the computer.
let flake = builtins.getFlake "path:${toString ../..}";
in flake.packages.x86_64-linux.niri-with-agent-seat.overrideAttrs (old: {
  doCheck = false;
  postPatch = old.postPatch + ''
    python3 - <<'PY'
import re
tty, winit, keys = (open(p).read() for p in ("src/backend/tty.rs", "src/backend/winit.rs", "src/input/mod.rs"))
start = tty.index("use smithay::backend::input::{ButtonState")
block = tty[start:tty.index("state.niri.agent.consent_button = None;", start)] + "state.niri.agent.consent_button = None;"
note = ("if matches!(event, smithay::backend::input::InputEvent::Keyboard { .. }) { state.agent_note_physical_key(); }"
        " else { state.niri.agent.invalidate_layout(); }"
        " if matches!(event, smithay::backend::input::InputEvent::PointerButton { .. }) { state.agent_restore_selection(); }")
old = "WinitEvent::Input(event) => state.process_input_event(event),"
assert old in winit
open("src/backend/winit.rs", "w").write(winit.replace(old, "WinitEvent::Input(event) => {" + note + block + "}"))
keys, n = re.subn(r"std::any::TypeId::of::<I>\(\)\s*==\s*std::any::TypeId::of::<LibinputInputBackend>\(\)", "true", keys)
assert n == 3, n
open("src/input/mod.rs", "w").write(keys)
PY
  '';
  nativeBuildInputs = old.nativeBuildInputs ++ [ flake.inputs.nixpkgs.legacyPackages.x86_64-linux.python3 ];
})
