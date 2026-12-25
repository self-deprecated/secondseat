#!/usr/bin/env bash
# Runs in the guest: build the native helpers, install units, (re)start what changed.
set -euo pipefail
cd /opt/secondseat
if ! [ -e /usr/include/libdeflate.h ]; then
    trap 'sudo nft -f /etc/nftables.conf' EXIT
    sudo nft add rule inet desk out accept
    sudo apt-get install -y -q libdeflate-dev
    sudo nft -f /etc/nftables.conf
fi
client_flags=()
if [[ $(uname -m) == x86_64 ]]; then
    client_flags=(-DTINY_CLIENT -nostdlib -ffreestanding -fno-stack-protector -fno-asynchronous-unwind-tables -Wl,-z,noseparate-code)
fi
gcc -O2 -Wall -Wextra -static "${client_flags[@]}" -o bin/secondseat.new lib/client.c
mv bin/secondseat.new bin/secondseat
gcc -std=c23 -O2 -Wall -Wextra -static -o bin/secondseat-mcp.new lib/mcp.c
mv bin/secondseat-mcp.new bin/secondseat-mcp
gcc -O3 -march=native -fopenmp-simd -fno-math-errno -Wall -Wextra -shared -fPIC \
    -o lib/libsecondseat.so.new lib/broker.c lib/act.c lib/png.c -ldeflate -lz -lm -pthread
gcc -O3 -march=native -fopenmp-simd -fno-math-errno -Wall -Wextra -shared -fPIC $(pkg-config --cflags freetype2) \
    -o lib/libvision.so.new lib/ocr.c -lfreetype -lm -pthread
mv lib/libvision.so.new lib/libvision.so
mv lib/libsecondseat.so.new lib/libsecondseat.so  # new inode: the running daemon has the old one mapped
chmod 0755 lib/daemon.py lib/doctor.py
ln -sfn ../lib/doctor.py bin/secondseat-doctor
python3 -m compileall -q lib/*.py
# The guest has no outbound network. Epiphany holds back every page load until its ad-block list has
# been downloaded or the attempt times out (20 s), so default ad blocking to off on this machine.
# This is only a schema default: a user's own setting still wins.
override=/usr/share/glib-2.0/schemas/90_secondseat-offline.gschema.override
if ! sudo cmp -s deploy/offline.gschema.override "$override"; then
    sudo install -m 0644 deploy/offline.gschema.override "$override"
    sudo glib-compile-schemas /usr/share/glib-2.0/schemas
fi
sudo install -d -o desk -g ops -m 2750 run
sudo install -D -m 0644 deploy/secondseat.service /etc/systemd/user/secondseat.service
sudo install -D -m 0644 deploy/niri-override.conf /etc/systemd/user/niri.service.d/50-secondseat.conf
user() { sudo systemctl --user -M desk@ "$@"; }
user daemon-reload
user enable --quiet secondseat.service

running=$(sudo readlink "/proc/$(user show -P MainPID niri.service)/exe" || true)
if [ "$running" != /opt/secondseat/bin/niri ]; then  # also true for "... (deleted)" after a rebuild
    # niri.service is a user unit started by desk-niri's niri-session, so stop both.
    sudo systemctl stop desk-niri.service
    user stop niri.service
    sudo systemctl start desk-niri.service
    for _ in $(seq 100); do
        user is-active --quiet niri.service && break
        sleep 0.1
    done
fi
# GTK can try to activate its portal while the compositor is down. In
# that case D-Bus retries on a long timeout and new GTK windows never map
# in time. Start the backends against the live session before declaring ready.
user start xdg-desktop-portal-gtk.service xdg-desktop-portal-gnome.service
user start xdg-desktop-portal.service
# Editors call fsync before their window opens, and would have to wait for what was just built.
sync
user restart secondseat.service
for _ in $(seq 100); do
    if bin/secondseat health; then exit 0; fi
    sleep 0.1
done >/tmp/secondseat-health
cat /tmp/secondseat-health >&2
exit 1
