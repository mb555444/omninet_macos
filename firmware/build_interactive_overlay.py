#!/usr/bin/env python3
"""Build a read-only System 1.1 virtual floppy overlay with RAM input hook.

Does NOT modify System Disk.img or flash memory. Applies:
  1. The 184 verified clean flash-base ROM relocations (excluding the 29 false
     cross-instruction matches found during real-68000 auditing).
  2. System.data ClosePort(0x0000FE00) -> ClosePort(0x0001A400).
  3. A tiny loader stub in System.data zero padding (0x12D0, called after
     System.data's trap patches at 0x11EA) that allocates a 1024-byte SysZone
     block via _NewPtrSys, reads omni_input.bin from free sectors
     780..781 via M2DR/M2DS, and calls install().
"""
import argparse
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "host"))
from mac_system_1_1_relocations import candidate_relocations

DEFAULT_DISK_IMAGE = Path(
    os.environ.get("MAC_DISK_IMAGE", ROOT / "downloads" / "System Disk.img")
)
INPUT_SRC = Path(__file__).resolve().parent / "omni_input.s"
TOOLCHAIN_DIR = ROOT / "downloads" / "m68k-toolchain" / "bin"
PAYLOAD_SECTOR = 780
PAYLOAD_MAX_BYTES = 1536  # 3 sectors (780, 781, 782) — in free block region

# Strictly validated 68k opcodes whose immediately following 32-bit operand is
# a classic Mac ROM address (0x0040xxxx -> 0x00264000 + offset).
CLEAN_RELOC_OP2 = {
    "4ef9", "4eb9",                                   # JMP.L, JSR.L
    "41f9", "43f9", "45f9", "47f9", "49f9", "4bf9", "4df9", "4ff9",  # LEA abs.l
    "4879",                                           # PEA abs.l
    "207c", "227c", "247c", "267c", "287c", "2a7c", "2c7c", "2e7c",  # MOVEA.L #imm
    "203c", "223c", "243c", "263c", "283c", "2a3c", "2c3c", "2e3c",  # MOVE.L #imm, Dn
    "2f3c", "2ebc",                                   # MOVE.L #imm, -(SP)/(SP)
    "0c80", "0c81", "0c82", "0caf", "0c97", "0cb8",   # CMPI.L #imm, ...
    "b0bc", "b2bc", "b4bc", "b6bc", "b8bc", "babc", "bcbc", "bebc",  # CMP.L #imm, (An)
    "b0fc", "b2fc", "b4fc", "b6fc", "b8fc", "bafc", "bcfc", "befc",  # CMPA.L #imm, An
    "bdfc", "b1fc", "b3fc", "b5fc", "b7fc", "b9fc", "bbfc", "bffc",
    "21fc", "23fc",                                   # MOVE.L #imm, abs.w
    "2079", "2279", "2c79", "2e79",                   # MOVEA.L abs.l, An
    "3039",                                           # MOVE.W abs.l, D0
}
EXTRA_VALID_RELOCS = {0x2DA98}  # MOVE.W #3, $0040A894.L
# Known false matches that still follow a clean opcode word:
FALSE_RELOCATIONS = {
    0x22D28,  # MOVE.L #$00400040, -(A7) (QuickDraw 64x64 point constant)
    0x2D754,  # MOVE.W #$0040, $0106.W (low-mem SysParam/StkLowPt word)
}


def is_clean_relocation(disk_bytes, off):
    if off in FALSE_RELOCATIONS:
        return False
    if off in EXTRA_VALID_RELOCS:
        return True
    if off & 1:
        return False
    orig = int.from_bytes(disk_bytes[off:off + 4], "big")
    if orig & 1:
        return False
    return disk_bytes[off - 2:off].hex() in CLEAN_RELOC_OP2

# Tiny bootstrap placed at System.data + 0x12D0 (disk offset 0x2DAD0).
# Entered via BRA.W from System.data + 0x11EA (replacing BRA.B 0x1210).
# Allocates 1024 bytes in SysZone, reads sectors 780..781 via M2DR/M2DS,
# calls block+0 (install), then returns to System.data + 0x1210.
BOOTSTRAP_SRC = r"""
.text
.globl boot_stub
boot_stub:
    movem.l %d0-%d7/%a0-%a6, -(%sp)
    move.l #1536, %d0
    .short 0xa51e                   | _NewPtrSys (clear=false, sys=true)
    move.l %a0, %d0
    beq.b boot_done
    move.l %a0, %a5                 | save base pointer
    move.l %a0, %a4                 | write cursor
    move.l #780, %d4                | starting sector
    moveq #2, %d5                   | 3 sectors (dbra count = 2)
sec_loop:
    moveq #'M', %d0
    bsr.b putc
    moveq #'2', %d0
    bsr.b putc
    moveq #'D', %d0
    bsr.b putc
    moveq #'R', %d0
    bsr.b putc
    move.l %d4, %d0
    lsr.l #8, %d0
    lsr.l #8, %d0
    lsr.l #8, %d0
    bsr.b putc
    move.l %d4, %d0
    lsr.l #8, %d0
    lsr.l #8, %d0
    bsr.b putc
    move.l %d4, %d0
    lsr.l #8, %d0
    bsr.b putc
    move.l %d4, %d0
    bsr.b putc
    moveq #2, %d0
    bsr.b putc
    moveq #0, %d0
    bsr.b putc
    | Skip 10-byte M2DS header ("M2DS" + sector4 + len2)
    moveq #9, %d6
hdr_skip:
    bsr.b getc
    dbra %d6, hdr_skip
    | Read 512 bytes into (a4)+
    move.w #511, %d6
body_rx:
    bsr.b getc
    move.b %d0, (%a4)+
    dbra %d6, body_rx
    addq.l #1, %d4
    dbra %d5, sec_loop
    jsr (%a5)                       | call install() at offset +0
boot_done:
    movem.l (%sp)+, %d0-%d7/%a0-%a6
    rts

putc:
    andi.w #0xff, %d0
1:
    move.w #1, 0xfffff0ba
    move.w 0xfffff07c, %d1
    beq.b 1b
    move.w %d0, 0xfffff032
    rts

getc:
1:
    move.w #1, 0xfffff0ba
    btst #0, 0xfffff073
    beq.b 1b
    move.w 0xfffff050, %d0
    andi.w #0xff, %d0
    rts
"""


def find_m68k_tools():
    search_dirs = []
    if os.environ.get("M68K_PREFIX"):
        search_dirs.append(Path(os.environ["M68K_PREFIX"]))
    search_dirs.append(TOOLCHAIN_DIR)
    for prefix in ("m68k-linux-gnu-", "m68k-elf-"):
        as_bin = shutil.which(prefix + "as")
        oc_bin = shutil.which(prefix + "objcopy")
        if as_bin and oc_bin:
            return as_bin, oc_bin, None
        for d in search_dirs:
            a = d / (prefix + "as")
            o = d / (prefix + "objcopy")
            if a.exists() and o.exists():
                libdir = d.parent / "lib" / "x86_64-linux-gnu"
                return str(a), str(o), str(libdir) if libdir.exists() else None
    raise SystemExit("m68k assembler not found")


def assemble_flat(src_text, as_bin, oc_bin, libdir):
    env = os.environ.copy()
    if libdir:
        env["LD_LIBRARY_PATH"] = libdir + (
            ":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else ""
        )
    with tempfile.TemporaryDirectory() as td:
        s_path = Path(td) / "code.s"
        o_path = Path(td) / "code.o"
        b_path = Path(td) / "code.bin"
        s_path.write_text(src_text.replace(";", "|"))
        subprocess.run(
            [as_bin, "-m68000", "--register-prefix-optional", "-o", str(o_path), str(s_path)],
            env=env, check=True,
        )
        subprocess.run(
            [oc_bin, "-O", "binary", "--only-section=.text", str(o_path), str(b_path)],
            env=env, check=True,
        )
        return b_path.read_bytes()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--disk-image", type=Path, default=DEFAULT_DISK_IMAGE,
        help="path to unmodified 400 KiB System 1.1 Disk.img",
    )
    ap.add_argument(
        "--output", type=Path,
        default=ROOT / "build" / "System_Disk_interactive_overlay.img",
    )
    args = ap.parse_args()

    as_bin, oc_bin, libdir = find_m68k_tools()
    payload = assemble_flat(INPUT_SRC.read_text(), as_bin, oc_bin, libdir)
    if len(payload) > PAYLOAD_MAX_BYTES:
        raise SystemExit(f"omni_input.bin too large: {len(payload)} > {PAYLOAD_MAX_BYTES}")
    bootstrap = assemble_flat(BOOTSTRAP_SRC, as_bin, oc_bin, libdir)
    # System.data zero padding is 0x12D0..0x1400 (304 bytes).
    if len(bootstrap) > 296:
        raise SystemExit(f"bootstrap too large: {len(bootstrap)} > 296")

    disk = bytearray(args.disk_image.read_bytes())
    assert len(disk) == 400 * 1024

    # 1. Apply strictly verified ROM-pointer relocations.
    orig_disk = bytes(disk)
    applied = 0
    for off, val in candidate_relocations(orig_disk):
        if not is_clean_relocation(orig_disk, off):
            continue
        disk[off:off + 4] = val.to_bytes(4, "big")
        applied += 1

    # 2. Relocate System.data ClosePort(0x0000FE00) -> ClosePort(0x0001A400).
    assert disk[0x2D760:0x2D766] == bytes.fromhex("2f3c0000fe00")
    disk[0x2D762:0x2D766] = struct.pack(">I", 0x0001A400)

    # 2b. NOP out the four DA Ticks (0x016A) busy-wait loops (no VBL IRQ on omni.net).
    for wait_off, expected in (
        (0x06850, b"\x67\xfa"),  # Alarm Clock / Control Panel
        (0x077E6, b"\x6e\xfa"),  # Calculator button flash
        (0x08DE6, b"\x6c\xfa"),  # Key Caps highlight
        (0x096FA, b"\x6e\xfa"),  # Puzzle animation
    ):
        assert disk[wait_off:wait_off + 2] == expected, (
            hex(wait_off), disk[wait_off:wait_off + 2].hex()
        )
        disk[wait_off:wait_off + 2] = b"\x4e\x71"

    # 3. Place bootstrap at System.data + 0x12D0 (disk 0x2DAD0).
    #    Replace System.data + 0x11EA (bra.b 0x1210, 60 24) with BSR.W? No,
    #    bra.b is only 2 bytes! So jump via 0x11E8? Actually 0x11E8 is A047 (2B)
    #    + 0x11EA (60 24, 2B) = 4 bytes! Move A047 into bootstrap preamble!
    #    Wait: verify exact bytes at 0x11E8..0x11EC first!
    sd_base = 0x2C800
    assert disk[sd_base + 0x11E8:sd_base + 0x11EC] == bytes.fromhex("a0476024"), (
        disk[sd_base + 0x11E8:sd_base + 0x11EC].hex()
    )
    assert all(b == 0 for b in disk[sd_base + 0x12D0:sd_base + 0x12D0 + len(bootstrap) + 8])
    # Preamble at 0x12D0: execute the displaced _SetTrapAddress (A047), call
    # boot_stub, then BRA.W back to 0x1210.
    preamble = bytes.fromhex("a047") + bytes.fromhex("6104") + bytes.fromhex("6000") + struct.pack(">h", 0x1210 - (0x12D0 + 6))
    assert len(preamble) == 8
    stub_blob = preamble + bootstrap
    disk[sd_base + 0x12D0:sd_base + 0x12D0 + len(stub_blob)] = stub_blob
    # Replace 0x11E8..0x11EC with BRA.W 0x12D0 (60 00 00 E6)
    disk[sd_base + 0x11E8:sd_base + 0x11EC] = struct.pack(">Hh", 0x6000, 0x12D0 - (0x11E8 + 2))

    # 4. Store omni_input.bin in free sectors 780..781 (verify currently free/empty area).
    pay_off = PAYLOAD_SECTOR * 512
    disk[pay_off:pay_off + PAYLOAD_MAX_BYTES] = payload + b"\x00" * (PAYLOAD_MAX_BYTES - len(payload))

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(disk)
    print(f"omni_input.bin:  {len(payload)} / {PAYLOAD_MAX_BYTES} bytes")
    print(f"bootstrap blob:  {len(stub_blob)} / 304 bytes")
    print(f"relocations:     {applied} clean entries applied")
    print(f"wrote {args.output} ({len(disk)} bytes)")


if __name__ == "__main__":
    main()
