"""Terncy attr-41 codec. Wire layout adapted from lifetimr's MIT branch
9559dd1bde6df4181d4ca2dbb339cab810d8467e; see ../LICENSE.
Only the button-indicator property is supported.
"""

import struct

MAX = 262144
ATTR = 41


def vint(n):
    if not 0 <= n < 2**64:
        raise ValueError("integer out of range")
    a = bytearray()
    while n >= 128:
        a.append((n & 127) | 128)
        n >>= 7
    a.append(n)
    return bytes(a)


def rv(b, i, limit):
    v = 0
    for j in range(limit):
        if i == len(b):
            raise EOFError
        c = b[i]
        i += 1
        v |= (c & 127) << (7 * j)
        if c < 128:
            return v, i
    raise ValueError("overlong integer")


def ld(n, v):
    return vint(8 * n + 2) + vint(len(v)) + v


def vi(n, v):
    return vint(8 * n) + vint(v)


def fields(b):
    i = 0
    while i < len(b):
        k, i = rv(b, i, 5)
        n, t = k >> 3, k & 7
        if n == 0:
            raise ValueError("zero field")
        if t == 0:
            v, i = rv(b, i, 10)
        elif t in (1, 2, 5):
            if t == 2:
                size, i = rv(b, i, 5)
            else:
                size = 8 if t == 1 else 4
            if size > len(b) - i:
                raise ValueError("truncated field")
            v = b[i : i + size]
            i += size
        else:
            raise ValueError("unsupported wire type")
        yield n, t, v


def string(s):
    b = s.encode()
    return struct.pack(">H", len(b)) + b


def packet(t, b):
    return bytes([t]) + vint(len(b)) + b


def unpack(b):
    if len(b) < 2:
        return None
    try:
        size, i = rv(b, 1, 4)
    except EOFError:
        return None
    if size > MAX:
        raise ValueError("oversized packet")
    if len(b) < i + size:
        return None
    return b[0], bytes(b[i : i + size]), i + size


def connect(client, user, token):
    return packet(
        0x10,
        string("MQTT")
        + b"\x04\xc2\0\x3c"
        + string(client)
        + string(user)
        + string(token),
    )


def subscribe(user, hub):
    return packet(
        0x82,
        b"\0\1" + string("message/" + user) + b"\1" + string("event/" + hub) + b"\1",
    )


def connack(kind, b):
    if kind != 0x20 or len(b) != 2 or b[0] != 0 or b[1] != 0:
        raise ValueError("MQTT authorization refused")


def suback(kind, b):
    if (
        kind != 0x90
        or len(b) != 4
        or b[:2] != b"\0\1"
        or any(x not in (0, 1) for x in b[2:])
    ):
        raise ValueError("MQTT subscription refused")


def request(corr, user, hub, eid, value, pid):
    args = ld(1, eid.encode()) + vi(2, ATTR)
    if value is not None:
        if type(value) is not bool:
            raise ValueError("invalid LED value")
        args += vi(3, int(value)) + vi(5, 0) + vi(9, 0)
    body = (
        ld(1, corr.encode())
        + ld(3, user.encode())
        + ld(41 if value is None else 63, args)
    )
    return packet(0x32, string("message/" + hub) + struct.pack(">H", pid) + body)


def result(body, *, explicit_read=False):
    corr = kind = scalar = None
    for n, t, v in fields(body):
        if n == 2:
            if t != 2 or corr is not None:
                raise ValueError("invalid correlation")
            corr = v.decode("ascii")
        elif n in (10, 42, 64):
            if kind is not None or t != 2:
                raise ValueError("invalid result")
            kind = n
            values = {}
            for f, wt, x in fields(v):
                if f in (1, 2):
                    if wt != 0 or f in values:
                        raise ValueError("invalid scalar")
                    values[f] = x
                elif n == 42:
                    raise ValueError("unexpected read response field")
            # #42 is a typed read response with proto3 scalar default zero.
            # New unknown device families must prove an explicit boolean.
            if n != 10 and values.get(1, 0) == 0:
                scalar = (values.get(2) if explicit_read else values.get(2, 0)) if n == 42 else 0
    return corr, kind, scalar


def reports(body):
    for n, t, event in fields(body):
        if (n, t) != (8, 2):
            continue
        eid = None
        attrs = []
        for f, wt, v in fields(event):
            if (f, wt) == (1, 2):
                if eid is not None:
                    raise ValueError("ambiguous endpoint")
                eid = v.decode("ascii")
            if (f, wt) == (2, 2):
                attrs.append(list(fields(v)))
        for attr in attrs:
            ids = [v for n, t, v in attr if (n, t) == (1, 0)]
            if ids != [ATTR] or not eid:
                continue
            vs = [(t, v) for n, t, v in attr if n in (2, 5)]
            # A hub event may elide value entirely. Read, don't infer darkness.
            yield (
                eid,
                bool(vs[0][1])
                if len(vs) == 1 and vs[0][0] == 0 and vs[0][1] in (0, 1)
                else None,
            )
