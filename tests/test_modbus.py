from sonnenwerk.modbus import decode, encode_u32


def test_decode_nan_and_sign():
    assert decode([0x8000, 0x0000], "S32") is None
    assert decode([0xFFFF, 0xFFFF], "U32") is None
    assert decode([0xFFFF, 0xFFFE], "S32") == -2
    assert decode([0x0001, 0x0000], "U32") == 65536
    assert decode([0, 0, 0x0001, 0x0002], "U64") == 65538
    assert decode([0xFFFF] * 4, "U64") is None


def test_encode_u32():
    assert encode_u32(16000) == [0, 16000]
    assert encode_u32(70000) == [1, 4464]
