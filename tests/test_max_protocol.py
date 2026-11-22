import lz4.block
import msgpack
import pytest

from app.max_protocol import decode_frame, encode_frame


def test_known_header_and_bodyless_heartbeat():
    frame = bytes.fromhex("0a01 abcd 0001 00000000")
    assert encode_frame(1, 0xABCD, 1, {}) == frame
    assert decode_frame(frame) == {"cmd": 1, "seq": 0xABCD, "opcode": 1, "payload": {}}


def test_round_trip_lz4_and_preserve_large_chat_ids():
    payload = {"chatId": -78_387_493_838_230, "message": {"text": "test content " * 100}}
    packet = encode_frame(0, 7, 64, payload)
    assert packet[6] > 0
    assert decode_frame(packet) == {"cmd": 0, "seq": 7, "opcode": 64, "payload": payload}


def test_decode_server_extensions_and_numeric_map_keys():
    message_id = 116_765_779_164_748_382
    body = msgpack.packb({
        "chatId": 0,
        "message": {"id": msgpack.ExtType(1, msgpack.packb(message_id))},
        "participants": {42: True},
    }, use_bin_type=True)
    frame = bytes.fromhex("0a00 0003 0080 00") + len(body).to_bytes(3, "big") + body
    payload = decode_frame(frame)["payload"]
    assert payload == {"chatId": 0, "message": {"id": message_id}, "participants": {"42": True}}


def test_decode_compressed_server_frame():
    body = msgpack.packb({"text": "compressed test payload"})
    compressed = lz4.block.compress(body, store_size=False)
    frame = bytes.fromhex("0a01 0000 0006 01") + len(compressed).to_bytes(3, "big") + compressed
    assert decode_frame(frame)["payload"] == {"text": "compressed test payload"}


@pytest.mark.parametrize("frame", [
    b"short",
    bytes.fromhex("0b00 0000 0000 00000000"),
    bytes.fromhex("0a00 0000 0000 00000001"),
    bytes.fromhex("0a00 0000 0000 ff000001 00"),
    bytes.fromhex("0a00 0000 0000 00000001 c0"),
])
def test_reject_invalid_frames(frame):
    with pytest.raises(ValueError):
        decode_frame(frame)
