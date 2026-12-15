"""Modbus probe: choosing the shared or the separate connection, and refreshing over it."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.aecc_battery.const import (
    MB_AVAILABLE_CHARGE_POWER,
    MB_ENERGY_CHARGED,
    MB_TEMP_1,
    MB_TEMP_3,
    MODBUS_BLOCKS,
    MODBUS_REFRESH_INTERVAL,
    MODBUS_TRANSPORT_SEPARATE,
    MODBUS_TRANSPORT_SHARED,
)
from custom_components.aecc_battery.coordinator import AeccBatteryCoordinator
from custom_components.aecc_battery.tcp_client import ModbusException

from .test_modbus import _TSUN_BLOCKS, every_block, later, make_coordinator, round_calls, rounds


@pytest.fixture
def coordinator(hass: HomeAssistant) -> AeccBatteryCoordinator:
    return make_coordinator(hass)


def _separate_results() -> list[list[int]]:
    """One word list per block, in MODBUS_BLOCKS order."""
    return [list(_TSUN_BLOCKS[block]) for block in MODBUS_BLOCKS]


async def _probe_separate(coordinator: AeccBatteryCoordinator) -> None:
    coordinator.client.read_register_blocks = rounds(every_block(None), separate=_separate_results())
    await coordinator.async_probe_modbus()


async def test_shared_answers_stays_shared(coordinator: AeccBatteryCoordinator) -> None:
    await coordinator.async_probe_modbus()

    assert coordinator.modbus_transport == MODBUS_TRANSPORT_SHARED
    assert coordinator.modbus_supported is True
    coordinator.client.read_register_blocks.assert_awaited_once_with(MODBUS_BLOCKS, own_connection=False)


async def test_silent_shared_falls_back_to_separate(coordinator: AeccBatteryCoordinator) -> None:
    await _probe_separate(coordinator)

    assert coordinator.modbus_transport == MODBUS_TRANSPORT_SEPARATE
    assert coordinator.modbus_supported is True
    mock = coordinator.client.read_register_blocks
    assert round_calls(mock, own_connection=False) == 1
    assert round_calls(mock, own_connection=True) == 1
    assert coordinator.modbus[MB_AVAILABLE_CHARGE_POWER] == 2405
    assert coordinator.modbus[MB_TEMP_1] == 45.4
    assert coordinator.modbus[MB_TEMP_3] == 48.5
    assert coordinator.modbus[MB_ENERGY_CHARGED] == 50.9
    assert coordinator._last_modbus_error is None


async def test_failed_shared_connection_falls_back_to_separate(coordinator: AeccBatteryCoordinator) -> None:
    coordinator.client.read_register_blocks = rounds(None, separate=_separate_results())

    await coordinator.async_probe_modbus()

    assert coordinator.modbus_transport == MODBUS_TRANSPORT_SEPARATE
    assert coordinator.modbus_supported is True


async def test_refused_shared_does_not_fall_back(coordinator: AeccBatteryCoordinator) -> None:
    coordinator.client.read_register_blocks = rounds(every_block(ModbusException(2)), separate=_separate_results())

    await coordinator.async_probe_modbus()

    assert round_calls(coordinator.client.read_register_blocks, own_connection=True) == 0
    assert coordinator.modbus_supported is False
    assert coordinator.modbus_transport is None
    assert coordinator.modbus == {}


async def test_both_silent_is_unsupported(coordinator: AeccBatteryCoordinator) -> None:
    coordinator.client.read_register_blocks = rounds(every_block(None), separate=[None])

    await coordinator.async_probe_modbus()

    assert round_calls(coordinator.client.read_register_blocks, own_connection=True) == 1
    assert coordinator.modbus_supported is False
    assert coordinator.modbus_transport is None
    assert coordinator.modbus == {}
    assert coordinator._last_modbus_error == "no reply for 65030 x23"


async def test_separate_connection_failure_is_unsupported(coordinator: AeccBatteryCoordinator) -> None:
    coordinator.client.read_register_blocks = rounds(every_block(None), separate=None)

    await coordinator.async_probe_modbus()

    assert round_calls(coordinator.client.read_register_blocks, own_connection=True) == 1
    assert coordinator.modbus_supported is False
    assert coordinator.modbus_transport is None
    assert coordinator._last_modbus_error == "connection failed"


async def test_separate_refresh_rounds(coordinator: AeccBatteryCoordinator, monkeypatch) -> None:
    await _probe_separate(coordinator)
    client = coordinator.client
    updated = _separate_results()
    client.read_register_blocks = rounds(every_block(None), separate=updated)

    # Inside the interval: nothing is sent.
    await coordinator._async_maybe_refresh_modbus()
    client.read_register_blocks.assert_not_awaited()

    # A due round: one separate call, no shared reads.
    updated[1] = [500, 454, 485]
    later(monkeypatch, MODBUS_REFRESH_INTERVAL + 1)
    await coordinator._async_maybe_refresh_modbus()
    client.read_register_blocks.assert_awaited_once_with(MODBUS_BLOCKS, own_connection=True)
    assert coordinator.modbus[MB_TEMP_1] == 50.0

    # Same clock: throttled again.
    await coordinator._async_maybe_refresh_modbus()
    assert client.read_register_blocks.await_count == 1

    # A failed round keeps the values and the mode.
    client.read_register_blocks = rounds(every_block(None), separate=None)
    later(monkeypatch, 2 * (MODBUS_REFRESH_INTERVAL + 1))
    await coordinator._async_maybe_refresh_modbus()
    assert client.read_register_blocks.await_count == 1
    assert coordinator.modbus[MB_TEMP_1] == 50.0
    assert coordinator.modbus[MB_ENERGY_CHARGED] == 50.9
    assert coordinator.modbus_transport == MODBUS_TRANSPORT_SEPARATE
    assert coordinator.modbus_supported is True
    assert coordinator._last_modbus_error == "connection failed"
    assert round_calls(client.read_register_blocks, own_connection=False) == 0


async def test_shared_refresh_never_uses_separate(coordinator: AeccBatteryCoordinator, monkeypatch) -> None:
    await coordinator.async_probe_modbus()
    coordinator.client.read_register_blocks.reset_mock()

    later(monkeypatch, MODBUS_REFRESH_INTERVAL + 1)
    await coordinator._async_maybe_refresh_modbus()

    coordinator.client.read_register_blocks.assert_awaited_once_with(MODBUS_BLOCKS, own_connection=False)
    assert coordinator.modbus_transport == MODBUS_TRANSPORT_SHARED


async def test_shared_round_reopens_a_closed_socket_with_json(coordinator: AeccBatteryCoordinator) -> None:
    """Every round closes the socket, so the next shared round must not start it with Modbus."""
    client = coordinator.client
    client.json_socket_open = False

    async def reopen():
        client.json_socket_open = True
        return coordinator.data

    client.get_energy_parameters = AsyncMock(side_effect=reopen)

    await coordinator.async_probe_modbus()

    client.get_energy_parameters.assert_awaited_once()
    assert coordinator.modbus_transport == MODBUS_TRANSPORT_SHARED


async def test_shared_try_without_a_json_socket_reads_nothing(coordinator: AeccBatteryCoordinator) -> None:
    """When the JSON request cannot open a socket, the shared try must not open one with Modbus."""
    coordinator.client.json_socket_open = False
    coordinator.client.read_register_blocks = rounds(separate=_separate_results())

    await coordinator.async_probe_modbus()

    assert round_calls(coordinator.client.read_register_blocks, own_connection=False) == 0
    assert coordinator.modbus_transport == MODBUS_TRANSPORT_SEPARATE


@pytest.mark.parametrize("failed_block", [1, 2, 3])
async def test_later_shared_block_silent_stays_shared(coordinator: AeccBatteryCoordinator, failed_block: int) -> None:
    blocks = dict(_TSUN_BLOCKS)
    blocks[MODBUS_BLOCKS[failed_block]] = None
    coordinator.client.read_register_blocks = rounds(blocks)

    await coordinator.async_probe_modbus()

    assert coordinator.modbus_transport == MODBUS_TRANSPORT_SHARED
    assert coordinator.modbus_supported is True
    assert round_calls(coordinator.client.read_register_blocks, own_connection=True) == 0
    start, count = MODBUS_BLOCKS[failed_block]
    assert coordinator._last_modbus_error == f"no reply for {start} x{count}"
