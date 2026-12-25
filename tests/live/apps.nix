# Real applications for test_desktop.py. Large, so apart from the rest: nix build --impure -f apps.nix, and pass the path.
let
  flake = builtins.getFlake "path:${toString ../..}";
  pkgs = import flake.inputs.nixpkgs { system = "x86_64-linux"; };
in pkgs.buildEnv {
  name = "secondseat-live-apps"; ignoreCollisions = true; pathsToLink = [ "/bin" "/share/applications" ];
  paths = with pkgs; [ libreoffice thunar nautilus kdePackages.kate kdePackages.dolphin ];
}
