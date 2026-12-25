// Local help also works before installation of the broker or a desktop login.
#pragma once

static const struct usage {
    const char *command, *subcommand, *options, *description;
} usage[] = {
    {"doctor", 0, "", "Check Niri, the broker, accessibility, portals and fonts."},
    {"health", 0, "", "Check the broker and show its PID."},
    {"ask", 0, "[TEXT]", "Open the prompt to ask the agent for something, for a key binding. Press it again to start or end listening. With a text, start on that right away."},
    {"stop", 0, "", "Stop every session at once, for a key binding."},
    {"debug", 0, "[on|off|open|status]", "Keep recordings of sessions for finding out what went wrong: a log, pictures of the windows used, and what you said. open shows them in the browser."},
    {"status", 0, "[--waybar] [--watch]", "Show grant activity across workspaces. --waybar emits custom-module JSON. --watch streams changes."},
    {"jump-agent", 0, "", "Switch to the agent workspace. Run again to return to your previous workspace."},
    {"windows", 0, "", "List windows, IDs, workspace names, outputs, focus and logical geometry."},
    {"grant", 0, "create|revoke|revoke-all", "Issue or revoke an input and observation grant."},
    {"grant", "create", "--ttl SECONDS --scope JSON", "Scope accepts app_ids, paths and allow (observe, act) arrays."},
    {"grant", "revoke-all", "", "Stop all live grants and remove their overlays. Does not close applications."},
    {"grant", "revoke", "--id ID", "Stop grant activity and remove its overlays."},
    {"spawn", 0, "--grant ID [--workspace NAME] [--foreground] [--wait-window-ms MS] -- PROGRAM [ARG ...]",
     "Launch directly on agent, or current with --foreground. Wait up to 5000 ms by default. Requires act."},
    {"capture", 0, "[--window-id ID | --output NAME] --out PNG [--fresh] [--include-overlay] [--frame-hash | --since-hash HASH]",
     "Save a screenshot. Defaults to the active output."},
    {"stream", 0, "[--window-id ID | --output NAME] --frames N --out-dir DIR [--include-overlay]", "Write a sequence of PNG frames."},
    {"record", 0, "(--window-id ID | --output NAME) --out MP4_OR_DIR [--seconds S | --frames N] [--include-overlay] [--stop-on-takeover]",
     "Record MP4 or PNG frames. Default 5 seconds. Takeover detection requires a window."},
    {"a11y", 0, "--window-id ID [--fresh]", "Read accessible controls and their logical bounds."},
    {"ocr", 0, "--window-id ID [--fresh]", "Read visible text from pixels."},
    {"find-text", 0, "--window-id ID --text TEXT [--fresh]", "Locate visible text and return clickable centers."},
    {"wait", 0, "--window-id ID --mode change|stable [--stable-ms MS] [--timeout-ms MS]", "Wait for a changed or stable frame."},
    {"watch", 0, "[--window-id ID] [--grant ID]", "Stream events as newline-delimited JSON."},
    {"som", 0, "--window-id ID --out PNG [--max-marks N] [--ttl-ms MS] [--grant ID]", "Number controls and return marks and a som_id for click_mark."},
    {"act", 0, "--grant ID --json ACTION", "Send one JSON action with type and window_id. Use type, key, click, click_mark, drag, scroll or a semantic action."},
    {"confirm", 0, "--window-id ID --target TEXT --prompt TEXT [--timeout-s S] [--color HEX] [--grant ID]",
     "Ask for a physical decision on the focused window. Only approved=true means yes."},
    {"point-out", 0, "--window-id ID --target TEXT [--note TEXT] [--spotlight] [--animate-ms MS] [--ttl-ms MS] [--grant ID]", "Indicate a control without clicking."},
    {"explain", 0, "--window-id ID --targets JSON [--ttl-ms MS] [--grant ID]", "Annotate one to eight controls by name or {target,note}."},
    {"overlay", 0, "cursor|highlight|spotlight|callout|status|clear", "Draw or remove guidance. Use a subcommand with --help for options."},
    {"overlay", "cursor", "--window-id ID --x X --y Y [--label TEXT] [--animate-ms MS] [--ripple]", "Move the synthetic pointer without sending input."},
    {"overlay", "highlight", "--window-id ID --bounds JSON [--label TEXT] [--color HEX] [--id NAME]", "Outline a rectangle [x,y,width,height]."},
    {"overlay", "spotlight", "--window-id ID --bounds JSON [--note TEXT] [--color HEX]", "Dim outside [x,y,width,height]."},
    {"overlay", "callout", "--window-id ID --x X --y Y --text TEXT [--id NAME]", "Show a note at a logical position."},
    {"overlay", "status", "--window-id ID --text TEXT [--state running|waiting|paused] [--color HEX] [--pause-on-takeover] [--resume]", "Show an activity pill. Use --grant ID --state running --resume to acknowledge a physical pause."},
    {"overlay", "clear", "[--window-id ID] [--grant ID]", "Clear matching guidance. Omit both to clear all."},
    {"run-task", 0, "--grant ID --spec FILE", "Run a task from a JSON file."},
    {"audit", 0, "--grant ID", "Show the grant's audit trail."},
    {"mcp-stdio", 0, "[--allow-grants]", "Serve newline-delimited MCP JSON-RPC. Enable grant issuance only for a trusted client."},
};

static int help_flag(const char *arg) {
    return equal(arg, "-h") || equal(arg, "--help");
}

static void print_text(const char *s) {
    size_t n = 0;
    while (s[n]) n++;
    output(s, n);
}

static int help(int argc, char **argv) {
    if (argc == 2) {
        print_text("Usage: secondseat COMMAND [OPTIONS]\n\n"
                   "Session    ask  stop  debug  doctor  health  status  jump-agent  windows  mcp-stdio\n"
                   "Observe    capture  stream  record  a11y  ocr  find-text  wait  watch  som\n"
                   "Control    grant  spawn  act  run-task  audit\n"
                   "Guidance   point-out  explain  overlay  confirm\n\n"
                   "Run secondseat COMMAND --help for options. Most commands return JSON.\n");
        return 0;
    }
    for (size_t i = 0; i < sizeof usage / sizeof *usage; i++) {
        const struct usage *u = &usage[i];
        if (!equal(argv[1], u->command) || argc != (u->subcommand ? 4 : 3) ||
            (u->subcommand && !equal(argv[2], u->subcommand))) continue;
        print_text("Usage: secondseat ");
        print_text(u->command);
        if (u->subcommand) { print_text(" "); print_text(u->subcommand); }
        if (*u->options) { print_text(" "); print_text(u->options); }
        if (u->subcommand && equal(argv[1], "overlay") && !equal(argv[2], "clear"))
            print_text(" [--ttl-ms MS] [--grant ID]");
        print_text("\n");
        print_text(u->description);
        print_text("\n");
        return 0;
    }
    FAIL("unknown_command");
}
