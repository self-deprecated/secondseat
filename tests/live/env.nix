# Everything the live tests need inside the sandbox, from the flake's own nixpkgs.
let
  flake = builtins.getFlake "path:${toString ../..}";
  pkgs = import flake.inputs.nixpkgs { system = "x86_64-linux"; };
  python = pkgs.python3.withPackages (ps: [ ps.pygobject3 ps.pillow ]);
  gi = with pkgs; [ gtk4 pango gdk-pixbuf graphene harfbuzz glib gobject-introspection ];
in pkgs.runCommand "secondseat-live-env" { nativeBuildInputs = [ pkgs.makeWrapper ]; } ''
  mkdir -p $out/bin
  for p in ${pkgs.lib.concatMapStringsSep " " (p: "${pkgs.lib.getBin p}/bin") (with pkgs; [
    sway wtype wlrctl grim bubblewrap dbus foot kitty firefox chromium electron procps coreutils bash findutils gnugrep gnused gawk
    systemd util-linux wl-clipboard espeak-ng playerctl swaylock pipewire wireplumber ffmpeg-headless yazi ])}; do
    for f in $p/*; do ln -sf $f $out/bin/$(basename $f); done
  done
  makeWrapper ${python}/bin/python3 $out/bin/python3-gi \
    --prefix GI_TYPELIB_PATH : ${pkgs.lib.makeSearchPathOutput "out" "lib/girepository-1.0" gi}
  ln -s ${python}/bin/python3 $out/bin/python3
  ln -s ${pkgs.at-spi2-core}/libexec/at-spi-bus-launcher $out/bin/at-spi-bus-launcher
  ln -s ${pkgs.xdg-desktop-portal}/libexec/xdg-desktop-portal $out/bin/
  ln -s ${pkgs.xdg-desktop-portal-termfilechooser}/libexec/xdg-desktop-portal-termfilechooser $out/bin/
  mkdir -p $out/share/portals; ln -s ${pkgs.xdg-desktop-portal-termfilechooser}/share/xdg-desktop-portal/portals/* $out/share/portals/
  ln -s ${pkgs.at-spi2-core}/share/dbus-1 $out/share/dbus-1
  ln -s ${pkgs.makeFontsConf { fontDirectories = [ pkgs.dejavu_fonts pkgs.noto-fonts ]; }} $out/fonts.conf
''
