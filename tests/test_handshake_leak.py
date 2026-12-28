"""Regression: a failed handshake must not leave the BLE link open.

Tuya BLE devices accept only one connection and stop advertising while one is
held. If a connect succeeds but notifications/device-info/pairing fail, the
established client must be disconnected, otherwise the proxy keeps the link
and every later attempt finds no advertising device.
"""

# pylint: disable=protected-access,missing-function-docstring
from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from custom_components.tuya_ble.tuya_ble.base import TuyaBLEDevice

from .conftest import FakeBleakClient, FakeBLEManager, make_credentials, make_device


async def _run_attempt(
    dev: TuyaBLEDevice, client: FakeBleakClient, **patches: bool
) -> bool:
    async def fake_establish(*args: object, **kwargs: object) -> FakeBleakClient:
        return client

    with patch(
        "custom_components.tuya_ble.tuya_ble.base.establish_connection",
        side_effect=fake_establish,
    ):
        ctx = [
            patch.object(dev, name, return_value=value)
            for name, value in patches.items()
        ]
        for c in ctx:
            c.start()
        try:
            return await dev._try_connect_and_configure()
        finally:
            for c in ctx:
                c.stop()


@pytest.mark.parametrize(
    "patches",
    [
        {"_try_start_notifications": False},
        {"_try_send_device_info": False},
        {"_try_send_pairing": False},
    ],
)
async def test_failed_handshake_disconnects_client(patches: dict[str, bool]) -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    client = FakeBleakClient(is_connected=True)
    defaults = {
        "_try_start_notifications": True,
        "_try_send_device_info": True,
        "_try_send_pairing": True,
    }
    defaults.update(patches)
    result = await _run_attempt(dev, client, **defaults)
    assert result is False
    assert client.is_connected is False, "BLE link leaked after failed handshake"


async def test_successful_handshake_keeps_client() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    client = FakeBleakClient(is_connected=True)
    result = await _run_attempt(
        dev,
        client,
        _try_start_notifications=True,
        _try_send_device_info=True,
        _try_send_pairing=True,
    )
    assert result is True
    assert client.is_connected is True


class _HangingClient(FakeBleakClient):
    async def disconnect(self) -> None:
        await asyncio.sleep(3600)


async def test_hanging_disconnect_times_out_quietly() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    client = _HangingClient(is_connected=True)
    with patch("custom_components.tuya_ble.tuya_ble.base.DISCONNECT_TIMEOUT", 0.01):
        result = await _run_attempt(
            dev,
            client,
            _try_start_notifications=True,
            _try_send_device_info=False,
            _try_send_pairing=True,
        )
    assert result is False
    assert dev._client is None
