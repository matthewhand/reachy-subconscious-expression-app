"""Guardian-side supervisor for the opt-in voice process. IPC carries voice state only."""
import base64
import contextlib
import json
import math
import os
import socket
import subprocess
import sys
import threading
import time
import uuid

from ..core.ephemeral_paths import env_for
from ..wakewords.sensitivity import WakeSensitivitySchedule


# The separate worker owns wake capture, Haru and the private GPT-Live bridge.
# Keep their safety state, processing scope and audio settings together.
_WORKER_ENV = frozenset({
    "HOME", "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR",
    "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
    "ALSA_CONFIG_PATH", "ALSA_CARD", "PULSE_SERVER", "PULSE_SOURCE", "PULSE_SINK",
    "PULSE_COOKIE", "PIPEWIRE_REMOTE", "PIPEWIRE_RUNTIME_DIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS",
    "REACHY_ESTOP_PERSIST", "REACHY_ESTOP_LATCH_FILE", "REACHY_GUARDIAN_STATE_STALE_S",
    "REACHY_SLEEP_LOCK", "REACHY_SLEEP_LOCK_FILE", "REACHY_TIMED_SLEEP_FILE",
    "REACHY_PROCESSING_SCOPE", "REACHY_USER_SETTINGS_FILE",
    "REACHY_WAKE_AUDIO_DEVICE", "REACHY_VOICE_OUTPUT_DEVICE",
    "REACHY_TTS_NORMALIZE_FILE",
    "REACHY_WAKE_LOCKOUT_S", "REACHY_WAKE_LOWSENS_S",
    "REACHY_WAKE_RAMP_S", "REACHY_WAKE_MAX_THRESH_DELTA",
    "REACHY_AMBIENT_NOISE_SAMPLE_S", "REACHY_AMBIENT_NOISE_THRESHOLDS_FILE",
    "REACHY_AMBIENT_NOISE_THRESHOLDS",
    "REACHY_HARU_ENABLED", "REACHY_HARU_URL", "REACHY_HARU_CA_FILE",
    "REACHY_HARU_READY_TIMEOUT_S", "REACHY_HARU_ECHO_GATE", "REACHY_HARU_SETTINGS_FILE",
    "REACHY_GPT_LIVE_ENABLED", "REACHY_GPT_LIVE_FALLBACK_FROM",
    "REACHY_GPT_LIVE_ALLOW_CLOUD_FROM_HARU", "REACHY_GPT_LIVE_BRIDGE_URL",
    "REACHY_GPT_LIVE_TUNNEL_SOCKET",
}) | frozenset(env_for(name) for name in (
    "guardian_state", "voice_path", "conv_activity", "ambient_noise",
    "ambient_noise_history", "conv_alive",
))


def _worker_environment() -> dict[str, str]:
    source = os.environ.copy()
    environment = {name: value for name, value in source.items() if name in _WORKER_ENV}
    bridge_token = source.get("REACHY_GPT_LIVE_BRIDGE_TOKEN")
    if environment.get("REACHY_GPT_LIVE_ENABLED") == "1" and bridge_token:
        environment["REACHY_GPT_LIVE_BRIDGE_TOKEN"] = bridge_token
    return environment


class WorkerListener:
    def __init__(self, owner, models, on_detected, sensitivity=None, *, on_stop=None):
        self.owner = owner
        self.model_names = [models] if isinstance(models, str) else list(models)
        self.model_name = self.model_names[0]
        self.on_detected = on_detected
        self.on_stop = on_stop
        self.sensitivity_schedule = sensitivity or WakeSensitivitySchedule()
        self.sleep_at = self.sensitivity_schedule.sleep_start
        self.noise_tap = None
        self.frame_tap = None
        self.armed = bool(owner.wake_allowed())
        self.wanted = True

    def start(self):
        self.owner.attach(self)

    def stop(self, timeout=2):
        self.owner.detach(self)

    def pause(self):
        self.armed = False

    def resume(self):
        self.armed = bool(self.owner.wake_allowed())

    def is_armed(self):
        return self.armed and self.owner.connected and not self.owner.is_active()

    def models_wanted(self):
        return self.wanted

    def models_resident(self):
        return self.owner.resident

    def unload_models(self):
        self.wanted = False

    def load_models(self):
        self.wanted = True

    def on_sleep(self, now=None):
        self.sleep_at = time.monotonic() if now is None else now
        self.owner.wake_id = None
        self.sensitivity_schedule.engage(self.sleep_at)

    def on_wake(self):
        self.sleep_at = self.owner.sleep_at = None
        self.sensitivity_schedule.clear()

    def is_wake_locked(self, now=None):
        return self.sensitivity_schedule.is_locked(time.monotonic() if now is None else now)


class Announcement:
    def __init__(self, owner, path):
        self.owner = owner
        self.request = [uuid.uuid4().hex, os.path.abspath(path)]
        self.done = threading.Event()
        self.result = 1

    def poll(self):
        return self.result if self.done.is_set() else None

    def wait(self, timeout=None):
        if not self.done.wait(timeout):
            raise subprocess.TimeoutExpired("voice announcement", timeout)
        return self.result

    def kill(self):
        with self.owner._lock:
            if self.owner.clip is self:
                self.owner.finish_clip(False)


class VoiceProcess:
    owns_audio = True

    def __init__(self, command=None):
        self.command = command or [sys.executable, "-m", "reachy_subconscious_expression_app.conversation.voice_worker"]
        self.listener = None
        self.clip = None
        self.call = None
        self.connected = self.resident = False
        self.sleep_at = None
        self.wake_allowed = lambda: True
        self.wake_id = None
        self.call_wake_id = None
        self.pid = None
        self._lock = threading.RLock()
        self._thread = None
        self._channel = None
        self._quit = threading.Event()
        self._wake_busy = threading.Lock()

    def finish_clip(self, ok):
        if self.clip is not None:
            self.clip.result = 0 if ok else 1
            self.clip.done.set()
            self.clip = None

    def play_async(self, path):
        with self._lock:
            if not self.connected or self.call or self.clip:
                return None
            self.clip = Announcement(self, path)
            return self.clip

    def play_blocking(self, path):
        handle = self.play_async(path)
        if handle is None:
            return False
        try:
            return handle.wait(65) == 0
        except subprocess.TimeoutExpired:
            handle.kill()
            return False

    def listener_factory(self, models, on_detected, sensitivity=None, *, on_stop=None):
        return WorkerListener(self, models, on_detected, sensitivity, on_stop=on_stop)

    def attach(self, listener):
        with self._lock:
            self.listener = listener
            if self._thread is None:
                self._thread = threading.Thread(target=self._supervise, daemon=True, name="voice-supervisor")
                self._thread.start()

    def detach(self, listener):
        with self._lock:
            if self.listener is listener:
                self.listener = None
                self.call = None

    def start(self):
        with self._lock:
            if self.listener and not self.call:
                self.call = uuid.uuid4().hex
                self.call_wake_id, self.wake_id = self.wake_id, None

    def stop(self):
        with self._lock:
            self.call = None

    def is_active(self):
        with self._lock:
            return self.call is not None and self.connected

    def close(self):
        with self._lock:
            self._quit.set()
            if self._channel is not None:
                # Closing a socket in a different thread does not interrupt a
                # blocked recv. Wake the supervisor so it can reap the worker.
                with contextlib.suppress(OSError):
                    self._channel.shutdown(socket.SHUT_RDWR)
        if self._thread:
            self._thread.join(4)

    def _supervise(self):
        while not self._quit.is_set():
            if self.listener is None:
                self._quit.wait(.1)
                continue
            planned_restart = False
            try:
                planned_restart = self._run_child()
            except (OSError, ValueError, RuntimeError):
                pass
            finally:
                with self._lock:
                    if not planned_restart or self.listener is None or self._quit.is_set():
                        self.finish_clip(False)
                        self.call = self.call_wake_id = None
                    self.connected = self.resident = False
                    self.pid = self.wake_id = None
            self._quit.wait(.25)

    def _dispatch_detection(self, listener, event, *, stop_word=False):
        if self._quit.is_set() or not event or not listener.is_armed():
            return
        name, score = event
        if stop_word:
            from ..wakewords.registry import STOP_WORD_NAME
            if name != STOP_WORD_NAME or listener.on_stop is None:
                return
        elif name not in listener.model_names:
            return
        score = float(score)
        if not math.isfinite(score) or not 0 <= score <= 1:
            return
        if not self._wake_busy.acquire(blocking=False):
            return

        def deliver():
            try:
                if (not self._quit.is_set() and listener is self.listener
                        and listener.is_armed() and self.wake_allowed()):
                    if stop_word:
                        listener.on_stop(name, score)
                    else:
                        self.wake_id = name
                        listener.on_detected(name, score)
            finally:
                self._wake_busy.release()

        threading.Thread(target=deliver, daemon=True, name="guardian-wake-event").start()

    def _run_child(self) -> bool:
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with parent, child:
            proc = subprocess.Popen([*self.command, str(child.fileno())],
                                    env=_worker_environment(),
                                    pass_fds=(child.fileno(),), stdin=subprocess.DEVNULL)
            child.close()
            with self._lock:
                self._channel = parent
                self.pid = proc.pid
            try:
                parent.settimeout(20)
                while not self._quit.is_set():
                    with self._lock:
                        listener, call = self.listener, self.call
                        if listener is None:
                            break
                        request = dict(models=listener.model_names, armed=listener.armed,
                                       wanted=listener.wanted, sleep_at=listener.sleep_at, call=call,
                                       tap=listener.frame_tap is not None, wake_id=self.call_wake_id,
                                       clip=self.clip.request if self.clip else None)
                    parent.send(json.dumps(request).encode())
                    packet = parent.recv(65536)
                    if not packet:
                        break
                    reply = json.loads(packet)
                    parent.settimeout(2)
                    with self._lock:
                        if self._quit.is_set():
                            break
                        if reply.get("restart") is True:
                            if request["call"] is not None or request["clip"] is not None:
                                raise ValueError("voice worker retired with work assigned")
                            # This child received nothing it could have started. Any
                            # request accepted since the idle packet belongs to its successor.
                            self.connected = self.resident = False
                            return True
                        if self.listener is not listener:
                            continue
                        ack = reply.get("clip_done")
                        if self.clip and ack and ack[0] == self.clip.request[0]:
                            self.finish_clip(ack[1] is True)
                        self.connected = True
                        self.resident = reply.get("resident") is True
                        if call and reply.get("ended") == call and self.call == call:
                            self.call = None
                    self._dispatch_detection(listener, reply.get("stop_word"), stop_word=True)
                    self._dispatch_detection(listener, reply.get("wake"))
                    if listener.noise_tap and reply.get("rms") is not None:
                        listener.noise_tap(float(reply["rms"]))
                    tap = listener.frame_tap
                    if tap and request["tap"] and reply.get("pcm"):
                        tap(base64.b64decode(reply["pcm"], validate=True))
                    self._quit.wait(.025)
            finally:
                with self._lock:
                    self._channel = None
                    parent.close()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(.6)
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(1)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
        return False
