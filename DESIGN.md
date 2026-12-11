# DAB SFN field probe: design

Status: the analysis core, the recorder and the phone page exist and are tested against
synthetic signals and a simulated GPS only. Nothing has run on a receiver yet.

## Purpose

A battery-powered Raspberry Pi with an SDR and GPS that is driven around a
four-transmitter DAB single-frequency network and records enough to work out,
afterwards:

- the timing error of each transmitter relative to the others;
- the level of each transmitter at each position;
- reception quality (delay spread, energy outside the guard interval, MER, BER);
- anything else that can be computed from raw IQ, including audio playback.

It measures relative timing between transmitters. It does not measure absolute
timing against GPS, which would need a receiver with timestamped samples.

## Hardware

- Raspberry Pi 4 (4 GB), USB SSD, power bank.
- Receiver: RTL-SDR first (2.048 MS/s, 8-bit), Airspy Mini later (3 MS/s, 12-bit).
- GPS: USB puck (VK-162 class) through gpsd.
- Antenna: magnetic-mount Band III whip, passive. FM band-stop filter and SMA
  attenuators for work close to a mast.
- Control and preview from a phone over the Pi's own Wi-Fi hotspot.

## Principles

1. **Record continuously, decide later.** Raw IQ is kept so that analysis can be
   rerun as it improves. RTL-SDR is about 15 GB per hour, Airspy Mini about 43 GB.
   Burst mode (N seconds every M seconds or every X metres) is an option, not
   the default, because main-channel BER and audio need an unbroken stream.
2. **Two tiers per session.** Raw IQ segments, plus a small metrics log written
   about once a second (level, clipping, transmitters and delays, position).
   The metrics log drives the phone display and gives a quick map on its own.
3. **Everything is indexed by sample number.** GPS fixes and USB buffer arrivals
   are logged against the same monotonic clock, so any sample can be placed on
   the map to within tens of milliseconds.
4. **One receiver interface.** RTL-SDR, Airspy, file replay and the synthetic
   generator all look the same to the rest of the code. Analysis always runs at
   2.048 MS/s; other rates are resampled on load, and the raw file keeps the
   receiver's native rate.
5. **Fixed manual gain**, recorded in the session metadata, so levels are
   comparable along a drive.

## TII codes and network definitions

A TII code is two numbers: the pattern (main identifier, 0 to 69) and the comb
(sub identifier, 0 to 23). ODR-DabMod calls them `pattern` and `comb`; most
transmitter equipment and receivers call them main ID and sub ID. Network
files accept either pair of names.

The network this is being built for uses GatesAir transmitters, not ODR-DabMod.

Codes do not need to be known in advance. Every capture is searched for all
24 combs and 70 patterns, and whatever is found is reported.

A network definition (`sfnprobe/network.py`, a JSON file) is optional and adds:

- names, so results read "Site A" and unlisted codes stand out;
- positions and configured offsets, which the offset solver needs;
- a list of expected codes, which are then found at lower signal levels.

Several definitions can be kept and one chosen per session. A copy is stored
in the session, and because the raw IQ is kept, a session can be reprocessed
later against a corrected definition.

Restriction: transmitters in one network must have different combs. Any mix
of patterns works. Two transmitters on the same comb cannot be separated yet.

## Session layout

```
sessions/2026-12-14T093012Z/
  session.json        receiver, network definition, mode, note, start and end, counts
  iq/000000.cu8 ...   raw receiver samples, one-minute segments (.cs16 for Airspy)
  index.jsonl         per stored buffer: stream sample number, clock, file, offset
  gps.jsonl           every fix with the same monotonic clock
  metrics.jsonl       one analysis result per second
  events.jsonl        markers, missing samples, overruns, disk warnings
```

Sample numbers count every sample delivered since the session started, stored
or not, so burst recordings keep their place in time. `sfnprobe/session.py`
reads a session back and gives the position for any sample.

## Recorder service

Implemented in `sfnprobe/recorder.py`, with sources in `sfnprobe/sources.py`
and positions in `sfnprobe/gps.py`.

- A reader thread takes buffers from the receiver and passes them on; a writer
  thread stores them; a metrics thread analyses the latest 0.6 s once a second
  and skips a turn if it is still busy. Nothing blocks the reader.
- Missing samples are detected from the sample count against the clock, using
  the smallest shortfall over a second so that a late buffer is not mistaken
  for a lost one. Detection from jumps in the DAB frame position is not done yet.
- Segments are synced to disk when closed. Refuses to start without free disk
  and stops itself when space runs low.
- Modes: drive (continuous), burst (N seconds in every M), parked. Parked is
  only a label so far.
- Sources: synthetic, file replay, RTL-SDR through `rtl_sdr`, Airspy through
  `airspy_rx`. The last two are untested.
- Positions: gpsd client (tested against a stand-in server only) and a
  simulated drive.
- Not done: systemd unit, start on boot, distance-triggered bursts.

## Phone page

Implemented in `sfnprobe/web.py` and `sfnprobe/static/index.html`. Standard
library only, one self-contained page with nothing fetched from the internet,
so it works on the Pi's own hotspot. No login.

- **Live:** recorded time, disk free and hours remaining, GPS fix and speed,
  level, SNR, clipping warning, transmitters with delay and level, impulse
  response plot with the guard interval marked, faults.
- **Session controls:** network, mode, gain, burst timing, note, antenna,
  start, stop, markers. Preview runs the receiver and the measurements without
  writing anything, for checking signal and gain before a drive.
- **Networks:** create, edit and delete network definitions, with the checks
  described above. Fields are labelled main ID and sub ID.
- **Sessions:** list of what has been recorded.

- **Map:** the track of the current or any stored session, coloured by signal
  level, SNR, number of transmitters seen, or the level of one chosen site;
  transmitter sites, markers and the current position; tap a point for its
  measurements. Uses Leaflet, served from the probe itself.
- **Gain** can be changed during a preview or a recording. The receiver tools
  take gain on the command line, so the tool is restarted: there is a short
  gap, a `gain_changed` event is logged, and every measurement carries the
  gain in force. Levels either side of a change are not comparable.
- **Remembered choices:** the network, mode, gain, burst timing and antenna
  used last are stored on the probe and pre-selected next time.

- **Sessions:** solve timing, download the measurements (a zip with a CSV,
  the GPS track and the logs, without the raw samples), or delete a session.

### Map background

Three layers, in this order of preference:

1. Tiles stored on the probe (`sfnprobe/tiles.py`), fetched in advance over a
   wired connection for a chosen network plus a margin, or for the area on
   screen. Capped at 20,000 tiles per download.
2. A live street map loaded by the phone itself, if it has mobile data while
   joined to the hotspot.
3. A plain background. Track, sites and measurements are always drawn.

The source for stored tiles is a setting, and must be one whose terms allow
offline storage. OpenStreetMap's own tile server prohibits fetching tiles
that nobody is actively viewing, so downloads from it are refused. No source
has been chosen or tested yet; the download has only been run against a
stand-in.

## How timing is measured

Implemented in `sfnprobe/analyse.py`.

1. Frame sync from the null symbol; frequency offset from the cyclic prefix,
   with a search over whole carriers.
2. **Impulse response** from the phase reference symbol. Unambiguous over 1 ms,
   but it cannot say which transmitter made which peak, and two transmitters
   closer than about 1 us merge into one peak or cancel.
3. **Per-transmitter delay from TII.** In the null symbol each transmitter sends
   only its own 32 TII carriers. Their phase slope across the band gives that
   transmitter's delay, and their amplitude gives its level, free of the others.
   This still works when two transmitters arrive together.
4. The TII delay is ambiguous in steps of Tu/48 (20.8 us), because the carriers
   of one code are 48 apart. The right step is chosen by testing each candidate
   against the impulse response, strongest transmitter first, removing each one
   once placed. If the impulse response does not show the transmitter, the TII
   profile's own preference is kept and the result is flagged.
5. Delays are reported relative to the strongest transmitter, per frame, then
   the median over frames is taken. The receiver clock and FFT window cancel.

Things found while building it:

- Patterns 20 (0101 0101) and 49 (1010 1010) have carriers 96 apart, so their
  ambiguity is 10.4 us. Handled, but those two patterns are best avoided.
- ODR-DabMod has an `old_variant` TII option with a different phase on the
  second carrier of each pair. Both forms are recognised automatically.
- welle.io also estimates a TII delay, but only in whole samples (0.49 us).

## Offset solver

Implemented in `sfnprobe/solver.py`.

At a position, each transmitter's arrival time is its emission offset plus its
distance divided by the speed of light. Arrival times are measured relative to
one transmitter at that position, and the difference in distance is known from
the GPS fix and the site positions, so each position yields differences between
emission offsets. All positions are solved together for one offset per
transmitter, relative to a reference site.

- Distances use WGS84 coordinates. Heights are above local ground and terrain
  is ignored, which matters by nanoseconds except right beside a mast.
- Positions are interpolated between GPS fixes to the middle of each analysed
  window, not taken from the last fix.
- The fit is robust (per-pair medians to start, then Tukey biweight), so
  reflections and wrongly settled 20.8 us ambiguities are set aside, and counted.
- Reports, per site: offset, the offset the network definition intends, the
  difference, how many measurements were used and rejected, and their spread.
- The reference is the first site listed in the network that was measured,
  unless another is named. Only differences between sites are measurable, so
  the results cannot say which site of a pair is the one that is wrong.
- `python -m sfnprobe simulate` writes a simulated drive with chosen true
  offsets as an ordinary session, for exercising the map, the Sessions tab
  and the solver from samples to answer.
- Flags sites never measured alongside the others, codes received that are not
  in the network, and results from too few positions.
- Input is either the live measurements (fast) or a fresh analysis of the
  stored samples (`--reprocess`: longer windows, closer spacing, and a
  corrected network definition can be applied).
- Available as `python -m sfnprobe solve` and by tapping a session on the
  Sessions tab, where a different saved network can be chosen to solve against.

The quoted statistical error is small and misleading on its own. It does not
include errors in site positions, or reflections that bias every measurement
of a site the same way. A site position wrong by 30 m shifts results by up to
0.1 us.

Not done: maps of timing residuals, delay spread and energy outside the guard
interval; using the geometry to settle the 20.8 us ambiguity where the impulse
response could not.

## Later analysis

- Maps: level per transmitter, delay spread, share of energy outside the guard
  interval, strongest transmitter.
- **MER: done.** Measured on the phase change between symbols, with each
  symbol window placed just before the earliest significant arrival, so
  transmitters inside the guard interval do no harm and those outside it show
  up as a lower figure. In plain noise it reads about 1.7 dB under the SNR
  figure. Carriers count in proportion to their strength, so it will not match
  a test set that weights all carriers equally. An RTL-SDR's own noise limits
  it to roughly 25 to 30 dB, so it describes reception, not transmitter
  compliance. Shown live, on the map and in the export.
- FIC pseudo-BER (decode, re-encode, compare) and FIB CRC failure rate.
- Main-channel BER and audio by replaying segments through welle-cli first; a
  decoder of our own only if that proves insufficient.

## Setting up the Pi

`deploy/` holds an install script, a systemd unit that starts the phone page
on boot, a hotspot script and a first-evening checklist. None of it has been
run on a Pi. `python -m sfnprobe check` tests a set-up probe: it takes a
second from the receiver and reports level, clipping and TII codes, then checks
GPS, disk speed, processing speed and the clock.

The RTL-SDR source and the self-check are tested against a stand-in program
named `rtl_sdr` that plays a generated capture, including the restart on a gain
change. That covers this project's side of the conversation with the tool,
not the tool itself.

## Build order

1. Analysis core and synthetic signals. **Done, simulation only.**
2. Recorder service. **Done, simulated receiver and GPS only.**
3. Phone page. **Done, simulated receiver and GPS only.**
4. Offset solver and maps. **Solver and level maps done, simulation only.** Residual, delay-spread and guard-interval maps not done.
5. MER and FIC BER; main-channel BER and audio. **MER done, simulation only.** BER not started.
6. Airspy support in the recorder (the analysis already accepts 3 MS/s, 12-bit).

## Validation status

- Phase reference table checked carrier by carrier against welle.io's copy.
- TII carrier layout and pattern table taken from EN 300 401 clause 14.8 and
  compared with ODR-DabMod's implementation.
- 30 random four-transmitter networks (8-bit samples, one-second bursts, SNR 18
  to 32 dB, levels down to 18 dB below the strongest): every transmitter found,
  no false codes, delay error 7 ns RMS and 30 ns at worst.
- Two transmitters arriving 0.05 us apart at equal power are separated.

- Recorder: simulated sessions in drive and burst modes, 8-bit and 12-bit,
  with segment rotation, replay of a recorded file, and position lookup.
  A live analysis of 0.6 s took 0.1 s on a desktop-class machine; the Pi 4
  figure is unknown.

- Whole chain: a 70-stop simulated drive with offsets of +3.2, -1.5 and +12.0 us
  put in was solved as +3.21, -1.50 and +12.01 us from the generated samples.
- Offset solver: simulated drives of about 500 positions with 5% reflections
  and 3% ambiguity slips recover four sites' offsets to within 0.03 us; with
  40% reflections, within 0.04 us. End to end from generated IQ at six stops
  with true geometry: within 0.1 us.

All of that is against signals this project generated itself, with one path per
transmitter and an ideal receiver. It shows the method and the arithmetic are
right. It does not show performance on air. Real figures will be worse because
of reflections closer than about 1 us to the direct path, receiver phase noise
and movement.

**Next check that needs no receiver:** a few seconds of IQ written to a file by
ODR-DabMod with TII on, run offline purely as a test signal generator. That
tests the analysis against an independent modulator. It says nothing about the
GatesAir transmitters; only an on-air capture does that.

## Open questions

- Do the GatesAir transmitters send TII exactly as the standard describes?
  Expected, but unconfirmed until the first on-air capture. The analysis
  recognises both known forms and reports which it saw.
- Is the default continuous recording, or bursts?
- One ensemble on one frequency for the first version?
- Where the repository lives.
