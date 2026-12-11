"""Generate signals with known transmitter delays and check they are recovered."""
import numpy as np
import pytest

from sfnprobe import dab, iqfile
from sfnprobe.analyse import analyse
from sfnprobe.synth import Tx, synth

# Four transmitters sharing a pattern (main id) with different combs (sub id).
# The third arrives 0.2 us after the first, far closer than the impulse
# response can separate, and the fourth is weak and outside the guard interval.
NETWORK = [
    Tx(comb=1, pattern=11, delay_us=0.0, gain_db=0.0),
    Tx(comb=2, pattern=11, delay_us=23.40, gain_db=-5.0),
    Tx(comb=3, pattern=11, delay_us=0.20, gain_db=-3.0),
    Tx(comb=4, pattern=11, delay_us=287.30, gain_db=-20.0),
]


def _check(result, network, tol_us):
    assert result["ok"]
    got = {(t["comb"], t["pattern"]): t for t in result["transmitters"]}
    assert set(got) == {(t.comb, t.pattern) for t in network}
    ref = max(network, key=lambda t: t.gain_db)
    for t in network:
        g = got[(t.comb, t.pattern)]
        assert g["variant"] == t.variant
        assert abs(g["delay_us"] - (t.delay_us - ref.delay_us)) < tol_us
        assert abs(g["rel_db"] - (t.gain_db - ref.gain_db)) < 1.0


def test_phase_reference_has_flat_spectrum_and_unit_power():
    t = dab.prs_time()
    assert abs(np.mean(np.abs(t) ** 2) - 1) < 1e-9
    assert len(dab.TII_PATTERNS) == 70
    assert dab.TII_PATTERNS[0] == (0, 0, 0, 0, 1, 1, 1, 1)
    assert dab.TII_PATTERNS[11] == (0, 0, 1, 1, 0, 1, 1, 0)


def test_rtlsdr_like_capture():
    x = synth(NETWORK, nframes=12, snr_db=28, rx_cfo_hz=173.0)
    raw = iqfile.to_cu8(x)
    y, clipped = iqfile.from_cu8(raw)
    r = analyse(y, clipped)
    _check(r, NETWORK, tol_us=0.1)
    assert abs(r["cfo_hz"] - 173.0) < 5


def test_airspy_like_capture():
    x = synth(NETWORK, nframes=12, snr_db=28, rx_cfo_hz=-1260.0)
    raw = iqfile.to_cs16(iqfile.resample(x, dab.FS, 3_000_000), bits=12)
    y, clipped = iqfile.from_cs16(raw, bits=12)
    r = analyse(iqfile.resample(y, 3_000_000, dab.FS), clipped)
    _check(r, NETWORK, tol_us=0.1)
    assert abs(r["cfo_hz"] + 1260.0) < 5


def test_old_tii_variant_is_recognised():
    net = [Tx(comb=5, pattern=20, variant="old"),
           Tx(comb=9, pattern=20, delay_us=41.7, gain_db=-8, variant="old")]
    r = analyse(synth(net, nframes=8, snr_db=25))
    _check(r, net, tol_us=0.1)


@pytest.mark.parametrize("seed", [2, 3, 4, 5, 6])
def test_one_second_burst_in_poor_signal(seed):
    net = NETWORK[:3] + [Tx(comb=4, pattern=11, delay_us=287.30, gain_db=-15.0)]
    x = synth(net, nframes=11, snr_db=18, seed=seed, start=120_000)
    y, clipped = iqfile.from_cu8(iqfile.to_cu8(x))
    _check(analyse(y, clipped), net, tol_us=0.25)


def test_patterns_with_finer_ambiguity():
    assert dab.tii_ambiguity(0) == dab.NFFT / 48
    assert dab.tii_ambiguity(20) == dab.NFFT / 96


def test_echo_does_not_move_the_direct_path():
    net = [Tx(comb=1, pattern=3, echoes=[(6.0, -9.0)]),
           Tx(comb=7, pattern=3, delay_us=-12.5, gain_db=-2.0)]
    r = analyse(synth(net, nframes=10, snr_db=25))
    _check(r, net, tol_us=0.25)


@pytest.mark.parametrize("snr", [30, 20, 12])
def test_mer_tracks_noise(snr):
    """In plain noise, differential MER sits about 1.7 dB under the wideband SNR."""
    one = analyse(synth([Tx(1, 11)], nframes=6, snr_db=snr))
    sfn = analyse(synth(NETWORK[:3], nframes=6, snr_db=snr))
    assert abs(one["mer_db"] - (snr - 1.7)) < 0.7
    # with several transmitters some carriers are stronger than others, and the
    # figure leans towards the strong ones, so it reads a little higher
    assert snr - 2.5 < sfn["mer_db"] < snr + 2.5


def test_mer_shows_a_transmitter_outside_the_guard_interval():
    def mer(delay_us):
        return analyse(synth([Tx(1, 11), Tx(2, 11, delay_us, -3.0)], nframes=6, snr_db=35))["mer_db"]
    assert mer(100.0) > 30 and mer(200.0) > 30            # inside the 246 us guard interval: harmless
    assert mer(300.0) < 20 and mer(450.0) < 12            # outside it: interference
    assert analyse(synth([Tx(1, 11), Tx(2, 11, -200.0, -3.0)], nframes=6, snr_db=35))["mer_db"] > 30
