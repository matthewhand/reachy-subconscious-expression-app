"""Give the folded conversation model a working ``camera`` tool (M88).

The vendor conv app already ships a ``camera`` tool ("Take a picture with the
camera and ask a question about it"), but its ``__call__`` reads the frame from
``deps.camera_worker.get_latest_frame()``. In our FOLDED deployment we run conv
motor-free and *headless* (``no_camera=True``), so the conv app never builds a
``CameraWorker`` — ``deps.camera_worker`` is ``None`` and the vendor tool returns
``{"error": "Camera worker not available"}``. That's why the model truthfully
reports it has no webcam access even though the robot's camera is live: the one
real frame source (``robot.media.get_frame()``) lives on the *shared* ReachyMini
the guardian owns, which the conv guest deliberately never touches.

M88 closes that gap the same loose way as M79 (tool strip), M81 (``go_to_sleep``)
and M83 (``delegate_to_agent``): for the duration of a folded session we *replace*
conv's ``camera`` entry in the two registry globals with one whose handler grabs
a frame from the **shared** robot handle (captured at install time) and returns
``{"b64_im": <base64 jpeg>}``. We deliberately keep the tool **named ``camera``**
because the realtime backend special-cases that name: in
``openai_realtime._handle_tool_result`` (~line 430), when a tool named ``camera``
returns a result containing ``b64_im`` it does ``conversation.item.create`` with
an ``input_image`` ``data:image/jpeg;base64,…`` part and logs "Added camera image
to conversation" — i.e. it makes the model actually *see* the frame and answer
about it. So our tool reuses the vendor's exact contract; only the frame source
changes (shared ``robot.media`` instead of the absent camera worker).

Privacy: this conv "look" is intentionally kept separate from the guard camera
contract — unlike the guardian's ``_capture_frame`` (which publishes frames to
``live_contracts.write_camera_frame`` for the WebUI stream), this tool only ever
hands the frame to the realtime model and never republishes it.

The shared robot is captured by the installed tool instance; we restore the
prior ``camera`` entry (the broken vendor one) on teardown. The module imports
cleanly without the conv app installed and is unit-testable against a fake
``core_tools`` and a fake robot.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any, Callable, Dict, Optional

log = logging.getLogger("conscious.conv_camera")

# Keep the vendor name so the realtime backend's input_image injection fires.
CAMERA_TOOL_NAME = "camera"

_DESCRIPTION = (
    "Take a picture with the robot's camera and answer a question about what it "
    "sees. Call this whenever the user asks what you can see, to look at "
    "something, describe the surroundings, read something held up, or otherwise "
    "needs your vision. After calling it you'll be shown the captured image and "
    "can answer the question directly."
)

_PARAMETERS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "question": {
            "type": "string",
            "description": "The question to ask about the picture.",
        },
    },
    "required": ["question"],
}


def _default_frame_getter(robot: Any):
    """Grab one BGR frame from the shared robot's media.

    Mirrors the guardian's own ``reachy.media.get_frame()`` call (the single
    real frame source on the shared connection). Returns the frame ndarray or
    ``None``; never raises — callers treat ``None`` as "no frame".
    """
    try:
        return robot.media.get_frame()
    except Exception:
        log.debug("camera: shared robot.media.get_frame() raised", exc_info=True)
        return None


def _encode_frame_b64(frame: Any) -> str:
    """Encode a BGR frame as a base64 JPEG string (the vendor ``b64_im`` shape).

    Uses the vendor's ``encode_bgr_frame_as_jpeg`` (returns raw JPEG bytes), then
    base64-encodes exactly like the vendor camera tool does, so the realtime
    backend's ``data:image/jpeg;base64,<b64_im>`` injection gets a valid image.
    """
    from reachy_mini_conversation_app.camera_frame_encoding import (
        encode_bgr_frame_as_jpeg,
    )

    jpeg_bytes = encode_bgr_frame_as_jpeg(frame)
    return base64.b64encode(jpeg_bytes).decode("utf-8")


class ConvCameraTool:
    """A conv-compatible ``camera`` tool backed by the shared robot's media.

    Matches conv's ``Tool`` duck-type — an async ``__call__(deps, **kwargs)``
    returning a result dict, plus a ``spec()`` — without importing conv's
    abstract base, so the module stays import-safe. Ignores conv's ``deps``
    (whose ``camera_worker`` is ``None`` when folded) and reads the frame from
    the shared ``robot`` captured at construction.
    """

    name = CAMERA_TOOL_NAME
    description = _DESCRIPTION
    parameters_schema = _PARAMETERS_SCHEMA

    def __init__(
        self,
        robot: Any,
        *,
        frame_getter: Callable[[Any], Any] = _default_frame_getter,
        encode: Callable[[Any], str] = _encode_frame_b64,
    ) -> None:
        self._robot = robot
        self._frame_getter = frame_getter
        self._encode = encode

    def spec(self) -> Dict[str, Any]:
        """Realtime function spec — mirrors conv ``Tool.spec()`` shape."""
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        question = str(kwargs.get("question") or "").strip()
        try:
            # get_frame() is normally quick, but offload to a thread so a slow
            # camera read can never stall the realtime audio event loop.
            frame = await asyncio.to_thread(self._frame_getter, self._robot)
            if frame is None:
                log.warning("camera: no frame available from shared robot media")
                return {"error": "no frame"}
            b64_im = await asyncio.to_thread(self._encode, frame)
        except Exception:
            log.exception("camera: capture/encode failed")
            return {"error": "could not capture a frame"}

        log.info("camera: captured frame for question=%s", question[:120])
        # b64_im -> realtime backend injects it as an input_image (sees the pic);
        # echo the question + ok so the model has context in its tool output.
        return {"b64_im": b64_im, "ok": True, "question": question}


def install_camera_tool(robot: Any, tool: Optional[ConvCameraTool] = None):
    """Replace conv's ``camera`` tool with one backed by the shared ``robot``.

    Injects into conv's two registry globals for this session, capturing the
    shared robot handle so the tool reads frames from the single real source.
    Returns an opaque restore token (the saved registry globals) for
    :func:`remove_camera_tool`, or ``None`` if conv's tool module could not be
    imported (best-effort — must never block the conv loop).
    """
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — camera-tool install skipped",
                  exc_info=True)
        return None
    try:
        tool = tool or ConvCameraTool(robot)
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {**core.ALL_TOOLS, CAMERA_TOOL_NAME: tool}
        # Replace any existing spec of the same name (the broken vendor camera),
        # then append our fresh one.
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") != CAMERA_TOOL_NAME]
        specs.append(tool.spec())
        core.ALL_TOOL_SPECS = specs
        log.info("installed conv camera tool (shared-robot frames); tools now: %s",
                 sorted(core.ALL_TOOLS))
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("camera-tool install failed (non-fatal)")
        return None


def remove_camera_tool(token) -> None:
    """Restore conv's registry from an :func:`install_camera_tool` token.

    Restores the prior ``camera`` entry (the broken vendor one). Safe with
    ``None``. Best-effort — failures are swallowed.
    """
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv camera tool")
    except Exception:
        log.debug("camera-tool remove failed (non-fatal)", exc_info=True)
