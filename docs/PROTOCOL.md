# Triad AMS TCP Protocol Reference

This documents the device protocol used by `custom_components/triad_ams`,
including the extended command set reverse-engineered from packet captures of
third-party control software communicating with a Triad AMS-16 (firmware
V1.0054). All commands travel over a plain TCP connection to port `52000`.

## Framing

Two frame families exist. Both start with a magic byte pair, followed by a
length byte that covers the remaining payload.

- `FF 55 <len> <group> <opcode> [args...]` — original commands with
  single-byte values.
- `FF 56 <len> <group> <opcode> [args...]` — extended commands. Setters
  carry a 32-bit big-endian **signed** value; gain and Q values are scaled
  by 100 on the wire (e.g. `+12.00 dB` → `0x000004B0`).

Queries append `F5` after the opcode, followed by the 0-based channel byte.
Responses are null-terminated ASCII strings (padded to 150 bytes on the
wire), e.g. `Set Out[13] Low Shelf gain to 12`.

Channels (inputs, outputs) are 0-based on the wire and 1-based in responses.

The device also emits unsolicited `AudioSense:Input[N]: 0|1` events (N is
0-based) when input signal detection changes.

### Value encodings

| Kind | Encoding | Range |
| --- | --- | --- |
| Volume-like (volume, max volume, turn-on volume) | 1 byte, `0x00`–`0x64` | 0–100 |
| ±12 dB offsets (input gain, balance, legacy bass/treble) | `(dB + 12) * 2` | `0x00`–`0x30`, `0x18` = 0 dB |
| Sub volume offset (−12..0 dB) | `(dB + 12) * 2` | `0x00`–`0x18` |
| Test tone volume (−24..0 dB) | `(dB + 24) * 2` | `0x00`–`0x30` |
| Delays | 1 byte, milliseconds | 0–80 |
| FF56 frequencies | int32, Hz | e.g. 20–20000 |
| FF56 gain / Q | int32, value × 100 | e.g. −1200..1200 |

## Command table

`out`/`in` are 0-based channel bytes; `v4` is a 4-byte big-endian signed
value. Get variants insert `F5` before the channel byte.

### Routing, volume, mute (previously known)

| Function | Set | Get |
| --- | --- | --- |
| Route output to input | `FF 55 04 03 1D out in` | `FF 55 04 03 1D F5 out` |
| Disconnect output | `FF 55 04 03 1D out <input_count>` | — |
| Output volume | `FF 55 04 03 1E out val` | `FF 55 04 03 1E F5 out` |
| Mute on / off | `FF 55 03 03 17 out` / `FF 55 03 03 18 out` | `FF 55 04 03 17 F5 out` |
| Volume step up / down | `FF 55 03 03 13/14 out` (large: `15/16`) | — |
| Trigger zones 1-8 / 9-16 / ASG on | `FF 55 03 05 50 00/01/02` | — |
| Trigger zones off | `FF 55 03 05 51 00/01/02` | — |

### Input settings (new)

| Function | Set | Get |
| --- | --- | --- |
| Input gain (±12 dB) | `FF 55 04 02 04 in val` | `FF 55 04 02 04 F5 in` |
| Input delay (0–80 ms) | `FF 56 04 02 04 in ms` | `FF 56 04 02 04 F5 in` |
| Audio sense (signal detect) | — | `FF 56 04 02 03 F5 in` |

### Output settings (new)

| Function | Set | Get |
| --- | --- | --- |
| Max volume | `FF 55 04 03 1F out val` | `FF 55 04 03 1F F5 out` |
| Turn-on (start) volume | `FF 55 04 03 33 out val` | `FF 55 04 03 33 F5 out` |
| Balance (±12 dB) | `FF 55 04 03 31 out val` | `FF 55 04 03 31 F5 out` |
| Loudness on / off | `FF 55 03 03 1A/1B out` | `FF 55 04 03 1A F5 out` |
| Output delay (0–80 ms) | `FF 56 04 03 09 out ms` | `FF 56 04 03 09 F5 out` |
| Output DSP mode | `FF 56 04 03 0B out mode` | `FF 56 04 03 0B F5 out` |
| Stereo / mono (legacy) | `FF 55 03 03 10 / 11 out` | `FF 55 04 03 10 F5 out` |
| Bass / treble (legacy, ±12 dB) | `FF 55 04 03 2F / 30 out val` | `... F5 out` |

Output DSP modes: `0` = DSP Bypass Stereo, `1` = Stereo, `2` = Mono,
`3` = 2.1 Stereo, `4` = 2.1 Mono, `5` = Test Signal.

### Shelf filters (bass / treble tone controls, new)

| Parameter | Low shelf | High shelf |
| --- | --- | --- |
| Frequency | `FF 56 07 03 03 out v4` | `FF 56 07 03 01 out v4` |
| Gain (×100) | `FF 56 07 03 0D out v4` | `FF 56 07 03 0C out v4` |
| Q (×100) | `FF 56 07 03 04 out v4` | `FF 56 07 03 02 out v4` |

Gets use `FF 56 04 03 <op> F5 out`.

### 5-band room EQ (AMS8 v1, FF 55)

Verified live on Triad AMS-8 (firmware V1.05.74). Each band (1–5) uses a
single-byte opcode in group `0x03`:

| Parameter | Opcodes (Bands 1–5) | Set | Get | Integration status |
| --- | --- | --- | --- | --- |
| Center frequency | `0x20`–`0x24` | `FF 55 04 03 <op> out val` | `FF 55 04 03 <op> F5 out` | Read (entity labels) |
| Band gain (±12 dB) | `0x25`–`0x29` | `FF 55 04 03 <op> out val` | `FF 55 04 03 <op> F5 out` | Implemented |
| Band Q | `0x2A`–`0x2E` | `FF 55 04 03 <op> out val` | `FF 55 04 03 <op> F5 out` | Documented only (not implemented) |
| Output group | `0x32` | — | `FF 55 04 03 32 F5 out` | Documented only (not implemented) |

Band gains use the same `(dB + 12) * 2` encoding (`0x00`–`0x30`, `0x18` = 0 dB,
0.5 dB steps) as Bass, Treble, Balance, and Input Gain. Balance queries answer
`Bal Center`, `Bal L <n>`, or `Bal R <n>`.

### 12-band room EQ (new)

Sub-opcode = `(band - 1) * 0x10 + offset`, band 1–12, offset `0` =
frequency, `1` = gain (×100), `2` = Q (×100).

- Set: `FF 56 07 05 <sub> out v4`
- Get: `FF 56 04 05 <sub> F5 out`
- EQ lock: `FF 56 04 03 08 out 01|00`; query `FF 56 04 03 08 F5 out`

### 2.1 crossover (new)

| Function | Set | Get |
| --- | --- | --- |
| Crossover frequency | `FF 56 07 03 05 out v4` | `FF 56 04 03 05 F5 out` |
| Crossover type (0–5) | `FF 56 04 03 06 out val` | `FF 56 04 03 06 F5 out` |
| Sub volume offset | `FF 56 04 03 07 out val` | `FF 56 04 03 07 F5 out` |

Crossover types: `0/1/2` = Butterworth 12/24/48 dB/Oct, `3/4/5` =
Linkwitz-Riley 12/24/48 dB/Oct.

### Test tone (new)

- Volume (−24..0 dB): `FF 56 04 04 01 out val`
- The tone itself is enabled by selecting output mode `5` (Test Signal).

### Device-level (new)

| Function | Command | Response |
| --- | --- | --- |
| Reboot | `FF 55 03 06 B4 00` | `Reboot Command` |
| Factory reset (not exposed) | `FF 55 02 0B B0` | `Factory Reset Command` |
| Firmware version | `FF 55 03 06 65` | `Fw version : V1.0054`. Slow: about 4.7 s on an AMS-8 with V1.05.74. With a trailing `F5` (`FF 55 03 06 65 F5`) that firmware answers `Command error` at once. A late reply can surface on another open connection (see below) |
| MAC address | `FF 55 03 08 80 F5` | `Get MAC Add 00:0F:FF:xx:xx:xx` |
| Power status | `FF 55 03 01 01 F5` | `Get Power status : Working` |
| Power on / off | `FF 55 02 01 01 / 02` | (off requires physical reboot!) |

The firmware version query really is a five-byte frame: the length byte
says `03` but only two payload bytes (`06 65`) follow. This is a vendor
quirk confirmed in the packet captures, not a truncated capture.

Do not append `F5` to make the length byte come out right: a live AMS-8 on
V1.05.74 answers the six-byte `FF 55 03 06 65 F5` with `Command error`
immediately (probe run 2026-12-02).

The reply is slow on some firmware. An AMS-16 on V1.0054 answers at once,
but a live AMS-8 on V1.05.74 took about 4.7 seconds to send
`Fw version : V1.05.74` (probe run 2026-12-02). Nothing else happened on the
connection in between, so the amplifier is simply slow: it is not holding
the reply back until more bytes arrive.

The reply is not tied to the socket that asked. If the asking connection is
closed before the reply is ready, the amplifier delivers it on another open
connection instead, where it turns up unannounced in the middle of that
client's traffic. Any client that keeps a connection open can therefore see
a `Fw version` line it never asked for.

The integration handles this in two layers:

- The query is sent once per Home Assistant start (or integration reload),
  after the first command has succeeded, in the background through the paced
  command queue. It is not repeated on a reconnect, and entity setup does not
  wait for it.
- The query waits up to 8 seconds for a line starting with `Fw version`,
  reading past unsolicited events and unrelated frames. The command queue is
  held for that time: no other command is written to the connection until
  the reply has been read or the wait has run out, so the reply cannot be
  interleaved with another command's answer. `command error`, an unparseable
  reply or no reply leaves the version unset. None of those close the
  connection or mark the device unavailable.
- As a second line of defence, every other command recognises a `Fw version`
  line in its response stream (as its own frame, bundled with the real
  reply, or flushed as stale bytes before a send), records the version from
  it, skips it, and goes on to read its own reply. So a reply that arrives
  after the wait, or one meant for another connection, is still reported and
  never desynchronises the command that happens to read it.

The parsed version (`V` followed by digits and dots) is stored as the
device's `sw_version`.

## Timing notes (observed)

- Minimum inter-command delay: 25 ms (the integration uses 150 ms).
- Routing (`set output to input`) wants ~100 ms before the next command.
- Output mode / crossover / sub offset commands want ~50 ms.
- Power off is avoided: recovering requires a physical power cycle. This
  integration does not send it.
