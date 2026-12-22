#!/usr/bin/env python3
"""Display the interactive M2 framebuffer in a local X11 window."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import queue
import argparse
import struct
from pathlib import Path
from PIL import Image, ImageTk
from m2_frame import START, decode_packet
from mac_system_1_1_relocations import candidate_relocations

# US Macintosh virtual keycodes (classic Mac 128K/ADB layout) for ASCII/keysyms.
MAC_KEYCODES = {
    "a": 0x00, "s": 0x01, "d": 0x02, "f": 0x03, "h": 0x04, "g": 0x05,
    "z": 0x06, "x": 0x07, "c": 0x08, "v": 0x09, "b": 0x0B, "q": 0x0C,
    "w": 0x0D, "e": 0x0E, "r": 0x0F, "y": 0x10, "t": 0x11, "1": 0x12,
    "2": 0x13, "3": 0x14, "4": 0x15, "6": 0x16, "5": 0x17, "=": 0x18,
    "9": 0x19, "7": 0x1A, "-": 0x1B, "8": 0x1C, "0": 0x1D, "]": 0x1E,
    "o": 0x1F, "u": 0x20, "[": 0x21, "i": 0x22, "p": 0x23, "Return": 0x24,
    "l": 0x25, "j": 0x26, "'": 0x27, "k": 0x28, ";": 0x29, "\\": 0x2A,
    ",": 0x2B, "/": 0x2C, "n": 0x2D, "m": 0x2E, ".": 0x2F, "Tab": 0x30,
    "space": 0x31, "`": 0x32, "BackSpace": 0x33, "Delete": 0x33,
    "Escape": 0x35, "Shift_L": 0x38, "Shift_R": 0x38, "Caps_Lock": 0x39,
    "Alt_L": 0x3A, "Control_L": 0x37,
    "Left": 0x46, "Right": 0x42, "Up": 0x4D, "Down": 0x48,
}
SPECIAL_ASCII = {
    "Return": 0x0D, "Tab": 0x09, "space": 0x20, "BackSpace": 0x08,
    "Delete": 0x08, "Escape": 0x1B, "Left": 0x1C, "Right": 0x1D,
    "Up": 0x1E, "Down": 0x1F,
}

ROOT = Path(__file__).resolve().parent.parent
SCALE = 2
DISK_IMAGE = Path(os.environ.get("MAC_DISK_IMAGE", ROOT / "downloads" / "System Disk.img"))
REMOTE_DISK_IMAGE = "/tmp/omninet_system_disk.img"


class FrameRecorder:
    """Record exact framebuffer updates with real wall-clock timing via ffmpeg."""

    def __init__(self, output_path):
        self.output_path = Path(output_path).resolve()
        self._tmp = tempfile.TemporaryDirectory(prefix="omninet_rec_")
        self._dir = Path(self._tmp.name)
        self._frames = []  # list of (monotonic_ts, filename)

    def add(self, pil_img):
        ts = time.monotonic()
        name = "frame_%06d.png" % (len(self._frames) + 1)
        pil_img.save(self._dir / name)
        self._frames.append((ts, name))

    def finish(self):
        if not self._frames:
            print("record: no frames captured", file=sys.stderr)
            self._tmp.cleanup()
            return
        end_ts = time.monotonic()
        lines = ["ffconcat version 1.0"]
        for i, (ts, name) in enumerate(self._frames):
            next_ts = self._frames[i + 1][0] if i + 1 < len(self._frames) else end_ts
            dur = max(0.033, min(next_ts - ts, 30.0) if i + 1 == len(self._frames) else next_ts - ts)
            lines.append("file '%s'" % name)
            lines.append("duration %.4f" % dur)
        # Repeat final file so ffmpeg honors its trailing duration.
        lines.append("file '%s'" % self._frames[-1][1])
        concat_path = self._dir / "frames.ffconcat"
        concat_path.write_text("\n".join(lines) + "\n")

        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        suffix = self.output_path.suffix.lower()
        if suffix == ".gif":
            cmd = [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                "-i", "frames.ffconcat",
                "-vf", "fps=15,split[s0][s1];[s0]palettegen=max_colors=2:reserve_transparent=0[p];[s1][p]paletteuse=dither=none",
                str(self.output_path),
            ]
        else:
            cmd = [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                "-i", "frames.ffconcat",
                "-vf", "fps=30,pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-crf", "18", "-preset", "slow",
                "-movflags", "+faststart", "-an",
                str(self.output_path),
            ]
        print("record: encoding %d frames -> %s ..." % (len(self._frames), self.output_path),
              file=sys.stderr)
        res = subprocess.run(cmd, cwd=self._dir, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if res.returncode:
            print("record: ffmpeg failed (frames kept at %s):\n%s" %
                  (self._dir, res.stderr.decode(errors="replace")), file=sys.stderr)
            return
        size = self.output_path.stat().st_size
        print("record: wrote %s (%d bytes, %d frames)" %
              (self.output_path, size, len(self._frames)), file=sys.stderr)
        self._tmp.cleanup()


def ssh_prefix(host, ssh_key):
    cmd = ["ssh", "-o", "BatchMode=yes"]
    if ssh_key:
        cmd += ["-i", ssh_key]
    cmd.append(host)
    return cmd


def build_request(attach=False, flash_rom_overlay=False, disk_data=None,
                  baud=115200, program_data=None, program_addr=0x9000,
                  remote_disk_path=REMOTE_DISK_IMAGE, input_poll=False,
                  loader_data=None):
    """Build the remote request without connecting to the device."""
    if disk_data is None:
        disk_data = DISK_IMAGE.read_bytes()
    if program_data is None:
        program_data = (ROOT / "build" / "activate_flash_rom.bin").read_bytes()
    if loader_data is None:
        loader_data = (ROOT / "build" / "loader.bin").read_bytes()
    request = {
        "mode": "attach" if attach else "interactive",
        "loader_b64": base64.b64encode(loader_data).decode(),
        "program_b64": base64.b64encode(program_data).decode(),
        "program_addr": program_addr,
        "expected_vector": None,
        "serial_baud": baud,
        "verify_readback": True,
        "disk_image_path": remote_disk_path,
        "input_poll": input_poll,
    }
    if flash_rom_overlay:
        request["disk_relocations"] = candidate_relocations(disk_data)
    return request


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default=os.environ.get("OMNINET_HOST"),
                    help="SSH host owning /dev/ttyS0 (or set OMNINET_HOST)")
    ap.add_argument("--ssh-key", default=os.environ.get("OMNINET_SSH_KEY"),
                    help="optional SSH identity file (or set OMNINET_SSH_KEY)")
    ap.add_argument("--attach", action="store_true",
                    help="attach to the currently running Mac without re-uploading")
    ap.add_argument("--flash-rom-overlay", action="store_true",
                    help="apply the pinned flash-ROM disk relocation overlay")
    ap.add_argument("--baud", type=int, choices=(9600, 19200, 38400, 57600, 115200),
                    default=115200, help="serial baud rate (default: 115200)")
    ap.add_argument("--loader", type=Path,
                    default=ROOT / "build" / "loader.bin",
                    help="RAM loader binary (default: build/loader.bin)")
    ap.add_argument("--program", type=Path,
                    default=ROOT / "build" / "activate_flash_rom.bin",
                    help="RAM program to launch (default: build/activate_flash_rom.bin)")
    ap.add_argument("--program-addr", type=lambda x: int(x, 0), default=0x9000,
                    help="RAM load address (default: 0x9000)")
    ap.add_argument("--disk-image", type=Path, default=DISK_IMAGE,
                    help="400 KiB virtual floppy image to serve")
    ap.add_argument("--enable-input", action="store_true",
                    help="enable M2IN/M2IR mouse and keyboard forwarding")
    ap.add_argument("--record", type=Path, default=None,
                    help="record framebuffer directly to an MP4 or GIF via ffmpeg")
    args = ap.parse_args()
    if not args.host:
        ap.error("specify --host user@serial-host or set OMNINET_HOST")

    disk_data = args.disk_image.read_bytes()
    remote_disk = (REMOTE_DISK_IMAGE if args.disk_image.resolve() == DISK_IMAGE.resolve()
                   else "/tmp/omninet_system_disk_overlay.img")
    agent = (Path(__file__).resolve().parent / "omninet_agent.py").read_bytes()
    request = build_request(args.attach, args.flash_rom_overlay, disk_data,
                            args.baud, args.program.read_bytes(),
                            args.program_addr, remote_disk, args.enable_input,
                            args.loader.read_bytes())
    arg = base64.b64encode(json.dumps(request).encode()).decode()
    remote_agent = "/tmp/omninet_interactive_agent.py"
    base_ssh = ssh_prefix(args.host, args.ssh_key)
    upload = subprocess.run(
        base_ssh + ["cat > " + remote_agent],
        input=agent, stdout=subprocess.DEVNULL, stderr=sys.stderr)
    if upload.returncode:
        raise SystemExit("could not upload remote interactive agent")
    disk_upload = subprocess.run(
        base_ssh + ["cat > " + remote_disk],
        input=disk_data, stdout=subprocess.DEVNULL, stderr=sys.stderr)
    if disk_upload.returncode:
        raise SystemExit("could not upload the read-only virtual floppy image")
    proc = subprocess.Popen(
        base_ssh + ["python3", remote_agent, arg],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr)

    root = tk.Tk()
    root.title("omni.net Macintosh M2 (2x)")
    image = tk.PhotoImage(width=512 * SCALE, height=342 * SCALE)
    label = tk.Label(root, image=image, bg="black")
    label.pack()
    status = tk.Label(root, text="starting…", anchor="w")
    status.pack(fill="x")
    chunks = queue.Queue()
    buffer = bytearray()
    frames = 0
    recorder = FrameRecorder(args.record) if args.record else None

    def send(data):
        if proc.stdin:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except BrokenPipeError:
                pass

    def send_event(pkt):
        assert len(pkt) == 6
        send(pkt)

    def map_key(event):
        ks = event.keysym
        ascii_code = SPECIAL_ASCII.get(ks, 0)
        if not ascii_code and event.char and len(event.char) == 1 and ord(event.char) < 128:
            ascii_code = ord(event.char)
        kc = MAC_KEYCODES.get(ks, MAC_KEYCODES.get(ks.lower(), 0x7F))
        return kc, ascii_code

    def key_down(event):
        kc, ch = map_key(event)
        if ch or kc != 0x7F:
            send_event(bytes((ord("K"), kc & 0x7F, ch & 0xFF, 0, 0, 0)))

    def key_up(event):
        kc, ch = map_key(event)
        if ch or kc != 0x7F:
            send_event(bytes((ord("k"), kc & 0x7F, ch & 0xFF, 0, 0, 0)))

    btn_state = {"val": 0x80}  # 0x80 = up, 0x00 = down
    def send_mouse(event):
        x = max(0, min(511, event.x // SCALE))
        y = max(0, min(341, event.y // SCALE))
        send_event(struct.pack(">BBHH", ord("M"), btn_state["val"], x, y))

    def mouse_down(event):
        btn_state["val"] = 0x00
        send_mouse(event)

    def mouse_up(event):
        btn_state["val"] = 0x80
        send_mouse(event)

    def reader():
        while True:
            data = os.read(proc.stdout.fileno(), 8192)
            if not data:
                break
            chunks.put(data)

    def refresh():
        nonlocal buffer, frames
        while True:
            try:
                buffer.extend(chunks.get_nowait())
            except queue.Empty:
                break
        while True:
            pos = buffer.find(START)
            if pos < 0:
                if len(buffer) > len(START) - 1:
                    del buffer[:-(len(START) - 1)]
                break
            if pos:
                del buffer[:pos]
            try:
                packet = decode_packet(buffer)
            except ValueError:
                del buffer[:1]
                continue
            if packet is None:
                break
            body, consumed = packet
            del buffer[:consumed]
            try:
                raw = body
                status.configure(text="frame received (%d bytes)" % len(raw))
                # Pillow handles the packed Macintosh bitmap reliably, then
                # ImageTk hands the native image to the X11/Tk display.
                # Classic Mac 1-bit framebuffer uses 0=white, 1=black.
                mac_raw = bytes(b ^ 0xFF for b in raw)
                pil_img = Image.frombytes("1", (512, 342), mac_raw).convert("RGB").resize(
                    (512 * SCALE, 342 * SCALE), Image.Resampling.NEAREST)
                if recorder is not None:
                    recorder.add(pil_img)
                photo = ImageTk.PhotoImage(pil_img)
                label.configure(image=photo)
                label.image = photo
                frames += 1
                status.configure(text="frames: %d%s" % (frames, " [REC]" if recorder else ""))
            except (ValueError, tk.TclError) as exc:
                status.configure(text="image error: %s" % exc)
        if proc.poll() is None:
            root.after(30, refresh)
        else:
            status.configure(text="connection closed")

    if args.enable_input:
        root.bind("<KeyPress>", key_down)
        root.bind("<KeyRelease>", key_up)
        label.bind("<Motion>", send_mouse)
        label.bind("<ButtonPress-1>", mouse_down)
        label.bind("<ButtonRelease-1>", mouse_up)
    def on_close():
        send(b"R\x00\x00\x00\x00\x00" if args.enable_input else b"~RST")
        root.after(500, root.destroy)
    root.protocol("WM_DELETE_WINDOW", on_close)
    threading.Thread(target=reader, daemon=True).start()
    root.after(100, refresh)
    try:
        root.mainloop()
    finally:
        proc.terminate()
        if recorder is not None:
            recorder.finish()


if __name__ == "__main__":
    main()
