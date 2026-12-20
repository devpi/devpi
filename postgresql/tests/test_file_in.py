from devpi_postgresql.main import FileIn
from devpi_postgresql.main import SIGNATURE
from io import BytesIO
import pytest


def _make_pgcopy(payloads, ext=b""):
    parts = [SIGNATURE, b"\x00\x00\x00\x00", len(ext).to_bytes(4, "big"), ext]
    for payload in payloads:
        parts.extend(
            [
                (1).to_bytes(2, "big"),
                len(payload).to_bytes(4, "big"),
                payload,
            ]
        )
    parts.append((65535).to_bytes(2, "big"))
    return b"".join(parts)


class _ShortWriteBytesIO(BytesIO):
    def write(self, b):
        return super().write(b[:1])


@pytest.mark.parametrize("ext", [b"", b"ABCD", b"x" * 70000])
@pytest.mark.parametrize("payload", [b"", b"hello world"])
def test_file_in_single_write_and_header_ext(ext, payload):
    stream_bytes = _make_pgcopy([payload], ext=ext)
    out = BytesIO()
    stream = FileIn(out)
    written = stream.write(stream_bytes)
    assert written == len(stream_bytes)
    assert stream.got_data is True
    assert stream._state == "finished"
    assert out.getvalue() == payload


@pytest.mark.parametrize("chunk_size", [1, 3, 7, 13])
@pytest.mark.parametrize("payload", [b"", b"chunked binary payload"])
def test_file_in_chunked_writes(chunk_size, payload):
    stream_bytes = _make_pgcopy([payload], ext=b"EXTDATA")
    out = BytesIO()
    stream = FileIn(out)
    total = 0
    for idx in range(0, len(stream_bytes), chunk_size):
        chunk = memoryview(stream_bytes)[idx : idx + chunk_size]
        total += stream.write(chunk)
    assert total == len(stream_bytes)
    assert stream.got_data is True
    assert stream._state == "finished"
    assert out.getvalue() == payload


def test_file_in_chunked_large_header_ext():
    stream_bytes = _make_pgcopy([b"after-ext"], ext=b"z" * 70000)
    out = BytesIO()
    stream = FileIn(out)
    total = 0
    for idx in range(0, len(stream_bytes), 4096):
        total += stream.write(stream_bytes[idx : idx + 4096])
    assert total == len(stream_bytes)
    assert stream.got_data is True
    assert stream._state == "finished"
    assert out.getvalue() == b"after-ext"


def test_file_in_short_target_writes():
    stream_bytes = _make_pgcopy([b"abcdef"])
    out = _ShortWriteBytesIO()
    stream = FileIn(out)
    assert stream.write(stream_bytes) == len(stream_bytes)
    assert stream._state == "finished"
    assert out.getvalue() == b"abcdef"


def test_file_in_empty_result():
    stream_bytes = _make_pgcopy([])
    out = BytesIO()
    stream = FileIn(out)
    assert stream.write(stream_bytes) == len(stream_bytes)
    assert stream.got_data is False
    assert stream._state == "finished"
    assert out.getvalue() == b""


def test_file_in_rejects_second_tuple_single_and_split():
    stream_bytes = _make_pgcopy([b"hello", b"longer payload"])
    out = BytesIO()
    stream = FileIn(out)
    with pytest.raises(RuntimeError, match="More than one tuple"):
        stream.write(stream_bytes)
    assert out.getvalue() == b"hello"

    header = SIGNATURE + b"\x00\x00\x00\x00\x00\x00\x00\x00"
    tuple1 = (1).to_bytes(2, "big") + (5).to_bytes(4, "big") + b"hello"
    tuple2 = (1).to_bytes(2, "big") + (5).to_bytes(4, "big") + b"world"
    out2 = BytesIO()
    stream2 = FileIn(out2)
    stream2.write(header)
    stream2.write(tuple1)
    with pytest.raises(RuntimeError, match="More than one tuple"):
        stream2.write(tuple2)
    assert out2.getvalue() == b"hello"


def test_file_in_rejects_null_datasize():
    stream_bytes = (
        SIGNATURE
        + b"\x00\x00\x00\x00\x00\x00\x00\x00"
        + (1).to_bytes(2, "big")
        + (-1).to_bytes(4, "big", signed=True)
        + (65535).to_bytes(2, "big")
    )
    out = BytesIO()
    stream = FileIn(out)
    with pytest.raises(RuntimeError, match="Invalid data size -1"):
        stream.write(stream_bytes)


def test_file_in_rejects_trailing_bytes_after_finished():
    stream_bytes = _make_pgcopy([b"ok"])
    out = BytesIO()
    stream = FileIn(out)
    with pytest.raises(RuntimeError, match="Can't read more data"):
        stream.write(stream_bytes + b"extra")

    out2 = BytesIO()
    stream2 = FileIn(out2)
    stream2.write(stream_bytes)
    assert stream2.write(b"") == 0
    with pytest.raises(RuntimeError, match="Can't read more data"):
        stream2.write(b"extra")


def test_file_in_invalid_state_message():
    out = BytesIO()
    stream = FileIn(out)
    stream._set_state("bogus", 1)
    with pytest.raises(RuntimeError, match="Invalid state 'bogus'"):
        stream.write(b"x")
