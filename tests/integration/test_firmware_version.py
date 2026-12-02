"""
Integration tests for the firmware version query (issue #230).

These run the real coordinator/connection stack over TCP against the
simulator. They model the live AMS-8 failure (firmware V1.05.74), where the
reply to the query arrives only after the query stopped waiting, and prove
that the next command still gets its own answer, nothing reconnects, the
device never goes unavailable, and the version is still recorded.

A later probe of the same amplifier measured the reply at about 4.7 s. The
query now waits 8 s, holding the command queue, so it normally reads its own
reply; the late-reply cases stay as the second line of defence.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from custom_components.triad_ams.connection import FIRMWARE_QUERY
from custom_components.triad_ams.coordinator import (
    TriadCoordinator,
    TriadCoordinatorConfig,
)
from custom_components.triad_ams.exceptions import TransientDeviceError
from tests.integration.simulator import TriadAmsSimulator, triad_ams_simulator

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

VERSION = "V1.05.74"
# Patched firmware query wait (seconds); late replies arrive after it.
QUERY_WAIT = 0.3


class _Stack:
    """A started coordinator on a simulator, with availability tracking."""

    def __init__(
        self, simulator: TriadAmsSimulator, coordinator: TriadCoordinator
    ) -> None:
        """Attach listeners that record availability and versions."""
        self.simulator = simulator
        self.coordinator = coordinator
        self.availability: list[bool] = []
        self.versions: list[str] = []
        coordinator.add_availability_listener(self._on_availability)
        coordinator.add_firmware_listener(self.versions.append)

    def _on_availability(self, *, is_available: bool) -> None:
        self.availability.append(is_available)

    def assert_never_disturbed(self) -> None:
        """Assert one TCP connection, never dropped, never unavailable."""
        assert self.simulator.connections == 1
        assert self.coordinator._conn.connect_count == 1
        assert self.coordinator._conn._writer is not None
        assert self.coordinator.is_available is True
        assert self.availability == []
        assert self.simulator.firmware_queries == 1


@contextlib.asynccontextmanager
async def _stack(
    *,
    mode: str = "immediate",
    firmware_response: str | None = "Fw version : V1.05.74",
    firmware_delay: float = 0.0,
    frame_size: int | None = None,
    query_wait: float = QUERY_WAIT,
) -> AsyncGenerator[_Stack]:
    """Run a started coordinator against a simulator with the given firmware."""
    with patch(
        "custom_components.triad_ams.connection.FIRMWARE_QUERY_TIMEOUT", query_wait
    ):
        async with triad_ams_simulator(frame_size=frame_size) as (
            simulator,
            host,
            port,
        ):
            simulator.firmware_response = firmware_response
            simulator.firmware_mode = mode
            simulator.firmware_delay = firmware_delay
            # Distinct volumes so a reply mixed up between outputs is caught.
            for output in range(1, 9):
                simulator._volumes[output] = 10 * output
            config = TriadCoordinatorConfig(
                host=host,
                port=port,
                input_count=8,
                min_send_interval=0.01,
                poll_interval=60.0,
            )
            coordinator = TriadCoordinator(config)
            stack = _Stack(simulator, coordinator)
            await coordinator.start()
            try:
                yield stack
            finally:
                await coordinator.stop()
                await coordinator.disconnect()


FRAME_SIZES = [None, 150]


class TestFirmwareVersionIntegration:
    """End-to-end behavior of the firmware query."""

    @pytest.mark.parametrize("frame_size", FRAME_SIZES)
    async def test_on_time_reply_read_once(self, frame_size: int | None) -> None:
        """The version is read once, however many commands follow."""
        async with _stack(frame_size=frame_size) as stack:
            for output in (1, 2, 3):
                volume = await stack.coordinator.get_output_volume(output)
                assert volume == pytest.approx(output / 10)
            await stack.coordinator._queue.join()

            assert stack.coordinator.firmware_version == VERSION
            assert stack.versions == [VERSION]
            stack.assert_never_disturbed()

    @pytest.mark.parametrize("frame_size", FRAME_SIZES)
    async def test_slow_reply_read_by_the_query_with_the_queue_held(
        self, frame_size: int | None
    ) -> None:
        """
        The measured AMS-8 timing, scaled 1:10: reply at 0.47 s, wait 0.8 s.

        The query reads its own reply, and the commands queued behind it are
        not sent until it has, so nothing is interleaved with the reply.
        """
        delay = 0.47
        async with _stack(
            mode="delayed",
            firmware_delay=delay,
            frame_size=frame_size,
            query_wait=0.8,
        ) as stack:
            coordinator = stack.coordinator
            simulator = stack.simulator
            returned: list[str | None] = []
            real_query = coordinator._conn.get_firmware_version

            async def _spy() -> str | None:
                returned.append(await real_query())
                return returned[-1]

            with patch.object(coordinator._conn, "get_firmware_version", _spy):
                # The first success queues the query; these wait behind it.
                assert await coordinator.get_output_volume(1) == pytest.approx(0.1)
                results = await asyncio.gather(
                    coordinator.get_output_volume(2),
                    coordinator.get_output_mute(3),
                    coordinator.get_output_source(4),
                    coordinator.get_output_volume(5),
                )
                await coordinator._queue.join()
            assert results[0] == pytest.approx(0.2)
            assert results[1] is False
            assert results[2] is None
            assert results[3] == pytest.approx(0.5)

            # The query itself returned the version (not the late-reply path).
            assert returned == [VERSION]
            assert coordinator.firmware_version == VERSION
            assert stack.versions == [VERSION]

            # Nothing reached the amplifier between the query and its reply.
            commands = [command for _at, command in simulator.command_log]
            index = commands.index(FIRMWARE_QUERY)
            assert index == 1
            assert len(commands) == 6
            query_at = simulator.command_log[index][0]
            reply_at = simulator.firmware_reply_sent_at
            assert reply_at is not None
            assert reply_at - query_at >= delay
            assert simulator.command_log[index + 1][0] >= reply_at
            stack.assert_never_disturbed()

    @pytest.mark.parametrize("frame_size", FRAME_SIZES)
    @pytest.mark.parametrize("mode", ["before_next", "bundled"])
    async def test_late_reply_read_by_the_next_command(
        self, mode: str, frame_size: int | None
    ) -> None:
        """The live AMS-8 failure: the next command reads the late reply."""
        async with _stack(mode=mode, frame_size=frame_size) as stack:
            coordinator = stack.coordinator
            # A burst like entity setup; the query is queued in the middle.
            results = await asyncio.gather(
                coordinator.get_output_volume(1),
                coordinator.get_output_volume(2),
                coordinator.get_output_mute(3),
                coordinator.get_output_source(4),
            )
            await coordinator._queue.join()
            assert results[0] == pytest.approx(0.1)
            assert results[1] == pytest.approx(0.2)
            assert results[2] is False
            assert results[3] is None

            # The command after the timed-out query gets its own answer.
            assert await coordinator.get_output_volume(5) == pytest.approx(0.5)
            await coordinator.set_output_volume(6, 0.33)
            assert await coordinator.get_output_volume(6) == pytest.approx(0.33)
            await coordinator._queue.join()

            assert coordinator.firmware_version == VERSION
            assert stack.versions == [VERSION]
            stack.assert_never_disturbed()

    @pytest.mark.parametrize("frame_size", FRAME_SIZES)
    async def test_late_reply_while_idle(self, frame_size: int | None) -> None:
        """A reply that lands between commands is recorded, not misread."""
        async with _stack(
            mode="delayed", firmware_delay=QUERY_WAIT + 0.3, frame_size=frame_size
        ) as stack:
            coordinator = stack.coordinator
            assert await coordinator.get_output_volume(1) == pytest.approx(0.1)
            await coordinator._queue.join()  # the query has given up
            assert coordinator.firmware_version is None

            await asyncio.sleep(0.6)  # the late reply arrives meanwhile
            assert await coordinator.get_output_volume(2) == pytest.approx(0.2)
            assert await coordinator.get_output_mute(2) is False

            assert coordinator.firmware_version == VERSION
            assert stack.versions == [VERSION]
            stack.assert_never_disturbed()

    async def test_late_reply_racing_normal_traffic(self) -> None:
        """A reply landing in the middle of steady traffic never desyncs it."""
        async with _stack(mode="delayed", firmware_delay=QUERY_WAIT + 0.5) as stack:
            coordinator = stack.coordinator
            for _ in range(4):
                for output in (1, 2, 3):
                    volume = await coordinator.get_output_volume(output)
                    assert volume == pytest.approx(output / 10)
            await coordinator._queue.join()

            assert coordinator.firmware_version == VERSION
            assert stack.versions == [VERSION]
            stack.assert_never_disturbed()

    async def test_late_reply_in_place_of_the_next_answer(self) -> None:
        """If a command loses its reply to the late line it fails softly."""
        async with _stack(mode="instead_of_next") as stack:
            coordinator = stack.coordinator
            assert await coordinator.get_output_volume(1) == pytest.approx(0.1)
            await coordinator._queue.join()
            with (
                patch("custom_components.triad_ams.connection.CONNECTION_TIMEOUT", 0.5),
                pytest.raises(TransientDeviceError),
            ):
                await coordinator.get_output_volume(2)
            assert await coordinator.get_output_volume(2) == pytest.approx(0.2)

            assert coordinator.firmware_version == VERSION
            stack.assert_never_disturbed()

    @pytest.mark.parametrize(
        "firmware_response",
        [
            None,  # no reply at all: the wait runs out
            "command error",  # firmware does not know the query
            "",  # empty frame
            "Get Out[1] Volume : -44.1",  # mismatched reply
            "�� garbage �",  # garbage
            "Fw version : unknown",  # firmware line that cannot be parsed
        ],
    )
    async def test_unusable_reply_never_drops_connection(
        self, firmware_response: str | None
    ) -> None:
        """Every failure mode leaves the socket up and the version unset."""
        async with _stack(firmware_response=firmware_response) as stack:
            coordinator = stack.coordinator
            assert await coordinator.get_output_volume(1) == pytest.approx(0.1)
            await coordinator._queue.join()

            assert coordinator.firmware_version is None
            stack.assert_never_disturbed()

            # Normal traffic continues on the same connection, in sync,
            # and the query is not retried.
            await coordinator.set_output_volume(2, 0.6)
            assert await coordinator.get_output_volume(2) == pytest.approx(0.6)
            assert await coordinator.get_output_mute(2) is False
            await coordinator._queue.join()
            assert stack.versions == []
            stack.assert_never_disturbed()

    async def test_query_not_repeated_after_reconnect(self) -> None:
        """A dropped and reopened connection is not queried again."""
        async with _stack(firmware_response=None) as stack:
            coordinator = stack.coordinator
            await coordinator.get_output_volume(1)
            await coordinator._queue.join()
            assert stack.simulator.firmware_queries == 1

            coordinator._conn.close_nowait()
            await coordinator.get_output_volume(1)
            await coordinator.get_output_volume(2)
            await coordinator._queue.join()

            assert coordinator._conn.connect_count == 2
            assert stack.simulator.firmware_queries == 1
