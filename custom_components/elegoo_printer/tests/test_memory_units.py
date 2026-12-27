"""Automatic MB/GB display for remaining printer storage."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.const import UnitOfInformation

from custom_components.elegoo_printer import sensor as sensor_platform
from custom_components.elegoo_printer.definitions import PRINTER_ATTRIBUTES_COMMON


@pytest.fixture
def memory_sensor():
    """Build the shared numeric storage sensor with data in bits."""
    coordinator = MagicMock()
    coordinator.data.attributes.remaining_memory = 0
    description = next(
        item for item in PRINTER_ATTRIBUTES_COMMON if item.key == "remaining_memory"
    )
    sensor = sensor_platform.ElegooPrinterSensor(coordinator, description)
    sensor.hass = MagicMock()
    sensor.entity_id = "sensor.printer_remaining_memory"
    sensor.platform = MagicMock(default_language_platform_translations={})
    sensor.async_write_ha_state = MagicMock()
    return sensor


@pytest.mark.parametrize(
    ("free_bytes", "unit", "value"),
    [
        (None, UnitOfInformation.MEGABYTES, None),
        (0, UnitOfInformation.MEGABYTES, 0),
        (500_000_000, UnitOfInformation.MEGABYTES, 500),
        (999_999_999, UnitOfInformation.MEGABYTES, 999.999999),
        (1_000_000_000, UnitOfInformation.GIGABYTES, 1),
        (5_210_000_000, UnitOfInformation.GIGABYTES, 5.21),
    ],
)
def test_memory_display_threshold(memory_sensor, free_bytes, unit, value):
    """HA converts the numeric bit value into the selected decimal display unit."""
    sensor = memory_sensor
    sensor.coordinator.data.attributes.remaining_memory = (
        free_bytes * 8 if free_bytes is not None else None
    )
    assert sensor.native_unit_of_measurement == UnitOfInformation.BITS
    assert sensor.unit_of_measurement == unit
    if value is None:
        assert sensor.state is None
    else:
        assert float(sensor.state) == pytest.approx(value)


@pytest.fixture
def registered_memory(memory_sensor, monkeypatch):
    """Model an existing entity with HA's previously saved MB suggestion."""
    sensor = memory_sensor
    sensor.registry_entry = SimpleNamespace(
        entity_id=sensor.entity_id,
        options={
            "sensor.private": {"suggested_unit_of_measurement": "MB"},
            "sensor": {"suggested_display_precision": 2},
        },
    )
    registry = MagicMock()

    def update_options(entity_id, domain, options):
        assert entity_id == sensor.entity_id
        sensor.registry_entry.options[domain] = options
        return sensor.registry_entry

    registry.async_update_entity_options.side_effect = update_options
    monkeypatch.setattr(sensor_platform.er, "async_get", lambda _hass: registry)
    sensor.async_registry_entry_updated()
    return sensor, registry


async def test_registered_memory_switches_units_on_updates(registered_memory):
    """Existing MB entities migrate and cross the threshold in either direction."""
    sensor, registry = registered_memory
    sensor.coordinator.data.attributes.remaining_memory = 5_210_000_000 * 8
    await sensor.async_added_to_hass()
    # Deliver the registry change as HA does before publishing the new unit.
    sensor.async_registry_entry_updated()
    assert sensor.unit_of_measurement == "GB"
    assert float(sensor.state) == pytest.approx(5.21)
    registry.async_update_entity_options.assert_called_once()
    registry.async_update_entity_options.reset_mock()

    for free_bytes, unit, value in [
        (5_000_000_000, "GB", 5),
        (500_000_000, "MB", 500),
        (1_000_000_000, "GB", 1),
    ]:
        sensor.coordinator.data.attributes.remaining_memory = free_bytes * 8
        sensor._handle_coordinator_update()
        sensor.async_registry_entry_updated()
        assert sensor.unit_of_measurement == unit
        assert float(sensor.state) == pytest.approx(value)
    assert registry.async_update_entity_options.call_count == 2


@pytest.mark.parametrize("chosen_unit", ["MB", "GB"])
async def test_memory_preserves_explicit_user_unit(registered_memory, chosen_unit):
    """An explicit display-unit selection remains in control across updates."""
    sensor, registry = registered_memory
    sensor.registry_entry.options["sensor"]["unit_of_measurement"] = chosen_unit
    sensor.async_registry_entry_updated()
    registry.async_update_entity_options.reset_mock()
    await sensor.async_added_to_hass()
    for free_bytes in (5_210_000_000, 500_000_000):
        sensor.coordinator.data.attributes.remaining_memory = free_bytes * 8
        sensor._handle_coordinator_update()
        assert sensor.unit_of_measurement == chosen_unit
        divisor = 1_000_000 if chosen_unit == "MB" else 1_000_000_000
        assert float(sensor.state) == pytest.approx(free_bytes / divisor)
    registry.async_update_entity_options.assert_not_called()
