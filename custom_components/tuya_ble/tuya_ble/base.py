"""Tuya BLE device protocol implementation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
import hashlib
import json
import logging
import time
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    BleakNotFoundError,
    establish_connection,
)
from Crypto.Cipher import AES

from .const import (
    CHARACTERISTIC_NOTIFY,
    CONNECT_ATTEMPTS,
    DISCONNECT_TIMEOUT,
    MANUFACTURER_DATA_ID,
    PAIRING_REQUEST_LENGTH,
    RECONNECT_ADVERT_SILENCE,
    RECONNECT_PAUSE_MAX,
    RECONNECT_ROUND_ATTEMPTS,
    RECONNECT_ROUND_PAUSE,
    RECONNECT_WAKE_MIN_GAP,
    SERVICE_UUID,
    DPType,
    TuyaBLECode,
    TuyaBLEDataPointType,
)
from .datapoints import TuyaBLEDataPoint, TuyaBLEDataPoints
from .exceptions import TuyaBLEConnectionLostError, TuyaBLEDeviceError
from .manager import AbstractTuyaBLEDeviceManager, TuyaBLEDeviceCredentials
from .protocol_mixin import (
    BLE_CONNECTION_EXCEPTIONS,
    BLEAK_EXCEPTIONS,
    TuyaBLEProtocol,
)

_LOGGER = logging.getLogger(__name__)

global_connect_lock = asyncio.Lock()


@dataclass(frozen=True)
class TuyaBLEAdvertisementInfo:
    """Identity data decoded from a Tuya BLE advertisement."""

    product_id: str | None
    uuid: str
    is_bound: bool
    protocol_version: int


def decode_tuya_ble_advertisement(
    advertisement_data: AdvertisementData,
) -> TuyaBLEAdvertisementInfo | None:
    """Decode product and device identity from a Tuya BLE advertisement."""
    if not advertisement_data.service_data or not advertisement_data.manufacturer_data:
        return None
    raw_product_id = advertisement_data.service_data.get(SERVICE_UUID)
    raw_manufacturer_data = advertisement_data.manufacturer_data.get(
        MANUFACTURER_DATA_ID
    )
    if (
        not raw_product_id
        or len(raw_product_id) <= 1
        or raw_product_id[0] != 0
        or not raw_manufacturer_data
        or len(raw_manufacturer_data) <= 6
    ):
        return None

    product_id = raw_product_id[1:]
    encrypted_uuid = raw_manufacturer_data[6:]
    if len(encrypted_uuid) % AES.block_size:
        return None

    try:
        key = hashlib.md5(product_id, usedforsecurity=False).digest()
        cipher = AES.new(key, AES.MODE_CBC, key)  # noqa: S5542
        uuid = cipher.decrypt(encrypted_uuid).rstrip(b"\x00").decode("utf-8")
    except ValueError:
        return None
    if not uuid:
        return None
    return TuyaBLEAdvertisementInfo(
        product_id=(
            product_id.decode("utf-8")
            if product_id.isascii() and product_id.decode("ascii").isprintable()
            else None
        ),
        uuid=uuid,
        is_bound=(raw_manufacturer_data[0] & 0x80) != 0,
        protocol_version=raw_manufacturer_data[1],
    )


@dataclass
class TuyaBLEDeviceFunction:
    """Models a code, DP and values for a device data point."""

    code: str
    dp_id: int
    type: DPType
    values: str | dict[str, Any] | list[Any] | None = field(default=None)

    def __setattr__(
        self, name: str, value: str | dict[str, Any] | list[Any] | None
    ) -> None:
        if name == "values" and isinstance(value, str):
            # Only containers are unwrapped: a scalar JSON document stays a str,
            # so an int or bool from the cloud can't reach DPType(...) lookups
            # that expect str | dict | list | None.
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                pass
            else:
                if isinstance(parsed, (dict, list)):
                    value = parsed
        super().__setattr__(name, value)


class TuyaBLEDevice(TuyaBLEProtocol):
    """Represents a Tuya BLE device and manages its BLE connection."""

    def __init__(
        self,
        device_manager: AbstractTuyaBLEDeviceManager,
        ble_device: BLEDevice,
        advertisement_data: AdvertisementData | None = None,
    ) -> None:
        """Initialize device state, connection locks, and credential buffers."""
        self.device_manager = device_manager
        self._device_info: TuyaBLEDeviceCredentials | None = None
        self._ble_device = ble_device
        self._ble_device_callback: Callable[[], BLEDevice | None] | None = None
        self._advertisement_data = advertisement_data
        self._operation_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._client: BleakClientWithServiceCache | None = None
        self._expected_disconnect = False
        self._connected_callbacks: list[Callable[[], None]] = []
        self._callbacks: list[Callable[[list[TuyaBLEDataPoint]], None]] = []
        self._disconnected_callbacks: list[Callable[[], None]] = []
        self._current_seq_num = 1
        self._seq_num_lock = asyncio.Lock()

        self._is_bound = False
        self._flags = 0
        self._protocol_version = 2

        self._device_version: str = ""
        self._protocol_version_str: str = ""
        self._hardware_version: str = ""

        self._auth_key: bytes | None = None
        self._local_key: bytes | None = None
        self._login_key: bytes | None = None
        self._session_key: bytes | None = None

        self._is_paired = False

        self._input_buffer: bytearray | None = None
        self._input_expected_packet_num = 0
        self._input_expected_length = 0
        self._input_reassembly_deadline = 0.0
        self._input_expected_responses: dict[int, asyncio.Future[int]] = {}
        self._uuid: str = ""

        self._datapoints = TuyaBLEDataPoints(self)
        self._function: dict[str, TuyaBLEDeviceFunction] = {}
        self._status_range: dict[str, TuyaBLEDeviceFunction] = {}

        self._reconnect_task: asyncio.Task[None] | None = None
        self._reconnect_pause = RECONNECT_ROUND_PAUSE
        self._reconnect_wake: asyncio.Event | None = None
        self._last_advertisement: float | None = None
        self._last_advertisement_wake: float | None = None
        self._connect_owner: asyncio.Task[Any] | None = None
        self._connect_aborted = False
        self._outage_reported = False
        self._send_response_tasks: set[asyncio.Task[None]] = set()

    def set_ble_device_and_advertisement_data(
        self, ble_device: BLEDevice, advertisement_data: AdvertisementData
    ) -> None:
        """Update the underlying BLE device and advertisement data after a new scan.

        An advertisement after a silence means the device came back, so the
        background reconnect loop starts over with its shortest pause and ends
        a running one. See `_advertisement_means_back` for the guards.
        """
        self._ble_device = ble_device
        self._advertisement_data = advertisement_data
        if self._advertisement_means_back():
            self._reset_reconnect_backoff()

    def _advertisement_means_back(self) -> bool:
        """Record an advertisement; return True if it should wake the loop.

        Only an advertisement after RECONNECT_ADVERT_SILENCE seconds of silence
        counts, and at most one per RECONNECT_WAKE_MIN_GAP seconds, so a steady
        stream from a weak device seen by several proxies resets nothing.
        """
        now = self._now()
        last, self._last_advertisement = self._last_advertisement, now
        if last is not None and now - last < RECONNECT_ADVERT_SILENCE:
            return False
        last_wake = self._last_advertisement_wake
        if last_wake is not None and now - last_wake < RECONNECT_WAKE_MIN_GAP:
            return False
        self._last_advertisement_wake = now
        return True

    @staticmethod
    def _now() -> float:
        """Return the event loop's monotonic time (time.monotonic outside a loop)."""
        try:
            return asyncio.get_running_loop().time()
        except RuntimeError:
            return time.monotonic()

    def set_ble_device_callback(
        self, callback: Callable[[], BLEDevice | None] | None
    ) -> None:
        """Set a source of a fresh BLEDevice, asked before every connect attempt.

        Home Assistant passes ``bluetooth.async_ble_device_from_address`` here.
        Under Home Assistant this changes little: its client wrapper picks the
        proxy by address when it connects, and bleak-retry-connector 4.7.1
        does not read ``ble_device_callback``. It is kept because it is
        harmless, and a plain bleak client does connect to the device given.
        """
        self._ble_device_callback = callback

    def _current_ble_device(self) -> BLEDevice:
        """Return a fresh BLEDevice if one is available, else the cached one."""
        if self._ble_device_callback is not None:
            fresh = self._ble_device_callback()
            if fresh is not None:
                return fresh
        return self._ble_device

    def _has_connectable_path(self) -> bool:
        """Return whether any adapter or proxy can currently connect to the device.

        Without a callback there is no way to tell, so assume there is one.
        """
        return (
            self._ble_device_callback is None or self._ble_device_callback() is not None
        )

    async def initialize(self) -> None:
        """Initialize the device by loading credentials and decoding advertisements."""
        _LOGGER.debug("%s: Initializing", self.address)
        if await self._update_device_info():
            self._decode_advertisement_data()

    def initialize_with_credentials(
        self, credentials: TuyaBLEDeviceCredentials
    ) -> None:
        """Initialize the device with pre-built credentials (no cloud needed)."""
        _LOGGER.debug("%s: Initializing with stored credentials", self.address)
        self._device_info = credentials
        local_key = credentials.local_key.encode()
        if len(local_key) < 6:
            raise TuyaBLEDeviceError(0)
        self._local_key = local_key[:6]
        self._login_key = hashlib.md5(self._local_key, usedforsecurity=False).digest()
        self.append_functions(
            credentials.functions if credentials.functions else [],
            credentials.status_range if credentials.status_range else [],
        )
        self._decode_advertisement_data()

    def _build_pairing_request(self) -> bytes:
        result = bytearray()
        if self._device_info is None or self._local_key is None:
            raise TuyaBLEDeviceError(0)

        result += self._device_info.uuid.encode()
        result += self._local_key
        result += self._device_info.device_id.encode()
        if len(result) > PAIRING_REQUEST_LENGTH:
            _LOGGER.error(
                "%s: Pairing request of %d bytes exceeds the %d byte frame",
                self.address,
                len(result),
                PAIRING_REQUEST_LENGTH,
            )
            raise TuyaBLEDeviceError(0)

        return bytes(result).ljust(PAIRING_REQUEST_LENGTH, b"\x00")

    async def pair(self) -> None:
        """Send pairing request."""
        await self._send_packet(
            TuyaBLECode.FUN_SENDER_PAIR, self._build_pairing_request()
        )

    async def update(self) -> None:
        """Request the current device status."""
        _LOGGER.debug("%s: Updating", self.address)
        await self._send_packet(TuyaBLECode.FUN_SENDER_DEVICE_STATUS, b"")

    async def _update_device_info(self) -> bool:
        if self._device_info is None:
            if self.device_manager:
                self._device_info = await self.device_manager.get_device_credentials(
                    self._ble_device.address
                )
            if self._device_info:
                local_key = self._device_info.local_key.encode()
                if len(local_key) < 6:
                    raise TuyaBLEDeviceError(0)
                self._local_key = local_key[:6]
                self._login_key = hashlib.md5(
                    self._local_key, usedforsecurity=False
                ).digest()
                self.append_functions(
                    self._device_info.functions if self._device_info.functions else [],
                    self._device_info.status_range
                    if self._device_info.status_range
                    else [],
                )

        return self._device_info is not None

    def _decode_advertisement_data(self) -> None:
        """Decode the advertisement data from the BLE device."""
        if not self._advertisement_data:
            return

        if (
            manufacturer_data := self._advertisement_data.manufacturer_data.get(
                MANUFACTURER_DATA_ID
            )
        ) and len(manufacturer_data) > 6:
            self._is_bound = (manufacturer_data[0] & 0x80) != 0
            self._protocol_version = manufacturer_data[1]

        if advert := decode_tuya_ble_advertisement(self._advertisement_data):
            self._uuid = advert.uuid

    @property
    def address(self) -> str:
        """Return the Bluetooth MAC address of the device."""
        return self._ble_device.address

    @property
    def name(self) -> str:
        """Get the name of the device."""
        if self._device_info:
            return self._device_info.device_name or self._ble_device.address
        return self._ble_device.name or self._ble_device.address

    @property
    def cloud_name(self) -> str:
        """Get the cloud-configured device name, if any."""
        if self._device_info:
            return self._device_info.device_name or ""
        return ""

    @property
    def advertised_name(self) -> str:
        """Get the Bluetooth-advertised device name, if any."""
        return self._ble_device.name or ""

    @property
    def rssi(self) -> int | None:
        """Return the latest RSSI signal strength from advertisement data, or None."""
        if self._advertisement_data:
            return self._advertisement_data.rssi
        return None

    @property
    def uuid(self) -> str:
        """Return the device UUID."""
        if self._device_info is not None:
            return self._device_info.uuid
        return ""

    @property
    def local_key(self) -> str:
        """Return the device local key."""
        if self._device_info is not None:
            return self._device_info.local_key
        return ""

    @property
    def category(self) -> str:
        """Return the device category."""
        if self._device_info is not None:
            return self._device_info.category
        return ""

    @property
    def device_id(self) -> str:
        """Return the device ID."""
        if self._device_info is not None:
            return self._device_info.device_id
        return ""

    @property
    def product_id(self) -> str:
        """Return the product ID."""
        if self._device_info is not None:
            return self._device_info.product_id
        return ""

    @property
    def product_model(self) -> str:
        """Return the product model."""
        if self._device_info is not None:
            return self._device_info.product_model or ""
        return ""

    @property
    def product_name(self) -> str:
        """Return the product name."""
        if self._device_info is not None:
            return self._device_info.product_name or ""
        return ""

    @property
    def device_version(self) -> str:
        """Return the device firmware version."""
        return self._device_version

    @property
    def hardware_version(self) -> str:
        """Return the hardware version."""
        return self._hardware_version

    @property
    def protocol_version(self) -> str:
        """Return the protocol version string."""
        return self._protocol_version_str

    @property
    def function(self) -> dict[str, TuyaBLEDeviceFunction]:
        """Return the device function definitions."""
        return self._function

    @property
    def status_range(self) -> dict[str, TuyaBLEDeviceFunction]:
        """Return the device status range definitions."""
        return self._status_range

    def append_functions(
        self,
        function: list[dict[str, Any]] | None,
        status_range: list[dict[str, Any]] | None,
    ) -> None:
        """Parse and store function/status_range credential lists."""
        self._append_function_list(function, self._function, "function")
        self._append_function_list(status_range, self._status_range, "status")

    def _append_function_list(
        self,
        entries: list[dict[str, Any]] | None,
        target: dict[str, TuyaBLEDeviceFunction],
        kind: str,
    ) -> None:
        """Populate a function/status_range dict, skipping entries with no DP ID."""
        if not entries:
            return
        for f in entries:
            dpcode = f.get("code")
            if dpcode and "dp_id" in f:
                target[dpcode] = TuyaBLEDeviceFunction(**f)
            elif dpcode:
                _LOGGER.warning(
                    "%s: Ignoring %s metadata without a DP ID for %s",
                    self.address,
                    kind,
                    dpcode,
                )

    @property
    def datapoints(self) -> TuyaBLEDataPoints:
        """Get datapoints exposed by device."""
        return self._datapoints

    def get_or_create_datapoint(
        self,
        dp_id: int,
        dp_type: TuyaBLEDataPointType,
        value: bytes | bool | int | str | None = None,
    ) -> TuyaBLEDataPoint:
        """Return an existing datapoint by ID, or create and register a new one."""
        return self._datapoints.get_or_create(dp_id, dp_type, value)

    def _fire_connected_callbacks(self) -> None:
        """Invoke all registered connected callbacks, isolating each."""
        for callback in self._connected_callbacks:
            try:
                callback()
            except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                _LOGGER.warning(
                    "%s: Connected callback failed", self.address, exc_info=True
                )

    def register_connected_callback(
        self, callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Register a callback to be called when the device connects."""

        def unregister_callback() -> None:
            with suppress(ValueError):
                self._connected_callbacks.remove(callback)

        self._connected_callbacks.append(callback)
        return unregister_callback

    def register_callback(
        self,
        callback: Callable[[list[TuyaBLEDataPoint]], None],
    ) -> Callable[[], None]:
        """Register a callback to be called when the state changes."""

        def unregister_callback() -> None:
            with suppress(ValueError):
                self._callbacks.remove(callback)

        self._callbacks.append(callback)
        return unregister_callback

    def _fire_disconnected_callbacks(self) -> None:
        """Invoke all registered disconnected callbacks, isolating each."""
        for callback in self._disconnected_callbacks:
            try:
                callback()
            except Exception:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                _LOGGER.warning(
                    "%s: Disconnected callback failed", self.address, exc_info=True
                )

    def register_disconnected_callback(
        self, callback: Callable[[], None]
    ) -> Callable[[], None]:
        """Register a callback to be called when device disconnected."""

        def unregister_callback() -> None:
            with suppress(ValueError):
                self._disconnected_callbacks.remove(callback)

        self._disconnected_callbacks.append(callback)
        return unregister_callback

    async def stop(self) -> None:
        """Stop the TuyaBLE and cancel any in-flight background tasks."""
        _LOGGER.debug("%s: Stop", self.address)
        # Set before touching any lock, otherwise an in-flight connect holds
        # _connect_lock and stop() blocks behind its whole retry loop.
        self._expected_disconnect = True
        # The attempt itself can still take minutes, whichever task runs it.
        owner = self._connect_owner
        if owner is not None and owner is not asyncio.current_task():
            self._connect_aborted = owner.cancel()
        for task in self._background_tasks():
            if not task.done():
                task.cancel()
        await self._execute_disconnect()
        for task in self._background_tasks():
            with suppress(asyncio.CancelledError, Exception):
                await task

    def _background_tasks(self) -> tuple[asyncio.Task[None], ...]:
        """Snapshot the currently tracked background tasks."""
        return tuple(
            task
            for task in (
                self._reconnect_task,
                *self._send_response_tasks,
            )
            if task is not None
        )

    def _disconnected(self, client: BleakClientWithServiceCache) -> None:
        """Handle BLE disconnection: fire callbacks and reconnect."""
        if self._client is not None and client is not self._client:
            # A late callback from a client already released, e.g. after a
            # failed handshake: it must not fail the current link's responses.
            _LOGGER.debug("%s: Ignoring disconnect of a stale client", self.address)
            return
        was_paired = self._is_paired
        self._is_paired = False
        # A dropped link never delivers the awaited responses: fail them now
        # instead of letting each sender wait the full RESPONSE_WAIT_TIMEOUT.
        self._cancel_pending_responses()
        self._fire_disconnected_callbacks()
        if self._expected_disconnect:
            _LOGGER.debug(
                "%s: Disconnected from device; RSSI: %s",
                self.address,
                self.rssi,
            )
            return
        self._client = None
        _LOGGER.warning(
            "%s: Device unexpectedly disconnected; RSSI: %s",
            self.address,
            self.rssi,
        )
        if was_paired:
            _LOGGER.debug(
                "%s: Scheduling reconnect; RSSI: %s",
                self.address,
                self.rssi,
            )
            self._schedule_reconnect()

    async def _execute_disconnect(self) -> None:
        """Execute disconnection."""
        self._expected_disconnect = True
        self._cancel_pending_responses()
        async with self._connect_lock:
            client = self._client
            self._client = None
            if client and client.is_connected:
                await client.stop_notify(CHARACTERISTIC_NOTIFY)
                await client.disconnect()
        async with self._seq_num_lock:
            self._current_seq_num = 1

    def _cancel_pending_responses(self) -> None:
        """Fail every awaited response so no sender waits for its full timeout."""
        pending = list(self._input_expected_responses.items())
        self._input_expected_responses.clear()
        for seq_num, future in pending:
            if not future.done():
                future.set_exception(TuyaBLEConnectionLostError())
            _LOGGER.debug(
                "%s: Cancelled pending response for packet #%s", self.address, seq_num
            )

    async def _ensure_connected(self, background: bool = False) -> None:
        """Ensure connection to device is established.

        ``background`` marks a round of the reconnect loop: it makes only
        RECONNECT_ROUND_ATTEMPTS attempts and does not start another loop.
        """
        if self._expected_disconnect:
            return
        if self._connect_lock.locked():
            # Expected whenever a command and a background round meet; it only
            # means this caller waits, so it is not worth a warning.
            _LOGGER.debug(
                "%s: Connection already in progress,"
                " waiting for it to complete; RSSI: %s",
                self.address,
                self.rssi,
            )
        if self._is_ready():
            return
        async with self._connect_lock:
            if self._is_ready():
                return
            self._connect_owner = owner = asyncio.current_task()
            try:
                await self._connect_with_retries(background)
            except asyncio.CancelledError:
                # stop() cancels the attempt, not the service call or update
                # that happens to run it. A cancellation from elsewhere counts.
                if not self._connect_aborted or owner is None or owner.uncancel():
                    raise
            finally:
                self._connect_owner = None
                self._connect_aborted = False
        self._log_connection_status()

    def _is_ready(self) -> bool:
        """Return True if the device is connected and paired."""
        return bool(self._client and self._client.is_connected and self._is_paired)

    async def _try_connect_and_configure(self) -> bool:
        """Try one connection + handshake cycle. Returns True on success."""
        client = await self._try_establish_connection()
        if client is None:
            return False
        self._client = client
        configured = False
        try:
            configured = (
                await self._try_start_notifications()
                and await self._try_send_device_info()
                and await self._try_send_pairing()
            )
        finally:
            # Also on cancellation, which would otherwise leak the link.
            if not configured:
                await self._release_failed_client(client)
        return configured

    async def _release_failed_client(self, client: BleakClientWithServiceCache) -> None:
        """Drop a link whose handshake or write failed.

        Tuya BLE devices accept a single connection and stop advertising while
        it is held, so a leaked link makes the device unreachable for every
        later attempt until it is power-cycled.
        """
        if self._client is client:
            self._client = None
        if not client.is_connected:
            return
        _LOGGER.debug("%s: Releasing the failed connection", self.address)
        with suppress(*BLE_CONNECTION_EXCEPTIONS):
            await asyncio.wait_for(client.disconnect(), DISCONNECT_TIMEOUT)

    async def _connect_with_retries(self, background: bool = False) -> None:
        """Make a bounded number of connect attempts, raising on failure.

        A background reconnect round makes RECONNECT_ROUND_ATTEMPTS attempts. A
        command or update makes CONNECT_ATTEMPTS and then leaves the device to
        the reconnect loop. Without a connectable path no attempt can succeed,
        so none is made and the connect lock stays free for other devices.
        """
        attempts = RECONNECT_ROUND_ATTEMPTS if background else CONNECT_ATTEMPTS
        for _ in range(attempts):
            if self._expected_disconnect:
                return
            if not self._has_connectable_path():
                _LOGGER.debug(
                    "%s: No connectable adapter or proxy in range", self.address
                )
                break
            if await self._try_connect_and_configure():
                return
        if self._expected_disconnect:
            return
        self._report_outage()
        if not background:
            self._schedule_reconnect(RECONNECT_ROUND_PAUSE)
        raise BleakNotFoundError()

    def _report_outage(self) -> None:
        """Warn once per outage; the details of every attempt are logged at debug."""
        _LOGGER.log(
            logging.DEBUG if self._outage_reported else logging.WARNING,
            "%s: Unable to connect, retrying in the background; RSSI: %s. "
            "Check power, range and that a connectable Bluetooth proxy is nearby",
            self.address,
            self.rssi,
        )
        self._outage_reported = True

    async def _try_establish_connection(
        self,
    ) -> BleakClientWithServiceCache | None:
        """Try to establish a BLE connection. Returns client or None."""
        try:
            async with global_connect_lock:
                _LOGGER.debug("%s: Connecting; RSSI: %s", self.address, self.rssi)
                client = await establish_connection(
                    BleakClientWithServiceCache,
                    self._current_ble_device(),
                    self.address,
                    self._disconnected,
                    use_services_cache=True,
                    ble_device_callback=self._current_ble_device,
                )
        except BleakNotFoundError:
            _LOGGER.debug(
                "%s: device not found, not in range, or poor RSSI: %s",
                self.address,
                self.rssi,
                exc_info=True,
            )
            return None
        except BLEAK_EXCEPTIONS:
            _LOGGER.debug("%s: communication failed", self.address, exc_info=True)
            return None
        except BLE_CONNECTION_EXCEPTIONS:
            _LOGGER.debug("%s: unexpected error", self.address, exc_info=True)
            return None

        if client and client.is_connected:
            _LOGGER.debug("%s: Connected; RSSI: %s", self.address, self.rssi)
            return client
        return None

    async def _try_start_notifications(self) -> bool:
        """Start GATT notifications. Returns True on success."""
        if not self._client or not self._client.is_connected:
            return False
        try:
            await self._client.start_notify(
                CHARACTERISTIC_NOTIFY, self._safe_notification_handler
            )
            return True
        except BLE_CONNECTION_EXCEPTIONS as err:
            self._client = None
            _LOGGER.warning(
                "%s: starting notifications failed, retrying: %s",
                self.address,
                err,
            )
            return False

    async def _try_send_device_info(self) -> bool:
        """Send device info request. Returns True on success."""
        if not self._client or not self._client.is_connected:
            return False
        _LOGGER.debug("%s: Sending device info request", self.address)
        try:
            if not await self._send_packet_while_connected(
                TuyaBLECode.FUN_SENDER_DEVICE_INFO,
                bytes(0),
                0,
                True,
            ):
                self._client = None
                _LOGGER.error(
                    "%s: Sending device info request failed",
                    self.address,
                )
                return False
            return True
        except BLE_CONNECTION_EXCEPTIONS:
            self._client = None
            _LOGGER.warning(
                "%s: Sending device info request failed",
                self.address,
                exc_info=True,
            )
            return False

    async def _try_send_pairing(self) -> bool:
        """Send pairing request. Returns True on success."""
        if not self._client or not self._client.is_connected:
            return False
        _LOGGER.debug("%s: Sending pairing request", self.address)
        try:
            if not await self._send_packet_while_connected(
                TuyaBLECode.FUN_SENDER_PAIR,
                self._build_pairing_request(),
                0,
                True,
            ):
                self._client = None
                _LOGGER.error(
                    "%s: Sending pairing request failed",
                    self.address,
                )
                return False
            return True
        except BLE_CONNECTION_EXCEPTIONS:
            self._client = None
            _LOGGER.warning(
                "%s: Sending pairing request failed",
                self.address,
                exc_info=True,
            )
            return False

    def _log_connection_status(self) -> None:
        """Log final connection status after setup."""
        if not self._client:
            _LOGGER.error("%s: No client device", self.address)
            return
        if not self._client.is_connected:
            _LOGGER.error("%s: Not connected", self.address)
            return
        if self._is_paired:
            _LOGGER.log(
                logging.INFO if self._outage_reported else logging.DEBUG,
                "%s: Successfully connected",
                self.address,
            )
            self._outage_reported = False
            self._reset_reconnect_backoff()
            self._fire_connected_callbacks()
        else:
            _LOGGER.error("%s: Connected but not paired", self.address)

    async def _reconnect(self, delay: float = 0.0) -> None:
        """Reconnect in short rounds with a growing pause between them.

        Each round makes RECONNECT_ROUND_ATTEMPTS connect attempts. After a
        failed round the loop pauses, starting at RECONNECT_ROUND_PAUSE and
        doubling up to RECONNECT_PAUSE_MAX; an advertisement after a silence
        resets the pause and ends it early. ``delay`` pauses before the first
        round. The loop stays inside this one task and never reschedules.
        """
        pause = delay
        while not self._expected_disconnect:
            if pause > 0:
                await self._wait_reconnect_pause(pause)
                if self._expected_disconnect:
                    return
            if await self._reconnect_round() or self._expected_disconnect:
                return
            pause = self._reconnect_pause
            self._reconnect_pause = min(pause * 2, RECONNECT_PAUSE_MAX)
            _LOGGER.debug(
                "%s: Reconnect failed, retrying in %.0f s", self.address, pause
            )

    async def _reconnect_round(self) -> bool:
        """Run one background connect round. Returns True if the device is ready.

        No exception is not enough: the link can drop between the pairing
        reply and this task resuming, and then the loop must go on.
        """
        _LOGGER.debug("%s: Reconnect, ensuring connection", self.address)
        async with self._seq_num_lock:
            self._current_seq_num = 1
        try:
            await self._ensure_connected(background=True)
        except BLE_CONNECTION_EXCEPTIONS:
            # Includes TuyaBLEError, e.g. no session key or no device info: the
            # device stays unreachable until those are resolved, so keep retrying
            # rather than leaving it permanently disconnected.
            _LOGGER.debug("%s: Reconnect round failed", self.address, exc_info=True)
            return False
        _LOGGER.debug("%s: Reconnect, connection ensured", self.address)
        return self._is_ready()

    async def _wait_reconnect_pause(self, delay: float) -> None:
        """Wait up to ``delay`` seconds; `_reset_reconnect_backoff` ends it early."""
        wake = asyncio.Event()
        self._reconnect_wake = wake
        try:
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), delay)
        finally:
            self._reconnect_wake = None

    def _reset_reconnect_backoff(self) -> None:
        """Start the reconnect pause over at its base value and end a running one."""
        self._reconnect_pause = RECONNECT_ROUND_PAUSE
        if self._reconnect_wake is not None:
            self._reconnect_wake.set()

    def schedule_reconnect(self, delay: float = 0.0) -> None:
        """Start the background reconnect loop unless one is already pending.

        ``delay`` pauses before the first round, e.g. after a caller has just
        run a full connect round of its own.
        """
        self._schedule_reconnect(delay)
