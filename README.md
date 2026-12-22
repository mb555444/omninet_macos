# Classic Macintosh on a ZyXEL omni.net D

I had an old 1990s **ZyXEL omni.net D** ISDN terminal adapter sitting in a box
of spare hardware. ISDN is long dead, so it wasn't doing much anymore. Out of
curiosity I hooked it up to a serial port, dumped the firmware, and found out it
runs a **Motorola 68000-class CPU** with **128 KiB of RAM** and **512 KiB of
flash**.

That's roughly the same core spec as a 1984 Macintosh 128K, so I figured I'd
see how far I could get trying to boot classic Mac OS on it.

It ended up working better than expected:

- The modem still boots into its regular ZyXEL V1.05 firmware and responds to
  `AT` commands normally.
- A 16-byte RAM trampoline jumps into a patched **1984 Macintosh 128K ROM**
  stored in an unused 64 KiB region of the modem's flash.
- It boots through the **"Welcome to Macintosh."** dialog into **System 1.1 /
  Finder 1.1g**, streaming the `512×342` screen over 115200-baud serial to a
  2× X11 window on the host PC.
- The host serves the 400 KiB System 1.1 disk image read-only, one 512-byte
  sector at a time, over the same serial line.
- Mouse tracking, clicks, menus, keyboard input, **Get Info**, **Note Pad**,
  and **Calculator** (`2 + 3 = 5`) all work. Closing the viewer reboots back
  into the ZyXEL AT prompt.

No external code, Apple ROMs, Mac disk images, or ZyXEL firmware binaries are
included in this repository. Everything is built locally from your own copies.

<img src="media/omninet-device.jpg" alt="ZyXEL omni.net D connected over serial with three jumper wires" width="420">

[Demo video running on real hardware (`media/omninet-macos-demo.mp4`)](media/omninet-macos-demo.mp4)

## What works, what doesn't, and what's emulated

**Works**
- Boots through the **"Welcome to Macintosh."** dialog into **System 1.1 / Finder 1.1g** directly on the modem's real 68000 CPU.
- Keeps the stock ZyXEL V1.05 firmware and `AT` prompt intact; closing the viewer reboots cleanly back to `AT → OK`.
- Streams the `512×342` framebuffer to a 2× X11 viewer over 115200-baud serial using dirty-frame hashing.
- Mouse tracking, clicks, pull-down menus, and keyboard input.
- **Get Info**, **Note Pad**, and **Calculator** (`2 + 3 = 5`).

**Doesn't work**
- **Saving / writes:** The virtual floppy is read-only (`wPrErr`), so Note Pad edits and moved icons don't persist.
- **Sound:** There's no Mac audio hardware.
- **Real timing / clock:** No RTC or 60 Hz VBL interrupt, so `MenuFlash` and four DA `Ticks` spin-waits are patched out (and timing-sensitive software won't behave properly).
- **Mac ports:** No AppleTalk, printer, or extra modem port inside Mac OS; the single UART is busy carrying screen, disk, and input.
- **Broader software support:** Only System 1.1 / Finder 1.1g and a few desk accessories have been tested. Software with hardcoded `0x0040xxxx` ROM addresses would need relocations too.

**Host-assisted / stubbed**
- **Not emulated:** The CPU, 128 KiB RAM, and patched Mac ROM all run directly on the omni.net D. (Musashi was only used offline for debugging.)
- **Display:** No video chip; the framebuffer in RAM (`0x1A700`) is RLE-compressed and sent over serial to the X11 viewer.
- **Floppy drive:** `.Sony` is replaced with a read-only serial proxy; the host serves 512-byte sectors from `System Disk.img` with 131 ROM-pointer relocations and the input hook overlay applied.
- **Mouse & keyboard:** Captured in the X11 viewer and polled synchronously over serial (`M2IN`/`M2IR`) into Mac low-memory state and `_PostEvent`.
- **VIA / IWM / SCC:** Stubbed out in `firmware/omni_shim.s`.

## How it came together

### 1. Finding the AT debug menu

The modem accepts regular AT commands on `/dev/ttyS0` and auto-bauds up to
115200. Going through its built-in help pages turned up a debug menu with a few
very useful commands:

- `ATRaddr`: hex dump 256 bytes at `addr`
- `ATWW[B]addr=val`: write a word (or byte) to RAM
- `ATDNXfrom,length`: dump memory over XMODEM-CRC (`lrzsz` `rx`)
- `ATUPX`: XMODEM firmware updater

After taking a full 512 KiB flash backup with `rx`, probing memory showed
128 KiB of RAM at `0x000000–0x01FFFF`, 512 KiB of flash at `0x200000–0x27FFFF`,
and UART registers under `0xFFFFF0xx`.

### 2. A small RAM loader over IRQ 68

Writing a whole program word-by-word with `ATWW` would be slow, so the first
real piece of code was a 222-byte 68k loader (`firmware/loader.s`) that accepts
binary uploads at 115200 baud.

Rather than overwriting a full 32-bit interrupt vector while the firmware is
running, the loader is placed at `(vector68 & 0xFFFF)` (`0x0000817A` on V1.06,
`0x00008030` on V1.05). Turning it on is then a single 16-bit write that flips
the high word of vector 68 from `0x0020` to `0x0000`. Sending one trigger byte
fires the serial RX interrupt, masks IRQs, receives the payload, runs it,
restores vector 68, and returns to the AT prompt:

```text
loader_addr = 0x0000817a  (222 bytes, readback verified)
loader_ready = true       ('L')
loader_go    = true       ('G')
program_output = "Hello World\r\n"
prompt_restored = true
```

### 3. Fixed address decoding and the watchdog

A classic Mac expects its ROM at `0x400000`, so I checked whether the modem had
programmable chip selects to remap flash there. Reading `0x0000F2` in
supervisor mode returned `0x0000` (no MC68302-style BAR), peripherals mirrored
every `0x400`, RAM mirrored across `0x000000–0x1FFFFF`, and `0x400000+` was open
bus. The decode is fixed in hardware, which meant rebasing and patching the Mac
ROM instead.

I also ran into the hardware watchdog at `0xFFFFF0BA`. If nothing writes `1` to
it every 0.5–0.7 seconds, the modem cold-resets. Every polling loop from this
point on had to kick it.

### 4. First Mac ROM code on the hardware

Using [`jonathanschilling/mac_rom`](https://github.com/jonathanschilling/mac_rom)
(which builds the stock `mac_128k` ROM, MD5 `1d7f52d2d490524954f6afce083d9593`),
I rebased a test build into RAM at `0x9040`, skipped the missing Mac hardware
init (SCC/VIA/IWM and the 512K RAM check), replaced `BootBeep` with a UART
print, recalculated the ROM checksum, and ran it through the loader:

```text
"ok": true, "program_output": "OMNI-MAC\r\n", "prompt_restored": true
```

### 5. Graphics, virtual floppy, and running out of RAM

With that working, I added `firmware/omni_shim.s` in the unused Sony driver
space inside the ROM. It stubs VIA and IWM, replaces `.Sony` with a read-only
sector proxy over UART (`M2DR`/`M2DS`), and RLE-compresses the `512×342`
framebuffer at `0x1A700` into `M2FC`/`FC2M` packets.

That got `[VIA]`, `[IWM]`, `[FILL]`, `[DRAW]`, and a real framebuffer dump out
of the device, and immediately ran into the 128 KiB ceiling. With the 64 KiB
ROM living in RAM, the application heap topped out at `0x9040` (16,960 bytes
gross). Finder's `CODE` 2 resource alone is 32,384 bytes, so there was no way to
keep the ROM in RAM and still load Finder.

### 6. Moving the ROM into flash

The V1.05 flash dump had a blank 64 KiB block (`0xFF` throughout) at
`0x264000–0x273FFF`, which was exactly big enough for the patched Mac ROM.

The `ATUPX` updater took a couple of tries to satisfy. Our first candidate put
a `JMP` (`0x4EF9`) at payload offset `0`, which `ATUPX` rejected with
`Incorrect upload file....`. Disassembling the updater showed it checks for
`0x31FC` as the first word, plus a 16-bit end-around-carry checksum at offset
`0x7BFFE`.

Leaving the entire V1.05 startup path untouched and only filling the blank slot
(plus updating the checksum) kept normal modem boot working while raising
`ApplLimit` to `0x19000`. A 16-byte RAM trampoline
(`firmware/activate_flash_rom.s`) enters `0x26402A` on demand.

The first launch from flash sent back a real Mac framebuffer matching the
emulator byte-for-byte (a Sad Mac), then stopped at random sector numbers (0,
2, 5, 39) and quietly reset back to the AT prompt:

```text
M2DS sector=0 length=512 payload=512 relocations=0 write_ms=0.066 drain_ms=0.001
M2DS sector=1 length=512 payload=512 relocations=2 write_ms=0.068 drain_ms=0.001
M2DS sector=2 length=512 payload=512 relocations=0 write_ms=0.064 drain_ms=0.001
M2DS sector=3 length=512 payload=512 relocations=0 write_ms=0.063 drain_ms=0.001
M2DS sector=4 length=512 payload=512 relocations=0 write_ms=0.064 drain_ms=0.001
M2DS sector=5 length=512 payload=512 relocations=0 write_ms=0.071 drain_ms=0.001
```

The timestamps made the problem obvious. After an earlier NVRAM clear the modem
was back at 9600 baud, where a single 522-byte sector reply takes ~544 ms, and
`shim_uart_getbyte` wasn't kicking the watchdog. Every read was racing the
watchdog timer.

### 7. Debugging real-hardware odd addresses and reaching Finder

Switching back to 115200 baud (~45 ms per sector) got straight past the
watchdog stall and reached sector 365 (`System.data`) and the Happy Mac frame.
Right after that, the real 68000 threw an Address Error (`[EX] 0x002641AE`).

Musashi hadn't been trapping odd-address accesses, so it ran right past it.
Adding an odd-address check to Musashi pointed directly at the bug:

```text
ODD READ n=4 a=00ffffff pc=00266d88 sp=00007f98 disk_reqs=45
FIRST ODD D0=00ffffff D1=0000a023 A0=00ffffff A1=00ffffff ...
```

Our ROM patch had relocated the temporary boot `screenPort` to `0x1A400`, but
`System.data` (`0x2D760`) still called `ClosePort(0x0000FE00)`. Because `0xFE00`
still contained `0xFFFFFFFF`, `ClosePort` passed `0xFFFFFFFF` to
`DisposHandle`, which read from `0x00FFFFFF` and faulted on real 68000
hardware.

Auditing the rest of the boot also turned up bad matches from our original raw
scan for `0x0040xxxx` ROM pointers (for example Finder's `0x26D28`, where
`MOVE.L $40(A2),D0` got turned into `MOVE.L $27(A2),D0`). Fixing those in the
host-side sector overlay got us to the Finder 1.1g desktop on real hardware:

```text
[VIA] [IWM] [FILL] [AB] [SKIP40] [LN] [GO] [T32] [GRA] [FNT] [WIN] [MM]x6 [EV] [TP]
M2 serial stats: {"frames": 94, "disk_requests": 172, "valid_disk_requests": 172, "disk_replies": 172}
```

The final 21,888-byte framebuffer matched Musashi bit-for-bit.

### 8. Mouse, keyboard, and desk accessories

To add input without reflashing again, I wrote `firmware/omni_input.s`
(1,192 bytes) and tucked it into unused sectors `780–782` of the floppy
overlay. A small stub in `System.data`'s zero padding loads it into a `SysZone`
block at boot and hooks `_GetNextEvent`, `_EventAvail`, and `_Button`.

That added:
- Dirty-frame hashing (32-bit rolling `ROL+XOR`), so idle Finder sends zero
  frames and boot traffic drops from ~143 KB to ~18 KB
- Synchronous `M2IN`/`M2IR` polling (~100 polls/s, no overlap with `M2DS`
  sector reads)
- Absolute mouse position, button transitions, `JCrsrTask` cursor redraws, and
  keyboard events (`KeyMap` + `_PostEvent`)
- A clean reboot command (`'R'`) targeting `0x00200008` (fixing a `0x00020008`
  RAM-mirror typo in the earlier `shim_reboot`)

First live click test pulling down the File menu:

```text
frame 1 .. frame 6
sent click_down(62,10)
frame 7
frame 8
sent click_up(62,10)
frame 9
sent clean reboot R
M2 serial stats: {"frames": 9, "disk_requests": 175, "valid_disk_requests": 175,
                  "disk_replies": 175, "input_polls": 241, "input_events": 3}
```

Using it turned up two remaining issues:
1. Selecting **Get Info** (or any other menu item) hung in `_MenuSelect`, which
   waits for `Ticks` to advance during menu-item blinking. Clearing `MenuFlash`
   (`0x0A24`) in `poll_and_sync` fixed all menus.
2. Opening **Note Pad** and **Calculator** hit the rest of the false
   relocations (corrupted `SUBI.W #$40,D0` / `ORI.W #$C000,D0` instructions and
   25 SANE floating-point constants) plus four `CMP.L Ticks,D0` busy-wait loops
   in `Calculator`, `Key Caps`, `Puzzle`, and `Alarm Clock`/`Control Panel`.
   Filtering the relocation map on actual 68k instruction boundaries cut it
   from 213 entries across 51 sectors down to **131 entries across 11 sectors**,
   and NOPing those four wait loops made the desk accessories usable.

### 9. Restoring "Welcome to Macintosh."

Classic Mac OS actually draws the **"Welcome to Macintosh."** greeting via
`_SysError(40)` (`dsGreeting`, entry 40 in `System`'s `DSAT` resource). Our
early debug shim had been skipping `D0 = 40` thinking it was a boot error.

Letting `SysError(40)` run, adding watchdog kicks to `shim_uart_getbyte`, and
fixing `shim_reboot` to `0x00200008` produced the `D298` flash payload:

```text
stock md5:      1d7f52d2d490524954f6afce083d9593
rom base:       0x264000
reset vector:   0x0026402a
new checksum:   0x288f685c
shim:           3256 bytes @ 0x265822
wrote build/OD_E105_MAC_ROM_WELCOME.BIN (507904 bytes)
firmware checksum: 0xd298
```

After uploading with `ATUPX`:

```text
AT
OK
ATI1
ZyXEL omni.net DATA DSS1: V 1.05
D298
OK
```

Launching the viewer now shows the original **"Welcome to Macintosh."** dialog
and goes straight into Finder 1.1g.

## Hardware limitations

The omni.net D is close enough to a Mac 128K to make this possible, though its
hardware limits shaped most of the design:

- **128 KiB RAM (why the ROM lives in flash):** The Mac 128K ROM is 64 KiB, the
  `512×342` framebuffer is ~21.4 KiB (`0x1A700–0x1FC7F`), and `SysZone`,
  low-memory globals, boot blocks, and stack take around 20 KiB more. Keeping
  the ROM in RAM (`0x9040–0x1903F`) only left `0x4E00–0x9040` (16,960 bytes
  gross) for the application heap, which can't fit Finder's 32,384-byte `CODE` 2
  resource. Putting the ROM in the blank flash slot at `0x264000–0x273FFF`
  raised `ApplLimit` to `0x19000` (~82 KiB heap) while leaving V1.05 intact.
- **Fixed address decode (`0x400000` is open bus):** Without a programmable
  chip-select register to map flash to `0x400000`, the ROM and 131 hardcoded
  `0x0040xxxx` pointers on the System 1.1 disk had to be rebased to `0x264000`.
- **One serial port at 115200 baud:** Display updates, floppy sectors, and
  input all share the same UART (~11.5 KB/s max). Each 512-byte sector takes
  ~45 ms and a full desktop frame takes ~130 ms, so dirty-frame hashing and
  synchronous `M2IN`/`M2IR` polling keep it responsive.
- **No Mac peripherals or VBL interrupt:** There is no VIA, SCC, IWM, sound,
  keyboard/mouse hardware, or 60 Hz VBL tick. That's why `MenuFlash` and the
  four DA `Ticks` spin-waits had to be disabled.
- **Hardware watchdog (~0.5–0.7 s):** Without periodic writes of `1` to
  `0xFFFFF0BA`, the modem resets itself. At 9600 baud a single sector reply
  takes ~544 ms, so 115200 baud and watchdog kicks in all polling loops are
  necessary.
- **Read-only virtual floppy:** The `.Sony` proxy rejects writes with `wPrErr`,
  so edits in `Note Pad` or icon positions don't persist.

More details on memory map, registers, and wire formats are in
[docs/HARDWARE.md](docs/HARDWARE.md) and [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Prerequisites

1. A 68k cross-assembler (`m68k-linux-gnu-as` / `objcopy`, or `m68k-elf-*`) on
   `PATH` or via `M68K_PREFIX`, plus `llvm-nm`.
2. [`jonathanschilling/mac_rom`](https://github.com/jonathanschilling/mac_rom)
   cloned to `downloads/mac_rom` (or set `MAC_ROM_DIR`). The builder checks the
   stock `mac_128k` MD5 (`1d7f52d2d490524954f6afce083d9593`).
3. Official ZyXEL omni.net D V1.05 DSS1 firmware `OD_E105.BIN` (`507,904` bytes,
   SHA-256 `cd2853014345b34e7f6525022e2d2582c20ea869b331ae88f36b4f267367bae7`).
4. Macintosh System 1.1 (Finder 1.1g) 400 KiB `System Disk.img` (`409,600`
   bytes, SHA-256
   `b0a35cfb484dd91c70e5a5a16e382f1d1ec41b87b5f8ebeaddd8da643c8ce5ef`).
5. Python 3 with `Pillow` (`pip install -r requirements.txt`) and `tkinter`.
6. A Linux machine with `/dev/ttyS0` connected to the modem (and `lrzsz`
   `rx`/`sx` for backups and firmware uploads).

## Building and running

```sh
# 1. Assemble the RAM loader and 16-byte trampoline
mkdir -p build
m68k-linux-gnu-as -m68000 --register-prefix-optional -o build/loader.o firmware/loader.s
m68k-linux-gnu-objcopy -O binary --only-section=.text build/loader.o build/loader.bin
m68k-linux-gnu-as -m68000 --register-prefix-optional -o build/activate.o firmware/activate_flash_rom.s
m68k-linux-gnu-objcopy -O binary --only-section=.text build/activate.o build/activate_flash_rom.bin

# 2. Build the V1.05 payload with the Mac ROM in the blank flash slot
python3 firmware/build_flash_storage_rom.py \
  --vendor-image /path/to/OD_E105.BIN \
  --output build/OD_E105_MAC_ROM_WELCOME.BIN

# 3. Build the read-only interactive floppy overlay (original disk stays untouched)
python3 firmware/build_interactive_overlay.py \
  --disk-image "/path/to/System Disk.img" \
  --output build/System_Disk_interactive_overlay.img
```

### Flashing (optional)

Back up the full 512 KiB flash first (`host/dump_with_rx.py` over `lrzsz`
`rx`). Don't modify the boot/kernel region (`0x200000–0x203FFF`) or write to
`0xFFF110–0xFFF11F`.

The payload leaves V1.05 startup untouched and only fills `0x264000–0x273FFF`
plus the checksum word (`D298`). Upload it via `ATUPX` (e.g.
`picocom -b 115200 --send-cmd 'sx -X -vv' /dev/ttyS0`). Afterwards `ATI1`
should report `ZyXEL omni.net DATA DSS1: V 1.05`, checksum `D298`.

### Booting Mac OS

```sh
export OMNINET_HOST=user@serial-host
# export OMNINET_SSH_KEY=/path/to/key

python3 host/interactive_m2.py \
  --enable-input \
  --baud 115200 \
  --loader build/loader.bin \
  --program build/activate_flash_rom.bin \
  --program-addr 0x9000 \
  --disk-image build/System_Disk_interactive_overlay.img
```

Closing the window sends `'R'` to reboot cleanly back to `0x00200008`.

## Credits

- [`jonathanschilling/mac_rom`](https://github.com/jonathanschilling/mac_rom) for
  the reconstructed, commented 68k Macintosh 128K ROM source.
- [`evansm7/umac`](https://github.com/evansm7/umac) for reference on the
  paravirtual `.Sony` floppy approach.
- Musashi, used offline during debugging (not vendored here).
