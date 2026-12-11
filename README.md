# dab-sfn-probe

Field probe for DAB single-frequency networks: measures the relative timing and
level of each transmitter from raw IQ, using the TII codes. See `DESIGN.md` for
the plan and the method.

The offline analysis, a synthetic signal generator, the recorder and the phone page exist so far.
Nothing has been run on a receiver.

## Try it

```
pip install numpy scipy pytest
python -m pytest -q

# four transmitters: comb, pattern, delay in us, level in dB
python -m sfnprobe synth test.cu8 --tx 1,11,0,0 --tx 2,11,23.4,-5 --tx 3,11,0.2,-3 --tx 4,11,187.3,-15
python -m sfnprobe analyse test.cu8
```

A capture from a receiver:

```
rtl_sdr -f 225648000 -s 2048000 -g 20 -n 8192000 capture.cu8      # 4 s, block 12B
python -m sfnprobe analyse capture.cu8

airspy_rx -f 225.648 -a 3000000 -t 2 -n 12000000 -r capture.cs16  # 4 s, 16-bit IQ
python -m sfnprobe analyse capture.cs16 --format cs16 --fs 3000000
```

The receiver command lines above are untested.

Record a simulated session, then summarise it:

```
python -m sfnprobe network mux.json          # check a network definition
python -m sfnprobe record --source synth --network mux.json --gps sim --seconds 10
python -m sfnprobe session sessions/<name>
python -m sfnprobe solve sessions/<name> --reprocess   # transmitter timing offsets
```

On the Pi (untested): `python -m sfnprobe record --source rtlsdr --network mux.json --gps gpsd`

The phone page, against a simulated receiver:

```
python -m sfnprobe serve --source synth --gps sim      # then open http://localhost:8080
```

On the Pi (untested): `python -m sfnprobe serve --source rtlsdr --gps gpsd`, then join the
Pi's hotspot and open `http://10.42.0.1:8080` (the usual address of a NetworkManager hotspot).

## Layout

- `sfnprobe/dab.py` mode I constants, phase reference symbol, TII codes
- `sfnprobe/synth.py` synthetic network with known delays
- `sfnprobe/iqfile.py` cu8 and cs16 files, resampling
- `sfnprobe/analyse.py` sync, impulse response, per-transmitter delay and level
- `sfnprobe/network.py` network definitions and the Band III channel table
- `sfnprobe/sources.py` synthetic, file, RTL-SDR and Airspy sources
- `sfnprobe/gps.py` gpsd client and simulated drive
- `sfnprobe/recorder.py` session recording with live metrics
- `sfnprobe/session.py` reading a session back
- `sfnprobe/web.py`, `sfnprobe/static/` the phone page (Leaflet is vendored under `static/vendor`)
- `sfnprobe/tiles.py` map tiles stored on the probe
- `sfnprobe/solver.py` transmitter timing offsets from a whole drive
- `sfnprobe/simulate.py` simulated drives with a known answer
- `sfnprobe/check.py` self-check for a newly set-up probe
- `deploy/` Pi install script, service, hotspot script and first-evening checklist (all untested)
- `tests/` recovery of known delays; simulated recording sessions
