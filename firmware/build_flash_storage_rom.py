#!/usr/bin/env python3
"""Rebuild the V1.05 storage-only payload with the Mac ROM in flash.

This only creates a local firmware payload. It does not communicate with or
write to a device. Pass an explicit output path; existing files are protected
unless --force is supplied.
"""
import argparse
import hashlib
import importlib.util
import struct
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
FIRMWARE_DIR = Path(__file__).resolve().parent
VENDOR_IMAGE = ROOT / "downloads" / "fw105" / "OD_E105.BIN"
VENDOR_SHA256 = "cd2853014345b34e7f6525022e2d2582c20ea869b331ae88f36b4f267367bae7"
EXPECTED_PAYLOAD_SHA256 = (
    "12dfd08339428bd54d46d63a184c6790e1c29a8f14e2c7a2f790466666542bcf"
)

FLASH_ROM_BASE = 0x264000
FLASH_ROM_SLOT_OFFSET = 0x60000
FLASH_ROM_SIZE = 0x10000
APP_CHECKSUM_OFFSET = 0x7BFFE
APP_LENGTH = 0x7C000
APP_HEAP_LIMIT = 0x19000


def load_rom_builder():
    path = FIRMWARE_DIR / "build_omni_rom.py"
    spec = importlib.util.spec_from_file_location("build_omni_rom", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load %s" % path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def add_receive_diagnostics(source):
    header_check = """    cmpi.b #2, %d2
    bne disk_offline

    move.w #511, %d3
"""
    header_marked = """    cmpi.b #2, %d2
    bne disk_offline
    lea msg_rx_header(%pc), %a0
    bsr.w shim_puts

    move.w #511, %d3
"""
    if source.count(header_check) != 1:
        raise RuntimeError("disk reply header insertion point changed")
    source = source.replace(header_check, header_marked, 1)

    receive_loop = """    move.w #511, %d3
disk_sector_rx:
    bsr.w shim_uart_getbyte
    move.b %d0, (%a4)+
    sub.w #1, %d3
    bpl disk_sector_rx

    move.l 0x00019004, %a0
"""
    receive_checked = """    move.w #511, %d3
disk_sector_rx:
    bsr.w shim_uart_getbyte
    move.b %d0, (%a4)+
    sub.w #1, %d3
    bpl disk_sector_rx

    lea msg_rx_body(%pc), %a0
    bsr.w shim_puts
    ; Diagnostic-only 16-bit word-sum check. The host appends the
    ; big-endian sum after every 512-byte M2DS payload.
    lea -512(%a4), %a5
    moveq #0, %d0
    move.w #255, %d1
1:
    add.w (%a5)+, %d0
    dbra %d1, 1b
    move.w %d0, %d3

    moveq #0, %d2
    bsr.w shim_uart_getbyte
    move.b %d0, %d2
    lsl.w #8, %d2
    bsr.w shim_uart_getbyte
    or.b %d0, %d2
    cmp.w %d3, %d2
    bne disk_checksum_error
    lea msg_rx_checksum_ok(%pc), %a0
    bsr.w shim_puts

    move.l 0x00019004, %a0
"""
    if source.count(receive_loop) != 1:
        raise RuntimeError("disk sector receive insertion point changed")
    source = source.replace(receive_loop, receive_checked, 1)

    error_block = """disk_param_error:
    lea 0x0001900c, %a2
"""
    error_block_with_checksum = """disk_checksum_error:
    lea msg_rx_checksum_bad(%pc), %a0
    bsr.w shim_puts
    lea 0x0001900c, %a2
    move.w #0xffc0, (%a2)             ; offLinErr (-64)
    bra disk_prime_done
disk_param_error:
    lea 0x0001900c, %a2
"""
    if source.count(error_block) != 1:
        raise RuntimeError("disk error insertion point changed")
    source = source.replace(error_block, error_block_with_checksum, 1)

    message_anchor = """msg_disk_zero:
    .ascii "[ZE]\\r\\n"
    .byte 0
"""
    messages = """msg_disk_zero:
    .ascii "[ZE]\\r\\n"
    .byte 0
msg_rx_header:
    .byte 1, 0
msg_rx_body:
    .byte 2, 0
msg_rx_checksum_ok:
    .byte 3, 0
msg_rx_checksum_bad:
    .byte 4, 0
"""
    if source.count(message_anchor) != 1:
        raise RuntimeError("diagnostic message insertion point changed")
    return source.replace(message_anchor, messages, 1)


def build_flash_rom(builder, workdir, receive_diagnostics=False):
    source = (FIRMWARE_DIR / "omni_shim.s").read_text()

    # Rebase ROM-relative constants and the writable shim state for flash.
    for instruction in ("cmpa.l", "movea.l"):
        old_text = "%s #0x00009040" % instruction
        new_text = "%s #0x%08x" % (instruction, APP_HEAP_LIMIT)
        if source.count(old_text) != 1:
            raise RuntimeError("expected app-heap clamp point changed: %s" %
                               instruction)
        source = source.replace(old_text, new_text, 1)

    replacements = {
        "0x000090ec": FLASH_ROM_BASE + 0xAC,
        "0x00009116": FLASH_ROM_BASE + 0xD6,
        "0x000092ba": FLASH_ROM_BASE + 0x27A,
        "0x0000a796": FLASH_ROM_BASE + 0x1756,
        "0x0000bc8c": FLASH_ROM_BASE + 0x2C4C,
        "0x0000c296": FLASH_ROM_BASE + 0x3256,
        "0x00009040": FLASH_ROM_BASE,
    }
    for old, address in replacements.items():
        old_text = "0x%08x" % int(old, 16)
        new_text = "0x%08x" % address
        if old_text not in source:
            raise RuntimeError("expected shim constant %s was not found" % old_text)
        source = source.replace(old_text, new_text)

    state_addresses = {
        "shim_abort_state": 0x19000,
        "shim_event_once": 0x19001,
        "shim_disk_pb": 0x19004,
        "shim_disk_dce": 0x19008,
        "shim_disk_result": 0x1900C,
        "shim_exception_once": 0x1900E,
        "shim_main_active": 0x1900F,
        "shim_main_frame_done": 0x19010,
        "shim_original_flush": 0x19012,
        "shim_original_initgraf": 0x19014,
        "shim_original_initfonts": 0x19016,
        "shim_original_initwindows": 0x19018,
    }
    for label, address in state_addresses.items():
        old_text = "%s(%%pc)" % label
        if old_text not in source:
            raise RuntimeError("expected writable shim state %s was not found" %
                               label)
        source = source.replace(old_text, "0x%08x" % address)

    # Initialize the expanded RAM window and clear the flash shim's RAM state.
    old = """    bne 1b
    move.l #0x1a000, %a0
    move.l #0x1800, %d0
"""
    new = """    bne 1b
    move.l #0x9000, %a0
    move.l #0x4400, %d0
3:
    move.l %d1, (%a0)+
    move.w #1, (%a1)
    sub.l #1, %d0
    bne 3b
    move.l #0x1a000, %a0
    move.l #0x1800, %d0
"""
    if source.count(old) != 1:
        raise RuntimeError("RAM-fill insertion point changed")
    source = source.replace(old, new, 1)

    old = """    bne 2b
    ; clear icon-draw counter in the gap at 0x1A400
"""
    new = """    bne 2b
    ; clear writable shim state above the app heap
    move.l #0x19000, %a0
    moveq #0, %d0
    moveq #6, %d1
4:
    move.l %d0, (%a0)+
    dbra %d1, 4b
    ; clear icon-draw counter in the gap at 0x1A400
"""
    if source.count(old) != 1:
        raise RuntimeError("shim-state initialization insertion point changed")
    source = source.replace(old, new, 1)

    if receive_diagnostics:
        source = add_receive_diagnostics(source)

    shim_source = workdir / "omni_shim_flash.s"
    shim_source.write_text(source)

    builder.SHIM_SRC = shim_source
    builder.OUT_DIR = workdir / "rom-build"
    # build_omni_rom.main() formats its final status paths relative to ROOT.
    # Its source inputs are already absolute, so use the staging root here.
    builder.ROOT = workdir
    builder.ROM_BASE = FLASH_ROM_BASE
    builder.SHIM_ADDR = FLASH_ROM_BASE + builder.SHIM_ROM_OFF
    builder.APP_HEAP_LIMIT = APP_HEAP_LIMIT

    patches = list(builder.BASE_PATCHES)
    expected_offsets = (0x000004, 0x0002CC, 0x0030DA)
    for index, expected in zip((0, 1, 7), expected_offsets):
        if patches[index][0] != expected:
            raise RuntimeError("base patch table changed at index %d" % index)
    patches[0] = (
        patches[0][0], patches[0][1],
        struct.pack(">I", FLASH_ROM_BASE + 0x2A),
    )
    patches[1] = (
        patches[1][0], patches[1][1],
        struct.pack(">I", FLASH_ROM_BASE),
    )
    patches[7] = (
        patches[7][0], patches[7][1],
        struct.pack(">HIH", 0x243C, APP_HEAP_LIMIT, 0x4E71),
    )
    builder.BASE_PATCHES = patches

    builder.main()
    rom = (builder.OUT_DIR / "omni-rom.bin").read_bytes()
    if len(rom) != FLASH_ROM_SIZE:
        raise RuntimeError("unexpected Mac ROM size: %d" % len(rom))
    if rom[4:8] != struct.pack(">I", FLASH_ROM_BASE + 0x2A):
        raise RuntimeError("flash ROM reset vector does not target 0x26402a")

    # SysError is ROM offset 0x0944 in the pinned 128K ROM map. Derive the
    # target from the emitted JMP so diagnostic code may move shim symbols.
    if rom[0x0944:0x0946] != bytes.fromhex("4ef9"):
        raise RuntimeError("SysError hook is not an absolute JMP")
    hook_address = int.from_bytes(rom[0x0946:0x094A], "big")
    hook_offset = hook_address - FLASH_ROM_BASE
    if not 0 <= hook_offset <= FLASH_ROM_SIZE - 6:
        raise RuntimeError("SysError hook target is outside the flash ROM")
    expected_hook = bytes.fromhex("4ef9") + struct.pack(">I", hook_address) + \
        bytes.fromhex("4e71")
    if rom[0x0944:0x094C] != expected_hook:
        raise RuntimeError("SysError hook jump mismatch: %s" %
                           rom[0x0944:0x094C].hex())
    if rom[hook_offset:hook_offset + 6] != bytes.fromhex("0c8000000028"):
        raise RuntimeError("SysError shim does not begin with CMPI.L #40,D0")
    if receive_diagnostics:
        # A leading unconditional branch was inserted into this shim routine;
        # the first branch target is the diagnostic comparison instruction.
        if bytes.fromhex("0c8000000028") not in \
                rom[hook_offset:hook_offset + 32]:
            raise RuntimeError("diagnostic SysError shim lost its error check")
    return rom


def firmware_checksum(data):
    """Return the firmware's 16-bit end-around-carry sum, excluding its word."""
    if len(data) != APP_LENGTH or len(data) & 1:
        raise ValueError("unexpected V1.05 application payload length")
    total = sum(struct.unpack(">%dH" % (APP_CHECKSUM_OFFSET // 2),
                              data[:APP_CHECKSUM_OFFSET]))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return total


def make_payload(rom, vendor_image=VENDOR_IMAGE):
    vendor = Path(vendor_image).read_bytes()
    if len(vendor) != APP_LENGTH:
        raise RuntimeError("unexpected vendor V1.05 image size")
    if hashlib.sha256(vendor).hexdigest() != VENDOR_SHA256:
        raise RuntimeError("vendor V1.05 image SHA-256 mismatch")
    if vendor[FLASH_ROM_SLOT_OFFSET:
              FLASH_ROM_SLOT_OFFSET + FLASH_ROM_SIZE] != b"\xff" * FLASH_ROM_SIZE:
        raise RuntimeError("reserved Mac ROM flash slot is no longer erased")

    payload = bytearray(vendor)
    payload[FLASH_ROM_SLOT_OFFSET:
            FLASH_ROM_SLOT_OFFSET + FLASH_ROM_SIZE] = rom
    checksum = firmware_checksum(payload)
    struct.pack_into(">H", payload, APP_CHECKSUM_OFFSET, checksum)

    if payload[:12] != vendor[:12]:
        raise RuntimeError("vendor startup prefix changed")
    if payload[:FLASH_ROM_SLOT_OFFSET] != vendor[:FLASH_ROM_SLOT_OFFSET]:
        raise RuntimeError("bytes before the Mac ROM slot changed")
    if payload[FLASH_ROM_SLOT_OFFSET + FLASH_ROM_SIZE:
               APP_CHECKSUM_OFFSET] != \
            vendor[FLASH_ROM_SLOT_OFFSET + FLASH_ROM_SIZE:APP_CHECKSUM_OFFSET]:
        raise RuntimeError("bytes after the Mac ROM slot changed")
    if firmware_checksum(payload) != checksum:
        raise RuntimeError("firmware checksum verification failed")
    return bytes(payload), checksum


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--vendor-image", type=Path, default=VENDOR_IMAGE,
        help="path to official V1.05 DSS1 firmware (OD_E105.BIN)",
    )
    parser.add_argument(
        "--output", required=True, type=Path,
        help="destination for the generated payload (must not already exist)",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="allow replacing an existing output file",
    )
    parser.add_argument(
        "--receive-diagnostics", action="store_true",
        help="build a diagnostic ROM that requires a host-appended 16-bit "
             "word-sum and emits stage bytes 0x01..0x04",
    )
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists() and not args.force:
        raise SystemExit("output exists; choose another path or pass --force")

    builder = load_rom_builder()
    with tempfile.TemporaryDirectory(prefix="omninet-flash-build-") as td:
        rom = build_flash_rom(builder, Path(td), args.receive_diagnostics)
        payload, checksum = make_payload(rom, args.vendor_image)

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    print("wrote %s (%d bytes)" % (output, len(payload)))
    print("firmware checksum: 0x%04x" % checksum)
    print("payload SHA-256: %s" % digest)
    if args.receive_diagnostics:
        print("diagnostic payload: pair only with --disk-reply-checksum16 "
              "(stage bytes: 01=header, 02=body, 03=sum OK, 04=sum error)")
    elif digest == EXPECTED_PAYLOAD_SHA256:
        print("matches the previously validated storage-only payload")
    else:
        print("note: generated bytes differ from the previously validated payload")


if __name__ == "__main__":
    main()
