"""Constants for the Triad AMS integration."""

import asyncio

DOMAIN = "triad_ams"

VOLUME_STEPS = 0x64  # Device expects 0..0x64 (0..100) for volume-related values

# DSP / EQ protocol constants (FF 55)
DSP_DB_MIN = -12.0
DSP_DB_MAX = 12.0
DSP_DB_STEP = 0.5
DSP_DB_MAX_WIRE = 0x30  # 0x00 = -12.0 dB, 0x18 = 0.0 dB, 0x30 = +12.0 dB
DSP_MAX_VOLUME_MIN = 1
EQ_BAND_COUNT = 5
EQ_BAND_FREQ_BASE_OP = 0x20  # 0x20..0x24 -> Band 1..5 Freq
EQ_BAND_GAIN_BASE_OP = 0x25  # 0x25..0x29 -> Band 1..5 Gain
DSP_STARTUP_SYNC_DELAY = 1.5  # Seconds before initial background DSP read

# Connection and timeout constants
CONNECTION_TIMEOUT = 5.0  # Timeout for connection operations (seconds)
SHUTDOWN_TIMEOUT = 1.0  # Timeout for graceful shutdown of workers (seconds)
DEVICE_COMMAND_DELAY = 0.1  # Delay between command send and response read (seconds)
POST_CONNECT_DELAY = 0.2  # Delay after establishing connection (seconds)
# Max wait for the optional firmware version reply (seconds). A live AMS-8 on
# V1.05.74 took about 4.7 s to answer (measured 2026-12-02), so 5 s left only
# 0.3 s of margin. The command queue is held for the whole wait, so that
# nothing else is on the wire when the reply arrives. The query runs once per
# Home Assistant start, so a firmware that never answers stalls the queue for
# this long exactly once.
FIRMWARE_QUERY_TIMEOUT = 8.0
BUFFER_DRAIN_TIMEOUT = 0.05  # Max wait when draining padding/stale bytes (seconds)
# Consecutive clean exchanges (no padding drained, no stale bytes flushed)
# before a connection decides the firmware uses single-NUL framing and stops
# paying the timed drain/flush windows on every command.
CLEAN_EXCHANGES_TO_SKIP_DRAIN = 3

# Network-related exceptions that should trigger connection reset
NETWORK_EXCEPTIONS: tuple[type[Exception], ...] = (
    OSError,
    TimeoutError,
    asyncio.IncompleteReadError,
    asyncio.CancelledError,
)
