import base64
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

from telegram_ping_mcp import attachments
from telegram_ping_mcp.attachments import (
    DOWNLOAD_LINK_TTL,
    INLINE_ATTACHMENT_BYTES,
    attachment_content,
    attachment_download_url,
    verified_download_grant,
)


def item(data=b"synthetic content", mime="application/octet-stream"):
    return {
        "attachment_id": "synthetic-handle",
        "message_id": 1,
        "data": data,
        "name": "synthetic.bin",
        "mime_type": mime,
        "size": len(data),
    }


def test_small_binary_uses_standard_blob_resource():
    source = item()
    content = attachment_content(source)
    assert json.loads(content[0].text)["size"] == len(source["data"])
    assert content[1].type == "resource"
    assert base64.b64decode(content[1].resource.blob) == source["data"]


def test_small_image_uses_standard_image_content():
    source = item(b"synthetic image", "image/png")
    content = attachment_content(source)
    assert content[1].type == "image"
    assert base64.b64decode(content[1].data) == source["data"]


def test_metadata_only_attachment_has_authenticated_download_instructions():
    source = item()
    del source["data"]
    source["size"] = 100 * 1024 * 1024
    content = attachment_content(source)
    assert len(content) == 1
    metadata = json.loads(content[0].text)
    assert metadata["download_path"] == "/attachments/synthetic-handle"
    assert "Bearer authorization" in metadata["download_instructions"]
    assert "data" not in metadata


def test_large_file_is_never_base64_encoded_or_previewed(monkeypatch):
    def forbidden_encoding(*_):
        raise AssertionError("Large files must not be base64 encoded.")

    monkeypatch.setattr(base64, "b64encode", forbidden_encoding)
    content = attachment_content(item(b"x" * (INLINE_ATTACHMENT_BYTES + 1), "text/plain"))
    assert len(content) == 1
    assert len(content[0].text) < 1000
    assert json.loads(content[0].text)["size"] == INLINE_ATTACHMENT_BYTES + 1


def test_inline_size_budget_leaves_room_for_json_encoding():
    # A text preview with escaped control characters increases the serialized size too.
    source = item(b"\x00" * INLINE_ATTACHMENT_BYTES, "text/plain")
    blocks = attachment_content(source)
    encoded = json.dumps([block.model_dump(mode="json") for block in blocks]).encode()
    assert base64.b64decode(blocks[-1].resource.blob) == source["data"]
    assert len(encoded) < 8 * 1024 * 1024


def test_temporary_download_link_expires_at_its_deadline(monkeypatch):
    issued = 1_800_000_000
    clock = SimpleNamespace(time=lambda: issued)
    monkeypatch.setattr(attachments, "time", clock)
    key = "synthetic-signing-key"
    grant = "a" * 64
    url = urlsplit(attachment_download_url("https://connector.example", key, "b" * 32, grant))
    clock.time = lambda: issued + DOWNLOAD_LINK_TTL - 1
    assert verified_download_grant(key, url.path, url.query.encode()) == grant
    clock.time = lambda: issued + DOWNLOAD_LINK_TTL
    assert verified_download_grant(key, url.path, url.query.encode()) is None
