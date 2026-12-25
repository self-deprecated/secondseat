{ lib, stdenv, pkg-config, makeWrapper, python3, freetype, libdeflate, zlib, fontconfig, quickshell, pipewire }:
let
  python = python3.withPackages (ps: [ ps.dbus-python ps.pillow ]);
in stdenv.mkDerivation {
  pname = "secondseat";
  version = "0.1.0";
  src = ../src;
  strictDeps = true;
  nativeBuildInputs = [ pkg-config makeWrapper ];
  buildInputs = [ freetype libdeflate zlib ];
  buildPhase = ''
    runHook preBuild
    $CC -O2 -Wall -Wextra -DUSER_RUNTIME -DPREFIX=\"$out\" client.c -o secondseat
    $CC -O2 -Wall -Wextra -std=c23 -DUSER_RUNTIME -DPREFIX=\"$out\" mcp.c -o secondseat-mcp
    $CC -O3 -fopenmp-simd -fno-math-errno -Wall -Wextra -shared -fPIC \
      -o libsecondseat.so broker.c act.c png.c -ldeflate -lz -lm -pthread
    $CC -O3 -fopenmp-simd -fno-math-errno -Wall -Wextra -shared -fPIC $(pkg-config --cflags freetype2) \
      -o libvision.so ocr.c -lfreetype -lm -pthread
    runHook postBuild
  '';
  installPhase = ''
    runHook preInstall
    install -Dm755 secondseat secondseat-mcp -t $out/bin
    install -Dm644 *.py mcp_tools.json libsecondseat.so libvision.so -t $out/lib
    cp -r browser-config $out/lib
    mkdir -p $out/share/secondseat
    cp -r panel $out/share/secondseat/panel
    makeWrapper ${quickshell}/bin/quickshell $out/bin/secondseat-panel --add-flags "-p $out/share/secondseat/panel/shell.qml"
    substituteInPlace $out/lib/doctor.py --replace-fail 'SOCKET_DIR = "/opt/secondseat/run"' 'SOCKET_DIR = None'
    substituteInPlace $out/lib/daemon.py \
      --replace-fail 'SOCKET_DIR = "/opt/secondseat/run"' 'SOCKET_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR", ""), "secondseat")'
    ${python}/bin/python3 -Es -m compileall -q "$out/lib"
    for name in daemon doctor; do
      script=$name
      if [ "$name" = daemon ]; then script=serve; fi
      makeWrapper ${python}/bin/python3 "$out/bin/secondseat-$name" \
        --add-flags "-EsB" --add-flags "$out/lib/$script.py" \
        --prefix PATH : ${lib.makeBinPath [ fontconfig ]}
    done
    makeWrapper ${python}/bin/python3 $out/bin/secondseat-agent --add-flags "-EsB $out/lib/agent.py" \
      --suffix PATH : ${lib.makeBinPath [ pipewire ]}
    runHook postInstall
  '';
  doInstallCheck = stdenv.buildPlatform.canExecute stdenv.hostPlatform;
  installCheckPhase = ''
    runHook preInstallCheck
    export XDG_RUNTIME_DIR=$(mktemp -d)
    unset NIRI_SOCKET DBUS_SESSION_BUS_ADDRESS DISPLAY
    cd "$out/lib"
    ${python}/bin/python3 -EsB - <<'PY'
import json, os, subprocess
import daemon
daemon.load()
import tasks, semantic, grounding, record, diff, ocr, live, agent, page
assert daemon.SOCKET_DIR == os.path.join(os.environ['XDG_RUNTIME_DIR'], 'secondseat')
cli = os.path.join(os.environ['out'], 'bin', 'secondseat')
doctor = subprocess.run([cli, 'doctor'], capture_output=True, timeout=10)
assert doctor.returncode == 1
checks = json.loads(doctor.stdout)['checks']
assert checks['broker']['hint'] and checks['niri_ipc']['hint']
request = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
reply = subprocess.check_output([cli, 'mcp-stdio'], input=request, timeout=5)
names = {t['name'] for t in json.loads(reply)['result']['tools']}
assert {'explain', 'point_out', 'som', 'confirm', 'act', 'record', 'doctor', 'spawn', 'status', 'grant_revoke',
        'session_start', 'session_do', 'session_end'} <= names
assert 'grant_create' not in names
assert subprocess.check_output([cli, 'spawn', '--help']).startswith(b'Usage: secondseat spawn')
# Private runtime with no broker, and a writable directory that must be rejected.
os.chmod(os.environ['XDG_RUNTIME_DIR'], 0o777)
result = subprocess.run([cli, 'health'], capture_output=True, timeout=5)
assert json.loads(result.stdout)['error'] == 'invalid_runtime_dir'
PY
    runHook postInstallCheck
  '';
  meta = {
    description = "Computer use for niri that does not take over your computer";
    homepage = "https://github.com/self-deprecated/secondseat";
    license = lib.licenses.gpl3Plus;
    mainProgram = "secondseat";
    platforms = [ "x86_64-linux" "aarch64-linux" ];
  };
}
