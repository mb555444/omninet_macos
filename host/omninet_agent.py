#!/usr/bin/env python3
"""Remote-side agent for the ZyXEL omni.net D RAM loader test.

Runs on the Linux host connected to /dev/ttyS0 and takes a base64-encoded
JSON request as argv[1]:

  {
    "mode": "upload" | "run",
    "loader_b64": ...,
    "program_b64": ...,
    "program_addr": 0x10000,
    "expected_vector": null (optional; otherwise read vector 68 via ATR),
    "verify_readback": true
  }

For "run":
  1. sync AT prompt
  2. read vector 68 from RAM (ATR)
  3. upload loader to RAM via ATWW at (vector & 0xffff), then verify by ATR
  4. write vector-68 high word to 0x0000 (low word already equals loader addr)
  5. send trigger byte; loader answers 'L'
  6. send header(addr,len,sum16) + payload; loader answers 'G' then executes
  7. loader restores the detected vector before entering the program and again
     if it returns via RTS
"""
import sys, os, json, base64, time, select, termios, re, struct, threading
import hashlib

DEV = '/dev/ttyS0'
DEFAULT_BAUD = 115200
LOADER_VECTOR_LITERAL = struct.pack('>I', 0x0020817a)
BAUD_RATES = {
    9600: termios.B9600,
    19200: termios.B19200,
    38400: termios.B38400,
    57600: termios.B57600,
    115200: termios.B115200,
}
LOG_PATH = '/tmp/omninet_serial.log'
LOGF = None
M2_START = b'M2FC'
M2_END = b'FC2M'
M2_DISK_REQUEST = b'M2DR'
M2_DISK_REPLY = b'M2DS'
M2_INPUT_POLL = b'M2IN'
M2_INPUT_REPLY = b'M2IR'
M2_EVENT_BYTES = 6
FRAME_BYTES = 21888
DISK_BYTES = 409600
DISK_SECTOR_BYTES = 512


def render_bytes(data):
    out = []
    for b in data:
        if b == 0x0d:
            out.append('\\r')
        elif b == 0x0a:
            out.append('\\n')
        elif b == 0x09:
            out.append('\\t')
        elif b == 0x5c:
            out.append('\\\\')
        elif 0x20 <= b < 0x7f:
            out.append(chr(b))
        else:
            out.append('\\x%02x' % b)
    return ''.join(out)


def log_event(direction, data):
    if not data or LOGF is None:
        return
    ts = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    # one line per direction chunk: timestamp, direction, length, escaped text
    LOGF.write(('%s %s[%d]: %s\n' % (ts, direction, len(data), render_bytes(data))).encode())


def log_header(text):
    if LOGF is None:
        return
    ts = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    LOGF.write(('# %s %s\n' % (ts, text)).encode())


def log_disk_reply(sector, length, payload, relocations, write_ms, drain_ms):
    """Record the exact sector bytes queued for transmission and its timing."""
    if LOGF is None:
        return
    start = sector * DISK_SECTOR_BYTES
    end = start + DISK_SECTOR_BYTES
    patched = sum(1 for offset in relocations
                  if max(start, offset) < min(end, offset + 4))
    ts = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    line = (
        '%s M2DS sector=%d length=%d payload=%d relocations=%d '
        'sha256=%s write_ms=%.3f drain_ms=%.3f\n' %
        (ts, sector, length, len(payload), patched,
         hashlib.sha256(payload).hexdigest(), write_ms, drain_ms)
    )
    LOGF.write(line.encode())


def serial_speed(baud):
    try:
        return BAUD_RATES[int(baud)]
    except (KeyError, TypeError, ValueError):
        raise ValueError('unsupported serial baud rate: %r' % (baud,))


def open_serial(flush=True, baud=DEFAULT_BAUD):
    speed = serial_speed(baud)
    fd = os.open(DEV, os.O_RDWR | os.O_NOCTTY)
    attrs = termios.tcgetattr(fd)
    cc = attrs[6]
    cc[termios.VMIN] = 1
    cc[termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW,
                      [0, 0, termios.CS8 | termios.CREAD | termios.CLOCAL,
                       0, speed, speed, cc])
    if flush:
        termios.tcflush(fd, termios.TCIOFLUSH)
    return fd


def write_all(fd, data):
    log_event('TX', data)
    while data:
        n = os.write(fd, data[:1024])
        data = data[n:]


def write_serial_reply(fd, data):
    while data:
        n = os.write(fd, data[:1024])
        data = data[n:]


def m2_frame_size(data):
    """Return a complete compressed frame's wire size, or None if partial."""
    if not data.startswith(M2_START):
        raise ValueError('missing M2FC marker')
    pos = len(M2_START)
    produced = 0
    while produced < FRAME_BYTES:
        if pos >= len(data):
            return None
        token = data[pos]
        pos += 1
        if token < 0x80:
            count = token + 1
            if pos + count > len(data):
                return None
            pos += count
        elif token < 0xC0:
            count = (token & 0x3F) + 3
            if pos >= len(data):
                return None
            pos += 1
        else:
            count = (token & 0x3F) + 3
            if pos + 2 > len(data):
                return None
            pos += 2
        produced += count
        if produced > FRAME_BYTES:
            raise ValueError('compressed frame exceeds framebuffer size')
    if pos + len(M2_END) > len(data):
        return None
    if data[pos:pos + len(M2_END)] != M2_END:
        raise ValueError('missing FC2M marker')
    return pos + len(M2_END)


def parse_disk_relocations(entries, disk_data):
    """Validate an emulator-derived ROM-pointer relocation overlay."""
    if entries is None:
        return {}
    if disk_data is None or len(disk_data) != DISK_BYTES:
        raise ValueError('disk relocations require a 400 KiB image')
    if not isinstance(entries, list):
        raise ValueError('disk_relocations must be a list of [offset, value] pairs')

    relocations = {}
    for entry in entries:
        if (not isinstance(entry, (list, tuple)) or len(entry) != 2 or
                any(not isinstance(value, int) or isinstance(value, bool)
                    for value in entry)):
            raise ValueError('invalid disk relocation entry: %r' % (entry,))
        offset, replacement = entry
        if offset < 0 or offset + 4 > DISK_BYTES:
            raise ValueError('disk relocation offset is out of range: 0x%x' % offset)
        if offset in relocations:
            raise ValueError('duplicate disk relocation offset: 0x%x' % offset)
        original = int.from_bytes(disk_data[offset:offset + 4], 'big')
        expected = 0x00264000 + (original - 0x00400000)
        if not 0x00400000 <= original < 0x00410000 or replacement != expected:
            raise ValueError('disk relocation does not match the flash-base mapping '
                             'at 0x%x' % offset)
        relocations[offset] = replacement.to_bytes(4, 'big')
    return relocations


def _read_disk_sector(disk_data, sector, relocations):
    start = sector * DISK_SECTOR_BYTES
    end = start + DISK_SECTOR_BYTES
    payload = bytearray(disk_data[start:end])
    for offset, replacement in relocations.items():
        overlap_start = max(start, offset)
        overlap_end = min(end, offset + len(replacement))
        if overlap_start < overlap_end:
            payload[overlap_start - start:overlap_end - start] = \
                replacement[overlap_start - offset:overlap_end - offset]
    return bytes(payload)


def checksum16_words(data):
    """Return the BE 16-bit additive checksum used by diagnostic replies."""
    if len(data) & 1:
        raise ValueError('16-bit checksum data must have even length')
    return sum(int.from_bytes(data[i:i + 2], 'big')
               for i in range(0, len(data), 2)) & 0xffff


def enqueue_input_events(input_queue, data, raw_buf=None):
    """Parse 6-byte M2IR event packets into input_queue, coalescing mouse moves."""
    if raw_buf is None:
        raw_buf = bytearray()
    raw_buf.extend(data)
    while len(raw_buf) >= M2_EVENT_BYTES:
        tag = raw_buf[0:1]
        if tag == b'~' and raw_buf.startswith(b'~RST'):
            del raw_buf[:4]
            input_queue.append(b'R\x00\x00\x00\x00\x00')
            continue
        if tag not in (b'M', b'K', b'k', b'F', b'R'):
            del raw_buf[:1]
            continue
        pkt = bytes(raw_buf[:M2_EVENT_BYTES])
        del raw_buf[:M2_EVENT_BYTES]
        # Coalesce consecutive mouse moves with identical button state.
        if (tag == b'M' and input_queue and
                input_queue[-1][0:2] == pkt[0:2]):
            input_queue[-1] = pkt
        else:
            input_queue.append(pkt)


def process_interactive_wire(fd, wire, disk_data, stats=None, relocations=None,
                             drain_replies=False, reply_checksum16=False,
                             input_queue=None):
    """Forward M2 frames and answer virtual-floppy / input-poll requests."""
    if relocations is None:
        relocations = {}
    markers = (M2_START, M2_DISK_REQUEST, M2_INPUT_POLL)
    while wire:
        if wire.startswith(M2_START):
            try:
                size = m2_frame_size(wire)
            except ValueError:
                del wire[:1]
                continue
            if size is None:
                return
            sys.stdout.buffer.write(wire[:size])
            sys.stdout.buffer.flush()
            if stats is not None:
                stats['frames'] += 1
            del wire[:size]
            continue

        if wire.startswith(M2_INPUT_POLL):
            del wire[:len(M2_INPUT_POLL)]
            batch = []
            if input_queue:
                batch = input_queue[:16]
                del input_queue[:len(batch)]
            reply = M2_INPUT_REPLY + bytes((len(batch),)) + b''.join(batch)
            write_serial_reply(fd, reply)
            if stats is not None:
                stats['input_polls'] = stats.get('input_polls', 0) + 1
                stats['input_events'] = stats.get('input_events', 0) + len(batch)
            continue

        if wire.startswith(M2_DISK_REQUEST):
            if len(wire) < 10:
                return
            sector = int.from_bytes(wire[4:8], 'big')
            length = int.from_bytes(wire[8:10], 'big')
            del wire[:10]
            if stats is not None:
                stats['disk_requests'] += 1
            payload = b''
            if (disk_data is not None and
                    length == DISK_SECTOR_BYTES and
                    0 <= sector < DISK_BYTES // DISK_SECTOR_BYTES):
                payload = _read_disk_sector(disk_data, sector, relocations)
                if stats is not None:
                    stats['valid_disk_requests'] += 1
                    stats['sectors'].append(sector)
            reply = (M2_DISK_REPLY + sector.to_bytes(4, 'big') +
                     len(payload).to_bytes(2, 'big') + payload)
            if reply_checksum16:
                reply += checksum16_words(payload).to_bytes(2, 'big')
            tx_start = time.monotonic()
            write_serial_reply(fd, reply)
            write_end = time.monotonic()
            if drain_replies:
                termios.tcdrain(fd)
            drain_end = time.monotonic()
            log_disk_reply(sector, length, payload, relocations,
                           (write_end - tx_start) * 1000,
                           (drain_end - write_end) * 1000)
            if stats is not None:
                stats['disk_replies'] += 1
            continue

        positions = [(wire.find(marker), marker) for marker in markers]
        positions = [(pos, marker) for pos, marker in positions if pos >= 0]
        if positions:
            pos, _ = min(positions, key=lambda item: item[0])
            if pos:
                sys.stdout.buffer.write(wire[:pos])
                sys.stdout.buffer.flush()
                del wire[:pos]
                continue
            # A marker may be split across serial reads.
            if len(wire) < 4:
                return
            del wire[:1]
            continue

        keep = max(len(marker) for marker in markers) - 1
        if len(wire) > keep:
            sys.stdout.buffer.write(wire[:-keep])
            sys.stdout.buffer.flush()
            del wire[:-keep]
        return


def interactive_loop(fd, disk_data, wire=None, stats=None, relocations=None,
                     drain_replies=False, reply_checksum16=False,
                     input_poll=False):
    """Forward framebuffer packets and service virtual-floppy reads."""
    if wire is None:
        wire = bytearray()
    if stats is None:
        stats = {
            'frames': 0,
            'disk_requests': 0,
            'valid_disk_requests': 0,
            'disk_replies': 0,
            'sectors': [],
        }
    input_queue = []
    stdin_buf = bytearray()
    stdin_fd = sys.stdin.fileno()
    while True:
        ready, _, _ = select.select([fd, stdin_fd], [], [], 0.1)
        if fd in ready:
            data = os.read(fd, 4096)
            if not data:
                break
            wire.extend(data)
            process_interactive_wire(fd, wire, disk_data, stats, relocations,
                                     drain_replies, reply_checksum16,
                                     input_queue)
        if stdin_fd in ready:
            data = os.read(stdin_fd, 4096)
            if not data:
                break
            if input_poll or stats.get('input_polls', 0) > 0:
                enqueue_input_events(input_queue, data, stdin_buf)
            else:
                write_all(fd, data)
    print('M2 serial stats: ' + json.dumps(stats), file=sys.stderr, flush=True)
    return stats


def rx_read(fd, n=4096):
    return os.read(fd, n)


def read_available(fd, timeout, idle=None):
    out = b''
    end = time.time() + timeout
    last = time.time()
    while True:
        now = time.time()
        if now >= end:
            break
        if idle is not None and out and (now - last) >= idle:
            break
        r, _, _ = select.select([fd], [], [], min(0.05, max(0.0, end - now)))
        if r:
            try:
                d = rx_read(fd, 4096)
            except OSError:
                break
            if not d:
                break
            out += d
            last = time.time()
    log_event('RX', out)
    return out


def read_until_any(fd, markers, timeout):
    out = b''
    end = time.time() + timeout
    while True:
        for m in markers:
            if m in out:
                log_event('RX', out)
                return out, m
        now = time.time()
        if now >= end:
            break
        r, _, _ = select.select([fd], [], [], min(0.05, max(0.0, end - now)))
        if r:
            try:
                d = rx_read(fd, 4096)
            except OSError:
                break
            if not d:
                break
            out += d
    for m in markers:
        if m in out:
            log_event('RX', out)
            return out, m
    log_event('RX', out)
    return out, None


def at_cmd(fd, cmd, timeout=1.0):
    write_all(fd, cmd.encode() + b'\r')
    resp, m = read_until_any(fd, [b'OK\r\n', b'ERROR\r\n'], timeout)
    if m != b'OK\r\n':
        raise RuntimeError('AT command failed: %r resp=%r' % (cmd, resp[-300:]))
    return resp


def clear_and_sync(fd):
    # Prefer a plain AT; only use CANs if the device is not at a prompt.
    for attempt in range(3):
        read_available(fd, 0.05)
        write_all(fd, b'AT\r')
        resp, m = read_until_any(fd, [b'OK\r\n', b'ERROR\r\n'], 1.0)
        if m == b'OK\r\n':
            read_available(fd, 0.05)
            return resp
        # abort any pending XMODEM / queued debug command
        silent = 0
        for _ in range(200):
            write_all(fd, b'\x18')
            r = read_available(fd, 0.25)
            if r:
                silent = 0
            else:
                silent += 1
                if silent >= 6:
                    break
        read_available(fd, 0.1)
    raise RuntimeError('failed to sync AT prompt')


def parse_atr(raw):
    mem = {}
    text = raw.replace(b'\r\n', b'\n')
    for line in text.split(b'\n'):
        m = re.match(rb'^([0-9A-Fa-f]{8})\s+((?:[0-9A-Fa-f]{4}\s+){1,8})', line)
        if not m:
            continue
        addr = int(m.group(1), 16)
        words = re.findall(rb'[0-9A-Fa-f]{4}', m.group(2))
        for i, w in enumerate(words):
            b = bytes.fromhex(w.decode())
            mem[addr + 2 * i] = b[0]
            mem[addr + 2 * i + 1] = b[1]
    return mem


def read_mem_atr(fd, addr, length):
    mem = {}
    pos = addr & ~0xF
    end = addr + length
    while pos < end:
        resp = at_cmd(fd, 'ATR%08X' % pos, 1.5)
        mem.update(parse_atr(resp))
        pos += 256
    out = bytearray()
    for a in range(addr, addr + length):
        if a not in mem:
            raise RuntimeError('ATR read did not return byte at %08x' % a)
        out.append(mem[a])
    return bytes(out)


def upload_via_atww(fd, addr, data):
    if addr & 1:
        raise RuntimeError('loader address must be even: %08x' % addr)
    if len(data) & 1:
        data = data + b'\x00'
    for off in range(0, len(data), 2):
        word = int.from_bytes(data[off:off + 2], 'big')
        at_cmd(fd, 'ATWW%08X=%04X' % (addr + off, word), 0.8)


def bind_loader_restore_vector(loader, original_vector):
    """Patch the loader's restore target to the vector read from this firmware."""
    count = loader.count(LOADER_VECTOR_LITERAL)
    if count != 1:
        raise RuntimeError('expected one loader restore-vector literal, found %d' %
                           count)
    return loader.replace(LOADER_VECTOR_LITERAL,
                          struct.pack('>I', original_vector), 1)


def main():
    global LOGF
    if len(sys.argv) < 2:
        raise SystemExit('usage: omninet_agent.py <base64-json>')
    req = json.loads(base64.b64decode(sys.argv[1]))
    LOGF = open(LOG_PATH, 'ab', buffering=0)
    log_header('run start mode=%s' % req.get('mode', 'run'))
    mode = req.get('mode', 'run')
    loader = base64.b64decode(req['loader_b64'])
    program = base64.b64decode(req.get('program_b64', ''))
    program_addr = int(req.get('program_addr', 0x10000))
    verify_readback = req.get('verify_readback', True)
    disk_data = None
    disk_relocations = {}
    disk_path = req.get('disk_image_path')
    if disk_path:
        with open(disk_path, 'rb') as disk_file:
            disk_data = disk_file.read()
        if len(disk_data) != DISK_BYTES:
            raise RuntimeError('virtual floppy image must be exactly 400 KiB')
    try:
        disk_relocations = parse_disk_relocations(
            req.get('disk_relocations'), disk_data)
    except ValueError as exc:
        raise RuntimeError(str(exc))
    if disk_relocations:
        log_header('read-only sector relocation overlay entries=%d' %
                   len(disk_relocations))

    result = {'ok': False, 'mode': mode}
    fd = open_serial(flush=(mode != 'attach'),
                     baud=req.get('serial_baud', DEFAULT_BAUD))
    try:
        if mode == 'attach':
            stats = interactive_loop(
                fd, disk_data, relocations=disk_relocations,
                drain_replies=bool(req.get('disk_reply_drain', False)),
                reply_checksum16=bool(
                    req.get('disk_reply_checksum16', False)),
                input_poll=bool(req.get('input_poll', False)))
            result['serial_stats'] = stats
            result['ok'] = True
            return

        clear_and_sync(fd)
        # 1) read current vector 68 (0x110)
        mem = parse_atr(at_cmd(fd, 'ATR00000100', 1.5))
        missing = [a for a in range(0x110, 0x114) if a not in mem]
        if missing:
            if not req.get('assume_vector'):
                raise RuntimeError('could not read vector 68 via ATR')
            if req.get('expected_vector') is None:
                raise RuntimeError('assume_vector requires expected_vector')
            orig_vec = int(req['expected_vector'])
            result['vector_source'] = 'assumed'
        else:
            orig_vec = int.from_bytes(bytes(mem[a] for a in range(0x110, 0x114)), 'big')
            result['vector_source'] = 'ATR'
        result['original_vector'] = '0x%08x' % orig_vec
        if req.get('expected_vector') is not None and orig_vec != int(req['expected_vector']):
            raise RuntimeError('unexpected vector 68: 0x%08x (wanted 0x%08x)' %
                               (orig_vec, int(req['expected_vector'])))
        loader = bind_loader_restore_vector(loader, orig_vec)
        result['restore_vector'] = '0x%08x' % orig_vec
        loader_addr = orig_vec & 0xFFFF
        if loader_addr & 1 or loader_addr < 0x400 or loader_addr + len(loader) >= 0x1C000:
            # 0x1C000 is above known zero hole / below firmware stack/buffers
            raise RuntimeError('unsuitable loader address 0x%08x from vector 0x%08x' %
                               (loader_addr, orig_vec))
        result['loader_addr'] = '0x%08x' % loader_addr
        result['loader_len'] = len(loader)
        if req.get('debug'):
            print('orig_vec=0x%08x loader_addr=0x%08x loader_len=%d' %
                  (orig_vec, loader_addr, len(loader)), file=sys.stderr, flush=True)

        # 2) upload loader via ATWW and optionally verify
        upload_via_atww(fd, loader_addr, loader)
        result['loader_uploaded'] = True
        if verify_readback:
            rb = read_mem_atr(fd, loader_addr, len(loader))
            if rb != loader:
                # find mismatch
                for i in range(len(loader)):
                    if rb[i] != loader[i]:
                        raise RuntimeError('loader readback mismatch at +0x%x: %02x != %02x' %
                                           (i, rb[i], loader[i]))
                raise RuntimeError('loader readback length mismatch')
            result['loader_verified'] = True

        if mode == 'upload':
            result['ok'] = True
            return

        # 3) one-word vector change: high word 0x0020 -> 0x0000.
        # Low word already equals loader_addr (0x817a for this firmware).
        if loader_addr != (orig_vec & 0xFFFF):
            raise RuntimeError('internal loader address/vector mismatch')
        at_cmd(fd, 'ATWW00000110=0000', 0.8)
        result['vector_redirected'] = True
        # No AT commands from here until the trigger byte.
        read_available(fd, 0.05)
        time.sleep(0.05)

        # 4) trigger RX interrupt with one byte
        write_all(fd, b'\x55')
        resp, m = read_until_any(fd, [b'L'], 2.0)
        if m != b'L':
            raise RuntimeError('loader did not send ready L: %r' % resp[-200:])
        result['loader_ready'] = True
        read_available(fd, 0.05)

        # 5) send header + payload
        chk = sum(program) & 0xFFFF
        header = struct.pack('>IIH', program_addr, len(program), chk)
        payload = header + program
        write_all(fd, payload)
        result['program_len'] = len(program)
        result['program_addr'] = '0x%08x' % program_addr
        result['program_checksum'] = '0x%04x' % chk

        # 6) expect 'G' (or 'E'), then program output.
        go_timeout = 5.0 + len(payload) / 5000.0
        resp2, m2 = read_until_any(fd, [b'G', b'E'], go_timeout)
        if m2 == b'E':
            raise RuntimeError('loader reported bad checksum (E)')
        if m2 != b'G':
            raise RuntimeError('loader did not send G: %r' % resp2[-200:])
        result['loader_go'] = True
        out = resp2[resp2.find(b'G') + 1:]
        if mode == 'interactive':
            wire = bytearray(out)
            stats = {
                'frames': 0,
                'disk_requests': 0,
                'valid_disk_requests': 0,
                'disk_replies': 0,
                'sectors': [],
            }
            drain_replies = bool(req.get('disk_reply_drain', False))
            reply_checksum16 = bool(
                req.get('disk_reply_checksum16', False))
            input_poll = bool(req.get('input_poll', False))
            input_queue = []
            process_interactive_wire(fd, wire, disk_data, stats,
                                     disk_relocations, drain_replies,
                                     reply_checksum16, input_queue)
            # Preserve a partial marker/packet from the loader's first read.
            # EOF from the SSH client closes the serial session instead of
            # leaving a daemon reader attached to the device.
            stats = interactive_loop(fd, disk_data, wire, stats,
                                     disk_relocations, drain_replies,
                                     reply_checksum16, input_poll)
            result['serial_stats'] = stats
            return

        # Allow long outputs (e.g. M2 screen dump ~44 KiB at 115200 baud).
        out += read_available(fd, 12.0, idle=0.5)
        result['program_output_b64'] = base64.b64encode(out).decode()
        result['program_output'] = out.decode('latin1', errors='replace')

        # 7) program returns (or shim reboots firmware); verify AT prompt.
        time.sleep(0.3)
        read_available(fd, 0.1)
        prompt_ok = False
        last_err = None
        for attempt in range(8):
            try:
                at_cmd(fd, 'AT', 1.0)
                prompt_ok = True
                break
            except Exception as e:
                last_err = e
                read_available(fd, 0.2)
        result['prompt_restored'] = prompt_ok
        if not prompt_ok:
            result['prompt_error'] = repr(last_err)
        result['ok'] = True
    except Exception as e:
        result['error'] = repr(e)
        # Best-effort: if vector was redirected and loader never took over,
        # try to restore it only if the prompt is still reachable.
    finally:
        os.close(fd)
        if LOGF is not None:
            LOGF.close()
            LOGF = None
        print(json.dumps(result))


if __name__ == '__main__':
    main()
