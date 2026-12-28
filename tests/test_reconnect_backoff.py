"""Reconnect behaviour: short background rounds, growing pause, fast failure.

A lamp once stayed unavailable for days because every attempt went through a
proxy that could not reach it. These tests pin the protocol-layer pieces that
keep a failing path from being hammered and stop dead links from stalling.
"""

# pylint: disable=protected-access,missing-function-docstring,missing-class-docstring
from __future__ import annotations

import asyncio
import logging
from typing import Any, cast
from unittest.mock import patch

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bleak.exc import BleakError
from bleak_retry_connector import BleakNotFoundError
import pytest

from custom_components.tuya_ble.tuya_ble.const import (
    CONNECT_ATTEMPTS,
    RECONNECT_ADVERT_SILENCE,
    RECONNECT_PAUSE_MAX,
    RECONNECT_ROUND_ATTEMPTS,
    RECONNECT_ROUND_PAUSE,
    RECONNECT_WAKE_MIN_GAP,
    TuyaBLECode,
)
from custom_components.tuya_ble.tuya_ble.exceptions import (
    TuyaBLEConnectionLostError,
    TuyaBLEError,
)

from .conftest import FakeBleakClient, FakeBLEManager, make_credentials, make_device

pytestmark = pytest.mark.filterwarnings("ignore::RuntimeWarning")


def _fresh() -> BLEDevice:
    return BLEDevice("AA:BB:CC:DD:EE:FF", "fresh", {"source": "proxy"})


def _advertise(dev: Any) -> None:
    """Deliver an advertisement the way the HA bluetooth callback does."""
    dev.set_ble_device_and_advertisement_data(
        dev._ble_device, cast(AdvertisementData, dev._advertisement_data)
    )


class _Clock:
    """Loop time the test moves by hand."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _make_ready(dev: Any) -> None:
    """Leave the device connected and paired, as a successful round does."""
    dev._client = FakeBleakClient(is_connected=True)
    dev._is_paired = True


def _failing_write_client() -> FakeBleakClient:
    """Return a connected fake client whose every GATT write fails."""
    client = FakeBleakClient(is_connected=True)

    async def fail_write(char: str, data: bytes, resp: bool) -> None:
        raise OSError("write failed")

    client.write_gatt_char = fail_write  # type: ignore[assignment]
    return client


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
    # A dedicated error, still caught by every TuyaBLEError handler.
    with pytest.raises(TuyaBLEConnectionLostError):
        future.result()
    assert issubclass(TuyaBLEConnectionLostError, TuyaBLEError)
    assert dev._input_expected_responses == {}


# --- Finding 1: short background rounds with a growing pause ---------------


async def test_background_round_makes_only_a_few_attempts() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    with (
        patch.object(dev, "_try_connect_and_configure", return_value=False) as tries,
        pytest.raises(BleakNotFoundError),
    ):
        await dev._ensure_connected(background=True)

    assert tries.await_count == RECONNECT_ROUND_ATTEMPTS


async def test_user_update_makes_a_few_attempts_then_hands_over() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    with (
        patch.object(dev, "_try_connect_and_configure", return_value=False) as tries,
        pytest.raises(BleakNotFoundError),
    ):
        await dev.update()

    assert tries.await_count == CONNECT_ATTEMPTS
    assert dev._reconnect_task is not None
    await dev.stop()


def _run_failing_rounds(
    dev: Any, rounds: int, on_pause: Any = None
) -> tuple[list[float], Any, Any]:
    """Patch a reconnect loop whose rounds all fail; stop after `rounds` pauses."""
    pauses: list[float] = []

    async def record_pause(delay: float) -> None:
        pauses.append(delay)
        if on_pause is not None:
            on_pause(len(pauses))
        if len(pauses) >= rounds:
            dev._expected_disconnect = True

    ensure = patch.object(dev, "_ensure_connected", side_effect=BleakError("down"))
    wait = patch.object(dev, "_wait_reconnect_pause", side_effect=record_pause)
    return pauses, ensure, wait


async def test_failed_reconnect_round_pauses_before_next_round() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    pauses, ensure, wait = _run_failing_rounds(dev, 1)
    with (
        wait,
        ensure as ensure_mock,
        patch.object(dev, "_spawn_background_task") as spawn,
    ):
        await dev._reconnect()

    assert pauses == [RECONNECT_ROUND_PAUSE]
    assert ensure_mock.await_count == 1
    ensure_mock.assert_awaited_with(background=True)
    # The loop runs inside its own task and never starts another one.
    spawn.assert_not_called()


async def test_reconnect_pause_doubles_up_to_the_cap() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    pauses, ensure, wait = _run_failing_rounds(dev, 8)
    with ensure, wait:
        await dev._reconnect()

    expected: list[float] = []
    pause = RECONNECT_ROUND_PAUSE
    for _ in range(8):
        expected.append(pause)
        pause = min(pause * 2, RECONNECT_PAUSE_MAX)
    assert pauses == expected
    assert pauses[-1] == RECONNECT_PAUSE_MAX


async def test_steady_advertisements_do_not_stop_the_pause_growing() -> None:
    """Two proxies relaying a weak lamp all the time must not reset anything."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    clock = _Clock()
    pauses: list[float] = []
    rounds = 8

    async def pause_with_advert_stream(delay: float) -> None:
        pauses.append(delay)
        wake = asyncio.Event()
        dev._reconnect_wake = wake
        end = clock.now + delay
        while clock.now < end:
            clock.now += 10
            _advertise(dev)
        dev._reconnect_wake = None
        # A pause an advertisement woke would have ended early.
        assert not wake.is_set()
        if len(pauses) >= rounds:
            dev._expected_disconnect = True

    with (
        patch.object(dev, "_now", side_effect=clock),
        patch.object(dev, "_ensure_connected", side_effect=BleakError("down")),
        patch.object(
            dev, "_wait_reconnect_pause", side_effect=pause_with_advert_stream
        ),
    ):
        _advertise(dev)  # the stream is already running when the loop starts
        await dev._reconnect()

    expected: list[float] = []
    pause = RECONNECT_ROUND_PAUSE
    for _ in range(rounds):
        expected.append(pause)
        pause = min(pause * 2, RECONNECT_PAUSE_MAX)
    assert pauses == expected
    assert pauses[-1] == RECONNECT_PAUSE_MAX


async def test_advertisement_after_long_silence_resets_the_pause() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    clock = _Clock()

    def come_back_in_third_pause(count: int) -> None:
        if count == 3:
            clock.now += RECONNECT_ADVERT_SILENCE + RECONNECT_WAKE_MIN_GAP
            _advertise(dev)

    pauses, ensure, wait = _run_failing_rounds(dev, 4, come_back_in_third_pause)
    with patch.object(dev, "_now", side_effect=clock), ensure, wait:
        _advertise(dev)  # seen once at setup, then silent (lamp switched off)
        await dev._reconnect()

    base = RECONNECT_ROUND_PAUSE
    assert pauses == [base, base * 2, base * 4, base]


async def test_advertisement_after_long_silence_ends_a_running_pause() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    clock = _Clock()
    with patch.object(dev, "_now", side_effect=clock):
        _advertise(dev)
        pause = asyncio.ensure_future(dev._wait_reconnect_pause(3600))
        await asyncio.sleep(0)
        clock.now += RECONNECT_ADVERT_SILENCE + RECONNECT_WAKE_MIN_GAP
        _advertise(dev)

        await asyncio.wait_for(pause, 1)


async def test_second_wake_inside_the_minimum_gap_is_ignored() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    clock = _Clock()
    with patch.object(dev, "_now", side_effect=clock):
        _advertise(dev)  # first sighting: counts as a wake
        dev._reconnect_pause = RECONNECT_PAUSE_MAX
        pause = asyncio.ensure_future(dev._wait_reconnect_pause(3600))
        await asyncio.sleep(0)

        # Silent long enough to count as back, but too soon after the last wake.
        clock.now += RECONNECT_ADVERT_SILENCE + 1
        assert clock.now < RECONNECT_WAKE_MIN_GAP
        _advertise(dev)
        await asyncio.sleep(0)
        assert not pause.done()
        assert dev._reconnect_pause == RECONNECT_PAUSE_MAX

        # After another silence and outside the gap, the wake is honoured.
        clock.now += max(RECONNECT_ADVERT_SILENCE, RECONNECT_WAKE_MIN_GAP) + 1
        _advertise(dev)
        await asyncio.wait_for(pause, 1)
        assert dev._reconnect_pause == RECONNECT_ROUND_PAUSE


async def test_successful_connection_resets_the_reconnect_pause() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    dev._reconnect_pause = RECONNECT_PAUSE_MAX
    dev._client = cast(Any, FakeBleakClient(is_connected=True))
    dev._is_paired = True

    dev._log_connection_status()

    assert dev._reconnect_pause == RECONNECT_ROUND_PAUSE


async def test_failed_rounds_do_not_warn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    _pauses, ensure, wait = _run_failing_rounds(dev, 3)
    with caplog.at_level(logging.DEBUG), ensure, wait:
        await dev._reconnect()

    warnings = [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and "Reconnect" in r.getMessage()
    ]
    # The outage itself is reported once, by _connect_with_retries().
    assert warnings == []


async def test_no_new_round_when_stopped_during_pause() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))

    async def stop_during_pause(_delay: float) -> None:
        dev._expected_disconnect = True

    with (
        patch.object(
            dev, "_ensure_connected", side_effect=BleakError("down")
        ) as ensure,
        patch.object(dev, "_wait_reconnect_pause", side_effect=stop_during_pause),
    ):
        await dev._reconnect()

    assert ensure.await_count == 1


async def test_round_without_error_but_not_connected_keeps_looping() -> None:
    """A link that drops right after pairing must not end the loop."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    rounds = 0
    pauses: list[float] = []

    async def ensure(**_kwargs: Any) -> None:
        nonlocal rounds
        rounds += 1
        # Round 1 returns without an error, but the link is already gone.
        if rounds == 2:
            _make_ready(dev)

    async def record_pause(delay: float) -> None:
        pauses.append(delay)

    with (
        patch.object(dev, "_ensure_connected", side_effect=ensure),
        patch.object(dev, "_wait_reconnect_pause", side_effect=record_pause),
    ):
        await dev._reconnect()

    assert rounds == 2
    assert pauses == [RECONNECT_ROUND_PAUSE]


async def test_stop_during_round_ends_loop_without_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))

    async def stop(**_kwargs: Any) -> None:
        dev._expected_disconnect = True

    with (
        caplog.at_level(logging.WARNING),
        patch.object(dev, "_ensure_connected", side_effect=stop),
        patch.object(dev, "_wait_reconnect_pause") as wait,
    ):
        await dev._reconnect()

    wait.assert_not_called()
    assert "Reconnect failed" not in caplog.text


# --- Finding 2: setup starts the loop with a pause, not a second round ------


async def test_schedule_reconnect_with_delay_pauses_before_first_round() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    order: list[str] = []

    async def pause(delay: float) -> None:
        order.append(f"pause {delay}")

    async def ensure(**_kwargs: Any) -> None:
        order.append("round")
        _make_ready(dev)

    with (
        patch.object(dev, "_wait_reconnect_pause", side_effect=pause),
        patch.object(dev, "_ensure_connected", side_effect=ensure),
    ):
        dev.schedule_reconnect(RECONNECT_ROUND_PAUSE)
        task = dev._reconnect_task
        assert task is not None
        await task

    assert order == [f"pause {RECONNECT_ROUND_PAUSE}", "round"]


async def test_public_schedule_reconnect_starts_one_loop() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    started = asyncio.Event()

    async def fake_reconnect(_delay: float = 0.0) -> None:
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


# --- Finding 3: a handshake write failure never forks the reconnect task ----


async def test_handshake_write_failure_keeps_a_single_reconnect_task() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    dev.initialize_with_credentials(make_credentials())
    in_pause = asyncio.Event()

    async def establish() -> FakeBleakClient:
        return _failing_write_client()

    async def long_pause(_delay: float) -> None:
        in_pause.set()
        await asyncio.sleep(3600)

    with (
        patch.object(dev, "_try_establish_connection", side_effect=establish),
        patch.object(dev, "_wait_reconnect_pause", side_effect=long_pause),
        patch.object(
            dev, "_spawn_background_task", wraps=dev._spawn_background_task
        ) as spawn,
    ):
        dev.schedule_reconnect()
        first = dev._reconnect_task
        await asyncio.wait_for(in_pause.wait(), 1)

        assert dev._reconnect_task is first
        assert [c.args[1] for c in spawn.call_args_list] == ["reconnect task"]

        await dev.stop()

    assert first is not None
    assert first.cancelled()


# --- Finding 4: a failed write leaves no unretrieved future exception -------


async def test_failed_write_leaves_no_unretrieved_future_exception() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    dev.initialize_with_credentials(make_credentials())
    dev._client = cast(Any, _failing_write_client())
    futures: list[asyncio.Future[int]] = []

    class RecordingDict(dict[int, asyncio.Future[int]]):
        def __setitem__(self, key: int, value: asyncio.Future[int]) -> None:
            futures.append(value)
            super().__setitem__(key, value)

    dev._input_expected_responses = RecordingDict()

    with (
        patch.object(dev, "_schedule_reconnect"),
        pytest.raises(BleakError),
    ):
        await dev._send_packet_while_connected(
            TuyaBLECode.FUN_SENDER_DEVICE_INFO, b"", 0, True
        )

    assert len(futures) == 1
    assert futures[0].done()
    # asyncio logs "Future exception was never retrieved" at ERROR exactly when
    # this flag is still set as the future is garbage-collected.
    assert not futures[0]._log_traceback


# --- Finding 7: a late disconnect from a released client is ignored ---------


async def test_disconnect_from_stale_client_is_ignored() -> None:
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    stale = FakeBleakClient(is_connected=False)
    current = FakeBleakClient(is_connected=True)
    dev._client = cast(Any, current)
    dev._is_paired = True
    future: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    dev._input_expected_responses[3] = future
    fired: list[int] = []
    dev.register_disconnected_callback(lambda: fired.append(1))

    with patch.object(dev, "_schedule_reconnect") as schedule:
        dev._disconnected(cast(Any, stale))

    assert not future.done()
    assert dev._input_expected_responses == {3: future}
    assert dev._client is current
    assert dev._is_paired is True
    assert not fired
    schedule.assert_not_called()
    future.cancel()


async def test_disconnect_with_no_current_client_still_runs() -> None:
    """A drop after the client was cleared, e.g. during stop(), still counts."""
    dev = make_device(manager=FakeBLEManager(make_credentials()))
    dev._expected_disconnect = True
    dev._is_paired = True
    fired: list[int] = []
    dev.register_disconnected_callback(lambda: fired.append(1))

    dev._disconnected(cast(Any, FakeBleakClient(is_connected=False)))

    assert dev._is_paired is False
    assert fired == [1]
