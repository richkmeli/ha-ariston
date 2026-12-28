"""Support for Ariston switches."""

from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant

from ariston.const import VelisDeviceProperties

from . import AristonConfigEntry
from .const import ARISTON_SWITCH_TYPES, AristonSwitchEntityDescription
from .coordinator import DeviceDataUpdateCoordinator
from .entity import AristonEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: AristonConfigEntry, async_add_entities
) -> None:
    """Set up the Ariston switches from config entry."""
    ariston_switches: list[AristonSwitch] = []
    for description in ARISTON_SWITCH_TYPES:
        coordinator: DeviceDataUpdateCoordinator | None = entry.runtime_data.get(
            description.coordinator
        )
        if coordinator is None:
            continue
        if coordinator.device and coordinator.device.are_device_features_available(
            description.device_features,
            description.system_types,
            description.whe_types,
        ):
            ariston_switches.append(
                AristonSwitch(
                    coordinator,
                    description,
                )
            )

    async_add_entities(ariston_switches)


class AristonSwitch(AristonEntity, SwitchEntity):
    """Base class for specific ariston switches."""

    def __init__(
        self,
        coordinator: DeviceDataUpdateCoordinator,
        description: AristonSwitchEntityDescription,
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator, description)

    @property
    def is_on(self):
        """Return true if switch is on."""
        return self.entity_description.get_is_on(self)

    async def _async_set(self, value: bool) -> None:
        """Apply the write and verify the power switch on the next poll."""
        if self.entity_description.key == VelisDeviceProperties.ON:
            await self.coordinator.async_apply_write(
                "power",
                value,
                lambda: self.entity_description.set_value(self, value),
            )
        else:
            await self.coordinator.async_guarded_write(
                lambda: self.entity_description.set_value(self, value)
            )
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs) -> None:
        """Turn the switch on."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs) -> None:
        """Turn the device off."""
        await self._async_set(False)
