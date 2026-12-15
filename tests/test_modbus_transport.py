"""Modbus over a connection of its own, against a protocol-aware fake device."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.aecc_battery.const import (
    CONF_HOST,
    CONF_MANUFACTURER,
    CONF_MODEL,
    CONF_NAME,
    CONF_PORT,
    DATA_MODBUS_CARRY,
    DOMAIN,
    MB_ENERGY_CHARGED,
    MB_TEMP_1,
    MODBUS_BLOCKS,
    MODBUS_REFRESH_INTERVAL,
    MODBUS_TRANSPORT_SEPARATE,
    MODBUS_TRANSPORT_SHARED,
    MODE_CUSTOM,
    MODE_SELF_CONSUMPTION,
)
from custom_components.aecc_battery.coordinator import AeccBatteryCoordinator
from custom_components.aecc_battery.diagnostics import async_get_config_entry_diagnostics
from custom_components.aecc_battery.sensor import _MODBUS_SENSORS
from custom_components.aecc_battery.tcp_client import AeccTcpClient, ModbusException
from custom_components.aecc_battery.tcp_manager import TCPClientManager
from tests.conftest import TSUN_BLOCKS, FakeDevice
from tests.test_modbus import every_block, hold_idle, later, make_coordinator, read_one, rounds

_HOST = "192.168.1.60"
_PORT = 8080

_ENTRY_DATA = {
    CONF_HOST: _HOST,
    CONF_PORT: _PORT,
    CONF_NAME: "Test Battery",
    CONF_MANUFACTURER: "Lunergy",
    CONF_MODEL: "Hub 2400 AC",
}

_EXPECTED_ROUND = [TSUN_BLOCKS[block] for block in MODBUS_BLOCKS]


@pytest.fixture(autouse=True)
def _clear_registry():
    TCPClientManager._connections.clear()
    yield
    TCPClientManager._connections.clear()


def _client() -> AeccTcpClient:
    return AeccTcpClient(_HOST, _PORT)


# ── Client: separate round ─────────────────────────────────────────────────────


async def test_separate_round_after_json(lunergy_device: FakeDevice) -> None:
    client = _client()
    assert await client.send_get("Foo") == {"SerialNumber": 1}

    assert await client.read_register_blocks(MODBUS_BLOCKS, own_connection=True) == _EXPECTED_ROUND

    # JSON socket closed before the Modbus one opened, Modbus closed afterwards.
    assert lunergy_device.events == ["open", "close", "open", "close"]
    assert lunergy_device.max_live == 1
    assert lunergy_device.live == 0
    assert client._manager.writer is None
    assert [c.protocol for c in lunergy_device.connections] == ["json", "modbus"]

    assert await client.send_get("Bar") == {"SerialNumber": 2}
    assert lunergy_device.events == ["open", "close", "open", "close", "open"]
    assert lunergy_device.max_live == 1
    assert client.consecutive_failures == 0


@pytest.mark.parametrize("error", [OSError("refused"), TimeoutError()], ids=["oserror", "timeout"])
async def test_separate_connect_failure(lunergy_device: FakeDevice, monkeypatch, error) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    client = _client()
    assert await client.send_get("Foo") is not None
    lunergy_device.connect_error = error

    assert await client.read_register_blocks(MODBUS_BLOCKS, own_connection=True) is None

    assert lunergy_device.live == 0
    assert client._manager.writer is None
    assert client.consecutive_failures == 0
    assert client._manager.read_timeout_streak == 0
    sleep.assert_not_awaited()


async def test_silent_block_stops_the_round(lunergy_device: FakeDevice) -> None:
    lunergy_device.silent_blocks = {MODBUS_BLOCKS[1]}
    client = _client()

    results = await client.read_register_blocks(MODBUS_BLOCKS, own_connection=True)

    assert results == [_EXPECTED_ROUND[0], None]
    assert lunergy_device.modbus_requests == list(MODBUS_BLOCKS[:2])
    assert lunergy_device.live == 0
    assert client._manager.writer is None
    assert client.consecutive_failures == 0
    assert client._manager.read_timeout_streak == 0


async def test_cancelled_round_leaves_no_socket(lunergy_device: FakeDevice, monkeypatch) -> None:
    monkeypatch.setattr("custom_components.aecc_battery.tcp_client.MODBUS_READ_TIMEOUT", 30)
    lunergy_device.silent_blocks = {MODBUS_BLOCKS[0]}
    client = _client()

    task = asyncio.ensure_future(client.read_register_blocks(MODBUS_BLOCKS, own_connection=True))
    while not lunergy_device.modbus_requests:
        await asyncio.sleep(0)
    assert lunergy_device.live == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert lunergy_device.live == 0
    assert client._manager.writer is None
    assert not client._io_lock.locked()


@pytest.mark.parametrize("round_first", [True, False], ids=["round-first", "json-first"])
async def test_round_concurrent_with_json(lunergy_device: FakeDevice, round_first: bool) -> None:
    client = _client()
    assert await client.send_get("Warmup") is not None

    round_coro = client.read_register_blocks(MODBUS_BLOCKS, own_connection=True)
    json_coro = client.send_get("Foo")
    if round_first:
        results, reply = await asyncio.gather(round_coro, json_coro)
    else:
        reply, results = await asyncio.gather(json_coro, round_coro)

    assert results == _EXPECTED_ROUND
    assert reply is not None and reply["SerialNumber"] == 2
    assert lunergy_device.max_live == 1
    assert not any(c.deaf for c in lunergy_device.connections)


# ── Client: shared socket ──────────────────────────────────────────────────────


async def test_shared_read_after_json_is_ignored_on_first_frame_firmware(lunergy_device: FakeDevice) -> None:
    client = _client()
    assert await client.send_get("Foo") is not None

    assert await read_one(client, *MODBUS_BLOCKS[0]) is None

    assert lunergy_device.connections[0].frames == [("json", True), ("modbus", False)]
    assert lunergy_device.live == 0  # the silent socket is closed
    assert client.consecutive_failures == 0


async def test_shared_read_after_json_is_answered_on_both_firmware(tsun_device: FakeDevice) -> None:
    client = _client()
    assert await client.send_get("Foo") is not None

    assert await read_one(client, *MODBUS_BLOCKS[0]) == _EXPECTED_ROUND[0]
    assert await client.send_get("Bar") is not None

    # The read ended its socket; the next JSON request opened a fresh one.
    assert tsun_device.opened == 2
    assert tsun_device.live == 1
    assert tsun_device.connections[0].frames == [("json", True), ("modbus", True)]
    assert tsun_device.connections[1].frames == [("json", True)]


async def test_shared_round_closes_the_socket(tsun_device: FakeDevice) -> None:
    client = _client()
    assert await client.send_get("Foo") is not None

    assert await client.read_register_blocks(MODBUS_BLOCKS, own_connection=False) == _EXPECTED_ROUND

    assert tsun_device.events == ["open", "close"]
    assert tsun_device.connections[0].frames[0] == ("json", True)
    assert client._manager.writer is None
    assert await client.send_get("Bar") is not None
    assert tsun_device.opened == 2
    assert not tsun_device.connections[1].carried_modbus


@pytest.mark.parametrize("own_connection", [False, True], ids=["shared", "separate"])
async def test_command_during_a_round_goes_out_on_a_fresh_socket(
    dropping_device: FakeDevice, own_connection: bool
) -> None:
    """A write queued behind a round must not reach the socket that carried Modbus."""
    client = _client()
    assert await client.send_get("Warmup") is not None

    round_coro = client.read_register_blocks(MODBUS_BLOCKS, own_connection=own_connection)
    write_coro = client.set_control_parameters({"3003": "1,00:00,23:59,500,0,6,5,0,0,100,10"})
    results, reply = await asyncio.gather(round_coro, write_coro)

    assert results == _EXPECTED_ROUND
    assert reply is not None
    assert dropping_device.running is True
    assert dropping_device.max_live == 1


@pytest.mark.parametrize("before_probe", ["closed", "connected_unused"])
async def test_probe_never_starts_a_socket_with_modbus(
    hass: HomeAssistant, lunergy_device: FakeDevice, before_probe: str
) -> None:
    """A socket closed or opened without JSON before the probe must not end up Modbus-first."""
    client = _client()
    assert await client.send_get("Foo") is not None
    await client._manager.close()
    if before_probe == "connected_unused":
        await client.async_connect()

    coord = hold_idle(AeccBatteryCoordinator(hass, client, device_name="T", manufacturer="Lunergy"))
    await coord.async_probe_modbus()

    assert coord.modbus_transport == MODBUS_TRANSPORT_SEPARATE
    assert coord.modbus_supported is True
    assert await client.send_get("Bar") is not None
    assert lunergy_device.max_live == 1


async def test_probe_on_an_open_json_socket_sends_no_extra_json(hass: HomeAssistant, tsun_device: FakeDevice) -> None:
    client = _client()
    assert await client.send_get("Foo") is not None

    coord = hold_idle(AeccBatteryCoordinator(hass, client, device_name="T", manufacturer="TSUN"))
    await coord.async_probe_modbus()

    assert coord.modbus_transport == MODBUS_TRANSPORT_SHARED
    assert [protocol for protocol, _ in tsun_device.connections[0].frames].count("json") == 1
    assert tsun_device.opened == 1


# ── End to end ─────────────────────────────────────────────────────────────────


async def _set_up(hass: HomeAssistant) -> tuple[MockConfigEntry, AeccBatteryCoordinator]:
    entry = MockConfigEntry(domain=DOMAIN, data=_ENTRY_DATA, unique_id=f"{_HOST}:{_PORT}")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry, hass.data[DOMAIN][entry.entry_id]


def _unique_ids(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    return {e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}


async def test_setup_on_first_frame_firmware_uses_separate(
    hass: HomeAssistant, lunergy_device: FakeDevice, monkeypatch
) -> None:
    lunergy_device.hold_idle()
    entry, coordinator = await _set_up(hass)

    assert coordinator.modbus_supported is True
    assert coordinator.modbus_transport == MODBUS_TRANSPORT_SEPARATE
    assert coordinator.modbus[MB_TEMP_1] == 45.4
    unique_ids = _unique_ids(hass, entry)
    assert {f"{entry.entry_id}_{spec[0]}" for spec in _MODBUS_SENSORS} <= unique_ids
    assert f"{entry.entry_id}_fault" in unique_ids
    assert lunergy_device.max_live == 1
    assert not any(c.deaf for c in lunergy_device.connections)

    # One throttled refresh round later, still one socket at a time.
    opened = lunergy_device.opened
    coordinator.modbus.clear()
    later(monkeypatch, MODBUS_REFRESH_INTERVAL + 1)
    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.modbus[MB_ENERGY_CHARGED] == 50.9
    assert lunergy_device.opened == opened + 2  # JSON reconnect, then the Modbus connection
    assert lunergy_device.max_live == 1
    assert coordinator.client.consecutive_failures == 0

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert lunergy_device.live == 0


async def test_setup_on_both_firmware_uses_shared(hass: HomeAssistant, tsun_device: FakeDevice) -> None:
    tsun_device.hold_idle()
    entry, coordinator = await _set_up(hass)

    assert coordinator.modbus_supported is True
    assert coordinator.modbus_transport == MODBUS_TRANSPORT_SHARED
    assert f"{entry.entry_id}_fault" in _unique_ids(hass, entry)
    assert tsun_device.connections[0].frames[0] == ("json", True)
    assert tsun_device.max_live == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert tsun_device.live == 0


async def test_commands_hold_on_firmware_that_drops_on_modbus(
    hass: HomeAssistant, dropping_device: FakeDevice, monkeypatch
) -> None:
    dropping_device.hold_idle()
    entry, coordinator = await _set_up(hass)
    assert coordinator.modbus_supported is True

    # A command after the probe goes out on a fresh socket and keeps running:
    # no Modbus round while it runs, however much time passes.
    assert await coordinator.async_set_power_setpoint(500)
    assert dropping_device.running is True
    requests = len(dropping_device.modbus_requests)
    for step in range(1, 4):
        later(monkeypatch, step * (MODBUS_REFRESH_INTERVAL + 1))
        await coordinator.async_refresh()
        assert coordinator.modbus_paused is True
    assert dropping_device.running is True
    assert len(dropping_device.modbus_requests) == requests

    # Back to idle: the next poll reads Modbus again.
    assert await coordinator.async_set_power_setpoint(0)
    await coordinator.async_refresh()
    assert len(dropping_device.modbus_requests) > requests
    assert coordinator.modbus_paused is False

    # The round left no socket that carried Modbus: a new command runs.
    assert await coordinator.async_set_power_setpoint(-500)
    assert dropping_device.running is True

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_probe_waits_for_an_idle_battery_then_reloads(
    hass: HomeAssistant, dropping_device: FakeDevice, monkeypatch
) -> None:
    # The battery is in Self-Consumption (AI) when Home Assistant starts.
    entry, coordinator = await _set_up(hass)
    assert coordinator.current_work_mode == MODE_SELF_CONSUMPTION
    assert coordinator.modbus_supported is None
    assert coordinator._modbus_probe_pending is True
    assert dropping_device.modbus_requests == []
    assert f"{entry.entry_id}_fault" not in _unique_ids(hass, entry)

    # Still busy: polls read no Modbus.
    await coordinator.async_refresh()
    assert dropping_device.modbus_requests == []

    # Held idle: the next poll probes and the entry reloads with the entities,
    # even when the battery is busy again by the time the reload sets up.
    schedule_reload = hass.config_entries.async_schedule_reload

    def busy_then_reload(entry_id: str) -> None:
        dropping_device.run_self_consumption()
        schedule_reload(entry_id)

    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", busy_then_reload)
    assert await coordinator.async_set_work_mode(MODE_CUSTOM)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    reloaded = hass.data[DOMAIN][entry.entry_id]
    assert reloaded is not coordinator
    # The reload took the probe's result over instead of probing again.
    assert hass.data[DATA_MODBUS_CARRY] == {}
    assert reloaded.current_work_mode == MODE_SELF_CONSUMPTION
    assert reloaded.modbus_transport == MODBUS_TRANSPORT_SHARED
    assert reloaded.modbus_supported is True
    assert reloaded._modbus_probe_pending is False
    assert f"{entry.entry_id}_fault" in _unique_ids(hass, entry)

    assert await hass.config_entries.async_unload(entry.entry_id)


# ── Coordinator: the idle gate ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("mode", "direction", "power", "idle"),
    [
        (MODE_CUSTOM, "Idle", 0, True),
        (MODE_CUSTOM, "Charge", 0, True),
        (MODE_CUSTOM, "Charge", 500, False),
        (MODE_CUSTOM, "Discharge", 300, False),
        (MODE_SELF_CONSUMPTION, "Idle", 0, False),
        (None, "Idle", 0, False),
    ],
)
async def test_idle_gate(hass: HomeAssistant, monkeypatch, mode, direction, power, idle: bool) -> None:
    coordinator = make_coordinator(hass)
    await coordinator.async_probe_modbus()
    coordinator.client.read_register_blocks.reset_mock()
    coordinator.current_work_mode = mode
    coordinator._commanded_direction = direction
    coordinator._commanded_power = power
    stamp = coordinator._last_modbus_refresh

    later(monkeypatch, MODBUS_REFRESH_INTERVAL + 1)
    await coordinator._async_maybe_refresh_modbus()

    assert coordinator.client.read_register_blocks.await_count == (1 if idle else 0)
    assert coordinator.modbus_paused is not idle
    if not idle:
        # Unstamped, so the round runs at the first idle poll.
        assert coordinator._last_modbus_refresh == stamp


async def test_round_after_a_busy_spell_runs_at_the_first_idle_poll(hass: HomeAssistant, monkeypatch) -> None:
    coordinator = make_coordinator(hass)
    await coordinator.async_probe_modbus()
    coordinator.client.read_register_blocks.reset_mock()
    coordinator._commanded_direction, coordinator._commanded_power = "Charge", 500
    later(monkeypatch, MODBUS_REFRESH_INTERVAL + 1)
    await coordinator._async_maybe_refresh_modbus()
    coordinator.client.read_register_blocks.assert_not_awaited()

    coordinator._commanded_direction, coordinator._commanded_power = "Idle", 0
    await coordinator._async_maybe_refresh_modbus()

    coordinator.client.read_register_blocks.assert_awaited_once()


async def _slow_write(coordinator: AeccBatteryCoordinator, reply) -> tuple[asyncio.Event, asyncio.Future]:
    """Start a setpoint write whose SET waits for the returned event."""
    release = asyncio.Event()

    async def slow_set(payload):
        await release.wait()
        return reply

    coordinator.client.set_control_parameters = AsyncMock(side_effect=slow_set)
    coordinator.client.get_control_parameters = AsyncMock(return_value=None)
    coordinator._WRITE_RETRY_ATTEMPTS = 0
    write = asyncio.ensure_future(coordinator.async_set_power_setpoint(500))
    await asyncio.sleep(0)
    assert coordinator._write_lock.locked()
    return release, write


async def test_command_that_lands_while_a_round_waits_stops_it(hass: HomeAssistant, monkeypatch) -> None:
    coordinator = make_coordinator(hass)
    await coordinator.async_probe_modbus()
    coordinator.client.read_register_blocks.reset_mock()
    later(monkeypatch, MODBUS_REFRESH_INTERVAL + 1)

    release, write = await _slow_write(coordinator, {"ok": True})
    refresh = asyncio.ensure_future(coordinator._async_maybe_refresh_modbus())
    await asyncio.sleep(0)
    release.set()
    assert await write is True
    await refresh

    assert coordinator._commanded_power == 500
    coordinator.client.read_register_blocks.assert_not_awaited()


async def test_command_without_acknowledgement_counts_as_running(hass: HomeAssistant, monkeypatch) -> None:
    """A SET whose reply was lost may still have started: no round may follow it."""
    coordinator = make_coordinator(hass)
    await coordinator.async_probe_modbus()
    coordinator.client.read_register_blocks.reset_mock()
    later(monkeypatch, MODBUS_REFRESH_INTERVAL + 1)

    release, write = await _slow_write(coordinator, None)
    release.set()
    assert await write is False
    await coordinator._async_maybe_refresh_modbus()

    assert coordinator._control_unknown is True
    coordinator.client.read_register_blocks.assert_not_awaited()


async def test_custom_after_an_unread_slot_stays_unknown(hass: HomeAssistant) -> None:
    """Selecting Custom leaves slot 3003 alone, so a slot never read stays unknown."""
    coordinator = make_coordinator(hass)
    coordinator.current_work_mode = None
    coordinator._control_unknown = True
    coordinator.client.set_control_parameters = AsyncMock(return_value={"ok": True})
    coordinator.client.get_control_parameters = AsyncMock(return_value=None)

    assert await coordinator.async_set_work_mode(MODE_CUSTOM)
    assert coordinator._battery_held_idle() is False

    assert await coordinator.async_set_power_setpoint(0)
    assert coordinator._battery_held_idle() is True

    # From a known slot, Custom keeps it known.
    assert await coordinator.async_set_work_mode(MODE_CUSTOM)
    assert coordinator._battery_held_idle() is True


_NO_SLOT = object()


@pytest.mark.parametrize(
    ("slot", "unknown"),
    [
        ("0,00:00,00:00,0,0,0,0,0,0,100,10", False),
        ("1,00:00,23:59,0,0,0,0,0,0,100,10", False),
        ("1,00:00,23:59,500,0,6,5,0,0,100,10", False),
        ("1,00:00", True),
        (_NO_SLOT, True),
        (None, True),  # no reply at all
    ],
)
async def test_initial_read_makes_the_slot_known(hass: HomeAssistant, slot, unknown: bool) -> None:
    coordinator = make_coordinator(hass)
    coordinator._control_unknown = True
    reply = None
    if slot is not None:
        info = {"3021": "0", "3022": "0"}
        if slot is not _NO_SLOT:
            info["3003"] = slot
        reply = {"ControlInfo": info}
    coordinator.client.get_control_parameters = AsyncMock(return_value=reply)

    await coordinator.async_read_initial_state()

    assert coordinator._control_unknown is unknown


async def test_pending_probe_rechecks_under_the_write_lock(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass)
    coordinator._modbus_probe_pending = True

    release, write = await _slow_write(coordinator, {"ok": True})
    probe = asyncio.ensure_future(coordinator._async_maybe_run_pending_probe())
    await asyncio.sleep(0)
    release.set()
    await write
    await probe

    coordinator.client.read_register_blocks.assert_not_awaited()
    assert coordinator._modbus_probe_pending is True


async def test_probe_at_setup_waits_while_busy(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass)
    coordinator.current_work_mode = MODE_SELF_CONSUMPTION

    await coordinator.async_probe_modbus()

    coordinator.client.read_register_blocks.assert_not_awaited()
    assert coordinator.modbus_supported is None
    assert coordinator._modbus_probe_pending is True
    assert coordinator.modbus_paused is True


async def test_pending_probe_reloads_once_when_modbus_answers(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass)
    coordinator.config_entry = MockConfigEntry(domain=DOMAIN, entry_id="pending")
    hass.config_entries.async_schedule_reload = MagicMock()
    coordinator.current_work_mode = MODE_SELF_CONSUMPTION
    await coordinator.async_probe_modbus()

    await coordinator._async_maybe_run_pending_probe()
    coordinator.client.read_register_blocks.assert_not_awaited()

    coordinator.current_work_mode = MODE_CUSTOM
    await coordinator._async_maybe_run_pending_probe()
    await coordinator._async_maybe_run_pending_probe()

    assert coordinator.modbus_supported is True
    assert coordinator._modbus_probe_pending is False
    hass.config_entries.async_schedule_reload.assert_called_once_with("pending")


async def test_pending_probe_without_an_answer_does_not_reload(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass)
    coordinator.config_entry = MockConfigEntry(domain=DOMAIN, entry_id="pending")
    hass.config_entries.async_schedule_reload = MagicMock()
    coordinator.client.read_register_blocks = rounds(every_block(ModbusException(2)))
    coordinator._modbus_probe_pending = True

    await coordinator._async_maybe_run_pending_probe()

    assert coordinator.modbus_supported is False
    assert coordinator._modbus_probe_pending is False
    hass.config_entries.async_schedule_reload.assert_not_called()


async def test_pending_probe_error_never_fails_the_poll(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass)
    coordinator.client.get_energy_parameters = AsyncMock(return_value=coordinator.data)
    coordinator.client.read_register_blocks = AsyncMock(side_effect=RuntimeError("boom"))
    coordinator._modbus_probe_pending = True

    assert await coordinator._async_update_data() == coordinator.data

    assert coordinator.modbus_supported is False
    assert coordinator._last_modbus_error == "boom"


# ── Diagnostics ────────────────────────────────────────────────────────────────


async def test_diagnostics_reports_separate_transport(hass: HomeAssistant, mock_tcp_client, mock_config_entry) -> None:
    coordinator = AeccBatteryCoordinator(hass, mock_tcp_client, device_name="Test Battery", manufacturer="Lunergy")
    coordinator.data = {"SSumInfoList": {"AverageBatteryAverageSOC": "75"}}
    coordinator.modbus_supported = True
    coordinator.modbus_transport = MODBUS_TRANSPORT_SEPARATE
    hass.data.setdefault(DOMAIN, {})[mock_config_entry.entry_id] = coordinator

    diag = await async_get_config_entry_diagnostics(hass, mock_config_entry)

    assert diag["modbus"]["transport"] == "separate"
    assert diag["modbus"]["probe_pending"] is False
    # No work mode read: not held idle, so rounds are paused.
    assert diag["modbus"]["paused"] is True
