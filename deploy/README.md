# Setting up the Pi

None of this has been run on a Pi. Treat every step as a first attempt, and
read the two scripts before running them.

## Before the hardware evening

1. Flash Raspberry Pi OS Lite (64-bit) and enable SSH.
2. Connect the Pi by Ethernet and clone this repository onto it.
3. Run `sudo deploy/install.sh`, then reboot.

The install script: installs numpy, scipy, the RTL-SDR tools and gpsd; stops
the kernel's TV driver from claiming the dongle; makes gpsd run without waiting
for a client; and installs a service that starts the phone page on boot. It
keeps data in `~/sfnprobe-data` unless `SFNPROBE_DATA` is set.

## First evening with the receiver and GPS

Work down this list. Each step isolates one unknown.

1. **Is the dongle seen?** `rtl_test -t`. If it reports no device, the TV
   driver may still be loaded (`lsmod | grep dvb`), or an RTL-SDR Blog V4
   needs a newer driver than the packaged one.
2. **Is the GPS seen?** `cgps -s`, with the puck outside or at a window.
   A first fix can take several minutes.
3. **Self-check:**
   `python3 -m sfnprobe check --source rtlsdr --channel 12B --gps gpsd --out ~/sfnprobe-data/sessions`
   This takes one second from the receiver and reports level, clipping and the
   TII codes it found, then checks GPS, disk speed, processing speed and clock.
4. **A short recording from the command line:**
   `python3 -m sfnprobe record --source rtlsdr --channel 12B --gps gpsd --seconds 20 --out ~/sfnprobe-data/sessions`
   Watch for `missing` staying at 0, then `python3 -m sfnprobe session <path>`.
5. **The phone page:** `sudo systemctl start sfnprobe`, then open
   `http://<the Pi's address>` from a computer on the same network. Use
   Preview to settle the gain before recording.
6. **The hotspot:** `sudo deploy/hotspot.sh <name> <password>`, join it from
   the phone, open `http://10.42.0.1`.

## Things most likely to need fixing

- The exact `rtl_sdr` and `airspy_rx` command lines in `sfnprobe/sources.py`.
- Whether `airspy_rx` will write samples to standard output at all.
- gpsd finding the GPS by itself. If not, set `DEVICES="/dev/ttyACM0"` in
  `/etc/default/gpsd`.
- Processing speed. If the self-check says a measurement takes close to a
  second, live measurements will be skipped; recording is unaffected.
- The clock. A Pi has no battery clock, so without a network it starts with
  the wrong date. Sessions are then named with the wrong date, but every GPS
  fix stores true time. Setting the system clock from GPS (chrony with gpsd)
  is not set up by the install script.

## Recording to an SSD

Mount the SSD, then set `SFNPROBE_SESSIONS` in `/etc/default/sfnprobe` to a
folder on it and `sudo systemctl restart sfnprobe`. On a Pi 4, a USB 3 drive
can disturb the 2.4 GHz hotspot; if it does, use a USB 2 port.
