#!/usr/bin/env python3
"""Dump omni.net memory via ATDNX using lrzsz rx (XMODEM-CRC)."""
import os, sys, time, select, termios, subprocess, argparse, hashlib

DEV = '/dev/ttyS0'
BAUD = termios.B115200
fd = None
cc = None

def reset_tty():
    global cc
    attrs = termios.tcgetattr(fd)
    cc = attrs[6]
    cc[termios.VMIN] = 1
    cc[termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW,
                      [0, 0, termios.CS8 | termios.CREAD | termios.CLOCAL,
                       0, BAUD, BAUD, cc])

def recv_until(marker, timeout):
    out = b''
    end = time.time() + timeout
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], max(0.0, min(0.05, end - time.time())))
        if r:
            try:
                d = os.read(fd, 4096)
            except OSError:
                break
            if not d:
                break
            out += d
            if marker in out:
                return out, True
    return out, False

def drain(seconds=0.05):
    out = b''
    end = time.time() + seconds
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], max(0.0, end - time.time()))
        if not r:
            break
        try:
            d = os.read(fd, 4096)
        except OSError:
            break
        if not d:
            break
        out += d
    return out

def sync_prompt():
    for attempt in range(6):
        reset_tty()
        drain(0.05)
        os.write(fd, b'AT\r')
        resp, ok = recv_until(b'OK\r\n', 1.0)
        if ok:
            if os.environ.get('DUMP_DEBUG'):
                print('[sync] AT -> %r' % resp, file=sys.stderr, flush=True)
            time.sleep(0.05)
            drain(0.05)
            return True
        if os.environ.get('DUMP_DEBUG'):
            print('[sync] AT failed resp=%r; sending CAN' % resp, file=sys.stderr, flush=True)
        reset_tty()
        os.write(fd, b'\x18\x18\x18')
        time.sleep(0.1)
        drain(0.1)
        time.sleep(0.2)
    return False

def dump_chunk(addr, length, part, errlog):
    if not sync_prompt():
        raise RuntimeError('failed to sync prompt before %06X' % addr)
    cmd = 'ATDNX%06X,%X\r' % (addr, length)
    if os.environ.get('DUMP_DEBUG'):
        print('[dump] TX %r' % cmd, file=sys.stderr, flush=True)
    os.write(fd, cmd.encode())
    resp, ok = recv_until(b'Starting XMODEM download...', 1.5)
    if os.environ.get('DUMP_DEBUG'):
        print('[dump] start resp=%r ok=%r' % (resp, ok), file=sys.stderr, flush=True)
    if not ok:
        raise RuntimeError('no XMODEM start for %06X: %r' % (addr, resp))
    # consume trailing newline/CR but no packet yet (device waits for rx init)
    time.sleep(0.05)
    extra = drain(0.05)
    if extra and os.environ.get('DUMP_DEBUG'):
        print('[dump] pre-rx extra=%r' % extra, file=sys.stderr, flush=True)
    try:
        os.unlink(part)
    except FileNotFoundError:
        pass
    with open(errlog, 'ab') as ef:
        p = subprocess.Popen(['rx', '-X', '-c', '-b', '-q', os.path.basename(part)],
                             cwd=os.path.dirname(part) or '.',
                             stdin=fd, stdout=fd, stderr=ef, close_fds=True)
        rc = p.wait(timeout=180)
    time.sleep(0.2)
    post = drain(0.3)
    if post and os.environ.get('DUMP_DEBUG'):
        print('[dump] post-rx=%r' % post, file=sys.stderr, flush=True)
    if rc != 0:
        raise RuntimeError('rx exited %d for %06X' % (rc, addr))
    if not os.path.exists(part) or os.path.getsize(part) != length:
        sz = os.path.getsize(part) if os.path.exists(part) else -1
        raise RuntimeError('bad size %d != %d for %06X' % (sz, length, addr))
    return open(part, 'rb').read()

def main():
    global fd
    ap = argparse.ArgumentParser()
    ap.add_argument('--base', type=lambda x: int(x, 0), default=0x200000)
    ap.add_argument('--total', type=lambda x: int(x, 0), default=0x80000)
    ap.add_argument('--chunk', type=lambda x: int(x, 0), default=0x10000)
    ap.add_argument('--out', default='/tmp/firmware_v106_rx.bin')
    ap.add_argument('--single', action='store_true')
    a = ap.parse_args()
    fd = os.open(DEV, os.O_RDWR | os.O_NOCTTY)
    reset_tty()
    termios.tcflush(fd, termios.TCIOFLUSH)
    errlog = '/tmp/dump_rx.err'
    open(errlog, 'wb').close()
    chunks = []
    off = 0
    while off < a.total:
        addr = a.base + off
        part = '/tmp/rx_part_%06X.bin' % addr
        print('dumping %06X len %X ...' % (addr, a.chunk), flush=True)
        data = dump_chunk(addr, a.chunk, part, errlog)
        print('  ok sha256=%s' % hashlib.sha256(data).hexdigest()[:16], flush=True)
        chunks.append(data)
        off += a.chunk
    with open(a.out, 'wb') as f:
        for c in chunks:
            f.write(c)
    print('wrote %s (%d bytes)' % (a.out, sum(len(c) for c in chunks)))
    # finish at prompt
    sync_prompt()
    os.close(fd)

if __name__ == '__main__':
    main()
