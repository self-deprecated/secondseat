#!/usr/bin/env bash
# Runs in the guest: build the patched source from /opt/niri-build.new.
set -euo pipefail
new=/opt/niri-build.new tree=/opt/niri-build
sudo install -d -o ops -g ops "$tree"
# Sync by content so that unchanged files keep their timestamps and cargo builds incrementally.
python3 - "$new" "$tree" <<'PY'
import os, shutil, sys
from pathlib import Path
new, tree = map(Path, sys.argv[1:])
wanted = {p.relative_to(new) for p in new.rglob("*") if p.is_file()}
for rel in wanted:
    src, dst = new / rel, tree / rel
    if not dst.exists() or src.read_bytes() != dst.read_bytes():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
for root, dirs, files in os.walk(tree):
    if Path(root) == tree and "target" in dirs:
        dirs.remove("target")
    for f in files:
        if (p := Path(root) / f).relative_to(tree) not in wanted:
            p.unlink()
PY
sudo rm -rf "$new"

cd "$tree"
if ! cargo fetch --locked --offline >/dev/null 2>&1; then
    trap 'sudo nft -f /etc/nftables.conf' EXIT
    sudo nft add rule inet desk out accept
    cargo fetch --locked
    sudo nft -f /etc/nftables.conf
fi
export CARGO_PROFILE_RELEASE_LTO=off CARGO_PROFILE_RELEASE_DEBUG=0 CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16 \
    CARGO_PROFILE_RELEASE_OPT_LEVEL=2 CARGO_PROFILE_RELEASE_OVERFLOW_CHECKS=false CARGO_INCREMENTAL=1 \
    NIRI_BUILD_COMMIT=secondseat
cargo build --release --locked --offline
install -m 0755 target/release/niri /opt/secondseat/bin/niri.new
mv /opt/secondseat/bin/niri.new /opt/secondseat/bin/niri
