"""Reconnect behaviour: fresh BLEDevice per attempt, fast failure, round pause.

A lamp once stayed unavailable for days because every attempt went through a
proxy that could not reach it. These tests pin the protocol-layer pieces that
keep a failing path from being hammered and stop dead links from stalling.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, patch

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
import pytest

from custom_components.tuya_ble.tuya_ble.const import RECONNECT_ROUND_PAUSE
from custom_components.tuya_ble.tuya_ble.exceptions import TuyaBLEDeviceError

from .conftest import FakeBleakClient, FakeBLEManager, make_credentials, make_device

pytestmark = pytest.mark.filterwarnings("ignore::RuntimeWarning")


def _fresh() -> BLEDevice:
    return BLEDevice("AA:BB:CC:DD:EE:FF", "fresh", {"source": "proxy"})


def test_current_ble_device_without_callback_uses_cached() -> None:
    dev = make_device()
    assert dev._current_ble_device() is dev._ble_device


def test_current_ble_device_prefers_fresh_device() -> None:
    dev = make_device()
    fresh = _fresh()
    dev.set_ble_device_callback(lambda: fresh)
    assert dev._current_ble_device() is fresh


def test_current_ble_device_falls_back_when_callback_returns_none() -> None:
    dev = make_device()
    cached = dev._ble_device
    dev.set_ble_device_callback(lambda: None)
    assert dev._current_ble_device() is cached


async def test_establish_connection_gets_fresh_device_and_callback() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    fresh = _fresh()
    dev.set_ble_device_callback(lambda: fresh)
    seen: dict[str, Any] = {}

    async def fake_establish(*args: Any, **kwargs: Any) -> FakeBleakClient:
        seen["device"] = args[1]
        seen["callback"] = kwargs["ble_device_callback"]
        return FakeBleakClient(is_connected=True)

    with patch(
        "custom_components.tuya_ble.tuya_ble.base.establish_connection",
        side_effect=fake_establish,
    ):
        client = await dev._try_establish_connection()

    assert client is not None
    assert seen["device"] is fresh
    assert seen["callback"]() is fresh


async def test_unexpected_disconnect_fails_pending_responses_at_once() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    future: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    dev._input_expected_responses[7] = future
    dev._client = cast(Any, FakeBleakClient(is_connected=False))

    dev._disconnected(dev._client)

    assert future.done()
    with pytest.raises(TuyaBLEDeviceError):
        future.result()
    assert dev._input_expected_responses == {}


async def test_failed_reconnect_round_pauses_before_next_round() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    with (
        patch.object(dev, "_ensure_connected", side_effect=BleakError("down")),
        patch(
            "custom_components.tuya_ble.tuya_ble.base.asyncio.sleep",
            new_callable=AsyncMock,
        ) as sleep,
        patch.object(dev, "_schedule_reconnect") as schedule,
    ):
        await dev._reconnect()

    sleep.assert_awaited_once_with(RECONNECT_ROUND_PAUSE)
    schedule.assert_called_once()


async def test_no_new_round_when_stopped_during_pause() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))

    async def stop_during_pause(_delay: float) -> None:
        dev._expected_disconnect = True

    with (
        patch.object(dev, "_ensure_connected", side_effect=BleakError("down")),
        patch(
            "custom_components.tuya_ble.tuya_ble.base.asyncio.sleep",
            side_effect=stop_during_pause,
        ),
        patch.object(dev, "_schedule_reconnect") as schedule,
    ):
        await dev._reconnect()

    schedule.assert_not_called()


async def test_public_schedule_reconnect_starts_one_loop() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    started = asyncio.Event()

    async def fake_reconnect() -> None:
        started.set()
        await asyncio.sleep(3600)

    with patch.object(dev, "_reconnect", side_effect=fake_reconnect):
        dev.schedule_reconnect()
        first = dev._reconnect_task
        dev.schedule_reconnect()
        assert dev._reconnect_task is first
        await started.wait()
        await dev.stop()

    assert first is not None
    assert first.cancelled()
