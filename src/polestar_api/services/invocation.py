"""Invocation service — lock, unlock, climate, windows, pre-cleaning, honk/flash."""

from __future__ import annotations

import asyncio
import logging
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING

from grpclib.exceptions import StreamTerminatedError

from .. import grpc as grpc_call
from ..wire import ProtoMessage
from ..models.honkflash import HonkAndFlashRequest, HonkAndFlashResponse, HonkFlashAction
from ..models.invocation import InvocationRequest, InvocationResponse, InvocationStatus
from ..models.locks import (
    CarLockRequest,
    CarLockResponse,
    CarUnlockRequest,
    CarUnlockResponse,
    LockAlarmLevel,
    LockFeedback,
    LockType,
    TrunkUnlockResponse,
    UnlockFeedback,
    UnlockType,
)
from ..models.climatization import (
    ClimatizationResponse,
    ClimatizationStartRequest,
    ClimatizationStopRequest,
    HeatingIntensity,
)
from ..models.precleaning import PreCleaningRequest
from ..models.wakeup import WakeUpReason, WakeUpResponse
from ..models.window import WindowControlRequest, WindowControlType
from ..exceptions import ApiError

if TYPE_CHECKING:
    from ..connection import GrpcConnection

_LOGGER = logging.getLogger(__name__)

# How long to keep reading a command's status updates before settling for the
# last good one.  Kept below the integration's 30 s command timeout.
DEFAULT_COMMAND_TIMEOUT = 20.0

# Statuses that are progress, not a result.  Anything else (car offline,
# timeouts, not allowed, ...) is an error and ends the command, as in the app.
_PROGRESS_STATUSES = frozenset({
    InvocationStatus.SENT,
    InvocationStatus.DELIVERED,
    InvocationStatus.SUCCESS,
})


@dataclass(frozen=True)
class _Envelope(ProtoMessage, schema={1: "response"}):
    """Field 1 of every command response is the shared InvocationResponse."""

    response: InvocationResponse | None = None


def _status_of(message: bytes) -> InvocationStatus | None:
    try:
        envelope = _Envelope.from_bytes(message)
    except Exception:  # noqa: BLE001 - unparseable: treat as unknown progress
        return None
    return envelope.response.status if envelope.response else None


class InvocationServiceClient:
    """Car command service — lock, unlock, climate, windows, pre-cleaning, honk/flash."""

    def __init__(
        self,
        connection: GrpcConnection,
        vin: str,
        command_timeout: float = DEFAULT_COMMAND_TIMEOUT,
    ) -> None:
        self._connection = connection
        self._vin = vin
        self._command_timeout = command_timeout

    @property
    def _svc(self) -> str:
        return self._connection.backend.invocation_svc

    def _request(self) -> InvocationRequest:
        return InvocationRequest(vin=self._vin)

    async def _call(self, method: str, request_bytes: bytes) -> bytes:
        """Send a command and follow its status updates until the car is done.

        The server streams progress (SENT, DELIVERED, SUCCESS) and closes the
        stream when the command has finished.  Like the Polestar app, read the
        stream and stop at the first SUCCESS or error status; otherwise return
        the last update when the stream closes.  If the stream stays open longer than the
        command timeout, settle for the last update received.
        """
        metadata = await self._connection.get_metadata(self._vin)
        metadata["vin"] = self._vin
        last: bytes | None = None
        try:
            async with asyncio.timeout(self._command_timeout):
                async with aclosing(grpc_call.unary_stream(
                    self._connection.channel,
                    f"{self._svc}/{method}",
                    request_bytes,
                    metadata=metadata,
                )) as stream:
                    async for message in stream:
                        last = message
                        status = _status_of(message)
                        _LOGGER.debug("%s status: %s", method, status)
                        if status is InvocationStatus.SUCCESS:
                            return message
                        if status is not None and status not in _PROGRESS_STATUSES:
                            return message
        except TimeoutError:
            if last is None:
                raise
            _LOGGER.debug(
                "%s still open after %.0fs; using last status %s",
                method, self._command_timeout, _status_of(last),
            )
        except StreamTerminatedError as err:
            # Seen live on Unlock: the server sends SENT, the car unlocks, and
            # the stream is then reset (~40 s later) instead of closing.  The
            # command was accepted, so keep the last status we got.
            if last is None:
                raise
            _LOGGER.debug("%s stream reset after %s: %s", method, _status_of(last), err)
        if last is None:
            raise ApiError(f"{method} returned no invocation response")
        return last

    async def lock(
        self,
        feedback: LockFeedback = LockFeedback.NORMAL,
        alarm_level: LockAlarmLevel = LockAlarmLevel.NORMAL,
    ) -> CarLockResponse:
        lock_type = LockType.LOCK_REDUCED_GUARD if alarm_level == LockAlarmLevel.REDUCED else LockType.LOCK
        req = CarLockRequest(request=self._request(), lock_type=lock_type)
        data = await self._call("Lock", req.to_bytes())
        return CarLockResponse.from_bytes(data)

    async def unlock(self, feedback: UnlockFeedback = UnlockFeedback.NORMAL) -> CarUnlockResponse:
        req = CarUnlockRequest(
            request=self._request(),
            unlock_type=UnlockType.UNLOCK_TYPE_UNSPECIFIED,
        )
        data = await self._call("Unlock", req.to_bytes())
        return CarUnlockResponse.from_bytes(data)

    async def trunk_unlock(self) -> TrunkUnlockResponse:
        req = CarUnlockRequest(
            request=self._request(),
            unlock_type=UnlockType.UNLOCK_TYPE_TRUNK_ONLY,
        )
        data = await self._call("Unlock", req.to_bytes())
        return TrunkUnlockResponse.from_bytes(data)

    async def honk_flash(self, action: HonkFlashAction = HonkFlashAction.FLASH) -> HonkAndFlashResponse:
        req = HonkAndFlashRequest(request=self._request(), honk_flash_type=action)
        data = await self._call("HonkFlash", req.to_bytes())
        return HonkAndFlashResponse.from_bytes(data)

    async def climatization_start(
        self,
        temperature: float = 0.0,
        front_left_seat: HeatingIntensity = HeatingIntensity.UNSPECIFIED,
        front_right_seat: HeatingIntensity = HeatingIntensity.UNSPECIFIED,
        rear_left_seat: HeatingIntensity = HeatingIntensity.UNSPECIFIED,
        rear_right_seat: HeatingIntensity = HeatingIntensity.UNSPECIFIED,
        steering_wheel: HeatingIntensity = HeatingIntensity.UNSPECIFIED,
    ) -> ClimatizationResponse:
        req = ClimatizationStartRequest(
            request=self._request(),
            compartment_temperature_celsius=temperature,
            front_left_seat=front_left_seat,
            front_right_seat=front_right_seat,
            rear_left_seat=rear_left_seat,
            rear_right_seat=rear_right_seat,
            steering_wheel=steering_wheel,
        )
        data = await self._call("ClimatizationStart", req.to_bytes())
        return ClimatizationResponse.from_bytes(data)

    async def climatization_stop(self) -> ClimatizationResponse:
        req = ClimatizationStopRequest(request=self._request())
        data = await self._call("ClimatizationStop", req.to_bytes())
        return ClimatizationResponse.from_bytes(data)

    async def wakeup(self, reason: WakeUpReason = WakeUpReason.UNDEFINED) -> WakeUpResponse:
        raise ApiError(
            "WakeUp is not implemented by invocation.InvocationService for the current Polestar backend",
        )

    async def precleaning_start(self) -> bytes:
        """Start pre-cleaning and return the raw invocation response bytes."""
        req = PreCleaningRequest(request=self._request(), start=True)
        return await self._call("PreCleaning", req.to_bytes())

    async def precleaning_stop(self) -> bytes:
        """Stop pre-cleaning and return the raw invocation response bytes."""
        req = PreCleaningRequest(request=self._request(), start=False)
        return await self._call("PreCleaning", req.to_bytes())

    async def window_control(self, action: WindowControlType) -> ClimatizationResponse:
        req = WindowControlRequest(request=self._request(), windows_control=action)
        data = await self._call("WindowControl", req.to_bytes())
        return ClimatizationResponse.from_bytes(data)
