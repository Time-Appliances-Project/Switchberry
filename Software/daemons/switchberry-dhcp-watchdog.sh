#!/usr/bin/env bash
# switchberry-dhcp-watchdog.sh
#
# Periodically checks if eth0 has an IPv4 address when configured for DHCP.
# If not, retries the existing NetworkManager DHCP profile by UUID.
#
# This is needed because eth0 is always link-UP (connected to the internal
# KSZ9567 switch), so NetworkManager sees carrier even when no RJ45 cable
# is plugged into the front panel. If DHCP fails at boot, NM may not retry
# on its own since carrier never transitions.

CONFIG_FILE="/etc/startup-dpll.json"
RETRY_INTERVAL=30   # seconds between checks when no address
STABLE_INTERVAL=60  # seconds between checks when address is present

# Check if configured for DHCP
get_network_mode() {
    python3 -c "
import json, sys
try:
    with open('$CONFIG_FILE') as f:
        d = json.load(f)
    print(d.get('network', {}).get('mode', 'DHCP').upper())
except Exception:
    print('DHCP')
" 2>/dev/null
}

# Check if eth0 has an IPv4 address
has_ipv4() {
    ip -4 addr show eth0 2>/dev/null | grep -q 'inet '
}

retry_dhcp() {
    local state profile
    read -r state _ < <(LC_ALL=C nmcli -g GENERAL.STATE device show eth0 2>/dev/null)
    # Retry when disconnected (30), activated without IPv4 (100), or failed (120).
    # NetworkManager can take 45 seconds to finish an activation already in progress.
    case "$state" in
        30|100|120) ;;
        *) return 0 ;;
    esac

    profile=$(python3 /usr/local/sbin/apply_network.py --dhcp-profile) || return 0
    if [ -z "$profile" ]; then
        echo "No saved eth0 DHCP profile found. Will check again."
        return 0
    fi
    echo "eth0 has no IPv4 address. Requesting DHCP with saved profile $profile."
    nmcli connection up uuid "$profile" ifname eth0 2>&1 || true
}

# --- Main ---

MODE=$(get_network_mode)
if [ "$MODE" != "DHCP" ]; then
    echo "Network mode is $MODE (not DHCP). Watchdog not needed. Exiting."
    exit 0
fi

echo "DHCP watchdog started for eth0. Retry interval: ${RETRY_INTERVAL}s"

# Handle SIGTERM gracefully
trap 'echo "DHCP watchdog stopping."; exit 0' SIGTERM SIGINT

while true; do
    if has_ipv4; then
        sleep "$STABLE_INTERVAL" &
        wait $!
    else
        retry_dhcp
        sleep "$RETRY_INTERVAL" &
        wait $!
    fi
done
