#!/usr/bin/env bash
set -euo pipefail

attempted="${STATE_DIRECTORY:?Run this script from switchberry-phy-recovery.service}/reboot-attempted"
phy=/sys/class/net/eth0/phydev
reattach=/usr/local/sbin/switchberry-phy-reattach.sh
failure=

read -r uptime _ < /proc/uptime
boot_seconds=${uptime%%.*}

prefer_ptp0() {
    if (( boot_seconds < 120 )) && ! systemctl is-active --quiet NetworkManager.service; then
        if ! /bin/bash "$reattach" --prefer-ptp0; then
            echo "Could not re-register the eth0 hardware clock. Continuing boot." >&2
        fi
        [[ -e $phy ]]
    fi
}

if [[ ! -e $phy ]]; then
    # Check only during boot, even if the unit is restarted by sb-reinstall.
    if (( boot_seconds >= 120 )); then
        echo "Outside the boot window. Skipping PHY recovery."
        exit 0
    fi

    # NetworkManager has not opened the interface yet. Wait for GENET to
    # register eth0, then ask the driver to attach its PHY before DHCP or PTP.
    for ((elapsed = 0; elapsed < 15 && boot_seconds + elapsed < 120; elapsed++)); do
        [[ ! -e /sys/class/net/eth0 ]] || break
        sleep 1
    done
    if [[ -e /sys/class/net/eth0 && ! -e $phy ]]; then
        ip link set dev eth0 up || true
    fi

    failure=$(dmesg --color=never | awk '
        tolower($0) ~ /bcmgenet.*eth0:.*(failed to (attach|connect) to phy|could not attach to phy)/ { last = $0 }
        tolower($0) ~ /mdio_bus unimac-mdio[^:]*: mdio device at address 0 is missing/ { last = $0 }
        END { if (last != "") print last }
    ')
fi

if [[ -e $phy ]]; then
    prefer_ptp0 || exit 1
    if [[ -d $attempted ]]; then
        rmdir -- "$attempted"
    fi
    echo "eth0 has an attached PHY. Boot recovery is armed for the next failure."
    exit 0
fi

if [[ -z $failure ]]; then
    echo "eth0 has no attached PHY. No CM4 PHY attach error was recorded this boot."
    exit 0
fi

echo "$failure"
if /bin/bash "$reattach" || [[ -e $phy ]]; then
    prefer_ptp0 || exit 1
    if [[ -d $attempted ]]; then
        rmdir -- "$attempted"
    fi
    echo "Recovered eth0 without rebooting."
    exit 0
fi

# Record the retry on disk before changing the mux. Keep it until a boot with
# a working PHY so repeated failures or interrupted recovery cannot loop.
if [[ -d $attempted ]]; then
    echo "CM4 PHY still missing after the recovery attempt. Leaving the system running."
    exit 0
fi
mkdir -- "$attempted"
sync -f "$STATE_DIRECTORY"

# V6 U30 channel S2 connects ETH_SYNC_OUT to the ClockMatrix input, away
# from PPS sources that can drive ETH_SYNC_OUT during the CM4 PHY reset.
gpioset --strict -t 0 CM4_MUX_SEL0=1 CM4_MUX_SEL1=0
if [[ $(gpioget --strict --as-is --numeric CM4_MUX_SEL0 CM4_MUX_SEL1) != '1 0' ]]; then
    echo "CM4 PPS multiplexer did not hold the recovery setting. Leaving the system running." >&2
    exit 1
fi

echo "CM4 PPS switched to the ClockMatrix input. Requesting one warm reboot."
systemctl --no-block reboot
