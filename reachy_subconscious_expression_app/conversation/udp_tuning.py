"""Tune the Pipecat session's ICE UDP sockets so a busy event loop cannot drop
inbound RTP or ICE consent checks (#204).

asyncio's selector datagram transport reads ONE datagram per readiness callback.
When the loop is starved (250-400 ms per pass during a chat), the kernel queue
fills to SO_RCVBUF within ~12 s, then the kernel drops reply-audio RTP (heard as
stutter) and the server's consent checks (session closed at ~35 s).

* ``enable_drain`` re-registers the socket's reader so each wake reads every
  waiting datagram (up to ``max_per_wake``).
* ``set_rcvbuf`` asks for a larger kernel buffer and WARNs with the effective
  size when ``net.core.rmem_max`` caps it.

Both are off unless set in the environment:
``REACHY_PIPECAT_UDP_RCVBUF`` (bytes) and ``REACHY_PIPECAT_UDP_DRAIN`` (max
datagrams per wake).
"""
from __future__ import annotations

import logging
import os
import socket
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


def settings_from_env() -> Dict[str, int]:
    out = {}
    for key, name in (("rcvbuf", "REACHY_PIPECAT_UDP_RCVBUF"),
                      ("drain", "REACHY_PIPECAT_UDP_DRAIN")):
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            out[key] = 0
            continue
        try:
            val = int(raw)
        except ValueError:
            raise ValueError(f"{name}={raw!r} is not an integer") from None
        if val < 0:
            raise ValueError(f"{name}={raw!r} must be >= 0")
        out[key] = val
    return out


def ice_datagram_transports(pc: Any) -> List[Any]:
    """Every asyncio datagram transport under the peer connection's ICE agents."""
    dtls_list = []
    for t in (pc.getTransceivers() or []):
        dtls = getattr(getattr(t, "receiver", None), "transport", None)
        if dtls is not None:
            dtls_list.append(dtls)
    sctp = getattr(pc, "sctp", None)
    if sctp is not None and getattr(sctp, "transport", None) is not None:
        dtls_list.append(sctp.transport)
    seen, out = set(), []
    for dtls in dtls_list:
        conn = getattr(getattr(dtls, "transport", None), "_connection", None)
        for proto in (getattr(conn, "_protocols", None) or []):
            tr = getattr(proto, "transport", None)
            if tr is not None and id(tr) not in seen:
                seen.add(id(tr))
                out.append(tr)
    return out


def set_rcvbuf(transport: Any, want: int) -> int:
    sock = transport.get_extra_info("socket")
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, int(want))
    eff = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
    # Linux reports double the requested value (bookkeeping overhead).
    if eff < want:
        logger.warning(
            "pipecat udp: SO_RCVBUF capped: wanted %d, kernel gave %d "
            "(raise net.core.rmem_max)", want, eff,
        )
    return eff


def enable_drain(transport: Any, max_per_wake: int = 64) -> bool:
    """Make the selector read up to ``max_per_wake`` datagrams per wake.

    Returns False (and WARNs) when the transport is not asyncio's selector
    datagram transport, so the caller can report it instead of assuming.
    """
    loop = getattr(transport, "_loop", None)
    sock = getattr(transport, "_sock", None)
    if loop is None or sock is None or not hasattr(loop, "_add_reader") \
            or not hasattr(transport, "_protocol"):
        logger.warning("pipecat udp: drain unavailable for %s", type(transport).__name__)
        return False
    max_size = getattr(transport, "max_size", 256 * 1024)
    cap = max(1, int(max_per_wake))

    def _drain_ready() -> None:
        for _ in range(cap):
            if transport._conn_lost:
                return
            try:
                data, addr = sock.recvfrom(max_size)
            except (BlockingIOError, InterruptedError):
                return
            except OSError as exc:
                transport._protocol.error_received(exc)
                return
            except (SystemExit, KeyboardInterrupt):
                raise
            except BaseException as exc:  # mirror asyncio's own reader
                transport._fatal_error(exc, "Fatal read error on datagram transport")
                return
            transport._protocol.datagram_received(data, addr)

    fd = sock.fileno()
    loop._remove_reader(fd)
    loop._add_reader(fd, _drain_ready)
    return True


def tune_peer_connection(pc: Any) -> Dict[str, Any]:
    cfg = settings_from_env()
    if not cfg["rcvbuf"] and not cfg["drain"]:
        return {"enabled": False}
    transports = ice_datagram_transports(pc)
    res: Dict[str, Any] = {"enabled": True, "sockets": len(transports),
                           "drained": 0, "rcvbuf": []}
    for tr in transports:
        if cfg["rcvbuf"]:
            res["rcvbuf"].append(set_rcvbuf(tr, cfg["rcvbuf"]))
        if cfg["drain"] and enable_drain(tr, cfg["drain"]):
            res["drained"] += 1
    if not transports:
        logger.warning("pipecat udp: tuning requested but no ICE sockets found")
    logger.info(
        "pipecat udp: tuned %d ICE socket(s): rcvbuf=%s drain=%d/wake on %d",
        res["sockets"], res["rcvbuf"], cfg["drain"], res["drained"],
    )
    return res
