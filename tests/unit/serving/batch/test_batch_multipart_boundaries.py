"""Multipart upload limits, boundary matching and names must not depend on chunk cuts."""

from unittest.mock import AsyncMock

import pytest

from serving.batch.multipart import MAX_HEADER_BYTES, MultipartError, read_multipart


async def _read(body, chunk_size, on_file_start=None):
    async def stream():
        for start in range(0, len(body), chunk_size):
            yield body[start : start + chunk_size]

    data = bytearray()

    async def collect(chunk):
        data.extend(chunk)

    await read_multipart(
        stream(),
        b"batch-test",
        on_field=AsyncMock(),
        on_file_start=on_file_start or AsyncMock(),
        on_file_data=collect,
        on_file_end=AsyncMock(),
    )
    return bytes(data)


@pytest.mark.parametrize("chunk_size", [1, 7, 31, 1024])
async def test_boundary_prefix_inside_file_is_preserved(chunk_size):
    content = b"first\r\n--batch-test-is-file-content\r\nlast\n"
    body = (
        b'--batch-test\r\nContent-Disposition: form-data; name="file"; filename="input.jsonl"'
        b"\r\n\r\n" + content + b"\r\n--batch-test--\r\n"
    )
    assert await _read(body, chunk_size) == content


@pytest.mark.parametrize("chunk_size", [1, 65536])
async def test_header_size_limit_applies_with_or_without_terminator_in_same_chunk(chunk_size):
    body = (
        b'--batch-test\r\nContent-Disposition: form-data; name="file"; filename="input.jsonl"\r\n'
        b"X-Padding: " + b"x" * MAX_HEADER_BYTES + b"\r\n\r\n{}\n\r\n--batch-test--\r\n"
    )
    with pytest.raises(MultipartError, match="headers are too large"):
        await _read(body, chunk_size)


@pytest.mark.parametrize("chunk_size", [1, 7, 65536])
async def test_headers_exactly_at_limit_accept_a_split_terminator(chunk_size):
    headers = b'Content-Disposition: form-data; name="file"; filename="input.jsonl"\r\nX-Padding: '
    headers += b"x" * (MAX_HEADER_BYTES - len(headers))
    body = b"--batch-test\r\n" + headers + b"\r\n\r\n{}\n\r\n--batch-test--\r\n"
    assert await _read(body, chunk_size) == b"{}\n"


@pytest.mark.parametrize("chunk_size", [1, 7, 65536])
@pytest.mark.parametrize(
    ("sent", "name"),
    [
        # What browsers and SDKs send: UTF-8 bytes, with %22, %0D and %0A escaped.
        ("评测数据 é %22v2%22.jsonl".encode(), '评测数据 é "v2".jsonl'),
        (b"a%0D%0Ab.jsonl", "a\r\nb.jsonl"),
        # Any other percent sign is the name's own.
        (b"100%25 done%2F.jsonl", "100%25 done%2F.jsonl"),
        # Not UTF-8: an older client's latin-1.
        (b"caf\xe9.jsonl", "café.jsonl"),
    ],
)
async def test_a_file_keeps_the_name_it_was_sent_with(chunk_size, sent, name):
    body = (
        b'--batch-test\r\nContent-Disposition: form-data; name="file"; filename="'
        + sent
        + b'"\r\n\r\n{}\n\r\n--batch-test--\r\n'
    )
    started = AsyncMock()

    assert await _read(body, chunk_size, on_file_start=started) == b"{}\n"
    started.assert_awaited_once_with("file", name)
