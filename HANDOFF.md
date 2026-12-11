# Handoff, 11 December 2026

Written at the point the work moves from a hardware-free session to a session
with the Raspberry Pi on the desk. Read this, then `DESIGN.md` for the method
and the detail. Delete or rewrite this file once it is out of date.

## What this is

A battery-powered Pi with an SDR and GPS, driven around a DAB single-frequency
network, that records raw IQ and works out each transmitter's timing relative
to the others, plus level and reception quality along the route. It is
controlled from a phone over the Pi's own Wi-Fi hotspot.

Owner: Dean Kavanagh. He runs a DAB multiplex with four transmitters, all with
TII enabled. The transmitters are **GatesAir**, not ODR-DabMod. He must be able
to use it on different networks with different TII codes.

## State of the build

Everything below exists, is on `main`, and passes its tests (46 tests, about
80 seconds). **None of it has run on a Pi or against a real receiver or GPS.**
Every result so far is from signals this project generated itself.

| Part | Where | State |
|---|---|---|
| Analysis: sync, impulse response, TII, per-transmitter delay and level, MER | `sfnprobe/analyse.py` | Done, simulation only |
| Recorder: segmented IQ, index, GPS log, live measurements, events | `sfnprobe/recorder.py`, `sources.py`, `gps.py` | Done, simulated receiver and GPS |
| Phone page: live view, map, networks, sessions, gain, preview | `sfnprobe/web.py`, `static/` | Done, simulated receiver and GPS |
| Stored map tiles | `sfnprobe/tiles.py` | Done; no tile source chosen |
| Offset solver | `sfnprobe/solver.py` | Done, simulated drives only |
| Simulated drives with a known answer | `sfnprobe/simulate.py` | Done |
| Self-check | `sfnprobe/check.py` | Done; receiver and GPS parts untested |
| Pi set-up | `deploy/` | Written, never run |
| FIC bit error rate, main-channel BER, audio | | Not started |

## Hardware

Arrived (11 December 2026):

- Raspberry Pi 4. OS to use: Raspberry Pi OS Lite, 64-bit, current (Trixie)
  release.
- USB SSD.
- USB GPS.
- A USB extension lead, meant for holding the receiver dongle away from the Pi.
- An Okzu C2020 power bank (believed to be 20,000 mAh; specification not found).

Not yet arrived, or not confirmed: the receiver (RTL-SDR first, an Airspy Mini
later), a magnetic-mount Band III whip with an SMB to SMA adapter, an FM
band-stop filter, SMA attenuators.

So the GPS and SSD steps below can be done now; the receiver steps cannot.

## What to do first, in this order

Each step isolates one unknown. `deploy/README.md` has the same list with
commands.

1. Run `sudo deploy/install.sh` on the Pi and fix whatever breaks. It has
   never been run.
2. With no receiver yet: set `SFNPROBE_SOURCE=synth` and `SFNPROBE_GPS=sim` in
   `/etc/default/sfnprobe`, start the service, and open the page from a phone.
3. Run `python3 -m sfnprobe check --source synth --gps none --out <sessions>`
   and note two numbers nobody has measured: how long one live measurement
   takes on a Pi 4, and how fast the storage writes.
4. Run the test suite on the Pi (`python3 -m pytest -q`). Expect it to be much
   slower than 80 seconds.
5. Set up the hotspot with `deploy/hotspot.sh` and confirm a phone can join and
   reach `http://10.42.0.1`.
6. GPS (here now): `cgps -s` with the puck at a window or outside, then the
   self-check with `--gps gpsd`. Then run the page with `SFNPROBE_SOURCE=synth`
   and `SFNPROBE_GPS=gpsd` and confirm the live view and map show the real
   position.
7. SSD (here now): find out how it is formatted. If it needs reformatting to
   ext4, that erases it, so ask Dean first. Mount it by UUID in `/etc/fstab`
   with `nofail`, point `SFNPROBE_SESSIONS` at a folder on it, and run the
   self-check to get its write speed. Try both a USB 3 and a USB 2 port, and
   see whether the hotspot stays usable with the drive on USB 3.
8. Power bank (here now): run the Pi from it and check `vcgencmd get_throttled`
   reports `0x0`; see whether its output drops when its charger is plugged in
   or removed.
9. When the receiver arrives: `rtl_test -t`, then the self-check with
   `--source rtlsdr --channel <block>`, then a 20-second recording from the
   command line, then the page.

## What is most likely to be wrong

- **The first on-air capture.** The analysis has only ever seen its own
  synthetic signals. Whether the GatesAir transmitters' TII matches what the
  code expects is unconfirmed. The analysis recognises the standard form and
  ODR-DabMod's old variant and reports which it saw.
- **The `rtl_sdr` and `airspy_rx` command lines** in `sfnprobe/sources.py`.
  Tested only against a stand-in program. Whether `airspy_rx` will write to
  standard output at all is unknown.
- **gpsd finding the GPS unaided**, and the gpsd client, which has only talked
  to a stand-in server.
- **Processing speed on the Pi 4.** A live measurement took 0.12 s on a
  desktop-class machine. If it nears one second on the Pi, measurements are
  skipped; recording is unaffected.
- **The clock.** A Pi has no battery clock. Without a network, sessions are
  named with the wrong date; true time is in every GPS fix. Setting the clock
  from GPS (chrony with gpsd) is not set up.
- **The hotspot on Trixie.** A phone may see it and fail to join; the hotspot
  script prints a workaround.
- **On-air accuracy.** Simulation recovers delays to tens of nanoseconds. Real
  reflections within about 1 us of the direct path will bias the result, and
  that case is untested.

## Decisions already made

- Work directly on `main`. A stale `recorder` branch exists on GitHub and can
  be deleted.
- Raw IQ is always kept; continuous recording is the default mode and bursts
  are an option. Dean has not explicitly confirmed continuous as his default.
- Transmitters in one network must have different sub IDs (combs). Any mix of
  main IDs (patterns) is fine.
- TII codes are discovered, not required in advance. A network definition adds
  names, positions and expected codes.
- The phone page uses the standard library only and fetches nothing from the
  internet except an optional live street map loaded by the phone itself.
- Stored map tiles must come from a source whose terms allow offline storage.
  OpenStreetMap's own tile server does not, and the code refuses it.
- British spelling. Site details in tests and screenshots are invented.

## Waiting on Dean

- Positions, main and sub IDs, and configured delay offsets of the four sites,
  for a real network definition.
- A choice of tile source, if he wants maps stored on the Pi.
- Optional: a few seconds of IQ written to a file by ODR-DabMod with TII on,
  as a check against an independent modulator before going on air.

## Not done, in rough order of value

1. Everything in "What to do first".
2. Setting the system clock from GPS.
3. FIC bit error rate (needs a Viterbi decoder, and a FIC encoder for the test
   signals; check tables against welle.io and ODR-DabMod, as was done for the
   phase reference table).
4. Using the site geometry to settle the 20.8 us TII ambiguity where the
   impulse response cannot.
5. Maps of timing residuals and of energy outside the guard interval.
6. Distance-triggered bursts; detecting lost samples from jumps in the DAB
   frame position.
7. Main-channel BER and audio, by replaying segments through welle-cli first.

## Working rules that were learned the hard way

- Run the whole test suite before every push, and do not push if anything
  fails. A push went out once with a failing test because the command chain
  did not stop on failure.
- A test stand-in for a receiver must deliver samples in real time. One that
  floods makes the recorder drop buffers, correctly.
- Count before you allocate: a request for map tiles over a huge area once
  exhausted memory before the limit was checked.
- Say plainly what has only been simulated. Do not quote on-air accuracy.
