#!/usr/bin/env bash
# Close Firefox windows whose SELECTED tab's title contains Frigate.
# All tabs in each matching window close. Inactive tabs are not inspected.
# Run as your desktop user inside your Hyprland session, without sudo.
set -euo pipefail

dry_run=false
syntax=lua
title_match=Frigate

usage() {
    cat <<'HELP'
Usage: close-frigate-firefox.sh [--dry-run] [--match TEXT] [--syntax MODE]

  --dry-run       Print matching windows without closing anything.
  --match TEXT    Case-insensitive literal title substring (default: Frigate).
  --syntax MODE   lua (default), lua55 (positional API), or legacy (0.54).
  --help          Show this help.

Matches Firefox windows by application class and CURRENT title, not URL.
Close requests apply to the whole window, including all its tabs.
Other Firefox windows remain open. Firefox confirmation dialogs are respected.
No matches is a successful no-op. The script runs once and exits.
HELP
}

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

while (($#)); do
    case "$1" in
        --dry-run) dry_run=true; shift ;;
        --match|--syntax)
            (($# >= 2)) || die "$1 requires a value"
            if [[ $1 == --match ]]; then title_match=$2; else syntax=$2; fi
            shift 2 ;;
        --help|-h) usage; exit 0 ;;
        *) die "Unknown option: $1" ;;
    esac
done
[[ -n $title_match ]] || die 'The title match must not be empty.'
case "$syntax" in lua|lua55|legacy) ;; *) die 'Invalid syntax mode.' ;; esac
for dependency in hyprctl jq; do
    command -v "$dependency" >/dev/null || die "Missing command: $dependency"
done

# No title or other page-controlled text is inserted into dispatch commands.
filter='def matches:
    ((.class // "") | test("(^|[.])firefox([.-]|$)"; "i"))
    and ((.title // "") | ascii_downcase | contains($needle | ascii_downcase));
    if type != "array" then error("Expected a clients array") else
        .[] | select(matches) | {address, pid, title}
    end'

clients=$(hyprctl -j clients) || die 'Cannot read Hyprland clients.'
matches=$(jq -c --arg needle "$title_match" "$filter" <<<"$clients")
if [[ -z $matches ]]; then
    printf 'No matching Firefox windows.\n'
    exit 0
fi

while IFS= read -r client; do
    address=$(jq -r '.address' <<<"$client")
    [[ $address =~ ^0x[0-9a-fA-F]+$ ]] || die 'Invalid window address.'
    label=$(jq -c '{address, title}' <<<"$client")
    if "$dry_run"; then
        printf 'Would close: %s\n' "$label"
        continue
    fi

    # Refresh before each close: a window may have changed tabs or disappeared.
    current=$(hyprctl -j clients) || die 'Cannot refresh Hyprland clients.'
    current_matches=$(jq -c --arg needle "$title_match" "$filter" <<<"$current")
    if ! jq -se --argjson original "$client" \
        'any(.[]; . == $original)' <<<"$current_matches" >/dev/null; then
        printf 'Skipped changed or closed window: %s\n' "$label"
        continue
    fi

    case "$syntax" in
        lua) command_args=(dispatch "hl.dsp.window.close({ window = \"address:$address\" })") ;;
        lua55) command_args=(dispatch "hl.dsp.window.close(\"address:$address\")") ;;
        legacy) command_args=(dispatch closewindow "address:$address") ;;
    esac
    reply=$(hyprctl "${command_args[@]}") || die "Close request failed: $label"
    [[ $reply =~ ^[[:space:]]*ok[[:space:]]*$ ]] || die "Hyprland rejected the close request: $reply"
    printf 'Close requested: %s\n' "$label"
done <<<"$matches"
