"""
Integration tests for the firmware version query (issue #230).

These run the real coordinator/connection stack against the simulator and
prove that every way the query can go wrong leaves the connection up, the
device available and normal commands working.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from custom_components.triad_ams.coordinator import (
    TriadCoordinator,
    TriadCoordinatorConfig,
)
from tests.integration.simulator import TriadAmsSimulator, triad_ams_simulator

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


@contextlib.asynccontextmanager
async def _stack(
    *, firmware_response: str | None, frame_size: int | None = None
) -> AsyncGenerator[tuple[TriadAmsSimulator, TriadCoordinator]]:
    """Run a started coordinator against a simulator with the given firmware."""
    async with triad_ams_simulator(frame_size=frame_size) as (simulator, host, port):
        simulator.firmware_response = firmware_response
        config = TriadCoordinatorConfig(
            host=host,
            port=port,
            input_count=8,
            min_send_interval=0.01,
            poll_interval=60.0,
        )
        coordinator = TriadCoordinator(config)
        await coordinator.start()
        try:
            yield simulator, coordinator
        finally:
            await coordinator.stop()
            await coordinator.disconnect()


class TestFirmwareVersionIntegration:
    """End-to-end behavior of the once-per-connection firmware query."""

    async def test_version_read_once_per_connection(self) -> None:
        """The version is read once, however many commands follow."""
        async with _stack(firmware_response="Fw version : V1.0054") as (
            simulator,
            coordinator,
        ):
            for _ in range(3):
                await coordinator.get_output_volume(1)
            await coordinator._queue.join()

            assert coordinator.firmware_version == "V1.0054"
            assert simulator.firmware_queries == 1
            assert coordinator._conn.connect_count == 1

    async def test_version_read_with_padded_frames(self) -> None:
        """Fixed-length NUL-padded replies (issue #164) parse the same."""
        async with _stack(firmware_response="Fw version : V1.0054", frame_size=150) as (
            simulator,
            coordinator,
        ):
            await coordinator.get_output_volume(1)
            await coordinator._queue.join()

            assert coordinator.firmware_version == "V1.0054"
            assert simulator.firmware_queries == 1
            # Still in sync afterwards
            await coordinator.set_output_volume(1, 0.4)
            assert abs(await coordinator.get_output_volume(1) - 0.4) < 0.02

    async def test_version_read_again_after_reconnect(self) -> None:
        """A dropped and reopened connection is queried once more."""
        async with _stack(firmware_response="Fw version : V1.0054") as (
            simulator,
            coordinator,
        ):
            await coordinator.get_output_volume(1)
            await coordinator._queue.join()
            assert simulator.firmware_queries == 1

            coordinator._conn.close_nowait()
            await coordinator.get_output_volume(1)
            await coordinator.get_output_volume(1)
            await coordinator._queue.join()

            assert coordinator._conn.connect_count == 2
            assert simulator.firmware_queries == 2
            assert coordinator.firmware_version == "V1.0054"

    @pytest.mark.parametrize(
        "firmware_response",
        [
            "command error",  # firmware does not know the query
            "",  # empty frame
            "Get Out[1] Volume : -44.1",  # mismatched reply
            "Fw version : unknown",  # matches loosely, cannot be parsed
            None,  # no reply at all: read times out
        ],
    )
    async def test_unusable_reply_never_drops_connection(
        self, firmware_response: str | None
    ) -> None:
        """Every failure mode leaves the socket up and the version unset."""
        availability: list[bool] = []

        def _on_availability(*, is_available: bool) -> None:
            availability.append(is_available)

        with patch(
            "custom_components.triad_ams.connection.FIRMWARE_QUERY_TIMEOUT", 0.3
        ):
            async with _stack(firmware_response=firmware_response) as (
                simulator,
                coordinator,
            ):
                coordinator.add_availability_listener(_on_availability)
                await coordinator.get_output_volume(1)
                await coordinator._queue.join()

                assert simulator.firmware_queries == 1
                assert coordinator.firmware_version is None
                assert coordinator.is_available is True
                assert availability == []
                assert coordinator._conn.connect_count == 1
                assert coordinator._conn._writer is not None

                # Normal traffic continues on the same connection, in sync,
                # and the query is not retried.
                await coordinator.set_output_volume(2, 0.6)
                assert abs(await coordinator.get_output_volume(2) - 0.6) < 0.02
                assert await coordinator.get_output_mute(2) is False
                await coordinator._queue.join()
                assert coordinator._conn.connect_count == 1
                assert simulator.firmware_queries == 1
