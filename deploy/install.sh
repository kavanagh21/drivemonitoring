#!/usr/bin/env bash
# Set up a Raspberry Pi as the SFN probe. Run from the repository, on the Pi,
# with a wired internet connection:
#
#     sudo deploy/install.sh
#
# UNTESTED: written without access to a Pi. Read it before running it.
# It installs packages, stops the kernel's TV driver from taking the RTL-SDR,
# tells gpsd to run without waiting for a client, and installs a service that
# starts the phone page on boot. It does not set up the hotspot (see
# deploy/hotspot.sh) and does not touch any disk.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "run with sudo" >&2
    exit 1
fi

RUN_AS="${SUDO_USER:-pi}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
DATA="${SFNPROBE_DATA:-/home/$RUN_AS/sfnprobe-data}"

echo "Installing for user $RUN_AS, code in $REPO, data in $DATA"

apt-get update
apt-get install -y python3-numpy python3-scipy rtl-sdr gpsd gpsd-clients
# Airspy tools are only needed with an Airspy receiver.
apt-get install -y airspy || echo "airspy tools not installed; only needed for an Airspy"

# The kernel's DVB-T driver claims RTL-SDR dongles unless told not to.
cat > /etc/modprobe.d/sfnprobe-rtlsdr.conf <<'CONF'
blacklist dvb_usb_rtl28xxu
CONF

# gpsd: keep the GPS running even when nothing is connected to it.
if [ -f /etc/default/gpsd ] && grep -q '^GPSD_OPTIONS=""' /etc/default/gpsd; then
    sed -i 's/^GPSD_OPTIONS=""/GPSD_OPTIONS="-n"/' /etc/default/gpsd
fi
systemctl enable gpsd.socket >/dev/null 2>&1 || true

install -d -o "$RUN_AS" -g "$RUN_AS" "$DATA" "$DATA/sessions" "$DATA/networks"

if [ ! -f /etc/default/sfnprobe ]; then
    cat > /etc/default/sfnprobe <<CONF
# Settings for the sfnprobe service. Edit, then: sudo systemctl restart sfnprobe
SFNPROBE_SOURCE=rtlsdr
SFNPROBE_GPS=gpsd
SFNPROBE_SESSIONS=$DATA/sessions
SFNPROBE_NETWORKS=$DATA/networks
SFNPROBE_PORT=80
CONF
fi

sed -e "s|@USER@|$RUN_AS|g" -e "s|@REPO@|$REPO|g" "$REPO/deploy/sfnprobe.service" \
    > /etc/systemd/system/sfnprobe.service
systemctl daemon-reload
systemctl enable sfnprobe.service

echo
echo "Done. Next:"
echo "  1. Reboot, so the driver change takes effect."
echo "  2. Run the self-check:  python3 -m sfnprobe check --source rtlsdr --channel 12B --gps gpsd --out $DATA/sessions"
echo "  3. Set up the hotspot:  sudo deploy/hotspot.sh <name> <password>"
echo "To record to an SSD, mount it and point SFNPROBE_SESSIONS in /etc/default/sfnprobe at it."
