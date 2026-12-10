# DAB SFN field probe: design

Status: planning. The analysis core exists and is tested against synthetic
signals only. Nothing has run on a receiver yet.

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

## Session layout (proposed)

```
sessions/2026-12-14T093012Z/
  session.json        receiver, sample rate, format, frequency, gain, antenna, software version
  iq/000000.cu8 ...   one-minute segments, raw receiver samples
  index.jsonl         sample number <-> monotonic time, one line per buffer
  gps.jsonl           raw gpsd reports with monotonic time
  metrics.jsonl       one analysis result per second
  events.jsonl        user markers, dropped-sample warnings, mode changes
```

## Recorder service

- Receiver thread fills a ring buffer; a writer thread drains it to disk.
  Nothing else is allowed to block the receiver thread.
- Dropped samples are detected from the sample count against wall-clock time
  and from jumps in the DAB frame position, and logged as events.
- Segment files are closed and synced each minute so a power cut loses little.
- Starts on boot as a systemd service. Refuses to start a session without
  enough free disk.
- Modes: drive (continuous), burst, parked (a labelled static capture).
- Developed against the file and synthetic sources and `gpsfake` before any
  hardware is attached.

## Phone page

Start and stop, mode, site note, marker button. Live: GPS fix and speed, level,
clipping, transmitters seen with delay and level, impulse response plot, free
disk, dropped-sample count.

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

## Offset solver (not written)

Each position gives measured delay differences between transmitter pairs. The
expected difference from geometry is known from the GPS fix and a table of
transmitter sites. Residuals from many positions are solved together for one
offset per transmitter, with a robust fit so reflections drop out. The geometry
also settles the 20.8 us ambiguity where the impulse response cannot.

Needs a site table: latitude, longitude, antenna height, TII comb and pattern,
configured delay offset.

## Later analysis

- Maps: level per transmitter, delay spread, share of energy outside the guard
  interval, strongest transmitter.
- MER from the differential constellation. An RTL-SDR's own noise limits this
  to roughly 25 to 30 dB, so it describes reception, not transmitter compliance.
- FIC pseudo-BER (decode, re-encode, compare) and FIB CRC failure rate.
- Main-channel BER and audio by replaying segments through welle-cli first; a
  decoder of our own only if that proves insufficient.

## Build order

1. Analysis core and synthetic signals. **Done, simulation only.**
2. Recorder service.
3. Phone page.
4. Offset solver and maps.
5. MER and FIC BER; main-channel BER and audio.
6. Airspy support in the recorder (the analysis already accepts 3 MS/s, 12-bit).

## Validation status

- Phase reference table checked carrier by carrier against welle.io's copy.
- TII carrier layout and pattern table taken from EN 300 401 clause 14.8 and
  compared with ODR-DabMod's implementation.
- 30 random four-transmitter networks (8-bit samples, one-second bursts, SNR 18
  to 32 dB, levels down to 18 dB below the strongest): every transmitter found,
  no false codes, delay error 7 ns RMS and 30 ns at worst.
- Two transmitters arriving 0.05 us apart at equal power are separated.

All of that is against signals this project generated itself, with one path per
transmitter and an ideal receiver. It shows the method and the arithmetic are
right. It does not show performance on air. Real figures will be worse because
of reflections closer than about 1 us to the direct path, receiver phase noise
and movement.

**Next check that needs no receiver:** a few seconds of IQ written to a file by
ODR-DabMod with TII on. That tests against an independent modulator.

## Open questions

- Are the four transmitters on the new or the old TII variant, and which
  pattern and combs do they use?
- Is the default continuous recording, or bursts?
- One ensemble on one frequency for the first version?
- Where the repository lives.
