"""Conscious-side in-process glue (M62).

Mirrors ``subconscious/`` on the other side of the desires queue. Houses the
pieces that let the conversation loop run *inside* our process, motor-free,
sharing the single ReachyMini with the subconscious:

  - ``movement_bridge`` — a MovementManager-shaped stub the conv app drives.
    Instead of commanding motors itself (the dual-owner conflict that forced
    the systemd containment), it translates conv expression calls into
    ``MotionDesire``s on our queue, so the subconscious — the single motor
    owner — animates them in its own primitive vocabulary.
  - ``conv_manager`` — drives the stock conversation ``run()`` in-process,
    motor-free, sharing our ReachyMini: swaps in the movement bridge + a no-op
    head wobbler and wraps the robot so conv's shutdown can't tear down the
    shared connection.
  - ``hook`` — an ``InProcessConsciousHook`` the guardian uses to start/stop
    that conv loop in a thread instead of ``systemctl``-ing the conv service.
"""
