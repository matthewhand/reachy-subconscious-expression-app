"""A silent child must be reaped without waiting for its startup timeout."""

import os
from pathlib import Path
import signal
import socket
import sys
import tempfile
import time
import unittest

from reachy_subconscious_expression_app.guardian.voice_process import VoiceProcess


class WorkerShutdownTest(unittest.TestCase):
    @unittest.skipUnless(hasattr(socket, "SOCK_SEQPACKET"), "voice worker uses SOCK_SEQPACKET")
    def test_close_reaps_worker_blocked_on_first_reply(self):
        script = """
import pathlib, socket, sys, time
with socket.socket(fileno=int(sys.argv[2])) as channel:
    assert channel.recv(32768)
    pathlib.Path(sys.argv[1]).touch()
    time.sleep(30)
"""
        with tempfile.TemporaryDirectory() as directory:
            contacted = Path(directory) / "received"
            worker = VoiceProcess([sys.executable, "-c", script, str(contacted)])
            listener = worker.listener_factory("okay_nabu", lambda *_: None)
            listener.start()
            try:
                timeout = time.monotonic() + 5
                while not contacted.exists() and time.monotonic() < timeout:
                    time.sleep(.02)
                self.assertTrue(contacted.exists(), "fixture child did not receive startup request")
                pid = worker.pid
                self.assertIsNotNone(pid)
                worker.close()
                self.assertFalse(worker._thread.is_alive())
                self.assertIsNone(worker.pid)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
            finally:
                if worker.pid is not None:
                    try:
                        os.kill(worker.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                worker.close()
