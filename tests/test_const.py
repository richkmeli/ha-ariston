"""Tests for Ariston constants and derived values."""

from __future__ import annotations

from unittest.mock import MagicMock

from ariston.const import (
    ConsumptionProperties,
    ConsumptionTimeInterval,
    ConsumptionType,
    DeviceProperties,
)
from homeassistant.util import dt as dt_util

from custom_components.ariston.const import (
    ARISTON_NUMBER_TYPES,
    ARISTON_SENSOR_TYPES,
    _daily_energy,
    _energy_last_reset,
    _estimated_power,
    _get_ch_heat_request,
    _get_dhw_flame,
)


def _entity(rated_power_w, is_heating):
    entity = MagicMock()
    entity.coordinator.rated_power_w = rated_power_w
    entity.device.is_heating = is_heating
    return entity


def test_estimated_power_disabled_without_rated_power():
    """No rated power configured means no power estimate."""
    assert _estimated_power(_entity(None, True)) is None


def test_estimated_power_while_heating():
    """The resistor draws the rated power while heating."""
    assert _estimated_power(_entity(1500, True)) == 1500


def test_estimated_power_while_idle():
    """No power draw when the water heater is not heating."""
    assert _estimated_power(_entity(1500, False)) == 0


def test_estimated_power_unknown_state():
    """A missing heating state is reported as no consumption."""
    assert _estimated_power(_entity(1500, None)) == 0


def _energy_entity(sequences):
    entity = MagicMock()
    entity.device.consumptions_sequences = sequences
    return entity


def test_daily_energy_sums_hourly_series():
    """Today's total is the sum of the hourly values, not the last one."""
    sequences = [
        {
            "k": ConsumptionType.DOMESTIC_HOT_WATER_ELECTRICITY.value,
            "p": ConsumptionTimeInterval.LAST_DAY.value,
            "v": [0, 0, 0.5, 1.25, 0, 0.25],
        }
    ]

    assert (
        _daily_energy(
            _energy_entity(sequences), ConsumptionType.DOMESTIC_HOT_WATER_ELECTRICITY
        )
        == 2.0
    )


def test_daily_energy_ignores_other_series():
    """Only the matching consumption type and period are used."""
    sequences = [
        {"k": ConsumptionType.CENTRAL_HEATING_GAS.value, "p": 2, "v": [5]},
        {
            "k": ConsumptionType.DOMESTIC_HOT_WATER_ELECTRICITY.value,
            "p": ConsumptionTimeInterval.LAST_WEEK.value,
            "v": [7],
        },
    ]

    assert (
        _daily_energy(
            _energy_entity(sequences), ConsumptionType.DOMESTIC_HOT_WATER_ELECTRICITY
        )
        is None
    )


def test_daily_energy_missing_series():
    """A device without metering has no consumption sequence."""
    assert (
        _daily_energy(
            _energy_entity([]), ConsumptionType.DOMESTIC_HOT_WATER_ELECTRICITY
        )
        is None
    )


def test_daily_energy_skips_empty_and_null_values():
    """Empty series and null samples do not break the sum."""
    sequences = [
        {
            "k": ConsumptionType.DOMESTIC_HOT_WATER_ELECTRICITY.value,
            "p": ConsumptionTimeInterval.LAST_DAY.value,
            "v": [None, 1.0],
        }
    ]

    assert (
        _daily_energy(
            _energy_entity(sequences), ConsumptionType.DOMESTIC_HOT_WATER_ELECTRICITY
        )
        == 1.0
    )
    sequences[0]["v"] = []
    assert (
        _daily_energy(
            _energy_entity(sequences), ConsumptionType.DOMESTIC_HOT_WATER_ELECTRICITY
        )
        is None
    )


def test_energy_last_reset_is_local_midnight():
    """Daily counters reset at the start of the local day."""
    last_reset = _energy_last_reset(_energy_entity([]))

    assert last_reset.tzinfo is not None
    assert (last_reset.hour, last_reset.minute, last_reset.second) == (0, 0, 0)
    assert last_reset.date() == dt_util.now().date()


def test_dhw_temperature_sensors_use_device_unit():
    """DHW sensors follow the unit reported by GALEVO/BSB devices."""
    entity = MagicMock()
    entity.device.water_heater_temperature_unit = "°F"

    for key in (
        DeviceProperties.DHW_STORAGE_TEMPERATURE,
        DeviceProperties.DHW_TEMP,
    ):
        description = next(
            description
            for description in ARISTON_SENSOR_TYPES
            if description.key == key
        )
        assert description.get_native_unit_of_measurement(entity) == "°F"


def test_ch_heat_request_reflects_zone_value():
    """The zoned CH heat request binary sensor reads its own zone."""
    entity = MagicMock()
    entity.zone = 2
    entity.device.get_zone_heat_request_value.return_value = 1

    assert _get_ch_heat_request(entity) is True
    entity.device.get_zone_heat_request_value.assert_called_once_with(2)


def test_dhw_flame_estimated_only_without_heating_request():
    """A flame with no zone heat request is attributed to DHW."""
    entity = MagicMock()
    entity.device.is_flame_on_value = True
    entity.device.zone_numbers = [1, 2]

    entity.device.get_zone_heat_request_value.side_effect = [False, False]
    assert _get_dhw_flame(entity) is True

    entity.device.get_zone_heat_request_value.side_effect = [True, False]
    assert _get_dhw_flame(entity) is False


def test_dhw_flame_estimated_is_off_without_flame():
    """No flame means no DHW flame estimate."""
    entity = MagicMock()
    entity.device.is_flame_on_value = False

    assert _get_dhw_flame(entity) is False


def test_energy_cost_step_is_fine_grained():
    """Energy costs accept sub-cent tariffs."""
    descriptions = {
        description.key: description for description in ARISTON_NUMBER_TYPES
    }

    assert descriptions[ConsumptionProperties.ELEC_COST].native_step == 0.0001
    assert descriptions[ConsumptionProperties.GAS_COST].native_step == 0.0001


def _nuos_pump_entity(model, values):
    from ariston.const import SystemType, WheType

    entity = _energy_entity(
        [
            {
                "k": ConsumptionType.DOMESTIC_HOT_WATER_HEATING_PUMP_ELECTRICITY.value,
                "p": ConsumptionTimeInterval.LAST_DAY.value,
                "v": values,
            }
        ]
    )
    entity.device.system_type = SystemType.VELIS
    entity.device.whe_type = WheType.NuosSplit
    entity.device.whe_model_type = model
    return entity


def test_nuos_split_model_6_pump_sums_todays_two_hour_buckets():
    """Model 6 (upstream #598) and 7 use rolling two-hour buckets.

    Only buckets assigned to the current local day count; summing the
    whole 24-bucket series would report roughly two days as today.
    """
    import datetime as dt
    import zoneinfo

    brussels = zoneinfo.ZoneInfo("Europe/Brussels")
    previous_tz = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(brussels)
    try:
        pump = ConsumptionType.DOMESTIC_HOT_WATER_HEATING_PUMP_ELECTRICITY
        for model in (6, 7):
            entity = _nuos_pump_entity(model, [0.1] * 24)
            for hour in (14, 15):
                now = dt.datetime(2026, 11, 28, hour, 5, tzinfo=brussels)
                assert _daily_energy(entity, pump, now=now) == 0.7

            # The cloud rotates one slot after 15:00 UTC; newest is 0.2.
            entity = _nuos_pump_entity(model, [0.1] * 23 + [0.2])
            now = dt.datetime(2026, 11, 28, 17, 5, tzinfo=brussels)
            assert _daily_energy(entity, pump, now=now) == 0.9
    finally:
        dt_util.set_default_time_zone(previous_tz)


def test_nuos_split_other_models_keep_hourly_series_sum():
    """Models other than 6/7 keep the fork's hourly-series behaviour."""
    pump = ConsumptionType.DOMESTIC_HOT_WATER_HEATING_PUMP_ELECTRICITY
    entity = _nuos_pump_entity(5, [0.1] * 24)

    assert _daily_energy(entity, pump) == 2.4
