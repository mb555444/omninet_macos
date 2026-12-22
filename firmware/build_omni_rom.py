#!/usr/bin/env python3
"""Build the omni.net-patched Macintosh 128K ROM (M2: RAM prototype + shim).

Builds the stock mac_128k ROM from downloads/mac_rom, applies the omni.net
patches, recomputes the ROM checksum, assembles the RAM hardware shim, and
writes:

  build/omni-rom.bin          - patched 64 KiB ROM, rebased to RAM base 0x9040
  build/omni-ram-payload.bin  - 0x40-byte loader entry trampoline (at 0x9000)
                                followed by the patched ROM at 0x9040

RAM prototype layout:
  0x9000..0x903F  loader payload wrapper (BRA.W -> 0x906A)
  0x9040..0x1903F patched ROM (base 0x9040, reset entry base+0x2A)
  ROM offsets 0x1822..       M2 shim replaces Sony DiskPrime implementation
  0x1A700..0x1FC80 Mac 512x342 screen buffer (inside 128 KiB RAM)

Build via:
  python3 firmware/build_flash_storage_rom.py --vendor-image /path/to/OD_E105.BIN --output build/OD_E105_MAC_ROM_WELCOME.BIN
"""
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAC_ROM = Path(os.environ.get("MAC_ROM_DIR", ROOT / "downloads" / "mac_rom"))
TOOLCHAIN_DIR = ROOT / "downloads" / "m68k-toolchain"
OUT_DIR = ROOT / "build"
SHIM_SRC = Path(__file__).resolve().parent / "omni_shim.s"

STOCK_MD5 = "1d7f52d2d490524954f6afce083d9593"

# RAM prototype base for the rebased ROM.
ROM_BASE = 0x9040
PAYLOAD_ADDR = 0x9000
WRAPPER_LEN = 0x40
SHIM_ROM_OFF = 0x1822               # Sony DiskPrime implementation area
SHIM_ROM_END = 0x2512               # before DT_Sony_NiblTbl
SHIM_ADDR = ROM_BASE + SHIM_ROM_OFF
BOOT_BLOCK_ADDR = 0x1A000
BOOT_SCREEN_PORT_ADDR = 0x1A400
APP_HEAP_LIMIT = ROM_BASE

def jmp_abs(addr):
    return bytes.fromhex("4ef9") + struct.pack(">I", addr)


# Patches applied to the stock (0x400000) ROM: (offset, expected_bytes, new_bytes)
# All offsets are file offsets in the 64 KiB ROM image.
BASE_PATCHES = [
    # --- rebase to ROM_BASE ---
    # ROM header reset vector: 0x0040002A -> ROM_BASE + 0x2A
    (0x000004, bytes.fromhex("0040002a"),
     struct.pack(">I", ROM_BASE + 0x2A)),
    # vectors.s INIT_MEMORY_MAP: MOVE.L #0x400000,(ROMBase).w -> #ROM_BASE
    # (instruction at 0x4002CA; immediate at file offset 0x2CC)
    (0x0002CC, bytes.fromhex("00400000"),
     struct.pack(">I", ROM_BASE)),

    # --- memory-map assumptions ---
    # COLD_START: skip READ_PHASE_LINES/PHASE_TIMING_INIT (SCC HW access)
    # 0x4C: BRA.B READ_PHASE_LINES (0x3A) -> BRA.B SCREEN_BUF_INIT (0x68)
    (0x00004C, bytes.fromhex("60ec"), bytes.fromhex("601a")),
    # SCREEN_BUF_INIT: RAM base 0x600000 -> 0x000000
    (0x00006A, bytes.fromhex("00600000"), bytes.fromhex("00000000")),
    # SCREEN_BUF_INIT: screen buffer 0x67A700 -> 0x01A700
    (0x000070, bytes.fromhex("0067a700"), bytes.fromhex("0001a700")),
    # Force 128 KiB RAM: A0 (MemTop) = 0x20000, skip 512K probe
    # LEA.L (0x7FFFC).L,A0 -> LEA.L (0x20000).L,A0
    (0x0002E0, bytes.fromhex("0007fffc"), bytes.fromhex("00020000")),
    # CLR.L (A0)+ ; TST.L (A1)+ ; BNE.B INIT_MEMORY_MAP ; MOVEA.L A1,A0
    # -> BRA.B INIT_MEMORY_MAP (0x2F2) + NOPs
    (0x0002EA, bytes.fromhex("42984a9966022049"),
     bytes.fromhex("60064e714e714e71")),
    # Keep the application heap below the RAM-resident ROM without changing
    # BufPtr, which startup also uses for other memory bookkeeping. ToMaxLimit
    # normally computes D2 = BufPtr - DefltStack; cap it at the ROM base.
    # This leaves the rest of INIT_MEMORY_MAP and the startup screen intact.
    (0x0030DA, bytes.fromhex("2438010c94b80322"),
     struct.pack(">HIH", 0x243C, APP_HEAP_LIMIT, 0x4E71)),
    # --- M2 boot/hardware adjustments ---
    # Stack pointer 0xFC00 would overlap the rebased ROM; move it to 0x8000.
    (0x0002B2, bytes.fromhex("0000fc00"), bytes.fromhex("00008000")),
    # SHOW_QMARK_OK: force the retry path (sets icon-cycle counter D5=8 and
    # emits an eject via our .Sony Control stub) instead of relying on VIA PB3.
    # BPL.B BOOT_READ_SETUP_RETRY -> BRA.B (opcode 6A -> 60)
    (0x0004BA, bytes.fromhex("6a44"), bytes.fromhex("6044")),
    # Skip the full-RAM pattern fill/verify passes (would overwrite the
    # RAM-resident ROM+shim, and take too long for the watchdog).
    # ADDRLINE_TEST: BRA.W PATTERN_FILL_VERIFY -> BRA.W PATTERN_TESTS_DONE
    (0x0006D8, bytes.fromhex("6000004c"), bytes.fromhex("6000001c")),
    # Keep interrupts masked after InitIOMgr (MOVE #0x2000,SR -> #0x2700,SR)
    (0x000460, bytes.fromhex("46fc2000"), bytes.fromhex("46fc2700")),
    # PlotDisk: skip the Ticks-change VBL wait (no VIA interrupts on omni.net)
    (0x000564, bytes.fromhex("67fa"), bytes.fromhex("4e71")),
    # The boot blocks normally load at 0x10000, overwriting this RAM-resident
    # ROM. Relocate the 1 KiB block to the reserved gap below the framebuffer.
    (0x0004CE, bytes.fromhex("227c00010000"),
     struct.pack(">HI", 0x227C, BOOT_BLOCK_ADDR)),
    # The stock boot code places screenPort at 0xFE00, overlapping the
    # RAM-resident ROM. Relocate its temporary GrafPort to the gap immediately
    # after the boot-block buffer, clear of the later A5 world near 0x1A540.
    (0x00046E, bytes.fromhex("48790000fe00"),
     struct.pack(">HI", 0x4879, BOOT_SCREEN_PORT_ADDR)),
    # Skip the long busy-wait animation delay loop (0x530: SUBQ/BRA)
    (0x000532, bytes.fromhex("66fc"), bytes.fromhex("4e71")),
]


def find_toolchain():
    candidates = []
    if os.environ.get("M68K_PREFIX"):
        candidates.append(Path(os.environ["M68K_PREFIX"]))
    candidates.append(TOOLCHAIN_DIR / "bin")
    for name in ("m68k-linux-gnu-as", "m68k-elf-as"):
        p = shutil.which(name)
        if p:
            return Path(p).parent, None
    for d in candidates:
        if (d / "m68k-linux-gnu-as").exists() or (d / "m68k-elf-as").exists():
            libdir = d.parent / "lib" / "x86_64-linux-gnu"
            return d, libdir if libdir.exists() else None
    raise SystemExit("no m68k assembler found (need m68k-linux-gnu-as/m68k-elf-as; "
                     "see downloads/m68k-toolchain)")


def tool_paths(bindir):
    for prefix in ("m68k-linux-gnu-", "m68k-elf-"):
        as_bin = bindir / (prefix + "as")
        if as_bin.exists():
            return as_bin, bindir / (prefix + "objcopy")
    raise SystemExit("m68k assembler/objcopy not found in %s" % bindir)


def find_llvm_nm():
    nm = shutil.which("llvm-nm-21") or shutil.which("llvm-nm")
    if not nm:
        raise SystemExit("llvm-nm not found")
    return nm


def run_tool(cmd, env, cwd=None):
    p = subprocess.run([str(c) for c in cmd], env=env, cwd=str(cwd) if cwd else None,
                       capture_output=True, text=True)
    if p.returncode != 0:
        sys.stderr.write("command failed: %s\n%s\n%s\n" %
                         (" ".join(str(c) for c in cmd), p.stdout, p.stderr))
        raise SystemExit(p.returncode)
    return p


def assemble_shim(td, bindir, libdir):
    as_bin, objcopy = tool_paths(bindir)
    nm = find_llvm_nm()
    env = os.environ.copy()
    if libdir:
        ld = str(libdir)
        env["LD_LIBRARY_PATH"] = ld + (":" + env["LD_LIBRARY_PATH"]
                                       if env.get("LD_LIBRARY_PATH") else "")
    obj = td / "omni_shim.o"
    binpath = td / "omni_shim.bin"
    source = td / "omni_shim_gas.s"
    # The shim uses clang/GNU-style ';' comments. GNU m68k-as uses '|' for
    # comments, so translate the comment delimiter in this temporary copy.
    source.write_text(SHIM_SRC.read_text().replace(";", "|"))
    run_tool([as_bin, "-m68000", "--register-prefix-optional", "-o", obj,
              source], env)
    run_tool([objcopy, "-O", "binary", "--only-section=.text", obj, binpath],
             env)
    symbols = {}
    p = run_tool([nm, "-n", obj], env)
    for line in p.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            symbols[parts[2]] = int(parts[0], 16)
    return binpath.read_bytes(), symbols


def main():
    bindir, libdir = find_toolchain()
    as_bin, objcopy = tool_paths(bindir)
    env = os.environ.copy()
    if libdir:
        ld = str(libdir)
        env["LD_LIBRARY_PATH"] = ld + (":" + env["LD_LIBRARY_PATH"]
                                       if env.get("LD_LIBRARY_PATH") else "")

    if not MAC_ROM.exists():
        raise SystemExit("missing %s" % MAC_ROM)
    if not SHIM_SRC.exists():
        raise SystemExit("missing %s" % SHIM_SRC)

    with tempfile.TemporaryDirectory(prefix="omni-macrom-") as td:
        td = Path(td)
        obj = td / "rom.o"
        binpath = td / "rom.bin"
        nm = find_llvm_nm()
        run_tool([as_bin, "-m68000", "--register-prefix-optional",
                  "-I" + str(MAC_ROM / "include"),
                  "--defsym", "ROM_TARGET=1", "-o", obj,
                  MAC_ROM / "rom_original.s"], env, cwd=MAC_ROM)
        run_tool([objcopy, "-O", "binary", obj, binpath], env)
        stock = binpath.read_bytes()
        nm_out = run_tool([nm, "-n", obj], env).stdout
        rom_symbols = {}
        for line in nm_out.splitlines():
            parts = line.split()
            if len(parts) >= 3:
                try:
                    rom_symbols[parts[-1]] = int(parts[0], 16)
                except ValueError:
                    pass
        getnext_event_off = rom_symbols.get("GetNextEvent")
        tbox_event_off = rom_symbols.get("TBOX_GET_EVENT")
        delay_off = rom_symbols.get("Delay")
        tick_count_off = rom_symbols.get("TickCount")
        sys_error_off = rom_symbols.get("SysError")
        to_deep_shit_off = rom_symbols.get("ToDeepShit")
        set_appl_base_off = rom_symbols.get("SetAppBase")
        launch_off = rom_symbols.get("Launch")

        if len(stock) != 0x10000:
            raise SystemExit("unexpected stock ROM size %d" % len(stock))
        if (getnext_event_off is None or tbox_event_off is None
                or delay_off is None or tick_count_off is None
                or sys_error_off is None or to_deep_shit_off is None
                or set_appl_base_off is None
                or launch_off is None):
            raise SystemExit("could not locate required Toolbox entry points")
        md5 = hashlib.md5(stock).hexdigest()
        if md5 != STOCK_MD5:
            raise SystemExit("stock ROM MD5 mismatch: %s != %s" % (md5, STOCK_MD5))
        shim, sym = assemble_shim(td, bindir, libdir)

    if SHIM_ROM_OFF + len(shim) > SHIM_ROM_END:
        raise SystemExit(
            "shim overlaps the Sony nibble table (%d bytes, ends at 0x%x; "
            "limit 0x%x)" %
            (len(shim), SHIM_ROM_OFF + len(shim), SHIM_ROM_END)
        )
    required = ("shim_via_init", "shim_iwm_init", "shim_ram_fill",
                "shim_sony_prime", "shim_sony_control", "shim_sony_status",
                "shim_set_appl_limit", "shim_delay", "shim_tick_count",
                "shim_event_hook", "shim_gne_continue",
                 "shim_tick_continue", "shim_sys_error",
                 "shim_sys_error_continue", "shim_deep_exception",
                 "shim_deep_exception_continue", "shim_set_appl_base",
                "shim_set_appl_base_continue", "shim_launch_hook",
                "shim_launch_continue", "shim_app_main_hook",
                "shim_app_main_continue", "shim_more_masters")
    for name in required:
        if name not in sym:
            raise SystemExit("shim symbol missing: %s" % name)

    def shim_addr(name):
        return SHIM_ADDR + sym[name]

    patches = list(BASE_PATCHES)
    # Redirect Mac hardware / driver entry points into the RAM shim.
    patches += [
        # VIA_INIT: MOVE.L #$efe1fe,A5 (6 bytes) -> JMP shim_via_init
        (0x00007C, bytes.fromhex("2a7c00efe1fe"), jmp_abs(shim_addr("shim_via_init"))),
        # IWM_INIT: MOVEA.L #$dfe1ff,A0 (6 bytes) -> JMP shim_iwm_init
        (0x0000AC, bytes.fromhex("207c00dfe1ff"), jmp_abs(shim_addr("shim_iwm_init"))),
        # RAM_FILL_INIT prologue (6 bytes) -> JMP shim_ram_fill
        (0x00026C, bytes.fromhex("204b72ff7002"), jmp_abs(shim_addr("shim_ram_fill"))),
        # E_Sony_Control (MOVE.L (JControl),-(SP); RTS) -> JMP shim_sony_control
        (0x00176A, bytes.fromhex("2f3802424e75"), jmp_abs(shim_addr("shim_sony_control"))),
        # E_Sony_Status called Sony_GetDrv1 inside the replaced Sony region.
        # Handle drvStsCode directly from the cached drive variables.
        (0x0017D4, bytes.fromhex("70ee0c680008001a"),
         jmp_abs(shim_addr("shim_sony_status")) + bytes.fromhex("4e71")),
        # E_Sony_Prime (MOVE.L (JDiskPrime),-(SP); RTS) -> JMP shim_sony_prime
        (0x00181C, bytes.fromhex("2f3802264e75"), jmp_abs(shim_addr("shim_sony_prime"))),
        # _SetApplLimit: route calls through a shim that clamps the requested
        # limit below the RAM-resident ROM, then returns through the stock RTS.
        (0x002C46, bytes.fromhex("21c801307000"),
         jmp_abs(shim_addr("shim_set_appl_limit"))),
        # _Delay waits for VIA VBL ticks; synthesize the requested tick
        # advance in the shim rather than hanging without Mac hardware.
        (delay_off, bytes.fromhex("46fc20002038"),
         jmp_abs(shim_addr("shim_delay"))),
        # _TickCount polls the low-memory Ticks value; increment it on each
        # call and resume at the journaling dispatcher.
        (tick_count_off, bytes.fromhex("43ef000422b8016a7200"),
         jmp_abs(shim_addr("shim_tick_count"))),
        # Report SetAppBase's requested zone boundary, then execute its
        # original MOVEM and SysZone load from the shim.
        (set_appl_base_off, bytes.fromhex("48e7103e2c7802a6"),
         jmp_abs(shim_addr("shim_set_appl_base")) + bytes.fromhex("4e71")),
        # Mark _Launch entry and reproduce its ST LaunchFlag / page-option
        # instructions before continuing.
        (launch_off, bytes.fromhex("50f8090231e800040936"),
         jmp_abs(shim_addr("shim_launch_hook")) + bytes.fromhex("4e714e71")),
        # Preserve the System CODE 0 call and mark whether its main routine
        # returns or continues toward the event loop.
        (0x004D0C, bytes.fromhex("4e933f380900"),
         jmp_abs(shim_addr("shim_app_main_hook"))),
        # Leave a breadcrumb if the Mac enters the fatal system-error path.
        (sys_error_off, bytes.fromhex("48f9ffff0007fc80"),
         jmp_abs(shim_addr("shim_sys_error")) + bytes.fromhex("4e71")),
        # Exception vectors branch directly to ToDeepShit, bypassing SysError.
        # Record the saved exception frame before resuming the stock panic path.
        (to_deep_shit_off, bytes.fromhex("48f9ffff0007fc80"),
         jmp_abs(shim_addr("shim_deep_exception")) + bytes.fromhex("4e71")),
        # Hook the shared event handler, not GetNextEvent's prologue:
        # EventAvail branches directly to TBOX_GET_EVENT.
        (tbox_event_off, bytes.fromhex("4e56000048e7"),
         jmp_abs(shim_addr("shim_event_hook"))),
    ]

    rom = bytearray(stock)
    for off, old, new in patches:
        if rom[off:off + len(old)] != old:
            raise SystemExit("patch mismatch at offset 0x%x: found %s expected %s" %
                             (off, rom[off:off + len(old)].hex(), old.hex()))
        if len(new) > len(old):
            raise SystemExit("patch at 0x%x grows beyond expected bytes" % off)
        rom[off:off + len(new)] = new

    # The hook replaces LINK plus the first word of the original MOVEM.
    # Recreate both instructions in the shim, then resume after the full
    # eight-byte shared-entry prologue.
    shim = bytearray(shim)
    struct.pack_into(">I", shim, sym["shim_gne_continue"],
                     ROM_BASE + tbox_event_off + 8)
    struct.pack_into(">I", shim, sym["shim_tick_continue"],
                     ROM_BASE + tick_count_off + 10)
    struct.pack_into(">I", shim, sym["shim_sys_error_continue"],
                     ROM_BASE + sys_error_off + 8)
    struct.pack_into(">I", shim, sym["shim_deep_exception_continue"],
                     ROM_BASE + to_deep_shit_off + 8)
    struct.pack_into(">I", shim, sym["shim_set_appl_base_continue"],
                     ROM_BASE + set_appl_base_off + 8)
    struct.pack_into(">I", shim, sym["shim_launch_continue"],
                     ROM_BASE + launch_off + 10)
    struct.pack_into(">I", shim, sym["shim_app_main_continue"],
                     ROM_BASE + 0x004D12)
    rom[SHIM_ROM_OFF:SHIM_ROM_OFF + len(shim)] = shim

    # Recompute Mac ROM checksum: sum of BE 16-bit words from offset 4.
    total = 0
    for i in range(4, len(rom), 2):
        total = (total + struct.unpack(">H", rom[i:i + 2])[0]) & 0xFFFFFFFF
    struct.pack_into(">I", rom, 0, total)

    OUT_DIR.mkdir(exist_ok=True)
    out_rom = OUT_DIR / "omni-rom.bin"
    out_payload = OUT_DIR / "omni-ram-payload.bin"
    out_rom.write_bytes(rom)

    # Loader payload: 0x40-byte wrapper at ROM_BASE - WRAPPER_LEN that
    # branches to ROM_BASE + 0x2A (reset entry), followed by the patched ROM.
    wrapper = bytearray([0x4E, 0x71]) * (WRAPPER_LEN // 2)  # NOP fill
    wrapper[0] = 0x60  # BRA.W
    wrapper[1] = 0x00
    target = ROM_BASE + 0x2A
    disp = target - (PAYLOAD_ADDR + 2)
    struct.pack_into(">H", wrapper, 2, disp & 0xFFFF)
    payload = bytes(wrapper) + bytes(rom)
    out_payload.write_bytes(payload)

    print("stock md5:      %s" % STOCK_MD5)
    print("rom base:       0x%06x" % ROM_BASE)
    print("reset vector:   0x%08x" % (ROM_BASE + 0x2A))
    print("boot blocks:    0x%06x (1 KiB RAM buffer)" % BOOT_BLOCK_ADDR)
    print("new checksum:   0x%08x" % total)
    print("shim:           %d bytes @ 0x%06x" % (len(shim), SHIM_ADDR))
    for name in required:
        print("  %-18s 0x%06x" % (name, shim_addr(name)))
    print("wrote %s (%d bytes)" % (out_rom, len(rom)))
    print("wrote %s (%d bytes)" % (out_payload, len(payload)))


if __name__ == "__main__":
    main()
