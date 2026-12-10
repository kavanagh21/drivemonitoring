# dab-sfn-probe

Field probe for DAB single-frequency networks: measures the relative timing and
level of each transmitter from raw IQ, using the TII codes. See `DESIGN.md` for
the plan and the method.

Only the offline analysis and a synthetic signal generator exist so far.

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

## Layout

- `sfnprobe/dab.py` mode I constants, phase reference symbol, TII codes
- `sfnprobe/synth.py` synthetic network with known delays
- `sfnprobe/iqfile.py` cu8 and cs16 files, resampling
- `sfnprobe/analyse.py` sync, impulse response, per-transmitter delay and level
- `tests/` recovery of known delays
