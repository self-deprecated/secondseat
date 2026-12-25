flake: { config, lib, pkgs, ... }:
let cfg = config.services.secondseat;
in {
  options.services.secondseat = {
    enable = lib.mkEnableOption "the Second Seat broker for a patched niri session";
    enableAccessibility = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Enable toolkit accessibility and the AT-SPI session bus at graphical login.";
    };
    agent = lib.mkOption {
      type = lib.types.nullOr (lib.types.submodule { freeformType = (pkgs.formats.json { }).type; });
      default = null;
      example = {
        base_url = "https://api.example.org/v1";
        model = "some-model";
        key_file = "~/.config/secondseat/key";
        extra.reasoning_effort = "low";
        speech = { url = "https://api.example.org/v1/audio/transcriptions"; model = "whisper-1"; };
        fallback_models = [ "another-model" ];
      };
      description = ''
        The model behind `secondseat ask`: any OpenAI-compatible Chat Completions API. `extra` is added to
        each request. Keys are read from files and never enter the Nix store. Bind a key to
        `secondseat ask` in the Niri configuration.
      '';
    };
    package = lib.mkOption {
      type = lib.types.package;
      default = flake.packages.${pkgs.stdenv.hostPlatform.system}.secondseat;
      description = "Package providing the Second Seat CLI and broker.";
    };
  };
  config = lib.mkIf cfg.enable {
    home.packages = [ cfg.package ];
    xdg.configFile."secondseat/agent.json" = lib.mkIf (cfg.agent != null) {
      source = (pkgs.formats.json { }).generate "secondseat-agent.json" cfg.agent;
    };
    home.sessionVariables = lib.mkIf cfg.enableAccessibility {
      ACCESSIBILITY_ENABLED = "1";
      QT_LINUX_ACCESSIBILITY_ALWAYS_ON = "1";
    };
    systemd.user.services.secondseat-accessibility = lib.mkIf cfg.enableAccessibility {
      Unit = {
        Description = "Enable toolkit accessibility on the session AT-SPI bus";
        PartOf = [ "graphical-session.target" ];
        Before = [ "secondseat.service" ];
      };
      Service = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${pkgs.systemd}/bin/busctl --user set-property org.a11y.Bus /org/a11y/bus org.a11y.Status IsEnabled b true";
      };
      Install.WantedBy = [ "graphical-session.target" ];
    };
    systemd.user.services.secondseat = {
      Unit = {
        Description = "Second Seat, computer use for niri";
        PartOf = [ "graphical-session.target" ];
        After = [ "niri.service" ];
        ConditionEnvironment = "NIRI_SOCKET";
      };
      Service = {
        ExecStart = "${cfg.package}/bin/secondseat-daemon";
        # Applications that a session opened belong to the person. They stay when the broker is replaced.
        KillMode = "process";
        OOMPolicy = "continue";
        RuntimeDirectory = "secondseat";
        RuntimeDirectoryMode = "0700";
        Restart = "on-failure";
        RestartSec = 1;
      };
      Install.WantedBy = [ "graphical-session.target" ];
    };
  };
}
