"""REQ #221: the conv loop spends ~25% of its busy time downmixing remote
Pipecat frames with float numpy (mean/rint/clip). Behind
REACHY_PIPECAT_FAST_DOWNMIX=1 packed int16 stereo uses integer math."""
from types import SimpleNamespace

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import pipecat_client as pc


class _Frame:
    def __init__(self, arr, channels, planar=False, samples=960):
        self._arr = arr
        self.layout = SimpleNamespace(channels=[0] * channels,
                                      name="stereo" if channels == 2 else "mono")
        self.format = SimpleNamespace(is_planar=planar)
        self.samples = samples
        self.sample_rate = 48000

    def to_ndarray(self):
        return self._arr


def _packed(left, right):
    out = np.empty(left.size * 2, dtype=np.int16)
    out[0::2], out[1::2] = left, right
    return out.reshape(1, -1)


@pytest.fixture
def spy(monkeypatch):
    calls = []
    real = pc._fast_downmix_s16

    def wrapped(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(pc, "_fast_downmix_s16", wrapped)
    return calls


def test_flag_is_off_by_default(monkeypatch, spy):
    monkeypatch.delenv(pc.FAST_DOWNMIX_ENV, raising=False)
    rng = np.random.default_rng(1)
    l, r = (rng.integers(-32768, 32767, 960).astype(np.int16) for _ in range(2))
    pc.remote_frame_to_mono_s16(_Frame(_packed(l, r), 2))
    assert spy == []


def test_flag_on_matches_reference_within_one_lsb(monkeypatch, spy):
    rng = np.random.default_rng(2)
    l, r = (rng.integers(-32768, 32767, 960).astype(np.int16) for _ in range(2))
    frame = _Frame(_packed(l, r), 2)
    monkeypatch.delenv(pc.FAST_DOWNMIX_ENV, raising=False)
    ref = pc.remote_frame_to_mono_s16(frame)
    monkeypatch.setenv(pc.FAST_DOWNMIX_ENV, "1")
    fast = pc.remote_frame_to_mono_s16(frame)
    assert spy == [1]
    assert fast.dtype == np.int16 and fast.shape == (960,)
    assert int(np.max(np.abs(fast.astype(np.int32) - ref))) <= 1


def test_flag_on_full_scale_does_not_wrap(monkeypatch):
    monkeypatch.setenv(pc.FAST_DOWNMIX_ENV, "1")
    lo = np.full(960, -32768, dtype=np.int16)
    hi = np.full(960, 32767, dtype=np.int16)
    assert (pc.remote_frame_to_mono_s16(_Frame(_packed(lo, lo), 2)) == -32768).all()
    assert (pc.remote_frame_to_mono_s16(_Frame(_packed(hi, hi), 2)) == 32767).all()


def test_flag_on_leaves_float_and_planar_on_the_reference_path(monkeypatch):
    monkeypatch.setenv(pc.FAST_DOWNMIX_ENV, "1")
    left = np.arange(960, dtype=np.int16)
    planar = pc.remote_frame_to_mono_s16(
        _Frame(np.stack([left, left * 0]), 2, planar=True))
    assert planar.shape == (960,)
    np.testing.assert_allclose(planar, left // 2, atol=1)
    fl = np.full((1, 1920), 0.5, dtype=np.float32)
    out = pc.remote_frame_to_mono_s16(_Frame(fl, 2))
    assert out.shape == (960,) and int(out[0]) == 16384 - 1 or int(out[0]) == 16383
