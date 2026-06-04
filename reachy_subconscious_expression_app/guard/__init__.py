"""Guard mode — watchful patrol behaviour for the idle robot.

Everything in this package is gated behind Guard mode and must never change
default behaviour when guard mode is off. Modules here take the robot handle
and motor callables by INJECTION so they are unit-testable with fakes and
never open a second ReachyMini connection (the guardian/folded app owns the
ONE robot connection).
"""

from __future__ import annotations
