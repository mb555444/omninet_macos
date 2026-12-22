# Serial Protocols

All runtime traffic shares the omni.net D DTE UART at **115200 8N1**
(auto-bauded by V1.05).

## 1. RAM Loader (`firmware/loader.s`)

Uploaded via `ATWW` word writes to `(vector68 & 0xFFFF)` so only the high word
of vector 68 (`0x00000110`) needs updating (`0x0020xxxx` → `0x0000xxxx`),
avoiding a torn-pointer race.

1. Host sends one trigger byte (`0x55`) → RX IRQ 68 enters loader.
2. Loader disables IRQs (`SR=0x2700`), kicks watchdog, replies `'L'`.
3. Host sends `addr32 BE | len32 BE | sum16 BE | payload` (`sum16` = sum of
   payload bytes mod 65536).
4. Loader verifies checksum: replies `'E'` on mismatch, `'G'` on success.
5. Loader restores the original firmware vector 68 (patched by `omninet_agent.py`
   from live `ATR00000100` readback) and calls `addr`.

## 2. Framebuffer Stream (`M2FC` / `FC2M`)

Encodes the exact `21,888`-byte (`512×342` 1-bit) framebuffer:

- Header: ASCII `M2FC` (4 bytes)
- Token stream (repeats until `21,888` output bytes are produced):
  - `0x00–0x7F`: `(tok + 1)` literal bytes (`1..128`)
  - `0x80–0xBF`: repeat next byte `((tok & 0x3F) + 3)` times (`3..66`)
  - `0xC0–0xFF`: alternate next 2 bytes `((tok & 0x3F) + 3)` bytes (`3..66`)
- Trailer: ASCII `FC2M` (4 bytes)

With `firmware/omni_input.s` loaded, a 32-bit rolling `ROL+XOR` hash gates
transmission so idle Finder sends zero redundant frames.

## 3. Virtual Read-Only Floppy (`M2DR` / `M2DS`)

The 400 KiB System 1.1 floppy stays on the host; `.Sony` reads are proxied
sector-by-sector (512 bytes):

- Device → Host: `M2DR` + `sector:u32 BE` + `length:u16 BE` (`0x0200`)
- Host → Device: `M2DS` + `sector:u32 BE` + `length:u16 BE` (`0x0200`) +
  `512` payload bytes (with verified `0x0040xxxx → 0x00264000+` relocations
  applied in flight)
- Optional diagnostic mode (`--receive-diagnostics` + `--disk-reply-checksum16`):
  appends a BE 16-bit additive word sum and emits stage bytes `0x01..0x04`.

## 4. Synchronous Input Poll (`M2IN` / `M2IR`)

When `firmware/omni_input.s` is loaded into `SysZone`, it hooks
`_GetNextEvent` (`$A970`), `_EventAvail` (`$A971`), and `_Button` (`$A974`)
and polls deterministically on every call (avoiding races with `M2DR`/`M2DS`):

- Device → Host: `M2IN` (4 bytes)
- Host → Device: `M2IR` (4 bytes) + `count:u8` (`0..16`) + `count` × 6-byte records

| Tag | Format (6 bytes) | Action |
|---|---|---|
| `'M'` | `'M', btn, x_hi, x_lo, y_hi, y_lo` | Absolute mouse (`0..511`, `0..341`), `btn`: `0x00`=down `0x80`=up; updates `MTemp`/`RawMouse`/`Mouse`, calls `JCrsrTask`, posts `mouseDown`/`mouseUp` on transitions |
| `'K'` | `'K', keycode, ascii, 0, 0, 0` | Sets `KeyMap` bit, posts `keyDown` |
| `'k'` | `'k', keycode, ascii, 0, 0, 0` | Clears `KeyMap` bit, posts `keyUp` |
| `'F'` | `'F', 0, 0, 0, 0, 0` | Force full framebuffer resend |
| `'R'` | `'R', 0, 0, 0, 0, 0` | Clean reboot to flash reset vector `0x00200008` |

The host agent coalesces consecutive `'M'` events with identical `btn` state so
pointer motion stays responsive without dropping button transitions.
