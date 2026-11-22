"""Binary WebSocket framing used by the MAX web client (protocol 10)."""

import math
import struct
from typing import Any

import lz4.block
import msgpack

# Wire format from Aist/max2tg@39c8a39.
_HEADER = struct.Struct(">BBHHI")
_VERSION = 10
_MAX_WIRE_BODY = 0xFFFFFF
_MAX_DECOMPRESSED = 32 * 1024 * 1024


def _decode_extension(code: int, data: bytes) -> Any:
    if code != 1:
        return msgpack.ExtType(code, data)
    value = msgpack.unpackb(data)
    if type(value) is not int:
        raise ValueError("MAX integer extension did not contain an integer")
    return value


def _stringify_map_keys(value: Any) -> Any:
    # Participant IDs used as dictionary keys were strings in the JSON client.
    if isinstance(value, dict):
        return {str(key): _stringify_map_keys(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_stringify_map_keys(item) for item in value]
    return value


def encode_frame(cmd: int, seq: int, opcode: int, payload: dict) -> bytes:
    body = msgpack.packb(payload, use_bin_type=True) if payload else b""
    factor = 0
    if len(body) > 32:
        compressed = lz4.block.compress(body, store_size=False)
        ratio = math.ceil(len(body) / len(compressed))
        if len(compressed) < len(body) and ratio <= 0x7F:
            body, factor = compressed, ratio
    if len(body) > _MAX_WIRE_BODY:
        raise ValueError("MAX frame body exceeds 24-bit length")
    return _HEADER.pack(_VERSION, cmd, seq, opcode, (factor << 24) | len(body)) + body


def decode_frame(frame: bytes) -> dict:
    if len(frame) < _HEADER.size:
        raise ValueError("MAX frame is shorter than its header")
    ver, cmd, seq, opcode, packed_length = _HEADER.unpack_from(frame)
    if ver != _VERSION:
        raise ValueError(f"Unsupported MAX protocol version: {ver}")
    factor, length = packed_length >> 24, packed_length & _MAX_WIRE_BODY
    body = frame[_HEADER.size:]
    if len(body) != length:
        raise ValueError("MAX frame body length does not match header")
    if factor:
        if factor > 0x7F or not length:
            raise ValueError("Unsupported MAX frame compression")
        body = lz4.block.decompress(
            body, uncompressed_size=min(length * factor, _MAX_DECOMPRESSED),
        )
    payload = msgpack.unpackb(
        body, raw=False, strict_map_key=False, ext_hook=_decode_extension,
    ) if body else {}
    if not isinstance(payload, dict):
        raise ValueError("MAX frame payload is not a map")
    return {"cmd": cmd, "seq": seq, "opcode": opcode, "payload": _stringify_map_keys(payload)}


def profile_contact(snapshot: dict) -> dict:
    profile = snapshot.get("profile") or {}
    return profile.get("contact") or profile
