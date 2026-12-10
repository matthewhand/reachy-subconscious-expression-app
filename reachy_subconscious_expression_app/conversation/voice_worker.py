"""Private voice subprocess. Its only control endpoint is an inherited socketpair."""
import asyncio
import base64
import contextlib
import fcntl
import json
import os
from pathlib import Path
import socket
import sys
import time


class Worker:
    def __init__(self, ports, restart_file):
        self.restart_file = restart_file
        self.ports = ports
        self.listener = self.task = self.call_id = self.ended = None
        self.models = self.wake = self.stop_word = self.rms = self.sleep_at = None
        self.clip_id = self.clip_task = self.clip_done = None
        self.tap = False
        self.tap_pcm = bytearray()
        self.audio = asyncio.Queue(maxsize=8)
        self.loop = asyncio.get_running_loop()

    def _mic_block(self, samples):
        if self.tap:
            self.tap_pcm.extend(samples)
            del self.tap_pcm[:-16384]
        if self.call_id:
            if self.audio.full():
                self.audio.get_nowait()
            self.audio.put_nowait(samples)

    async def stop_call(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
        self.task = self.call_id = None
        while not self.audio.empty():
            self.audio.get_nowait()

    def release_input(self):
        if self.listener:
            thread = getattr(self.listener, "_thread", None)
            self.listener.stop()
            if thread and thread.is_alive():
                raise RuntimeError("audio input did not release")
            self.listener = None
        self.wake = self.stop_word = self.rms = None
        self.tap_pcm.clear()

    def set_wake(self, name, score):
        self.wake = [name, score]

    def set_stop_word(self, name, score):
        from ..wakewords.registry import STOP_WORD_NAME

        if name == STOP_WORD_NAME and 0 <= score <= 1:
            # Capture the generation before hopping off the detector thread.
            event = (self.call_id, [name, score])
            self.loop.call_soon_threadsafe(self._record_stop_word, event)

    def _record_stop_word(self, event):
        if event[0] == self.call_id:
            self.stop_word = event

    async def run_call(self, call, wake_id):
        try:
            await self.ports.converse(self.audio, wake_id)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("voice call ended")
        finally:
            self.ended = call

    async def update_clip(self, request, call):
        wanted = request[0] if request else None
        if self.clip_task is not None and (self.clip_task.done() or call or self.clip_id != wanted):
            self.clip_task.cancel()
            result, = await asyncio.gather(self.clip_task, return_exceptions=True)
            self.clip_done = [self.clip_id, result is True]
            self.clip_task = None
        if request and self.clip_task is None and (not self.clip_done or self.clip_done[0] != wanted):
            if call:
                self.clip_done = [wanted, False]
            else:
                self.clip_id = wanted
                self.clip_task = asyncio.create_task(self.ports.announce(request[1]))

    async def update(self, state):
        call = state["call"]
        if self.task and (self.task.done() or call != self.call_id):
            await self.stop_call()
        await self.update_clip(state.get("clip"), call)
        models = tuple(state["models"])
        if self.listener and self.models != models:
            self.release_input()
        self.tap = bool(state["tap"])
        needs_input = state["armed"] or self.tap or (call and call != self.ended)
        if not needs_input:
            self.release_input()
        elif self.listener is None:
            self.models = models
            self.listener = self.ports.listener(list(models), self.set_wake, on_stop=self.set_stop_word)
            self.listener.frame_tap = lambda pcm: self.loop.call_soon_threadsafe(self._mic_block, pcm)
            self.listener.noise_tap = lambda rms: self.loop.call_soon_threadsafe(setattr, self, "rms", rms)
            self.sleep_at = None
            self.configure(state)
            self.listener.start()
        elif self.listener:
            self.configure(state)
        if call and call != self.ended and self.task is None:
            self.call_id = call
            self.task = asyncio.create_task(self.run_call(call, state.get('wake_id')))
        stop_for, stop_word = self.stop_word or (None, None)
        if stop_word and call and call == stop_for == self.call_id and call != self.ended:
            await self.stop_call()
            self.ended = call
            if self.listener is not None:
                self.listener.set_stop_only(False)
        accept_detection = bool(state["armed"] and not call and self.clip_task is None)
        result = dict(wake=self.wake if accept_detection else None,
                      stop_word=stop_word if accept_detection and stop_for is None else None,
                      rms=self.rms, ended=self.ended, clip_done=self.clip_done,
                      resident=bool(self.listener and self.listener.models_resident()),
                      pcm=base64.b64encode(self.tap_pcm).decode() if self.tap else "")
        self.wake = self.stop_word = self.rms = None
        self.tap_pcm.clear()
        return result

    def configure(self, state):
        listener = self.listener
        listener.set_stop_only(bool(state["call"] and state["call"] != self.ended))
        armed = bool(state["armed"] and not state["call"] and self.clip_task is None)
        if armed != listener.is_armed():
            (listener.resume if armed else listener.pause)()
        if state["wanted"] != listener.models_wanted():
            (listener.load_models if state["wanted"] else listener.unload_models)()
        if state["sleep_at"] != self.sleep_at:
            self.sleep_at = state["sleep_at"]
            if self.sleep_at is None:
                listener.on_wake()
            else:
                listener.on_sleep(self.sleep_at)

    async def serve(self, control):
        control.setblocking(False)
        try:
            while packet := await asyncio.wait_for(self.loop.sock_recv(control, 32768), 2):
                request = json.loads(packet)
                idle = not (request["call"] or request.get("clip") or self.task or self.clip_task)
                if idle and self.restart_file.exists():
                    self.restart_file.unlink(missing_ok=True)
                    # Retire only after acknowledging that this packet assigned no work.
                    await self.loop.sock_sendall(control, b'{"restart":true}')
                    return
                reply = await self.update(request)
                await self.loop.sock_sendall(control, json.dumps(reply).encode())
        finally:
            try:
                await self.update_clip(None, None)
                await self.stop_call()
            finally:
                self.release_input()


def run(fd, ports, runtime_dir=None):
    root = Path(runtime_dir or os.environ.get("XDG_RUNTIME_DIR") or
                (Path.home() / ".local/state")) / "reachy-voice"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = root.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077 or root.is_symlink():
        raise PermissionError("private voice runtime required")
    lock = os.open(root / "audio.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT, 0o600)
    with os.fdopen(lock, "r+b"), socket.socket(fileno=fd) as control:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        async def serve():
            await Worker(ports, root / "restart-when-idle").serve(control)
        asyncio.run(serve())


def production_ports():
    from .voice_audio import AudioPorts
    return AudioPorts(haru_primary=True)


if __name__ == "__main__":
    run(int(sys.argv[1]), production_ports())
