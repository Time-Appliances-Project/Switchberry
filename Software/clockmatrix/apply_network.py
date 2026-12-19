#!/usr/bin/env python3
"""
apply_network.py — Apply eth0 network configuration from startup-dpll.json.

Reads the 'network' section and configures eth0 via NetworkManager (nmcli).

Usage:
    sudo python3 apply_network.py [--config /etc/startup-dpll.json] [--dry-run]
"""
import json
import argparse
import os
import sys
import subprocess

DEFAULT_CONFIG = "/etc/startup-dpll.json"
# NetworkManager connection name for eth0 (use 'nmcli con show' to verify)
NM_CON_NAME = "Wired connection 1"


def nmcli(*args, dry_run=False):
    """Run an nmcli command. In dry-run mode, just print it."""
    cmd = ["nmcli"] + list(args)
    if dry_run:
        print(f"  [DRY RUN] {' '.join(cmd)}")
        return
    print(f"  $ {' '.join(cmd)}")
    subprocess.run(cmd, check=True)


def find_eth0_connection(dhcp_only=False):
    """Select an existing Ethernet profile by UUID."""
    profiles = subprocess.check_output(
        ["nmcli", "-t", "-f", "UUID,TYPE,DEVICE,AUTOCONNECT-PRIORITY,TIMESTAMP,NAME",
         "connection", "show"], text=True
    ).splitlines()
    candidates = []
    for profile in profiles:
        uuid, connection_type, device, autoconnect, timestamp, name = profile.split(":", 5)
        if connection_type != "802-3-ethernet" or device not in ("eth0", "", "--"):
            continue
        if device == "eth0":
            priority = 0
        else:
            interface = subprocess.check_output(
                ["nmcli", "-g", "connection.interface-name", "connection", "show", "uuid", uuid],
                text=True,
            ).strip()
            if interface == "eth0":
                priority = 1
            elif interface in ("", "--") and name == NM_CON_NAME:
                priority = 2
            else:
                continue
        # Prefer NetworkManager's autoconnect priority and the profile last used
        # successfully when more than one saved profile is bound to eth0.
        candidates.append((priority, -int(autoconnect), -int(timestamp or "0"), uuid))

    for _, _, _, uuid in sorted(candidates, key=lambda candidate: candidate[:3]):
        if dhcp_only:
            method = subprocess.check_output(
                ["nmcli", "-g", "ipv4.method", "connection", "show", "uuid", uuid], text=True
            ).strip()
            if method != "auto":
                continue
        return uuid
    return None


def main():
    parser = argparse.ArgumentParser(description="Apply eth0 network config from Switchberry JSON")
    parser.add_argument("--config", "-c", default=DEFAULT_CONFIG, help="Path to startup-dpll.json")
    parser.add_argument("--dry-run", action="store_true", help="Print changes without applying")
    parser.add_argument("--dhcp-profile", action="store_true",
                        help="Print the UUID of the existing eth0 DHCP profile, if present")
    args = parser.parse_args()

    if args.dhcp_profile:
        profile = find_eth0_connection(dhcp_only=True)
        if profile:
            print(profile)
        return

    if not os.path.isfile(args.config):
        print(f"Error: config file not found: {args.config}", file=sys.stderr)
        sys.exit(1)

    with open(args.config) as f:
        data = json.load(f)

    net = data.get("network", {})
    mode = net.get("mode", "DHCP").upper()

    con_name = find_eth0_connection()
    if not con_name:
        print("Error: no existing NetworkManager profile for eth0", file=sys.stderr)
        sys.exit(1)
    print(f"Using NetworkManager connection: '{con_name}'")

    if mode == "STATIC":
        ip = net.get("ip_address")
        cidr = net.get("cidr", 24)
        gw = net.get("gateway")
        dns = net.get("dns")
        if not ip:
            print("Error: STATIC mode requires ip_address in config", file=sys.stderr)
            sys.exit(1)

        print(f"Configuring eth0: STATIC {ip}/{cidr} gw={gw} dns={dns}")
        nmcli("con", "mod", con_name, "ipv4.method", "manual",
              "ipv4.addresses", f"{ip}/{cidr}", dry_run=args.dry_run)
        if gw:
            nmcli("con", "mod", con_name, "ipv4.gateway", gw, dry_run=args.dry_run)
        else:
            nmcli("con", "mod", con_name, "ipv4.gateway", "", dry_run=args.dry_run)
        if dns:
            nmcli("con", "mod", con_name, "ipv4.dns", dns, dry_run=args.dry_run)
        else:
            nmcli("con", "mod", con_name, "ipv4.dns", "", dry_run=args.dry_run)
    else:
        print("Configuring eth0: DHCP (auto)")
        # Clear each property individually — single combined call is unreliable
        nmcli("con", "mod", con_name, "ipv4.method", "auto", dry_run=args.dry_run)
        nmcli("con", "mod", con_name, "ipv4.addresses", "", dry_run=args.dry_run)
        nmcli("con", "mod", con_name, "ipv4.gateway", "", dry_run=args.dry_run)
        nmcli("con", "mod", con_name, "ipv4.dns", "", dry_run=args.dry_run)

    # If wlan0 exists, set eth0 route metric high so wifi stays as primary route
    if os.path.exists("/sys/class/net/wlan0"):
        print("wlan0 detected — setting eth0 route-metric to 9999")
        nmcli("con", "mod", con_name, "ipv4.route-metric", "9999", dry_run=args.dry_run)

    # Fire-and-forget: try to bring the connection up without waiting.
    # If eth0 has no carrier yet, nmcli will time out on its own — we don't block.
    if not args.dry_run:
        print("Requesting connection activation (not waiting)...")
        subprocess.Popen(["nmcli", "con", "up", con_name],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("Done.")


if __name__ == "__main__":
    main()
