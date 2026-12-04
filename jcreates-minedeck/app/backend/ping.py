"""Silent server-list ping: reads player count with zero log lines.

RCON makes the server log a "Thread RCON Client started/shutting down" pair on
every connection, which flooded the console when the status poll ran it every
few seconds. The vanilla Server List Ping (the same handshake a multiplayer
server list uses) returns the player list silently.
"""
import json
import os
import socket
import struct

from . import state


def _varint(n: int) -> bytes:
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        out += bytes([b | 0x80]) if n else bytes([b])
        if not n:
            return out


def _pop_varint(buf: bytes, i: int) -> tuple[int, int]:
    num = 0
    for shift in (0, 7, 14, 21, 28):
        if i >= len(buf):
            raise ValueError("varint past end of packet")
        b = buf[i]
        i += 1
        num |= (b & 0x7F) << shift
        if not b & 0x80:
            return num, i
    raise ValueError("varint too long")


def game_port() -> int:
    try:
        props = os.path.join(state.SERVER_DIR, "server.properties")
        with open(props) as f:
            for line in f:
                if line.strip().startswith("server-port="):
                    val = line.split("=", 1)[1].strip()
                    if val.isdigit():
                        return int(val)
    except OSError:
        pass
    return 25565


def ping(host: str = "127.0.0.1", port: int | None = None,
         timeout: float = 2.5) -> dict | None:
    """Server List Ping. Returns the status JSON, or None on any failure."""
    if port is None:
        port = game_port()
    try:
        host_b = host.encode()
        hs = (b"\x00" + _varint(754) + _varint(len(host_b)) + host_b
              + struct.pack(">H", port) + b"\x01")  # next state: status
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.sendall(_varint(len(hs)) + hs + b"\x01\x00")  # + status request
            length = _pop_varint_local(s)
            payload = _read_exact(s, length)
            _, i = _pop_varint(payload, 0)          # packet id 0x00
            slen, i = _pop_varint(payload, i)       # json string length
            return json.loads(payload[i:i + slen])
    except Exception:
        return None


def _read_exact(s: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = s.recv(n - len(data))
        if not chunk:
            raise EOFError("eof in packet body")
        data += chunk
    return data


def _pop_varint_local(s: socket.socket) -> int:
    num = 0
    for shift in (0, 7, 14, 21, 28):
        part = s.recv(1)
        if not part:
            raise EOFError("eof in packet length")
        b = part[0]
        num |= (b & 0x7F) << shift
        if not b & 0x80:
            return num
    raise ValueError("packet length varint too long")
