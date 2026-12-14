"""Pipecat ICE UDP sockets: drain every waiting datagram per wake, size SO_RCVBUF.

Behaviour under test (#204): when the event loop is starved, asyncio's datagram
transport reads ONE datagram per readiness callback, so the kernel queue fills and
inbound RTP + ICE consent checks are dropped. The drained transport must deliver
every waiting datagram in a single loop wake.
"""
import asyncio
import logging
import socket
import time

import pytest

from reachy_subconscious_expression_app.conversation import udp_tuning


class _Count(asyncio.DatagramProtocol):
    def __init__(self):
        self.n = 0

    def datagram_received(self, data, addr):
        self.n += 1


async def _endpoint():
    loop = asyncio.get_running_loop()
    tr, pr = await loop.create_datagram_endpoint(_Count, local_addr=("127.0.0.1", 0))
    return loop, tr, pr


def _blast(port, n):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for i in range(n):
        s.sendto(b"x" * 100, ("127.0.0.1", port))
    s.close()


async def _one_wake():
    # Exactly one selector pass: readers run once, then we observe.
    await asyncio.sleep(0)
    await asyncio.sleep(0)


def test_undrained_transport_reads_one_datagram_per_wake():
    async def go():
        loop, tr, pr = await _endpoint()
        _blast(tr.get_extra_info("sockname")[1], 50)
        time.sleep(0.05)  # starved loop: datagrams pile up in the kernel
        before = pr.n
        await _one_wake()
        tr.close()
        return pr.n - before
    assert asyncio.run(go()) <= 2


def test_drained_transport_delivers_every_waiting_datagram_in_one_wake():
    async def go():
        loop, tr, pr = await _endpoint()
        assert udp_tuning.enable_drain(tr, max_per_wake=256) is True
        port = tr.get_extra_info("sockname")[1]
        await asyncio.sleep(0.01)
        _blast(port, 50)
        time.sleep(0.05)  # starved loop: datagrams pile up in the kernel
        await _one_wake()
        n = pr.n
        tr.close()
        return n
    assert asyncio.run(go()) == 50


def test_drain_respects_cap_per_wake():
    async def go():
        loop, tr, pr = await _endpoint()
        udp_tuning.enable_drain(tr, max_per_wake=10)
        _sock = tr.get_extra_info("socket")
        # bypass the loop: queue 30 then run exactly one read callback
        _blast(tr.get_extra_info("sockname")[1], 30)
        time.sleep(0.02)
        await _one_wake()
        n_after = pr.n
        await asyncio.sleep(0.05)
        tr.close()
        return n_after, pr.n
    first, total = asyncio.run(go())
    assert total == 30
    assert 10 <= first <= 20  # cap honoured: not all 30 in one wake


def test_drain_closed_transport_stops_reading():
    async def go():
        loop, tr, pr = await _endpoint()
        udp_tuning.enable_drain(tr, max_per_wake=64)
        tr.close()
        await asyncio.sleep(0.01)
        return pr.n
    assert asyncio.run(go()) == 0


def test_set_rcvbuf_reports_effective_size_and_warns_when_capped(caplog):
    async def go():
        loop, tr, pr = await _endpoint()
        caplog.set_level(logging.WARNING)
        eff = udp_tuning.set_rcvbuf(tr, 1 << 30)  # 1 GiB: always above rmem_max
        tr.close()
        return eff
    eff = asyncio.run(go())
    assert eff > 0
    assert any("SO_RCVBUF capped" in r.getMessage() for r in caplog.records)


def test_set_rcvbuf_small_request_is_honoured_without_warning(caplog):
    async def go():
        loop, tr, pr = await _endpoint()
        caplog.set_level(logging.WARNING)
        eff = udp_tuning.set_rcvbuf(tr, 65536)
        tr.close()
        return eff
    assert asyncio.run(go()) >= 65536
    assert not any("capped" in r.getMessage() for r in caplog.records)


class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def test_ice_transports_found_through_peer_connection_and_deduplicated():
    t1, t2 = object(), object()
    conn = _Obj(_protocols=[_Obj(transport=t1), _Obj(transport=t2), _Obj(transport=None)])
    dtls = _Obj(transport=_Obj(_connection=conn))
    pc = _Obj(
        getTransceivers=lambda: [_Obj(receiver=_Obj(transport=dtls)), _Obj(receiver=_Obj(transport=dtls))],
        sctp=_Obj(transport=dtls),
    )
    assert udp_tuning.ice_datagram_transports(pc) == [t1, t2]


def test_tune_is_off_by_default(monkeypatch):
    monkeypatch.delenv("REACHY_PIPECAT_UDP_RCVBUF", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_UDP_DRAIN", raising=False)
    calls = []
    pc = _Obj(getTransceivers=lambda: calls.append(1) or [], sctp=None)
    assert udp_tuning.tune_peer_connection(pc) == {"enabled": False}
    assert calls == []


def test_tune_applies_env_settings(monkeypatch):
    monkeypatch.setenv("REACHY_PIPECAT_UDP_RCVBUF", "65536")
    monkeypatch.setenv("REACHY_PIPECAT_UDP_DRAIN", "128")

    async def go():
        loop, tr, pr = await _endpoint()
        conn = _Obj(_protocols=[_Obj(transport=tr)])
        dtls = _Obj(transport=_Obj(_connection=conn))
        pc = _Obj(getTransceivers=lambda: [_Obj(receiver=_Obj(transport=dtls))], sctp=None)
        res = udp_tuning.tune_peer_connection(pc)
        _blast(tr.get_extra_info("sockname")[1], 40)
        await asyncio.sleep(0.05)
        tr.close()
        return res, pr.n
    res, n = asyncio.run(go())
    assert res["enabled"] and res["sockets"] == 1 and res["drained"] == 1
    assert res["rcvbuf"][0] >= 65536
    assert n == 40


def test_bad_env_value_raises_instead_of_silently_ignoring(monkeypatch):
    monkeypatch.setenv("REACHY_PIPECAT_UDP_RCVBUF", "two-megs")
    with pytest.raises(ValueError):
        udp_tuning.settings_from_env()
