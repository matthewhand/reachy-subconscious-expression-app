"""#201: the guardian starts the import warm-up once, at boot."""

from reachy_subconscious_expression_app.core import warm_imports
from tests.unit.guardian.test_unlocked_boot_59 import _boot
from tests.unit.guardian.test_unlocked_boot_59 import _no_quiet_window  # noqa: F401
from tests.unit.guardian.test_sleep_lock import env  # noqa: F401


def test_guardian_boot_starts_import_warmup(env, monkeypatch):  # noqa: F811
    calls = []
    monkeypatch.setattr(warm_imports, "boot_warmup",
                        lambda *a, **k: calls.append(1))
    _boot(env, monkeypatch, "statue", "disabled")
    assert calls == [1]
