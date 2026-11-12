"""Issue #82 — pose imgsz + torch thread count readable at runtime."""

from __future__ import annotations

import os
import sys
import types

import pytest

from reachy_subconscious_expression_app.core import cpu_budget
from reachy_subconscious_expression_app.core import user_settings as us
from reachy_subconscious_expression_app.guard import pose


@pytest.fixture(autouse=True)
def _reset_budget():
    cpu_budget._reset_for_tests()
    yield
    cpu_budget._reset_for_tests()


def test_configured_imgsz_statue_default_is_256(monkeypatch):
    monkeypatch.delenv(pose.POSE_IMGSZ_ENV, raising=False)
    assert pose.configured_imgsz() == 256


def test_configured_imgsz_reads_user_settings_live():
    us.set_value("pose_imgsz", 256)
    assert pose.configured_imgsz() == 256
    us.set_value("pose_imgsz", 320)
    assert pose.configured_imgsz() == 320


def test_configured_imgsz_snaps_to_multiple_of_32():
    us.set_value("pose_imgsz", 200)
    assert pose.configured_imgsz() % 32 == 0
    assert 128 <= pose.configured_imgsz() <= 640


def test_torch_threads_statue_default_is_1(monkeypatch):
    monkeypatch.delenv(cpu_budget.TORCH_THREADS_ENV, raising=False)
    assert cpu_budget.torch_threads() == 1


def test_torch_threads_reads_user_settings_and_recaps(monkeypatch):
    seen = []
    fake = types.SimpleNamespace(set_num_threads=lambda n: seen.append(n))
    monkeypatch.setitem(sys.modules, "torch", fake)
    monkeypatch.delenv(cpu_budget.TORCH_THREADS_ENV, raising=False)
    us.set_value("torch_threads", 1)
    assert cpu_budget.cap_torch_threads() == 1
    us.set_value("torch_threads", 2)
    assert cpu_budget.torch_threads() == 2
    assert cpu_budget.cap_torch_threads() == 2
    assert seen == [1, 2]


def test_user_settings_reject_secret_keys_still():
    with pytest.raises(us.SettingError):
        us.set_value("openai_api_key", "sk-nope")
    assert "openai_api_key" not in us.ALLOWED
