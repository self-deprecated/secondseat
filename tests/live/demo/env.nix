# What the video needs on top of env.nix.
let
  flake = builtins.getFlake "path:${toString ../../..}";
  pkgs = import flake.inputs.nixpkgs { system = "x86_64-linux"; };
  fonts = pkgs.makeFontsConf { fontDirectories = [ pkgs.inter pkgs.jetbrains-mono pkgs.noto-fonts pkgs.dejavu_fonts ]; };
in pkgs.runCommand "secondseat-demo-env" { } ''
  mkdir -p $out/bin
  ln -s ${pkgs.gnome-text-editor}/bin/gnome-text-editor $out/bin/
  sed 's|</fontconfig>|<alias binding="same"><family>sans-serif</family><prefer><family>Inter</family></prefer></alias><alias binding="same"><family>Sans Serif</family><prefer><family>Inter</family></prefer></alias><alias binding="same"><family>DejaVu Sans</family><prefer><family>Inter</family></prefer></alias><alias binding="same"><family>system-ui</family><prefer><family>Inter</family></prefer></alias><alias binding="same"><family>monospace</family><prefer><family>JetBrains Mono</family></prefer></alias></fontconfig>|' ${fonts} > $out/fonts.conf
''
