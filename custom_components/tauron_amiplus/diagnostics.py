import datetime
import json
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import (CONF_ENERGY_STORAGE_RESET_DATE, CONF_KIND, CONF_NOTIFY_DEVICE, CONF_SCAN_INTERVAL,
                    CONF_SETTLEMENT_FACTOR, CONF_SHOW_12_MONTHS, CONF_SHOW_BALANCED, CONF_SHOW_BALANCED_YEAR,
                    CONF_SHOW_CONFIGURABLE, CONF_SHOW_CONFIGURABLE_DATE, CONF_SHOW_GENERATION, CONF_STORE_STATISTICS,
                    CONF_TARIFF, DEFAULT_SETTLEMENT_FACTOR, DOMAIN, KIND_OUTAGE)
from .energy_storage import calculate_monthly_window
from .history_import import async_get_statistics_readings, statistic_id
from .typing_helpers import TauronAmiplusConfigEntry

_LOGGER = logging.getLogger(__name__)
HISTORY_DAYS = 800


def mask_meter_id(meter_id: str | None) -> str | None:
    if not meter_id:
        return None
    meter_id = str(meter_id)
    return "***" + meter_id[-3:] if len(meter_id) > 3 else "***"


def redact(value: Any, meter_id: str | None, *secrets: str | None) -> Any:
    """Round-trip through JSON replacing the meter id and other secrets in every string."""
    text = json.dumps(value, default=str)
    replacements = [(meter_id, mask_meter_id(meter_id))] + [(secret, "***") for secret in secrets]
    for secret, replacement in replacements:
        if secret:
            text = text.replace(json.dumps(str(secret))[1:-1], replacement)
    return json.loads(text)


def monthly_sums(readings: list[dict[str, Any]]) -> dict[str, float]:
    sums: dict[str, float] = {}
    for reading in readings:
        period = str(reading.get("Date", ""))[:7]
        try:
            value = float(reading.get("EC"))
        except (TypeError, ValueError):
            continue
        if len(period) == 7:
            sums[period] = round(sums.get(period, 0.0) + value, 3)
    return dict(sorted(sums.items()))


def build_storage_diagnostics(generation: list[dict[str, Any]], consumption: list[dict[str, Any]],
                              today: datetime.date, factor: float,
                              reset_date: datetime.date | None) -> dict[str, Any]:
    """Monthly sums plus the storage calculation exactly as the sensor performs it."""
    result: dict[str, Any] = {
        "monthly_generation_kwh": monthly_sums(generation),
        "monthly_consumption_kwh": monthly_sums(consumption),
    }
    for name, window_start in (("configured_window", reset_date), ("rolling_12_months", None)):
        try:
            state, value, accuracy = calculate_monthly_window(generation, consumption, today,
                                                              settlement_factor=factor, window_start=window_start)
            result[name] = {"storage_kwh": value, "accuracy": accuracy, **state}
        except Exception as err:  # diagnostics must never fail
            result[name] = {"error": str(err)}
    return result


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: TauronAmiplusConfigEntry) -> dict[str, Any]:
    return await get_config_entry_diagnostics(hass, entry)


async def get_config_entry_diagnostics(hass: HomeAssistant, entry: TauronAmiplusConfigEntry) -> dict[str, Any]:
    if entry.data.get(CONF_KIND) == KIND_OUTAGE:
        return {
            "kind": KIND_OUTAGE,
            "scan_interval": entry.options.get(CONF_SCAN_INTERVAL),
            "notify_device_configured": bool(entry.options.get(CONF_NOTIFY_DEVICE)),
            "outages_announced": len(entry.runtime_data.data["outages"]),
        }

    coordinator = entry.runtime_data.coordinator
    meter_id = coordinator.meter_id
    today = datetime.date.today()

    try:
        end = datetime.datetime.now(datetime.timezone.utc)
        start = end - datetime.timedelta(days=HISTORY_DAYS)
        generation = await async_get_statistics_readings(hass, statistic_id(meter_id, "netto_oze"), start, end)
        consumption = await async_get_statistics_readings(hass, statistic_id(meter_id, "netto"), start, end)
        storage = build_storage_diagnostics(generation, consumption, today, coordinator.settlement_factor,
                                            coordinator.energy_storage_reset_date)
        storage["recorder_hours"] = {"generation": len(generation), "consumption": len(consumption)}
    except Exception as err:
        _LOGGER.debug("Diagnostics: failed to read the Recorder", exc_info=True)
        storage = {"error": str(err)}

    sensor_state = None
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"tauron_{meter_id}_domowy_magazyn_energii")
    if entity_id and (state := hass.states.get(entity_id)):
        sensor_state = {"state": state.state, "attributes": dict(state.attributes)}

    result = {
        "meter_id": mask_meter_id(meter_id),
        "tariff": entry.data.get(CONF_TARIFF),
        "detected_tariff": getattr(coordinator.data, "tariff", None),
        "options": {
            CONF_SHOW_GENERATION: entry.options.get(CONF_SHOW_GENERATION, False),
            CONF_SHOW_12_MONTHS: entry.options.get(CONF_SHOW_12_MONTHS, False),
            CONF_SHOW_BALANCED: entry.options.get(CONF_SHOW_BALANCED, False),
            CONF_SHOW_BALANCED_YEAR: entry.options.get(CONF_SHOW_BALANCED_YEAR, False),
            CONF_SHOW_CONFIGURABLE: entry.options.get(CONF_SHOW_CONFIGURABLE, False),
            CONF_SHOW_CONFIGURABLE_DATE: str(entry.options.get(CONF_SHOW_CONFIGURABLE_DATE) or ""),
            CONF_STORE_STATISTICS: entry.options.get(CONF_STORE_STATISTICS, False),
            CONF_SETTLEMENT_FACTOR: entry.options.get(CONF_SETTLEMENT_FACTOR, DEFAULT_SETTLEMENT_FACTOR),
            CONF_ENERGY_STORAGE_RESET_DATE: str(entry.options.get(CONF_ENERGY_STORAGE_RESET_DATE) or ""),
        },
        "last_update_success": coordinator.last_update_success,
        "update_interval": str(coordinator.update_interval),
        "energy_storage_sensor": sensor_state,
        "energy_storage": storage,
    }
    return redact(result, meter_id, getattr(coordinator, "meter_name", None))
