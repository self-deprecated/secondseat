{
  description = "Computer use for niri that does not take over your computer";
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/c555305170f8bdcc9d420912c04cdf3d6d61d08c";
    niri = {
      url = "github:YaLTeR/niri/c1146c0befd31358910c78672ee987ee336b889a";
      flake = false;
    };
  };

  outputs = { self, nixpkgs, niri }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      packagesFor = pkgs: {
        secondseat = pkgs.callPackage ./deploy/package.nix { };
        niri-with-agent-seat = pkgs.niri.overrideAttrs (old: {
          version = "25.11";
          src = niri;
          cargoDeps = pkgs.rustPlatform.importCargoLock {
            lockFile = niri + "/Cargo.lock";
            outputHashes."smithay-0.7.0" = "sha256-By+gqymYHqlrcLzy6J90i2utsxsmr1SP17jodA8apig=";
          };
          patches = [ ./niri-patch/secondseat.patch ];
          postPatch = old.postPatch + ''
            cp ${./niri-patch/agent.rs} src/agent.rs
            cp ${./niri-patch/overlay.rs} src/overlay.rs
            cp ${./tests/confirm.rs} src/tests/confirm.rs
            echo "mod confirm;" >> src/tests/mod.rs
          '';
          env = old.env // { NIRI_BUILD_COMMIT = "secondseat-${niri.shortRev}"; };
          preCheck = ''export XDG_RUNTIME_DIR=$(mktemp -d)'';
        });
      };
    in {
      packages = nixpkgs.lib.genAttrs systems (system:
        let packages = packagesFor nixpkgs.legacyPackages.${system};
        in packages // { default = packages.secondseat; });
      overlays.default = final: prev: packagesFor prev;
      homeManagerModules.default = import ./deploy/home-manager.nix self;
    };
}
