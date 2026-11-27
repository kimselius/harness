"""Images shown to a vision-capable model (--vision).

A tool cannot return an image: OpenAI-style APIs accept image parts only in user
messages, never in tool results. So a tool that produces one (read_file on a
PNG, an MCP tool returning image content) returns a line of text saying the
image follows, and queues the image on the Session. After every tool result of
the round is in the history, the agent appends one user message carrying them.

The base64 never reaches the session log: the log scrubber shortens data URLs,
and the agent logs path, type, size and hash instead. A resumed session gets a
text placeholder where the image was.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from typing import Any

from util import ToolError

# Larger images are refused rather than resized: resizing needs Pillow, and a
# shell tool can do it in one command when the model is told to.
MAX_IMAGE_BYTES = 5 * 1024 * 1024
# What an image costs in the token estimate, in characters. Counting the base64
# would put a 500 KB screenshot at ~170k tokens and set off compaction at once;
# real vision encoders charge a few hundred to ~1.5k tokens per image.
IMAGE_CHARS = 3000
PREFIX = "[harness] images"

_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)
SUPPORTED = {"image/png", "image/jpeg", "image/gif", "image/webp"}


def sniff(data: bytes) -> str | None:
    """The image type from its first bytes, or None if not one we can send."""
    for magic, mime in _MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def size_label(count: int) -> str:
    return f"{count / 1024:.0f} KB" if count >= 1024 else f"{count} B"


@dataclass
class Image:
    label: str  # where it came from: a workspace path, or server/tool
    mime: str
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    def describe(self) -> str:
        return f"{self.label} ({self.mime}, {size_label(len(self.data))})"

    def part(self) -> dict[str, Any]:
        encoded = base64.b64encode(self.data).decode("ascii")
        return {"type": "image_url", "image_url": {"url": f"data:{self.mime};base64,{encoded}"}}


def check(label: str, mime: str, data: bytes) -> Image:
    """Validate an image for attaching. ToolError says what to do instead."""
    if mime not in SUPPORTED:
        raise ToolError(
            f"{label} is {mime}, which cannot be shown; supported: PNG, JPEG, GIF, WebP"
        )
    if len(data) > MAX_IMAGE_BYTES:
        raise ToolError(
            f"{label} is {size_label(len(data))}, over the "
            f"{size_label(MAX_IMAGE_BYTES)} image limit. Make a smaller copy with a "
            "shell tool (e.g. `convert in.png -resize 1600x1600 out.png`, or "
            "`sips -Z 1600`) and read that."
        )
    return Image(label, mime, data)


def attached_note(image: Image) -> str:
    """The tool result text for an image that will follow."""
    return f"image attached below: {image.describe()}"


def message(images: list[Image]) -> dict[str, Any]:
    """One user message carrying every image of a tool round."""
    names = ", ".join(image.describe() for image in images)
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": f"{PREFIX} from this round's tool calls: {names}"},
            *(image.part() for image in images),
        ],
    }


def placeholder(records: list[dict[str, Any]]) -> str:
    """What a resumed session gets where images were attached."""
    names = ", ".join(
        f"{r.get('label')} ({r.get('mime')}, {size_label(r.get('bytes') or 0)})"
        for r in records
    )
    return f"{PREFIX} were attached here and are not restored after a resume: {names}"


def text_of(content: Any) -> str:
    """Message content as text: list content joined, images as placeholders."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            parts.append(part.get("text") or "")
        elif part.get("type") == "image_url":
            parts.append("[image]")
    return "\n".join(parts)


def count(content: Any) -> int:
    """Image parts in a message's content."""
    if not isinstance(content, list):
        return 0
    return sum(1 for p in content if isinstance(p, dict) and p.get("type") == "image_url")
