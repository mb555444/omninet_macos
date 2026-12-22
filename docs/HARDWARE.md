# ZyXEL omni.net D Hardware Notes

Findings gathered from read-only firmware analysis and RAM probes on a
**ZyXEL omni.net D** (`DATA DSS1: V 1.05` / `V 1.06`).

## CPU & Memory Map (Fixed Hardware Decode)

- **CPU**: Motorola 68000-class, big-endian (strict even-address word/long
  alignment — odd accesses raise vector 3 Address Error).
- **No MC68302/LC302-style BAR**: reading `0x0000F2` in supervisor mode
  (`SR=0x2700`) returns `0x0000`, not `0xBFFF`.
- **Address decode is fixed** (flash cannot be remapped to `0x400000`):

| Range | Backing | Notes |
|---|---|---|
| `0x000000–0x01FFFF` | 128 KiB RAM | Mirrored across `0x000000–0x1FFFFF` (A17–A20 ignored) |
| `0x200000–0x203FFF` | 16 KiB boot/kernel flash | Identical prefix across V1.05 and V1.06 |
| `0x204000–0x27FFFF` | Application flash (`0x7C000` B) | Includes erased slot `0x264000–0x273FFF` (64 KiB) on V1.05 |
| `0x280000–0x2FFFFF` | Unmapped | Reads `0xFFFF` |
| `0x300000–0x37FFFF` | Flash mirror | A20 ignored |
| `0x400000+` | Open bus | Stock Mac 128K ROM cannot run unmodified here |
| `0xFFF000–0xFFF3FF` | Peripheral registers | Mirrored every `0x400` (A10/A11 ignored) |

## Peripheral Registers (`0xFFFFF000`)

| Address | Function | Notes |
|---|---|---|
| `0xFFFFF032` | DTE UART TX data | Write low byte |
| `0xFFFFF050` | DTE UART RX data | Read low byte |
| `0xFFFFF073` | DTE UART RX status | Bit 0 set when byte available |
| `0xFFFFF07C` | DTE UART TX status | Nonzero when ready to transmit |
| `0xFFFFF0BA` | **Hardware watchdog** | Write word `1` periodically (~0.5–0.7 s timeout) |
| `0xFFFFF110–0xFFFFF11F` | **Live ISDN/serial regs** | **Do not write** — prior probe altered readback |

## Vendor Firmware Debug & Update Commands

- `ATRaddr` — hex dump 256 bytes at `addr` (e.g., `ATR00000100`).
- `ATWW[B]addr=hexval` — write word (or byte with `B`) to RAM.
- `ATDNXfrom,length` — dump memory over XMODEM-CRC (`lrzsz` `rx`).
- `ATUPX` — XMODEM application firmware updater (expects `0x31FC` as first
  instruction word and 16-bit end-around-carry checksum at offset `0x7BFFE`).
- Vector 68 (`0x00000110`) is the DTE serial RX IRQ:
  - V1.05: `0x00208030`
  - V1.06: `0x0020817A`

## Watchdog Timing Note

The hardware watchdog resets the modem after ~0.5–0.7 s without a write of `1`
to `0xFFFFF0BA`. At 9600 baud, a single 522-byte `M2DS` sector reply takes
~544 ms — right on the edge of the timeout. Both `firmware/loader.s`,
`firmware/omni_input.s`, and the updated `firmware/omni_shim.s` kick the
watchdog in every polling loop. V1.05 also auto-bauds cleanly to **115200 baud**
(~45 ms per sector reply).

## RAM Layout for Flash-Resident Mac 128K ROM

| Range | Purpose |
|---|---|
| `0x000000–0x0003FF` | 68k vector table |
| `0x000400–0x0007FF` | Mac A-trap dispatch table (512 entries) |
| `0x000B00–0x004DFF` | `SysZone` / `RAMBase` (includes `omni_input.bin` via `_NewPtrSys`) |
| `0x004E00–0x018FFF` | Application heap (`ApplLimit = 0x19000`, fits Finder `CODE` 2) |
| `0x019000–0x019FFF` | Shim writable state (`0x19000–0x19019`) + Finder stack |
| `0x01A000–0x01A3FF` | Relocated 1 KiB boot-block buffer (stock was `0x10000`) |
| `0x01A400–0x01A53F` | Relocated temporary boot `screenPort` (stock was `0xFE00`) |
| `0x01A700–0x01FC7F` | Mac 512×342 1-bit framebuffer (`21,888` bytes, `0`=white `1`=black) |
