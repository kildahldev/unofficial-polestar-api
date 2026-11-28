"""Command calls follow the whole invocation status stream, like the app."""

from __future__ import annotations

import asyncio

import pytest

from grpclib.exceptions import StreamTerminatedError

from polestar_api.exceptions import ApiError
from polestar_api.models.invocation import InvocationResponse, InvocationStatus
from polestar_api.models.locks import CarLockResponse
from polestar_api.services import invocation as inv
from polestar_api.services.invocation import InvocationServiceClient

S = InvocationStatus


class _Conn:
    channel = object()

    class backend:
        invocation_svc = "invocation.InvocationService"

    async def get_metadata(self, vin):
        return {}


def _msg(status: InvocationStatus) -> bytes:
    return CarLockResponse(response=InvocationResponse(vin="V", status=status)).to_bytes()


def _stream(statuses, *, hang: bool = False, delay: float = 0.0, reset: bool = False):
    seen: list[InvocationStatus] = []
    closed: list[bool] = []

    async def fake(channel, method, data, *, metadata=None):
        try:
            for status in statuses:
                if delay:
                    await asyncio.sleep(delay)
                seen.append(status)
                yield _msg(status)
            if reset:
                raise StreamTerminatedError("Stream reset by remote party, error_code: 2")
            if hang:
                await asyncio.sleep(3600)
        finally:
            closed.append(True)

    return fake, seen, closed


def _client(monkeypatch, fake, timeout=5.0):
    monkeypatch.setattr(inv.grpc_call, "unary_stream", fake)
    return InvocationServiceClient(_Conn(), "V", command_timeout=timeout)


async def test_waits_past_sent_until_success(monkeypatch):
    fake, seen, closed = _stream([S.SENT, S.DELIVERED, S.SUCCESS])
    result = await _client(monkeypatch, fake).lock()
    assert result.response.status is S.SUCCESS
    assert seen == [S.SENT, S.DELIVERED, S.SUCCESS]
    assert closed == [True]


async def test_error_after_sent_is_returned(monkeypatch):
    fake, seen, _ = _stream([S.SENT, S.CAR_OFFLINE, S.SUCCESS])
    result = await _client(monkeypatch, fake).unlock()
    assert result.response.status is S.CAR_OFFLINE
    assert seen == [S.SENT, S.CAR_OFFLINE]


async def test_response_timeout_from_car_is_returned(monkeypatch):
    fake, _, _ = _stream([S.SENT, S.DELIVERED, S.RESPONSE_TIMEOUT])
    result = await _client(monkeypatch, fake).lock()
    assert result.response.status is S.RESPONSE_TIMEOUT


async def test_stream_closing_without_success_returns_last(monkeypatch):
    fake, _, _ = _stream([S.SENT, S.DELIVERED])
    result = await _client(monkeypatch, fake).lock()
    assert result.response.status is S.DELIVERED


async def test_stops_at_success_even_if_stream_stays_open(monkeypatch):
    fake, _, closed = _stream([S.SENT, S.SUCCESS], hang=True)
    result = await asyncio.wait_for(_client(monkeypatch, fake).lock(), 1)
    assert result.response.status is S.SUCCESS
    assert closed == [True]


async def test_open_stream_settles_for_last_status_at_timeout(monkeypatch):
    fake, _, closed = _stream([S.SENT, S.DELIVERED], hang=True)
    result = await _client(monkeypatch, fake, timeout=0.05).lock()
    assert result.response.status is S.DELIVERED
    assert closed == [True]


async def test_timeout_with_no_message_raises(monkeypatch):
    fake, _, _ = _stream([], hang=True)
    with pytest.raises(TimeoutError):
        await _client(monkeypatch, fake, timeout=0.05).lock()


async def test_stream_reset_after_sent_keeps_sent(monkeypatch):
    # Live Unlock on a P4: SENT, car unlocks, then the server resets the stream.
    fake, _, _ = _stream([S.SENT], reset=True)
    result = await _client(monkeypatch, fake).unlock()
    assert result.response.status is S.SENT


async def test_stream_reset_before_any_message_raises(monkeypatch):
    fake, _, _ = _stream([], reset=True)
    with pytest.raises(StreamTerminatedError):
        await _client(monkeypatch, fake).unlock()


async def test_empty_stream_raises_api_error(monkeypatch):
    fake, _, _ = _stream([])
    with pytest.raises(ApiError):
        await _client(monkeypatch, fake).lock()
