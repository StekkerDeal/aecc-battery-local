"""DataUpdateCoordinator for the AECC Battery (Local TCP) integration."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.config_entries import UnknownEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .cleaners import CLEANERS, CleanerContext
from .const import (
    BRAND_AEG,
    DATA_MODBUS_CARRY,
    DEFAULT_BRAND_PROFILE,
    DOMAIN,
    MAX_REGISTER_POWER_DEFAULT,
    MIN_POLL_INTERVAL,
    MODBUS_BLOCKS,
    MODBUS_REFRESH_INTERVAL,
    MODBUS_REGISTERS,
    MODBUS_TRANSPORT_SEPARATE,
    MODBUS_TRANSPORT_SHARED,
    MODE_CUSTOM,
    MODE_REGISTERS,
    MODE_SELF_CONSUMPTION,
    POLL_INTERVAL,
    REG_AI_SMART_CHARGE,
    REG_AI_SMART_DISC,
    REG_CONTROL_TIME1,
    REG_CUSTOM_MODE,
    REG_EMS_ENABLE,
    REG_MAX_FEED_POWER,
    REG_MAX_SOC,
    REG_MIN_SOC,
    REG_SCHEDULE_MODE,
    SCHEDULE_MODE_CUSTOM,
    SCHEDULE_MODE_CUSTOM_AEG,
    WIFI_RSSI_REFRESH_INTERVAL,
)
from .tcp_client import AeccTcpClient, ModbusException

_LOGGER = logging.getLogger(__name__)


def _i16(word: int) -> int:
    """Signed 16-bit value of a Modbus register word."""
    return word - 0x10000 if word & 0x8000 else word


def _u32_low_first(low: int, high: int) -> int:
    """Two-register counter as the device stores it: low word first."""
    return low | (high << 16)


# ── Unified field mapping ─────────────────────────────────────────────────────
# Maps canonical sensor keys to
#   (summary_field, summary_scale, storage_field, storage_scale, aggregate_mode).
# System values read the summary field (SSumInfoList) when present, else
# aggregate the Storage_list entries (one per unit, mostly deciwatts) with the
# given scale. summary_field is None where no summary field matches a straight
# aggregate of the units.
# ──────────────────────────────────────────────────────────────────────────────

_AGG_SUM = "sum"
_AGG_AVG = "avg"

_FIELD_MAP: dict[str, tuple[str | None, float, str, float, str]] = {
    "battery_soc": ("AverageBatteryAverageSOC", 1.0, "BatterySoc", 1.0, _AGG_AVG),
    "ac_charging_power": ("TotalACChargePower", 1.0, "AcChargingPower", 0.1, _AGG_SUM),
    "battery_discharging_power": ("TotalBatteryOutputPower", 1.0, "BatteryDischargingPower", 0.1, _AGG_SUM),
    # TotalChargePower is not the unit sum (DC-side, after losses) - always sum.
    "battery_charging_power": (None, 1.0, "BatteryChargingPower", 0.1, _AGG_SUM),
    "pv_power": ("TotalPVPower", 1.0, "PvChargingPower", 0.1, _AGG_SUM),
    "pv_charging_power": ("TotalPVChargePower", 1.0, "PvChargingPower", 0.1, _AGG_SUM),
    # MeterTotalActivePower is the site CT meter, not a sum of the units.
    "grid_power": ("MeterTotalActivePower", 1.0, "AcInActivePower", 0.1, _AGG_SUM),
    # Backup power breaks both unit conventions: TotalBackUpPower is 10W units
    # (JET EPS test 2026-07-10: summary 183.2 vs storage 1832 under a ~1830W
    # load) and OffGridLoadPower is watts, not deciwatts (2000W heater test on
    # 2026-04-20).
    "backup_power": ("TotalBackUpPower", 10.0, "OffGridLoadPower", 1.0, _AGG_SUM),
    "pv1_power": (None, 1.0, "Pv1Power", 1.0, _AGG_SUM),
    "pv2_power": (None, 1.0, "Pv2Power", 1.0, _AGG_SUM),
}
# grid_export_power is derived in the sensor from grid_power (positive only).


class AeccBatteryCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(
        self,
        hass: HomeAssistant,
        client: AeccTcpClient,
        device_name: str,
        poll_interval: int = POLL_INTERVAL,
        manufacturer: str = "AECC",
        model: str = "",
        max_charge_power: int = MAX_REGISTER_POWER_DEFAULT,
        max_discharge_power: int = MAX_REGISTER_POWER_DEFAULT,
        brand_profile: dict[str, Any] | None = None,
    ) -> None:
        self.client = client
        self.device_name = device_name
        self._manufacturer = manufacturer
        self._model = model
        self._consecutive_failures: int = 0
        self._last_good_data: dict[str, Any] | None = None
        self._failure_tolerance: int = 5
        # Frame-guard state (issue #15): consecutive suspect frames held back,
        # plus counters surfaced through diagnostics.
        self._suspect_streak: int = 0
        self._suspect_frames_total: int = 0
        self._last_suspect_reason: str | None = None
        self._last_suspect_at: str | None = None
        self.device_serial: str | None = None
        self.firmware_version: str | None = None
        self.device_model: str | None = None
        self.wifi_rssi: int | None = None
        # Monotonic timestamp of the last WiFi RSSI re-read. None until the first
        # refresh; used to throttle the periodic DeviceManagement read.
        self._last_rssi_refresh: float | None = None
        # Modbus telemetry. None until the setup probe has run; the entities
        # only exist when it answered. Values are keyed by register address.
        self.modbus_supported: bool | None = None
        # "shared" (the JSON socket) or "separate" (a connection per round),
        # picked by the probe; None when Modbus is not available.
        self.modbus_transport: str | None = None
        self._modbus_first_block_silent = False
        # Set when setup found the battery busy: the probe runs at the first
        # poll with the battery held idle.
        self._modbus_probe_pending = False
        self.modbus: dict[int, int | float] = {}
        self._last_modbus_refresh: float | None = None
        self._last_modbus_error: str | None = None
        self._commanded_power: int = 0
        self._commanded_direction: str = "Idle"
        # True while what slot 3003 holds is not known: before the initial
        # read parsed it, and after a control write that may not have landed.
        self._control_unknown = True
        self._commanded_min_soc: int = 10
        self._commanded_max_soc: int = 100
        self.max_charge_power: int = max_charge_power
        self.max_discharge_power: int = max_discharge_power
        self.initial_min_soc: int | None = None
        self.initial_max_soc: int | None = None
        self.initial_work_mode: str | None = None
        self.initial_power: int | None = None
        # Single source of truth for the displayed work mode. All three
        # control entities (Work Mode select, Battery Direction, Power
        # slider) read from the coordinator so they never contradict each
        # other. Updated on every successful control write, after which
        # async_update_listeners() refreshes every entity at once.
        self._current_work_mode: str | None = None
        # Per-brand cleaning profile (thresholds for the physics-aware
        # cleaners). Defaults to the conservative "Other" profile so a
        # missing/typo'd brand still gets light protection without rejecting
        # legitimate readings.
        self.brand_profile: dict[str, Any] = dict(brand_profile or DEFAULT_BRAND_PROFILE)
        # State for the cleaner pipeline, last accepted (cleaned) value and
        # timestamp per canonical key. Used for rate-of-change checks and
        # for the hybrid hold-then-unavailable behavior in AeccSensor.
        self._cleaner_last_accepted: dict[str, float] = {}
        self._cleaner_last_accepted_at: dict[str, float] = {}
        # When the first valid frame arrived, for cleaners that need to
        # distinguish the device's warm-up frame from a steady reading.
        self._first_poll_at: float | None = None
        # Rolling audit trail of recent control writes. Surfaced through
        # diagnostics so we can correlate user-reported misbehaviour with
        # the exact register payloads sent and the post-write verify
        # results from the device.
        self._write_history: deque[dict[str, Any]] = deque(maxlen=20)
        # Serializes whole write sequences (attempt + retries). asyncio locks
        # wake waiters FIFO, so writes complete in issue order and a re-sent
        # (stale) payload can never land after a newer command - the client's
        # io_lock only orders individual sends, not multi-attempt sequences.
        self._write_lock = asyncio.Lock()
        # Writes in flight or waiting for the lock. When a newer write is
        # already queued behind the one being verified, its readback would
        # only report the newer payload, so the verify is skipped instead.
        self._pending_writes = 0
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{device_name}",
            update_interval=timedelta(seconds=max(poll_interval, MIN_POLL_INTERVAL)),
        )

    async def _async_setup(self) -> None:
        await self.client.async_connect()

    # Consecutive suspect frames (unit missing / SOC collapsed) held back
    # before a changed frame is accepted as the new reality, so a genuinely
    # removed unit still becomes visible within ~3 polls.
    _SUSPECT_FRAME_TOLERANCE: int = 3
    # A unit SOC reading of 0 is only impossible when the last good SOC was
    # at or above this; a pack at 4% draining to 0 is legitimate.
    _SOC_COLLAPSE_FLOOR: int = 5

    @staticmethod
    def _unit_label(unit: dict[str, Any]) -> str:
        """Non-sensitive unit identifier for logs and diagnostics.

        The stable unit key is the serial number, which must not leak into
        the free-text suspect reason (diagnostics redaction is key-based
        and cannot scrub values). DevAddr first, truncated serial fallback.
        """
        devaddr = unit.get("DevAddr")
        if devaddr is not None:
            return f"DevAddr {devaddr}"
        return f"SN ending {AeccBatteryCoordinator.unit_key(unit)[-4:]}"

    def _frame_suspect_reason(self, raw: dict[str, Any]) -> str | None:
        """Reason this frame is provably faulty vs the last good one, or None.

        Faulty dataloggers serve occasional partial frames (issue #15: a unit
        briefly absent from Storage_list, or present with SOC collapsed to 0).
        Unit presence and SOC are the only safe validity anchors - a power
        value of 0 is legitimate everywhere.
        """
        if self._last_good_data is None:
            return None
        last_units = {self.unit_key(u): u for u in self._last_good_data.get("Storage_list") or []}
        if not last_units:
            return None
        new_units = {self.unit_key(u): u for u in raw.get("Storage_list") or []}
        missing = [self._unit_label(u) for key, u in last_units.items() if key not in new_units]
        if missing:
            return f"unit(s) missing from Storage_list: {', '.join(missing)}"
        for key, unit in new_units.items():
            last_unit = last_units.get(key)
            if last_unit is None:
                continue
            try:
                new_soc = float(unit.get("BatterySoc"))
                last_soc = float(last_unit.get("BatterySoc"))
            except (TypeError, ValueError):
                continue
            if new_soc == 0 and last_soc >= self._SOC_COLLAPSE_FLOOR:
                return f"unit {self._unit_label(unit)} SOC collapsed from {last_soc:g} to 0"
        return None

    async def _async_update_data(self) -> dict[str, Any]:
        raw = await self.client.get_energy_parameters()

        valid = raw is not None and (raw.get("Storage_list") or raw.get("SSumInfoList"))

        if not valid:
            self._consecutive_failures += 1
            if self._consecutive_failures == 1:
                _LOGGER.warning(
                    "Poll response missing expected data (Storage_list/SSumInfoList). "
                    "Raw response keys: %s, raw (truncated): %.500s",
                    list(raw.keys()) if isinstance(raw, dict) else type(raw).__name__,
                    raw,
                )
            if self._consecutive_failures <= self._failure_tolerance and self._last_good_data is not None:
                _LOGGER.debug(
                    "Incomplete/missing poll response (%d/%d) - keeping last known data",
                    self._consecutive_failures,
                    self._failure_tolerance,
                )
                return self._last_good_data
            raise UpdateFailed(
                f"No valid response from {self.client.host}:{self.client.port} "
                f"after {self._consecutive_failures} consecutive failures"
            )

        self._consecutive_failures = 0
        self.note_poll()

        suspect_reason = self._frame_suspect_reason(raw)
        if suspect_reason is not None:
            if self._suspect_streak < self._SUSPECT_FRAME_TOLERANCE:
                self._suspect_streak += 1
                self._suspect_frames_total += 1
                self._last_suspect_reason = suspect_reason
                self._last_suspect_at = datetime.now(UTC).isoformat()
                _LOGGER.info(
                    "Rejecting suspect poll frame (%s) - keeping last good data (%d/%d)",
                    suspect_reason,
                    self._suspect_streak,
                    self._SUSPECT_FRAME_TOLERANCE,
                )
                return self._last_good_data
            _LOGGER.info(
                "Accepting changed poll frame (%s) after %d consecutive suspect polls",
                suspect_reason,
                self._suspect_streak,
            )
        self._suspect_streak = 0

        self._last_good_data = raw
        await self._async_maybe_refresh_rssi()
        await self._async_maybe_run_pending_probe()
        await self._async_maybe_refresh_modbus()
        return raw

    async def _async_maybe_refresh_rssi(self) -> None:
        """Re-read the WiFi RSSI on a throttle, after a good energy poll.

        Only runs when the setup probe already populated ``wifi_rssi`` (i.e. the
        device answers DeviceManagement and reports reg 76), so devices that do
        not support it never pay the extra command or its 3s timeout. A failed
        read leaves the last value in place and never propagates to the poll.
        """
        if self.wifi_rssi is None:
            return
        now = time.monotonic()
        if self._last_rssi_refresh is not None and (now - self._last_rssi_refresh) < WIFI_RSSI_REFRESH_INTERVAL:
            return
        self._last_rssi_refresh = now
        try:
            info = await self.client.get_device_management_info()
        except Exception as exc:  # noqa: BLE001 - never let RSSI refresh fail the poll
            _LOGGER.debug("WiFi RSSI refresh failed: %s", exc)
            return
        if info is not None:
            self._parse_device_management(info)

    def _manual_command_running(self) -> bool:
        """True while Custom / Manual runs a charge or discharge command."""
        return (
            self._current_work_mode == MODE_CUSTOM and self._commanded_direction != "Idle" and self._commanded_power > 0
        )

    def _battery_held_idle(self) -> bool:
        """True while Home Assistant holds the battery idle in Custom / Manual.

        Some firmware drops whatever the battery runs on any Modbus read, its own
        modes included, so the Modbus map is only read when there is nothing to
        drop.
        """
        return (
            self._current_work_mode == MODE_CUSTOM and not self._control_unknown and not self._manual_command_running()
        )

    async def _run_while_held_idle(self, action: Callable[[], Awaitable[None]]) -> bool:
        """Run ``action`` under the write lock when the battery is held idle there.

        Checked under the lock: a command that landed while this waited must
        not be followed by a Modbus read. False when the battery was busy.
        """
        async with self._write_lock:
            if not self._battery_held_idle():
                return False
            await action()
            return True

    @property
    def modbus_paused(self) -> bool:
        """True while Modbus rounds are held back because the battery is not idle."""
        return bool(self.modbus_supported or self._modbus_probe_pending) and not self._battery_held_idle()

    async def async_probe_modbus(self) -> None:
        """Probe the Modbus map at setup, or once the battery is held idle.

        While the battery runs something the probe waits, and the first idle
        poll runs it; when Modbus answers there, the entry reloads once so the
        Modbus entities get created.
        """
        if not await self._run_while_held_idle(self._probe_modbus):
            self._modbus_probe_pending = True
            _LOGGER.debug("Modbus probe waits until the battery is held idle")

    async def _async_maybe_run_pending_probe(self) -> None:
        """Run the probe that setup held back, at the first poll with the battery held idle."""
        if not self._modbus_probe_pending or not self._battery_held_idle():
            return

        async def _probe() -> None:
            self._modbus_probe_pending = False
            try:
                await self._probe_modbus()
            except Exception as exc:  # noqa: BLE001 - never let the probe fail the poll
                self.modbus_supported = False
                self.modbus_transport = None
                self._last_modbus_error = str(exc)
                _LOGGER.debug("Modbus probe failed: %s", exc)

        if not await self._run_while_held_idle(_probe) or not self.modbus_supported or self.config_entry is None:
            return
        entry_id = self.config_entry.entry_id
        # Handed to the reloaded setup, which then needs no probe of its own:
        # it could find the battery busy again and wait for another reload.
        carried = self.hass.data.setdefault(DATA_MODBUS_CARRY, {})
        carried[entry_id] = (self.modbus_transport, dict(self.modbus))
        _LOGGER.info("Modbus telemetry answered after setup, reloading to add its entities")
        try:
            self.hass.config_entries.async_schedule_reload(entry_id)
        except UnknownEntry:
            carried.pop(entry_id, None)

    def adopt_modbus(self, transport: str, values: dict[int, int | float]) -> None:
        """Take over a probe result and its values from before a reload."""
        self.modbus_supported = True
        self.modbus_transport = transport
        self.modbus = dict(values)

    async def _probe_modbus(self) -> None:
        """Find out whether, and over which connection, the device answers the Modbus map.

        The JSON socket first. Silence there, not a refusal, means firmware that
        only answers a connection's first protocol, so the blocks get one try on
        a connection of their own.
        """
        self.modbus_transport = MODBUS_TRANSPORT_SHARED
        supported = await self._refresh_modbus()
        if not supported and self._modbus_first_block_silent:
            self.modbus_transport = MODBUS_TRANSPORT_SEPARATE
            supported = await self._refresh_modbus()
        self.modbus_supported = supported
        if supported:
            _LOGGER.info(
                "Modbus telemetry available (%d registers, %s connection)", len(self.modbus), self.modbus_transport
            )
        else:
            self.modbus_transport = None
            _LOGGER.debug("Modbus telemetry not available: %s", self._last_modbus_error)

    async def _async_maybe_refresh_modbus(self) -> None:
        """Re-read the Modbus blocks on a throttle, after a good energy poll.

        A failed read leaves the previous values in place and never propagates
        to the poll, the same contract as the RSSI refresh. While the battery is
        not held idle the round waits, unstamped, so it runs at the first idle
        poll.
        """
        if not self.modbus_supported or not self._battery_held_idle():
            return
        now = time.monotonic()
        if self._last_modbus_refresh is not None and (now - self._last_modbus_refresh) < MODBUS_REFRESH_INTERVAL:
            return

        async def _round() -> None:
            self._last_modbus_refresh = now
            try:
                await self._refresh_modbus()
            except Exception as exc:  # noqa: BLE001 - never let the Modbus refresh fail the poll
                self._last_modbus_error = str(exc)
                _LOGGER.debug("Modbus refresh failed: %s", exc)

        await self._run_while_held_idle(_round)

    async def _refresh_modbus(self) -> bool:
        """Read every block over the probed connection and decode what answered.

        True when the first block answered. A block the device refuses (exception
        reply) is skipped, since a brand may expose part of the map. A block with
        no usable reply stops the round: the client has closed the socket and
        further frames would go nowhere. The shared try needs a socket that
        started with JSON, and every round closes it, so a closed one is opened
        with a JSON request first.
        """
        self._last_modbus_error = None
        separate = self.modbus_transport == MODBUS_TRANSPORT_SEPARATE
        if not separate and not self.client.json_socket_open:
            await self.client.get_energy_parameters()
        # Without a JSON socket to share, a Modbus-first socket would answer on
        # first-frame firmware and pass the probe as shared.
        results = None
        if separate or self.client.json_socket_open:
            results = await self.client.read_register_blocks(MODBUS_BLOCKS, own_connection=separate)
        if results is None:
            self._modbus_first_block_silent = True
            self._last_modbus_error = "connection failed"
            self._last_modbus_refresh = time.monotonic()
            return False
        self._modbus_first_block_silent = not results or results[0] is None

        words: dict[int, int] = {}
        first_block_ok = False
        for index, ((start, count), result) in enumerate(zip(MODBUS_BLOCKS, results, strict=False)):
            if result is None:
                self._last_modbus_error = f"no reply for {start} x{count}"
                break
            if isinstance(result, ModbusException):
                self._last_modbus_error = f"exception {result.code} for {start} x{count}"
                continue
            if index == 0:
                first_block_ok = True
            words.update(zip(range(start, start + count), result, strict=True))

        for register, (kind, factor) in MODBUS_REGISTERS.items():
            if register not in words:
                continue
            if kind == "u32":
                if register + 1 not in words:
                    continue
                raw = _u32_low_first(words[register], words[register + 1])
            elif kind == "i16":
                raw = _i16(words[register])
            else:
                raw = words[register]
            # The only fractional factor in the map is 0.1, hence one decimal.
            self.modbus[register] = raw if factor == 1 else round(raw * factor, 1)
        self._last_modbus_refresh = time.monotonic()
        return first_block_ok

    @property
    def modbus_refresh_age(self) -> float | None:
        """Seconds since the last Modbus round, None before the first."""
        if self._last_modbus_refresh is None:
            return None
        return time.monotonic() - self._last_modbus_refresh

    # ── Public access to commanded state (used by entity platforms) ──────────

    @property
    def commanded_power(self) -> int:
        return self._commanded_power

    @commanded_power.setter
    def commanded_power(self, value: int) -> None:
        self._commanded_power = value

    @property
    def commanded_direction(self) -> str:
        return self._commanded_direction

    @commanded_direction.setter
    def commanded_direction(self, value: str) -> None:
        self._commanded_direction = value

    @property
    def current_work_mode(self) -> str | None:
        return self._current_work_mode

    @current_work_mode.setter
    def current_work_mode(self, value: str | None) -> None:
        self._current_work_mode = value

    @property
    def max_register_power(self) -> int:
        """Symmetric bound: the larger of the two per-direction limits."""
        return max(self.max_charge_power, self.max_discharge_power)

    @property
    def hub_identifier(self) -> str:
        return self.device_serial or f"{self.client.host}:{self.client.port}"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.hub_identifier)},
            name=self.device_name,
            manufacturer=self._manufacturer,
            model=self._model or self.device_model or None,
            sw_version=self.firmware_version,
            configuration_url="https://github.com/StekkerDeal/aecc-battery-local",
        )

    @property
    def units(self) -> list[dict[str, Any]]:
        """All Storage_list entries - one per physical battery unit."""
        if not self.data:
            return []
        return self.data.get("Storage_list") or []

    @staticmethod
    def unit_key(unit: dict[str, Any]) -> str:
        """Stable unit identity: StorageSN, falling back to DevAddr."""
        sn = unit.get("StorageSN")
        if sn:
            return str(sn).strip()
        return f"addr{unit.get('DevAddr')}"

    def unit_identifier(self, unit: dict[str, Any]) -> str:
        """Registry identifier for one battery unit, namespaced under the hub."""
        return f"{self.hub_identifier}_unit_{self.unit_key(unit)}"

    def unit_device_info(self, unit: dict[str, Any]) -> DeviceInfo:
        """Child DeviceInfo for one battery unit, nested under the hub device."""
        devaddr = unit.get("DevAddr")
        label = devaddr if devaddr is not None else self.unit_key(unit)
        return DeviceInfo(
            identifiers={(DOMAIN, self.unit_identifier(unit))},
            name=f"{self.device_name} Battery {label}",
            manufacturer=self._manufacturer,
            model=self._model or self.device_model or None,
            via_device=(DOMAIN, self.hub_identifier),
        )

    @property
    def summary(self) -> dict[str, Any]:
        return self.data.get("SSumInfoList", {}) if self.data else {}

    def _wall_power_signal_w(self) -> float | None:
        """Best-effort wall-side power magnitude for cleaner physics checks.

        Returns a signed value: positive when the battery is charging,
        negative when discharging. None when neither AECC source has the
        data (cleaners then skip checks that depend on observable flow).

        Aggregates raw Storage_list fields directly to avoid triggering
        nested cleaner calls from get_value, this is the activity signal
        cleaners depend on, not a published sensor value.
        """
        for field in ("AcChargingPower", "BatteryChargingPower"):
            charge = self._aggregate_storage(field, 0.1, _AGG_SUM)
            if charge is not None and charge > 0:
                return charge
        discharge = self._aggregate_storage("BatteryDischargingPower", 0.1, _AGG_SUM)
        if discharge is not None and discharge > 0:
            return -discharge
        # Fall back to the summary fields (Lunergy primary).
        ac = self.summary.get("TotalACChargePower")
        out = self.summary.get("TotalBatteryOutputPower")
        try:
            ac_f = float(ac) if ac is not None else 0.0
            out_f = float(out) if out is not None else 0.0
            if ac_f > 0:
                return ac_f
            if out_f > 0:
                return -out_f
            if ac is not None or out is not None:
                return 0.0
        except (TypeError, ValueError):
            pass
        return None

    def _aggregate_storage(self, field: str, scale: float, mode: str) -> float | None:
        """Aggregate one Storage_list field across all units (sum or avg); None if absent everywhere."""
        values: list[float] = []
        for unit in self.units:
            val = unit.get(field)
            if val is None:
                continue
            try:
                values.append(float(val) * scale)
            except (TypeError, ValueError):
                continue
        if not values:
            return None
        total = sum(values)
        if mode == _AGG_AVG:
            total /= len(values)
        return round(total, 1)

    def _system_value(self, canonical_key: str) -> float | None:
        """Raw (pre-cleaner) system value: summary field first, else aggregate the units."""
        spec = _FIELD_MAP.get(canonical_key)
        if spec is None:
            return None
        summary_field, summary_scale, storage_field, storage_scale, agg_mode = spec
        if summary_field is not None:
            val = self.summary.get(summary_field)
            if val is not None:
                try:
                    return round(float(val) * summary_scale, 1)
                except (TypeError, ValueError):
                    pass
        return self._aggregate_storage(storage_field, storage_scale, agg_mode)

    def get_unit_value(self, unit_key: str, canonical_key: str) -> float | None:
        """Raw per-unit value, located by stable key (never list position) so a
        missing unit reads None instead of a neighbour's data. No cleaner.
        """
        spec = _FIELD_MAP.get(canonical_key)
        if spec is None:
            return None
        _, _, storage_field, storage_scale, _ = spec
        for unit in self.units:
            if self.unit_key(unit) != unit_key:
                continue
            val = unit.get(storage_field)
            if val is None:
                return None
            try:
                return round(float(val) * storage_scale, 1)
            except (TypeError, ValueError):
                return None
        return None

    def battery_power_w(self) -> float | None:
        """Signed battery power, positive = charging: PV in minus what leaves both sockets.

        The energy balance, so Home adds up with Energy Generated as solar.
        TotalGridOutputPower is positive towards the house; the backup socket
        is the second way out, so a grid-fed backup load is not charge. Not
        TotalChargePower: that is cell side, after losses, and 0 while
        discharging. PV is the summary total only; pv_power falls back to
        per-unit PvChargingPower, which is not panel output.
        """
        try:
            grid_output = float(self.summary["TotalGridOutputPower"])
        except (KeyError, TypeError, ValueError):
            return None
        try:
            pv = float(self.summary.get("TotalPVPower", 0))
        except (TypeError, ValueError):
            pv = 0.0
        backup = self.get_value("backup_power") or 0.0
        return round(pv - grid_output - backup, 1)

    def get_value(self, canonical_key: str, default: Any = None) -> Any:
        raw_value = self._system_value(canonical_key)
        if raw_value is None:
            return default

        cleaner = CLEANERS.get(canonical_key)
        if cleaner is None:
            return raw_value

        now = time.time()
        ctx = CleanerContext(
            key=canonical_key,
            raw_value=raw_value,
            last_accepted_value=self._cleaner_last_accepted.get(canonical_key),
            last_accepted_at=self._cleaner_last_accepted_at.get(canonical_key),
            now=now,
            wall_power_w=self._wall_power_signal_w(),
            profile=self.brand_profile,
            seconds_since_first_poll=self._seconds_since_first_poll(now),
        )
        cleaned = cleaner(ctx)
        if cleaned is None:
            _LOGGER.debug(
                "Cleaner rejected %s=%s (last_accepted=%s, wall_power=%s)",
                canonical_key,
                raw_value,
                ctx.last_accepted_value,
                ctx.wall_power_w,
            )
            return None
        # Record the accepted value/timestamp so the next call has fresh
        # state for rate-of-change checks. Only updates on accept.
        self._cleaner_last_accepted[canonical_key] = cleaned
        self._cleaner_last_accepted_at[canonical_key] = ctx.now
        return cleaned

    def note_poll(self) -> None:
        """Record that a valid frame arrived. One call per poll, not per value."""
        if self._first_poll_at is None:
            self._first_poll_at = time.time()

    def _seconds_since_first_poll(self, now: float) -> float | None:
        if self._first_poll_at is None:
            return None
        return now - self._first_poll_at

    def cleaner_last_accepted_at(self, canonical_key: str) -> float | None:
        """Last epoch-second timestamp when this key passed the cleaner.

        AeccSensor uses this for the hybrid hold-then-unavailable behavior:
        once readings have been rejected for longer than the brand's
        ``hold_last_value_seconds``, the entity goes unavailable instead
        of indefinitely showing a stale value.
        """
        return self._cleaner_last_accepted_at.get(canonical_key)

    # Delay between a SET command and the readback that verifies the device
    # actually accepted the change. Some AECC devices apply writes lazily;
    # a too-fast readback can hit the pre-write state and produce false
    # "mismatch" warnings. Half a second is empirically enough for Lunergy
    # and Sunpura without noticeably slowing user-facing UI updates.
    _WRITE_VERIFY_DELAY_SECONDS: float = 0.5

    # Re-sends after an unconfirmed write (issue #12). These dataloggers
    # periodically reset their single TCP connection; a write landing in a
    # reset window comes back unconfirmed (~2% of writes measured on a JET
    # bench unit). Control writes are idempotent, so re-sending is safe.
    # The client has already waited its reconnect cooldown before returning
    # None on a connection error; the extra delay covers the read-timeout
    # path where the socket is kept.
    _WRITE_RETRY_ATTEMPTS: int = 2
    _WRITE_RETRY_DELAY_SECONDS: float = 1.0
    # No retries once the connection-failure streak says sustained outage
    # rather than a reset blip: each extra attempt would burn the escalating
    # reconnect cooldown while newer writes queue behind the write lock.
    _WRITE_RETRY_OUTAGE_STREAK: int = 3

    async def _verify_write(
        self,
        expected: dict[str, str],
        operation: str,
    ) -> list[dict[str, Any]] | None:
        """Re-read registers after a write and warn on mismatch.

        Best-effort verification: the SET response already returned OK
        (otherwise the caller would have logged + returned False), so we
        do NOT change the return value of the calling write method. We
        only surface a WARNING when the device claimed success but the
        actual register state diverges, which is a real failure mode on
        AECC devices under load. Schedule slot strings (the long CSV) are
        log-only and never compared character-for-character because the
        device may normalise whitespace or trailing zeros.

        Returns a list of per-register verify entries (or ``None`` if the
        readback could not be performed) so callers like ``_logged_write``
        can persist the result for diagnostics. Each entry is
        ``{"register", "expected", "actual", "match"}`` where ``match`` is
        ``None`` for the schedule-slot string (log-only).
        """
        try:
            await asyncio.sleep(self._WRITE_VERIFY_DELAY_SECONDS)
            reg_addrs = [int(k) for k in expected.keys()]
            resp = await self.client.get_control_parameters(reg_addrs)
            if resp is None:
                _LOGGER.debug("Write-back verify for %s: no response (skipping)", operation)
                return None
            actual = resp.get("ControlInfo") or resp.get("GetParameters") or {}
            if not isinstance(actual, dict):
                return None
            results: list[dict[str, Any]] = []
            for reg, expected_val in expected.items():
                actual_val = actual.get(reg) or actual.get(int(reg))
                if reg == REG_CONTROL_TIME1:
                    # Schedule slot is a CSV string, device may reorder or
                    # rewrite parts. Log-only, no equality check.
                    _LOGGER.debug(
                        "Write-back verify for %s: %s = %r (expected %r)",
                        operation,
                        reg,
                        actual_val,
                        expected_val,
                    )
                    results.append(
                        {
                            "register": reg,
                            "expected": expected_val,
                            "actual": actual_val,
                            "match": None,
                        }
                    )
                    continue
                if actual_val is None:
                    results.append(
                        {
                            "register": reg,
                            "expected": expected_val,
                            "actual": None,
                            "match": None,
                        }
                    )
                    continue
                match = str(actual_val).strip() == str(expected_val).strip()
                results.append(
                    {
                        "register": reg,
                        "expected": expected_val,
                        "actual": actual_val,
                        "match": match,
                    }
                )
                if not match:
                    _LOGGER.warning(
                        "Write-back verify mismatch for %s: register %s expected %r, "
                        "device reports %r, write may have been silently dropped",
                        operation,
                        reg,
                        expected_val,
                        actual_val,
                    )
            return results
        except (TimeoutError, OSError, asyncio.IncompleteReadError) as exc:
            _LOGGER.debug("Write-back verify for %s failed: %s", operation, exc)
            return None

    async def _logged_write(
        self,
        payload: dict[str, str],
        operation: str,
        *,
        record: Callable[[bool], None] | None = None,
    ) -> bool:
        """Send a control-register write and append an entry to the audit trail.

        Wraps ``client.set_control_parameters`` + ``_verify_write`` so all
        mutating coordinator methods record what they sent, whether the
        device acknowledged, and the per-register verify outcome. The
        rolling buffer is exposed via ``write_history`` for diagnostics.

        A write with ``record`` changes what the battery runs. Its command
        counts as unknown until the write succeeds, since a lost
        acknowledgement or a cancel may still have started it; on success
        ``record`` stores the new state while the write lock is still held, so a
        Modbus round waiting on the lock sees it. It gets whether the command
        was known before this write.
        """
        entry: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "operation": operation,
            "payload": dict(payload),
            "response_received": False,
            "attempts": 0,
            "verify_result": None,
        }
        self._write_history.append(entry)
        self._pending_writes += 1
        try:
            async with self._write_lock:
                if record is None:
                    return await self._send_and_verify(entry, payload, operation)
                known_before = not self._control_unknown
                self._control_unknown = True
                success = await self._send_and_verify(entry, payload, operation)
                if success:
                    record(known_before)
                return success
        finally:
            self._pending_writes -= 1

    async def _send_and_verify(
        self,
        entry: dict[str, Any],
        payload: dict[str, str],
        operation: str,
    ) -> bool:
        """Body of ``_logged_write``; runs with the write lock held.

        The verify readback stays inside the lock on purpose. Issue #16
        diagnostics showed every readback reporting the *next* command's
        slot value: the lock used to cover only the SET, so a burst of
        writes had each verify race the following write. Holding the lock
        through the readback keeps the audit trail honest, and a verify is
        skipped altogether when another write is already waiting, because
        its result would describe that write rather than this one.
        """
        resp: dict[str, Any] | None = None
        for attempt in range(1 + self._WRITE_RETRY_ATTEMPTS):
            entry["attempts"] = attempt + 1
            resp = await self.client.set_control_parameters(payload)
            if resp is not None:
                break
            if attempt >= self._WRITE_RETRY_ATTEMPTS:
                break
            if self.client.consecutive_failures >= self._WRITE_RETRY_OUTAGE_STREAK:
                _LOGGER.debug(
                    "SET %s unconfirmed with device unreachable (failure streak %d) - not retrying",
                    operation,
                    self.client.consecutive_failures,
                )
                break
            _LOGGER.info(
                "SET %s unconfirmed - re-sending (retry %d of %d)",
                operation,
                attempt + 1,
                self._WRITE_RETRY_ATTEMPTS,
            )
            await asyncio.sleep(self._WRITE_RETRY_DELAY_SECONDS)
        entry["response_received"] = resp is not None
        if resp is None:
            _LOGGER.warning(
                "SET %s failed - no response from battery after %d attempt(s)",
                operation,
                entry["attempts"],
            )
            return False
        _LOGGER.debug("SET %s response: %s", operation, resp)
        if self._pending_writes > 1:
            _LOGGER.debug(
                "SET %s: newer write queued, skipping write-back verify",
                operation,
            )
            entry["verify_skipped"] = "superseded"
            return True
        entry["verify_result"] = await self._verify_write(payload, operation)
        return True

    @property
    def write_history(self) -> list[dict[str, Any]]:
        """Recent control writes with verify outcomes (newest last)."""
        return list(self._write_history)

    def _encode_active_slot(
        self,
        direction: str,
        power_w: int,
        field7: int,
        charge_soc: int,
        discharge_soc: int,
    ) -> str:
        """Build the active (timeSwitch=1) control slot string for register 3003.

        All brands encode the setpoint as a single signed power field (negative =
        charge, positive = discharge), confirmed on AFERIY and, via a live app-write
        capture (issue #8), on AEG (Solarcube). AEG differs only in field 6, which it
        wants as 0 (other brands work with field7 there). Idle/disabled slots are
        all-zero and layout-neutral, so they do not go through here. See
        REG_CONTROL_TIME1 in const.
        """
        reg_power = -power_w if direction == "Charge" else power_w
        field6 = 0 if self._manufacturer == BRAND_AEG else field7
        return f"1,00:00,23:59,{reg_power},0,6,{field6},0,0,{charge_soc},{discharge_soc}"

    def _decode_active_slot(self, parts: list[str]) -> tuple[int, str]:
        """Recover (power_w, direction) from an active slot's CSV fields.

        Inverse of ``_encode_active_slot``: field 3 is a signed setpoint
        (negative = charge, positive = discharge) on all brands.
        """
        reg_power = int(parts[3])
        if reg_power > 0:
            return reg_power, "Discharge"
        if reg_power < 0:
            return -reg_power, "Charge"
        return 0, "Idle"

    def _custom_schedule_mode(self) -> str:
        """Schedule-register value (3020) to pair with a manual setpoint.

        AEG wants 3, every other brand 6. See SCHEDULE_MODE_CUSTOM_AEG in const.
        """
        if self._manufacturer == BRAND_AEG:
            return SCHEDULE_MODE_CUSTOM_AEG
        return SCHEDULE_MODE_CUSTOM

    def _slot_for(self, direction: str, power_w: int) -> str:
        """Register 3003 slot for a command, carrying the commanded SOC limits.

        The battery enforces the limits written inside the active slot, not the
        standalone registers (#10), so any write that changes a limit while a
        command is running has to re-send the slot through here.
        """
        charge_soc = self._commanded_max_soc
        discharge_soc = self._commanded_min_soc
        if direction == "Idle" or power_w == 0:
            return f"0,00:00,00:00,0,0,0,0,0,0,{charge_soc},{discharge_soc}"
        has_storage = bool(self.data and self.data.get("Storage_list"))
        field7 = 5 if has_storage else 4
        return self._encode_active_slot(direction, power_w, field7, charge_soc, discharge_soc)

    def _active_slot_payload(self) -> dict[str, str]:
        """The slot register to add to a limit write, or nothing.

        Only while a manual command is running: an idle slot has nothing to
        honour, and in Self-Consumption the AI owns the slot.
        """
        if self._manual_command_running():
            return {REG_CONTROL_TIME1: self._slot_for(self._commanded_direction, self._commanded_power)}
        return {}

    async def async_set_battery_control(self, direction: str, power_w: int) -> bool:
        limit = self.max_charge_power if direction == "Charge" else self.max_discharge_power
        if direction != "Idle" and power_w > limit:
            _LOGGER.warning(
                "%s power %d W exceeds the configured %d W limit - clamping. "
                "Raise 'Max %s power' in the integration options to allow more.",
                direction,
                power_w,
                limit,
                direction.lower(),
            )
            power_w = limit

        slot1 = self._slot_for(direction, power_w)

        payload = {
            REG_EMS_ENABLE: "1",
            REG_SCHEDULE_MODE: self._custom_schedule_mode(),
            REG_AI_SMART_CHARGE: "0",
            REG_AI_SMART_DISC: "0",
            REG_CUSTOM_MODE: "1",
            REG_CONTROL_TIME1: slot1,
        }

        # Register 3039 lifts the device's local power cap. Written with the
        # larger of the two limits: it may gate charging as well as feeding,
        # and raising it pushes no power by itself - the per-direction clamp
        # above bounds what we command, and the app's "On Grid Output"
        # setting remains the device-side output cap.
        if self.max_register_power > MAX_REGISTER_POWER_DEFAULT:
            payload[REG_MAX_FEED_POWER] = str(self.max_register_power)

        _LOGGER.info(
            "SET battery_control direction=%s power=%d W -> 3003=%r",
            direction,
            power_w,
            slot1,
        )

        def _record(_known_before: bool) -> None:
            # Any manual direction/power command puts the device in Custom
            # mode, and slot 3003 now holds exactly this command.
            self._commanded_direction = direction
            self._commanded_power = power_w
            self._current_work_mode = MODE_CUSTOM
            self._control_unknown = False

        success = await self._logged_write(payload, f"battery_control({direction}, {power_w}W)", record=_record)
        if success:
            # Refresh every control entity so the Work Mode selector reflects
            # Custom instead of its stale value.
            self.async_update_listeners()
        return success

    async def async_set_power_setpoint(self, watts: float) -> bool:
        power_w = int(round(watts))
        if power_w == 0:
            return await self.async_set_battery_control("Idle", 0)
        elif power_w > 0:
            return await self.async_set_battery_control("Charge", power_w)
        else:
            return await self.async_set_battery_control("Discharge", abs(power_w))

    async def async_set_work_mode(self, mode: str) -> bool:
        registers = MODE_REGISTERS.get(mode)
        if registers is None:
            _LOGGER.warning("SET work_mode: unknown mode %r", mode)
            return False
        payload = dict(registers)
        if mode == MODE_CUSTOM:
            payload[REG_SCHEDULE_MODE] = self._custom_schedule_mode()
        _LOGGER.info("SET work_mode %r -> registers=%s", mode, payload)

        def _record(known_before: bool) -> None:
            self._current_work_mode = mode
            if mode == MODE_SELF_CONSUMPTION:
                # The AI decides now and the slot we wrote is cleared, so the
                # remembered setpoint is no longer what the battery is running.
                self._commanded_direction = "Idle"
                self._commanded_power = 0
                self._control_unknown = False
            else:
                # Custom leaves slot 3003 as it was: known only if it was before.
                self._control_unknown = not known_before

        success = await self._logged_write(payload, f"work_mode({mode})", record=_record)
        if success:
            self.async_update_listeners()
        return success

    async def async_set_min_soc(self, value: int) -> bool:
        self._commanded_min_soc = value
        payload = {REG_MIN_SOC: str(value), **self._active_slot_payload()}
        suffix = "+slot" if REG_CONTROL_TIME1 in payload else ""
        return await self._logged_write(payload, f"min_soc({value}%){suffix}")

    async def async_set_max_soc(self, value: int) -> bool:
        self._commanded_max_soc = value
        payload = {REG_MAX_SOC: str(value), **self._active_slot_payload()}
        suffix = "+slot" if REG_CONTROL_TIME1 in payload else ""
        return await self._logged_write(payload, f"max_soc({value}%){suffix}")

    async def async_read_initial_state(self) -> None:
        resp = await self.client.get_control_parameters(
            [
                int(REG_EMS_ENABLE),
                int(REG_CONTROL_TIME1),
                int(REG_AI_SMART_CHARGE),
                int(REG_AI_SMART_DISC),
                int(REG_MIN_SOC),
                int(REG_MAX_SOC),
                int(REG_CUSTOM_MODE),
            ]
        )
        if resp is None:
            _LOGGER.warning("Failed to read initial control parameters (no response from battery)")
            return
        params = resp.get("ControlInfo") or resp.get("GetParameters") or resp.get("Parameters") or {}
        if not isinstance(params, dict):
            _LOGGER.debug(
                "Control parameters unexpected type: %s, response keys: %s",
                type(params).__name__,
                list(resp.keys()),
            )
            return
        if not params:
            _LOGGER.debug("Control parameters empty, response keys: %s", list(resp.keys()))

        def _int(key: str) -> int | None:
            val = params.get(key) or params.get(int(key))
            if val is None:
                return None
            try:
                return int(val)
            except (TypeError, ValueError):
                return None

        min_soc = _int(REG_MIN_SOC)
        max_soc = _int(REG_MAX_SOC)
        ai_charge = _int(REG_AI_SMART_CHARGE)
        ai_discharge = _int(REG_AI_SMART_DISC)

        if min_soc is not None:
            self.initial_min_soc = min_soc
            self._commanded_min_soc = min_soc
            _LOGGER.info("Read initial min SOC: %d%%", min_soc)
        if max_soc is not None:
            self.initial_max_soc = max_soc
            self._commanded_max_soc = max_soc
            _LOGGER.info("Read initial max SOC: %d%%", max_soc)

        slot_str = params.get(REG_CONTROL_TIME1) or params.get(int(REG_CONTROL_TIME1))
        if slot_str and isinstance(slot_str, str):
            try:
                parts = slot_str.split(",")
                if len(parts) >= 5 and parts[0] == "1":
                    power, direction = self._decode_active_slot(parts)
                    self.initial_power = power
                    self._commanded_power = power
                    self._commanded_direction = direction
                    _LOGGER.info(
                        "Read initial power: %d W (direction: %s, slot: %r)",
                        self.initial_power,
                        self._commanded_direction,
                        slot_str,
                    )
                if parts[0] == "0" or (parts[0] == "1" and len(parts) >= 5):
                    self._control_unknown = False
            except (ValueError, IndexError):
                _LOGGER.debug("Failed to parse control time slot: %r", slot_str)

        # There is no "Disabled" mode. A device reporting EMS off (ems_on==0)
        # is shown as Custom; selecting a mode or direction re-enables it.
        if ai_charge == 1 or ai_discharge == 1:
            self.initial_work_mode = MODE_SELF_CONSUMPTION
        else:
            self.initial_work_mode = MODE_CUSTOM
        self._current_work_mode = self.initial_work_mode

        if self.initial_work_mode:
            _LOGGER.info("Read initial work mode: %s", self.initial_work_mode)

    async def async_probe_device_management(self) -> None:
        info = await self.client.get_device_management_info()
        if info is None:
            _LOGGER.debug("DeviceManagement probe returned nothing (not supported on all AECC devices)")
            return
        self._parse_device_management(info)

    def _parse_device_management(self, info: dict[str, Any]) -> None:
        """Parse identity + WiFi RSSI from a DeviceManagement response.

        JET returns the data under the ``ControlInfo`` key (the same container key
        as Energycontrolparameters); other devices (e.g. Sunpura) use
        ``DeviceManagementInfo``. Shared by the setup probe and the periodic RSSI
        refresh; only RSSI changes between calls, the identity fields are static.
        """
        params = (
            info.get("DeviceManagementInfo")
            or info.get("ControlInfo")
            or info.get("Parameters")
            or info.get("GetParameters")
            or {}
        )
        if not isinstance(params, dict):
            _LOGGER.debug(
                "DeviceManagement params unexpected type: %s, response keys: %s",
                type(params).__name__,
                list(info.keys()),
            )
            return

        serial = params.get("8") or params.get(8)
        firmware = params.get("21") or params.get(21)
        model = params.get("20") or params.get(20)
        rssi = params.get("76") or params.get(76)

        if serial:
            self.device_serial = str(serial).strip()
            _LOGGER.debug("DeviceManagement serial: %s", self.device_serial)
        if firmware:
            self.firmware_version = str(firmware).strip()
            _LOGGER.debug("DeviceManagement firmware: %s", self.firmware_version)
        if model:
            self.device_model = str(model).strip()
        if rssi is not None:
            try:
                self.wifi_rssi = int(float(str(rssi).strip()))
            except (TypeError, ValueError):
                _LOGGER.debug("DeviceManagement reg 76 (RSSI) not numeric: %r", rssi)
