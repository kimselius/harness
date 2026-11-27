"""Image checks (--vision). Run: .venv/bin/python tests/test_images.py"""

from __future__ import annotations

import base64
import json
import struct
import sys
import tempfile
import zlib
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import common  # noqa: E402
import mock_server  # noqa: E402
from common import check, make_agent, pairing_ok, records  # noqa: E402

import context  # noqa: E402
import images  # noqa: E402
import mcp_client  # noqa: E402
import sessions  # noqa: E402
from session import Session  # noqa: E402


def png(width: int = 4, height: int = 4, noise: int = 0) -> bytes:
    """A valid PNG; `noise` bytes of incompressible data make it big."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    body = chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    body += chunk(b"IDAT", zlib.compress(raw))
    if noise:
        import os
        body += chunk(b"tEXt", b"pad\x00" + os.urandom(noise))
    return b"\x89PNG\r\n\x1a\n" + body + chunk(b"IEND", b"")


def test_sniff() -> None:
    print("type detection")
    check("png", images.sniff(png()) == "image/png")
    check("jpeg", images.sniff(b"\xff\xd8\xff\xe0rest") == "image/jpeg")
    check("gif", images.sniff(b"GIF89a....") == "image/gif")
    check("webp", images.sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp")
    check("text is not an image", images.sniff(b"hello world") is None)
    check("svg stays text", images.sniff(b"<svg xmlns=") is None)


def test_vision_off(tmp: Path, base_url: str) -> None:
    print("vision off")
    agent = make_agent(tmp / "off", base_url)
    (agent.cfg.workspace / "pic.png").write_bytes(png())
    mock_server.set_script([("", [("read_file", {"path": "pic.png"})]), ("done", [])])
    with common.capture():
        agent.run("look at pic.png")
    result = next(m for m in agent.history if m["role"] == "tool")["content"]
    check("clear error, says not to retry",
          result.startswith("ERROR:") and "--vision is off" in result
          and "image/png" in result, result)
    check("nothing attached", not any(isinstance(m.get("content"), list)
                                      for m in agent.history))
    check("prompt does not mention images", "shows you the image"
          not in agent.cfg.system_prompt())


def test_vision_round(tmp: Path, base_url: str) -> None:
    print("vision on: an image in a round of two calls")
    agent = make_agent(tmp / "on", base_url, ["--vision"])
    data = png(8, 8)
    (agent.cfg.workspace / "pic.png").write_bytes(data)
    check("prompt tells the model", "shows you the image" in agent.cfg.system_prompt())
    mock_server.reset()
    mock_server.set_script([
        ("", [("read_file", {"path": "pic.png"}), ("shell", {"command": "echo hi"})]),
        ("a red square", []),
    ])
    with common.capture():
        text = agent.run("what is in pic.png?")
    check("turn finished", text == "a red square", text)
    roles = [m["role"] for m in agent.history]
    check("order: assistant, tool, tool, user(images), assistant",
          roles == ["user", "assistant", "tool", "tool", "user", "assistant"], str(roles))
    check("history pairing valid", pairing_ok(agent.history))
    first = agent.history[2]["content"]
    check("tool result announces it", first.startswith("image attached below: pic.png"),
          first)
    sent = mock_server.REQUESTS[1]["messages"]
    parts = [p for m in sent if isinstance(m.get("content"), list) for p in m["content"]]
    urls = [p["image_url"]["url"] for p in parts if p.get("type") == "image_url"]
    b64 = base64.b64encode(data).decode()
    check("the image went to the model as a data URL",
          urls == [f"data:image/png;base64,{b64}"], str(urls)[:120])
    check("tool results came before the image message",
          [m["role"] for m in sent][-3:] == ["tool", "user", "user"],
          str([m["role"] for m in sent]))
    log = agent.cfg.log_path.read_text()
    check("no base64 in the session log", b64 not in log)
    events = [r for r in records(agent) if r["type"] == "images_attached"]
    check("attachment logged with hash",
          events and events[0]["images"][0]["label"] == "pic.png"
          and len(events[0]["images"][0]["sha256"]) == 64, str(events)[:200])
    check("queue drained", agent.session.attachments == [])

    history, _ = sessions.load_history(agent.cfg.log_path, 6000, 250)
    check("replay keeps the shape", [m["role"] for m in history] == roles,
          str([m["role"] for m in history]))
    check("replay has a placeholder, not the picture",
          history[4]["content"].startswith(images.PREFIX)
          and "not restored" in history[4]["content"], str(history[4]["content"])[:80])
    check("replayed history valid", pairing_ok(history))


def test_limits(tmp: Path, base_url: str) -> None:
    print("size limit")
    agent = make_agent(tmp / "big", base_url, ["--vision"])
    (agent.cfg.workspace / "huge.png").write_bytes(png(noise=images.MAX_IMAGE_BYTES + 10))
    mock_server.set_script([("", [("read_file", {"path": "huge.png"})]), ("ok", [])])
    with common.capture():
        agent.run("read huge.png")
    result = next(m for m in agent.history if m["role"] == "tool")["content"]
    check("refused with a way out", "image limit" in result and "resize" in result, result)
    check("nothing attached", not any(isinstance(m.get("content"), list)
                                      for m in agent.history))


def test_meter_and_compaction(tmp: Path, base_url: str) -> None:
    print("token estimate and compaction with images")
    big = images.Image("shot.png", "image/png", b"\x00" * 600_000)
    message = images.message([big])
    meter = context.TokenMeter([])
    tokens = meter.tokens([message], with_tools=False)
    check("a 600 KB image is not counted as its base64", tokens < 2000, str(tokens))
    check("but it does count", tokens > 500, str(tokens))
    check("transcript shows a placeholder",
          "[image]" in context.render_transcript([message])
          and "base64" not in context.render_transcript([message]))
    check("not mistaken for the task", context.first_task([message]) is None)

    mock_server.set_script([("summary", [])])
    agent = make_agent(tmp / "cmp", base_url, ["--context-tokens", "8000", "--vision"])
    agent.history = [{"role": "user", "content": "describe the shots"}, message]
    agent.history += [{"role": "user", "content": f"m{i} " + "x" * 3000} for i in range(6)]
    with common.capture():
        done = agent.compact(reason="test")
    check("compaction with an image in the head works", done)
    check("the image went into the summary",
          not any(isinstance(m.get("content"), list) for m in agent.history))
    check("task still first", agent.history[0]["content"] == "describe the shots")
    summary_request = mock_server.REQUESTS[-1]["messages"]
    check("summarizer got no base64", "base64" not in json.dumps(summary_request))


def test_log_scrub() -> None:
    print("data URLs in the log")
    from logbook import _clip
    url = "data:image/png;base64," + "A" * 5000
    out = _clip({"messages": [{"content": [{"image_url": {"url": url}}]}]})
    short = out["messages"][0]["content"][0]["image_url"]["url"]
    check("shortened", short.startswith("data:image/png;base64,[") and len(short) < 80, short)


def test_mcp_images(tmp: Path) -> None:
    print("MCP image content")
    data = png()
    b64 = base64.b64encode(data).decode()
    blocks = [SimpleNamespace(type="text", text="here"),
              SimpleNamespace(type="image", mime_type="image/png", data=b64)]
    check("placeholder without vision", "not shown" in mcp_client.render_content(blocks))
    attach = mcp_client.Attacher("srv/tool")
    text = mcp_client.render_content(blocks, attach)
    check("announced with vision", "image attached below: srv/tool" in text, text)
    session = Session(tmp)
    attach.deliver(session)
    check("queued for the agent", len(session.attachments) == 1
          and session.attachments[0].data == data)
    bad = mcp_client.Attacher("srv/tool")
    text = mcp_client.render_content(
        [SimpleNamespace(type="image", mime_type="image/tiff", data=b64)], bad)
    check("unsupported type explained", "cannot be shown" in text and not bad.pending, text)
    cfg_off = SimpleNamespace(vision=False)
    check("no attacher without --vision", mcp_client._attacher(cfg_off, "x") is None)


def main() -> int:
    server, base_url = mock_server.start()
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        test_sniff()
        test_vision_off(tmp, base_url)
        test_vision_round(tmp, base_url)
        test_limits(tmp, base_url)
        test_meter_and_compaction(tmp, base_url)
        test_log_scrub()
        test_mcp_images(tmp)
    server.shutdown()
    return common.report()


if __name__ == "__main__":
    sys.exit(main())
