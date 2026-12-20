"""Return actual attachment content through standard MCP content blocks."""

import base64
import hmac
import json
import re
import time
from typing import Any
from urllib.parse import quote

from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent, TextContent

AttachmentContent = TextContent | ImageContent | EmbeddedResource
# Keep the Base64 payload below 7 MiB, leaving room for MCP JSON/SSE envelopes.
INLINE_ATTACHMENT_BYTES = 5 * 1024 * 1024
DOWNLOAD_LINK_TTL = 300
_DOWNLOAD_PATH = re.compile(r"/attachments/[A-Za-z0-9_-]{32}")
_DOWNLOAD_QUERY = re.compile(rb"download=([a-f0-9]{64})\.([0-9]{1,12})\.([a-f0-9]{64})")


def _sign_download(key: str, path: str, grant: str, expires: str) -> str:
    payload = f"telegram-attachment-url:v1\n{path}\n{grant}\n{expires}".encode("ascii")
    return hmac.digest(key.encode(), payload, "sha256").hex()


def attachment_download_url(issuer: str, key: str, attachment_id: str, grant: str) -> str:
    path = f"/attachments/{attachment_id}"
    expires = str(int(time.time()) + DOWNLOAD_LINK_TTL)
    signature = _sign_download(key, path, grant, expires)
    return f"{issuer}{path}?download={grant}.{expires}.{signature}"


def verified_download_grant(key: str, path: str, query: bytes) -> str | None:
    """Validate the single-file capability before consulting the OAuth grant store."""
    if _DOWNLOAD_PATH.fullmatch(path) is None:
        return None
    match = _DOWNLOAD_QUERY.fullmatch(query)
    if match is None:
        return None
    grant, expires, signature = (field.decode("ascii") for field in match.groups())
    if not 0 < int(expires) - int(time.time()) <= DOWNLOAD_LINK_TTL:
        return None
    if hmac.compare_digest(signature, _sign_download(key, path, grant, expires)):
        return grant
    return None


def attachment_content(
    item: dict[str, Any], *, download_url: str | None = None
) -> list[AttachmentContent]:
    data = item.get("data")
    metadata = {key: value for key, value in item.items() if key != "data"}
    if data is None or len(data) > INLINE_ATTACHMENT_BYTES:
        metadata["download_path"] = f"/attachments/{item['attachment_id']}"
        metadata["download_instructions"] = (
            "Download this path from the MCP server using the same Bearer authorization. "
            "Large files are returned through authenticated HTTP rather than inline MCP content."
        )
        if download_url is not None:
            metadata.update(
                download_url=download_url,
                download_url_expires_in_seconds=DOWNLOAD_LINK_TTL,
                download_instructions=(
                    "Download the original file from download_url over HTTPS if you need to "
                    "analyze its contents. You can also present this as a clickable download link. "
                    "It expires in five minutes and needs no additional authorization header. "
                    "Call get_attachment again for a fresh link."
                ),
            )
        return [TextContent(type="text", text=json.dumps(metadata, ensure_ascii=False))]
    mime = item["mime_type"]
    content: list[AttachmentContent] = [
        TextContent(type="text", text=json.dumps(metadata, ensure_ascii=False))
    ]
    if mime.startswith("text/") or mime in {"application/json", "application/xml"}:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
        else:
            # Do not flood model context when someone uploads a large text file.
            maximum = 60000
            suffix = (
                "\n[Text preview truncated; original bytes follow.]" if len(text) > maximum else ""
            )
            content.append(TextContent(type="text", text=text[:maximum] + suffix))
    encoded = base64.b64encode(data).decode("ascii")
    if mime in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
        content.append(ImageContent(type="image", data=encoded, mimeType=mime))
    else:
        uri = f"telegram-attachment://{item['attachment_id']}/{quote(item['name'], safe='')}"
        content.append(
            EmbeddedResource(
                type="resource",
                resource=BlobResourceContents(
                    uri=uri,
                    mimeType=mime,
                    blob=encoded,
                ),
            )
        )
    return content
