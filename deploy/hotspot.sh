#!/usr/bin/env bash
# Turn the Pi's Wi-Fi into a hotspot that comes up on every boot.
#
#     sudo deploy/hotspot.sh DAB-Probe some-password
#
# UNTESTED. Run it over a wired connection or at the Pi itself: the Pi's Wi-Fi
# stops being a client the moment this runs. The page is then at
# http://10.42.0.1 for anything that joins the hotspot.
set -euo pipefail

if [ "$#" -ne 2 ] || [ "${#2}" -lt 8 ]; then
    echo "usage: sudo $0 <network name> <password of at least 8 characters>" >&2
    exit 1
fi

nmcli device wifi hotspot ssid "$1" password "$2"
nmcli connection modify Hotspot connection.autoconnect yes

echo "Hotspot '$1' is up. If a phone can see it but not join, try:"
echo "  sudo nmcli connection modify Hotspot 802-11-wireless-security.pmf 1"
echo "  sudo nmcli connection up Hotspot"
echo "To go back to normal Wi-Fi:  sudo nmcli connection delete Hotspot"
