#!/usr/bin/env python3
"""M2 compressed framebuffer packet format and reference codec."""

FRAME_BYTES = 21888
START = b"M2FC"
END = b"FC2M"


def _repeat_length(data, pos):
    value = data[pos]
    end = min(len(data), pos + 66)
    i = pos + 1
    while i < end and data[i] == value:
        i += 1
    return i - pos


def _alternate_length(data, pos):
    if pos + 1 >= len(data) or data[pos] == data[pos + 1]:
        return 0
    first, second = data[pos], data[pos + 1]
    end = min(len(data), pos + 66)
    i = pos + 2
    expected = first
    while i < end and data[i] == expected:
        expected = second if expected == first else first
        i += 1
    return i - pos


def encode_tokens(raw):
    """Encode exactly one framebuffer into literal/repeat/alternating tokens."""
    if len(raw) != FRAME_BYTES:
        raise ValueError("frame must be exactly %d bytes" % FRAME_BYTES)

    encoded = bytearray()
    pos = 0
    literal_start = 0

    def flush_literal(end):
        nonlocal literal_start
        while literal_start < end:
            count = min(128, end - literal_start)
            encoded.append(count - 1)
            encoded.extend(raw[literal_start:literal_start + count])
            literal_start += count

    while pos < len(raw):
        repeat = _repeat_length(raw, pos)
        if repeat >= 3:
            flush_literal(pos)
            encoded.extend((0x80 | (repeat - 3), raw[pos]))
            pos += repeat
            literal_start = pos
            continue

        alternate = _alternate_length(raw, pos)
        if alternate >= 3:
            flush_literal(pos)
            encoded.extend((0xC0 | (alternate - 3), raw[pos], raw[pos + 1]))
            pos += alternate
            literal_start = pos
            continue

        pos += 1
        if pos - literal_start == 128:
            flush_literal(pos)

    flush_literal(pos)
    return bytes(encoded)


def encode_packet(raw):
    return START + encode_tokens(raw) + END


def decode_packet(data, offset=0):
    """Decode a packet at offset; return (raw, bytes_consumed), or None if partial."""
    if len(data) < offset + len(START):
        return None
    if data[offset:offset + len(START)] != START:
        raise ValueError("missing M2FC marker")

    pos = offset + len(START)
    raw = bytearray()
    while len(raw) < FRAME_BYTES:
        if pos >= len(data):
            return None
        control = data[pos]
        pos += 1
        if control < 0x80:
            count = control + 1
            if len(raw) + count > FRAME_BYTES:
                raise ValueError("literal token exceeds framebuffer size")
            if pos + count > len(data):
                return None
            raw.extend(data[pos:pos + count])
            pos += count
        elif control < 0xC0:
            count = (control & 0x3F) + 3
            if len(raw) + count > FRAME_BYTES:
                raise ValueError("repeat token exceeds framebuffer size")
            if pos >= len(data):
                return None
            raw.extend(bytes((data[pos],)) * count)
            pos += 1
        else:
            count = (control & 0x3F) + 3
            if len(raw) + count > FRAME_BYTES:
                raise ValueError("alternating token exceeds framebuffer size")
            if pos + 2 > len(data):
                return None
            first, second = data[pos], data[pos + 1]
            raw.extend((bytes((first, second)) * ((count + 1) // 2))[:count])
            pos += 2

    if pos + len(END) > len(data):
        return None
    if data[pos:pos + len(END)] != END:
        raise ValueError("missing FC2M marker")
    return bytes(raw), pos + len(END) - offset
