"""Light platform for Tuya BLE RGB and color-temperature lights."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.light import (
    LightEntity,
    LightEntityDescription,
)
from homeassistant.components.light.const import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_HS_COLOR,
    ColorMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import color as color_util

from .const import DOMAIN
from .device_registry import EntityDescriptor, get_registry
from .devices import (
    TuyaBLECoordinator,
    TuyaBLEData,
    TuyaBLEEntity,
    TuyaBLEProductInfo,
)
from .tuya_ble import TuyaBLEDataPointType, TuyaBLEDevice
from .util import remap_value

# Tuya "work_mode" enum indices. BLE carries enum values as integers, so the
# names ("white", "colour") cannot be serialized as DT_ENUM.
WORK_MODE_WHITE = 0
WORK_MODE_COLOUR = 1

# The colour temperature range the data point scale spans.
MIN_MIREDS = 153
MAX_MIREDS = 370


@dataclass
class TuyaBLELightMapping:
    """Mapping of Tuya BLE data points to a Home Assistant light entity."""

    description: LightEntityDescription
    switch_dp_id: int = 0
    brightness_dp_id: int = 0
    color_temp_dp_id: int = 0
    color_data_dp_id: int = 0
    color_mode_dp_id: int = 0
    brightness_min: int = 0
    brightness_max: int = 255
    color_temp_min: int = 0
    color_temp_max: int = 100


@dataclass
class TuyaBLECategoryLightMapping:
    """Container for product-specific and default light mappings."""

    products: dict[str, list[TuyaBLELightMapping]] | None = None
    mapping: list[TuyaBLELightMapping] | None = None


def _light_description(desc: EntityDescriptor) -> LightEntityDescription:
    """Build a LightEntityDescription from a registry descriptor."""
    return LightEntityDescription(
        key=desc.translation_key or "light",
        name=desc.name,
        icon=desc.icon,
    )


def _build_light_mapping(desc: EntityDescriptor) -> TuyaBLELightMapping:
    """Construct a light mapping from a registry descriptor."""
    extra = desc.extra
    kwargs: dict[str, Any] = {"description": _light_description(desc)}
    for field_name in (
        "switch_dp_id",
        "brightness_dp_id",
        "color_temp_dp_id",
        "color_data_dp_id",
        "color_mode_dp_id",
        "brightness_min",
        "brightness_max",
        "color_temp_min",
        "color_temp_max",
    ):
        if field_name in extra:
            kwargs[field_name] = extra[field_name]
    return TuyaBLELightMapping(**kwargs)


def _build_mapping() -> dict[str, TuyaBLECategoryLightMapping]:
    """Build the light mappings dict from the device registry."""
    registry = get_registry()
    result: dict[str, TuyaBLECategoryLightMapping] = {}
    for device_entities in registry.products.values():
        descriptors = device_entities.get("light")
        if not descriptors:
            continue
        category_mapping = result.setdefault(
            device_entities.category,
            TuyaBLECategoryLightMapping(products={}),
        )
        assert category_mapping.products is not None
        category_mapping.products[device_entities.product_id] = [
            _build_light_mapping(desc) for desc in descriptors
        ]
    for category, defaults in registry.category_defaults.items():
        default_descriptors = defaults.get("light")
        if not default_descriptors:
            continue
        category_mapping = result.setdefault(
            category, TuyaBLECategoryLightMapping(products={})
        )
        category_mapping.mapping = [
            _build_light_mapping(desc) for desc in default_descriptors
        ]
    return result


mapping: dict[str, TuyaBLECategoryLightMapping] = _build_mapping()


def get_mapping_by_device(device: TuyaBLEDevice) -> list[TuyaBLELightMapping]:
    """Get the light mappings for a device."""
    category = mapping.get(device.category)
    if category is not None and category.products is not None:
        product_mapping = category.products.get(device.product_id)
        if product_mapping is not None:
            return product_mapping
        if category.mapping is not None:
            return category.mapping
        return []
    return []


def _to_ha_brightness(value: int, low: int, high: int) -> int:
    """Scale a device brightness to 0-255, clamping reports outside its range."""
    return min(255, max(0, round(remap_value(value, low, high, 0, 255))))


class TuyaBLELight(TuyaBLEEntity, LightEntity):
    """Representation of a Tuya BLE Light."""

    entity_description: LightEntityDescription

    # Home Assistant offers this range, so it has to match the scale below:
    # its default minimum of 2000 K would map to a negative data point value.
    _attr_min_color_temp_kelvin = color_util.color_temperature_mired_to_kelvin(
        MAX_MIREDS
    )
    _attr_max_color_temp_kelvin = color_util.color_temperature_mired_to_kelvin(
        MIN_MIREDS
    )

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: TuyaBLECoordinator,
        device: TuyaBLEDevice,
        product: TuyaBLEProductInfo,
        light_mapping: TuyaBLELightMapping,
    ) -> None:
        super().__init__(hass, coordinator, device, product, light_mapping.description)
        self._mapping = light_mapping
        self._attr_supported_color_modes: set[ColorMode] = set()

        if self._mapping.color_data_dp_id != 0:
            self._attr_supported_color_modes.add(ColorMode.HS)
        if self._mapping.color_temp_dp_id != 0:
            self._attr_supported_color_modes.add(ColorMode.COLOR_TEMP)
        if self._mapping.brightness_dp_id != 0 and not self._attr_supported_color_modes:
            self._attr_supported_color_modes.add(ColorMode.BRIGHTNESS)
        if not self._attr_supported_color_modes:
            self._attr_supported_color_modes = {ColorMode.ONOFF}

    @callback
    def _handle_coordinator_update(self) -> None:
        """Write HA state — all properties read datapoints on demand."""
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        """Return true if light is on."""
        if self._mapping.switch_dp_id != 0:
            datapoint = self.device.datapoints[self._mapping.switch_dp_id]
            if datapoint is not None:
                return bool(datapoint.value)
        return False

    @property
    def brightness(self) -> int | None:
        """Return the brightness of the light (0-255)."""
        if self.color_mode == ColorMode.HS:
            color_data = self._get_color_data()
            if color_data is not None:
                _h, _s, v = color_data
                return _to_ha_brightness(v, 0, 1000)

        if self._mapping.brightness_dp_id == 0:
            return None
        datapoint = self.device.datapoints[self._mapping.brightness_dp_id]
        if datapoint is None:
            return None
        return _to_ha_brightness(
            int(datapoint.value),
            self._mapping.brightness_min,
            self._mapping.brightness_max,
        )

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in Kelvin."""
        if self._mapping.color_temp_dp_id == 0:
            return None
        datapoint = self.device.datapoints[self._mapping.color_temp_dp_id]
        if datapoint is None:
            return None
        mireds = remap_value(
            int(datapoint.value),
            self._mapping.color_temp_min,
            self._mapping.color_temp_max,
            MIN_MIREDS,
            MAX_MIREDS,
            reverse=True,
        )
        return color_util.color_temperature_mired_to_kelvin(round(mireds))

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """Return the HS color."""
        if self.color_mode != ColorMode.HS:
            return None
        color_data = self._get_color_data()
        if color_data is None:
            return None
        h, s, _v = color_data
        return (
            remap_value(h, 0, 360, 0, 360),
            remap_value(s, 0, 1000, 0, 100),
        )

    @property
    def color_mode(self) -> ColorMode:
        """Return the current color mode."""
        if self._mapping.color_mode_dp_id != 0 and self._mapping.color_data_dp_id != 0:
            datapoint = self.device.datapoints[self._mapping.color_mode_dp_id]
            if datapoint is not None and str(datapoint.value).lower() not in (
                "white",
                str(WORK_MODE_WHITE),
            ):
                return ColorMode.HS
        if self._mapping.color_temp_dp_id != 0:
            return ColorMode.COLOR_TEMP
        if self._mapping.brightness_dp_id != 0:
            return ColorMode.BRIGHTNESS
        return ColorMode.ONOFF

    def _requested_hs_color(self, kwargs: dict[str, Any]) -> tuple[float, float] | None:
        """Return the colour to write, or None when the call needs no colour write.

        In colour mode the brightness is part of the colour data point, and the
        white brightness data point has no visible effect. A call that changes
        only the brightness therefore rewrites the current colour.
        """
        if self._mapping.color_data_dp_id == 0:
            return None
        if ATTR_HS_COLOR in kwargs:
            hs_color: tuple[float, float] = kwargs[ATTR_HS_COLOR]
            return hs_color
        if ATTR_BRIGHTNESS in kwargs and ATTR_COLOR_TEMP_KELVIN not in kwargs:
            return self.hs_color
        return None

    def turn_on(self, **kwargs: Any) -> None:
        """Turn on the light."""
        commands: list[dict[str, Any]] = []

        if self._mapping.switch_dp_id != 0:
            commands.append({
                "dp_id": self._mapping.switch_dp_id,
                "dp_type": TuyaBLEDataPointType.DT_BOOL,
                "value": True,
            })

        # The device has a single work mode, so a colour wins over a colour
        # temperature given in the same call.
        hs_color = self._requested_hs_color(kwargs)

        if (
            hs_color is None
            and ATTR_COLOR_TEMP_KELVIN in kwargs
            and self._mapping.color_temp_dp_id != 0
        ):
            if self._mapping.color_mode_dp_id != 0:
                commands.append({
                    "dp_id": self._mapping.color_mode_dp_id,
                    "dp_type": TuyaBLEDataPointType.DT_ENUM,
                    "value": WORK_MODE_WHITE,
                })
            mireds = color_util.color_temperature_kelvin_to_mired(
                kwargs[ATTR_COLOR_TEMP_KELVIN]
            )
            value = round(
                remap_value(
                    min(MAX_MIREDS, max(MIN_MIREDS, mireds)),
                    MIN_MIREDS,
                    MAX_MIREDS,
                    self._mapping.color_temp_min,
                    self._mapping.color_temp_max,
                    reverse=True,
                )
            )
            commands.append({
                "dp_id": self._mapping.color_temp_dp_id,
                "dp_type": TuyaBLEDataPointType.DT_VALUE,
                "value": value,
            })

        if hs_color is not None:
            if self._mapping.color_mode_dp_id != 0:
                commands.append({
                    "dp_id": self._mapping.color_mode_dp_id,
                    "dp_type": TuyaBLEDataPointType.DT_ENUM,
                    "value": WORK_MODE_COLOUR,
                })
            # Full brightness while none is known: 0 would show no light at all.
            brightness = kwargs.get(ATTR_BRIGHTNESS, self.brightness or 255)
            h = round(hs_color[0])
            s = round(remap_value(hs_color[1], 0, 100, 0, 1000))
            v = round(remap_value(brightness, 0, 255, 0, 1000))
            commands.append({
                "dp_id": self._mapping.color_data_dp_id,
                "dp_type": TuyaBLEDataPointType.DT_STRING,
                "value": f"{h:04x}{s:04x}{v:04x}",
            })
        elif ATTR_BRIGHTNESS in kwargs and self._mapping.brightness_dp_id != 0:
            value = round(
                remap_value(
                    kwargs[ATTR_BRIGHTNESS],
                    0,
                    255,
                    self._mapping.brightness_min,
                    self._mapping.brightness_max,
                )
            )
            commands.append({
                "dp_id": self._mapping.brightness_dp_id,
                "dp_type": TuyaBLEDataPointType.DT_VALUE,
                "value": value,
            })

        if commands:
            self.send_multiple_dp_values([
                (command["dp_id"], command["dp_type"], command["value"])
                for command in commands
            ])

    def turn_off(self, **kwargs: Any) -> None:
        """Turn off the light."""
        if self._mapping.switch_dp_id != 0:
            self.send_multiple_dp_values([
                (self._mapping.switch_dp_id, TuyaBLEDataPointType.DT_BOOL, False)
            ])

    def _get_color_data(self) -> tuple[int, int, int] | None:
        """Parse the color data DP value into (h, s, v)."""
        if self._mapping.color_data_dp_id == 0:
            return None
        datapoint = self.device.datapoints[self._mapping.color_data_dp_id]
        if datapoint is None or not datapoint.value:
            return None
        status_data = str(datapoint.value)
        if len(status_data) == 12:
            h = int(status_data[:4], 16)
            s = int(status_data[4:8], 16)
            v = int(status_data[8:], 16)
            return (h, s, v)
        return None


async def async_setup_entry(  # noqa: S7503
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Tuya BLE lights."""
    data: TuyaBLEData = hass.data[DOMAIN][entry.entry_id]
    mappings = get_mapping_by_device(data.device)
    entities: list[TuyaBLELight] = []
    for light_mapping in mappings:
        entities.append(
            TuyaBLELight(
                hass,
                data.coordinator,
                data.device,
                data.product,
                light_mapping,
            )
        )
    async_add_entities(entities)
