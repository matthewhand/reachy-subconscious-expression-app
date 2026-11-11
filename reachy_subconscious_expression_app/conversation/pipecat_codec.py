"""Minimal Pipecat ``frames.proto`` codec (no pipecat-ai dependency).

Matches the official ``ProtobufFrameSerializer`` wire format:

* ``Frame.audio`` (field 2) = ``AudioRawFrame`` — outbound mic chunks
* ``Frame.message`` (field 4) = ``MessageFrame.data`` JSON — RTVI envelopes

``pipecat-ai`` 1.13.0 is a ~12 MB wheel and pulls onnxruntime, numba,
openai, pillow, resampy, soundfile and soxr. Do not add it to the robot
env. This codec is the compatible subset the live diarize client needs.

Verified against the public ``frames.proto`` schema (package ``pipecat``).
"""

from __future__ import annotations

import json
from typing import Any

# frames.proto — AudioRawFrame
_AF_ID = 1
_AF_NAME = 2
_AF_AUDIO = 3
_AF_RATE = 4
_AF_CH = 5
_AF_PTS = 6

# frames.proto — MessageFrame
_MF_DATA = 1

# frames.proto — Frame oneof
_FR_AUDIO = 2
_FR_MESSAGE = 4

_WIRE_VARINT = 0
_WIRE_LEN = 2

OUTPUT_AUDIO_NAME = "OutputAudioRawFrame"


def _encode_varint(n: int) -> bytes:
    n = int(n) & ((1 << 64) - 1)
    out = bytearray()
    while n > 0x7F:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _encode_key(field: int, wire: int) -> bytes:
    return _encode_varint((int(field) << 3) | int(wire))


def _encode_len(field: int, data: bytes) -> bytes:
    payload = bytes(data)
    return _encode_key(field, _WIRE_LEN) + _encode_varint(len(payload)) + payload


def _encode_string(field: int, text: str) -> bytes:
    return _encode_len(field, (text or "").encode("utf-8"))


def _encode_varint_field(field: int, n: int) -> bytes:
    n = int(n)
    if n == 0:
        return b""
    return _encode_key(field, _WIRE_VARINT) + _encode_varint(n)


def encode_audio_raw_frame(
    audio: bytes,
    *,
    sample_rate: int = 16000,
    num_channels: int = 1,
    frame_id: int = 1,
    name: str = OUTPUT_AUDIO_NAME,
    pts: int | None = None,
) -> bytes:
    """Serialize an ``OutputAudioRawFrame`` as a Pipecat ``Frame`` (binary)."""
    inner = b"".join((
        _encode_varint_field(_AF_ID, frame_id),
        _encode_string(_AF_NAME, name),
        _encode_len(_AF_AUDIO, audio),
        _encode_varint_field(_AF_RATE, sample_rate),
        _encode_varint_field(_AF_CH, num_channels),
        b"" if pts in (None, 0) else _encode_varint_field(_AF_PTS, pts),
    ))
    return _encode_len(_FR_AUDIO, inner)


def encode_message_frame(data: str | dict[str, Any]) -> bytes:
    """Serialize an RTVI / transport message as a Pipecat ``MessageFrame``."""
    if isinstance(data, dict):
        payload = json.dumps(data, separators=(",", ":"))
    else:
        payload = str(data)
    return _encode_len(_FR_MESSAGE, _encode_string(_MF_DATA, payload))


def _decode_varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = 0
    n = 0
    while i < len(buf):
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        if not (b & 0x80):
            return n, i
        shift += 7
        if shift > 63:
            break
    raise ValueError("truncated protobuf varint")


def _decode_fields(buf: bytes) -> dict[int, list[int | bytes]]:
    i = 0
    fields: dict[int, list[int | bytes]] = {}
    n = len(buf)
    while i < n:
        key, i = _decode_varint(buf, i)
        field = key >> 3
        wire = key & 7
        if wire == _WIRE_VARINT:
            val, i = _decode_varint(buf, i)
        elif wire == _WIRE_LEN:
            ln, i = _decode_varint(buf, i)
            if i + ln > n:
                raise ValueError("truncated protobuf length field")
            val = buf[i : i + ln]
            i += ln
        elif wire == 1:
            if i + 8 > n:
                raise ValueError("truncated protobuf fixed64")
            val = buf[i : i + 8]
            i += 8
        elif wire == 5:
            if i + 4 > n:
                raise ValueError("truncated protobuf fixed32")
            val = buf[i : i + 4]
            i += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        fields.setdefault(field, []).append(val)
    return fields


def _last(fields: dict[int, list[int | bytes]], key: int) -> int | bytes | None:
    vals = fields.get(key)
    if not vals:
        return None
    return vals[-1]


def decode_frame(raw: bytes) -> dict[str, Any]:
    """Decode a Pipecat ``Frame``. Unknown oneof arms are ignored."""
    if not raw:
        return {"kind": "empty"}
    fields = _decode_fields(raw)
    audio = _last(fields, _FR_AUDIO)
    if isinstance(audio, (bytes, bytearray)):
        inner = _decode_fields(bytes(audio))
        name_b = _last(inner, _AF_NAME)
        audio_b = _last(inner, _AF_AUDIO)
        return {
            "kind": "audio",
            "id": int(_last(inner, _AF_ID) or 0),
            "name": (
                name_b.decode("utf-8", errors="replace")
                if isinstance(name_b, (bytes, bytearray))
                else ""
            ),
            "audio": bytes(audio_b) if isinstance(audio_b, (bytes, bytearray)) else b"",
            "sample_rate": int(_last(inner, _AF_RATE) or 0),
            "num_channels": int(_last(inner, _AF_CH) or 0),
            "pts": _last(inner, _AF_PTS),
        }
    message = _last(fields, _FR_MESSAGE)
    if isinstance(message, (bytes, bytearray)):
        inner = _decode_fields(bytes(message))
        data_b = _last(inner, _MF_DATA)
        text = (
            data_b.decode("utf-8", errors="replace")
            if isinstance(data_b, (bytes, bytearray))
            else ""
        )
        parsed: Any = text
        if text:
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = text
        return {"kind": "message", "data": parsed, "raw": text}
    return {"kind": "other", "fields": list(fields.keys())}


def rtvi_message_from_frame(decoded: dict[str, Any]) -> dict[str, Any] | None:
    """Return the RTVI envelope from a decoded ``MessageFrame``, if any."""
    if not decoded or decoded.get("kind") != "message":
        return None
    data = decoded.get("data")
    return data if isinstance(data, dict) else None
