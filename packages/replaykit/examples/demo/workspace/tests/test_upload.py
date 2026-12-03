import io

from src.upload import upload


def test_upload_empty_file_returns_empty_bytes():
    assert upload(io.BytesIO(b"")) == b""


def test_upload_returns_content():
    assert upload(io.BytesIO(b"hello")) == b"hello"
