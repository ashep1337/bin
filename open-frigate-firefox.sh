#!/usr/bin/env bash
# Open a new Firefox window and place it fullscreen on a Hyprland monitor.
# Uses the existing Firefox profile so saved Frigate sign-in can be reused.
# Requires Hyprland's Lua dispatchers (0.55+), Firefox, jq, and flock.
set -euo pipefail

monitor=${1:-DP-2}
url='https://frigate.shephard.cc'

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }
if [[ $monitor == --help || $monitor == -h ]]; then
    printf 'Usage: %s [MONITOR]\nDefault monitor: DP-2\nOpens a new Firefox window on every run.\n' "${0##*/}"
    exit 0
fi
(($# <= 1)) || die 'Pass one monitor name, e.g. DP-2.'
[[ $monitor =~ ^[A-Za-z0-9_.:-]+$ ]] || die 'Use a monitor connector name such as DP-2.'
for dependency in hyprctl firefox jq flock nohup; do
    command -v "$dependency" >/dev/null || die "Missing command: $dependency"
done
[[ -n ${XDG_RUNTIME_DIR:-} ]] || die 'Run this inside your Hyprland desktop session.'

# Serialize this script's launches, without leaving the lock in Firefox.
exec 9>"$XDG_RUNTIME_DIR/open-frigate-firefox.lock"
flock -n 9 || die 'Another Frigate launch is already in progress.'

monitors=$(hyprctl -j monitors) || die 'Cannot read Hyprland monitors.'
jq -e --arg monitor "$monitor" \
    'any(.[]; .name == $monitor and (.disabled != true))' \
    <<<"$monitors" >/dev/null || die "Monitor $monitor is not active. Check: hyprctl monitors"

before=$(hyprctl -j clients) || die 'Cannot read Hyprland windows.'
old_addresses=$(jq -ce 'if type == "array" then map(.address) else error("Expected clients array") end' <<<"$before")
state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/frigate-launch"
mkdir -p -- "$state_dir"
log="$state_dir/firefox.log"
nohup firefox --new-window "$url" >"$log" 2>&1 </dev/null 9>&- &

# Firefox may forward the request to an existing browser process; its launcher
# PID therefore cannot reliably identify the new window. Compare addresses.
# If multiple new Firefox windows appear, stop rather than choose arbitrarily.
address=''
deadline=$((SECONDS + 30))
while ((SECONDS < deadline)); do
    current=$(hyprctl -j clients) || die 'Cannot refresh Hyprland windows.'
    candidates=$(jq -c --argjson old "$old_addresses" '
        if type != "array" then error("Expected clients array") else
            [.[] | select(
                ((.class // "") | test("(^|[.])firefox([.-]|$)"; "i"))
                and (.address as $address | $old | index($address) == null)
                and (.mapped != false)
            )]
        end' <<<"$current")
    count=$(jq 'length' <<<"$candidates")
    if ((count > 1)); then
        die 'Several new Firefox windows appeared. Placement stopped; retry with Firefox already running.'
    elif ((count == 1)); then
        address=$(jq -r '.[0].address' <<<"$candidates")
        break
    fi
    sleep 0.2
done
[[ $address =~ ^0x[0-9a-fA-F]+$ ]] || die "No new Firefox window appeared within 30 seconds. See $log"

dispatch() {
    local reply
    reply=$(hyprctl dispatch "$1") || die 'Hyprland dispatch failed.'
    [[ $reply =~ ^[[:space:]]*ok[[:space:]]*$ ]] || die "Hyprland rejected the request: $reply"
}

# Both actions explicitly target the new window, independently of keyboard focus.
dispatch "hl.dsp.window.move({ window = \"address:$address\", monitor = \"$monitor\" })"
dispatch "hl.dsp.window.fullscreen({ window = \"address:$address\", action = \"set\", mode = \"fullscreen\" })"
printf 'Opened Frigate fullscreen on %s (window %s).\n' "$monitor" "$address"
