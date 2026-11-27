"""Context accounting and history compaction.

Token counts are estimated from characters and then self-calibrated against the
`prompt_tokens` the server reports, so the estimate converges on the real
tokenizer within a couple of requests instead of relying on a fixed guess.
"""

from __future__ import annotations

import json
from typing import Any

import images

# Starting guess, replaced by measured values once usage comes back.
DEFAULT_CHARS_PER_TOKEN = 3.6
MIN_CHARS_PER_TOKEN = 1.5
MAX_CHARS_PER_TOKEN = 8.0

# Per-message cap when rendering old tool output into the summary request.
RENDER_TOOL_CHARS = 800

SUMMARY_SYSTEM = """\
You are writing a progress record so an agent can carry on exactly where it left
off, with the earlier transcript gone.

The user's original request is preserved separately, word for word, and the agent
will see it. So do not restate the goal, do not rewrite the instructions, and never
phrase anything as a new instruction — you are describing the past, not assigning
work. An agent reading your note must not conclude that it should start over.

Write a dense record, no preamble, no pleasantries. Cover, in this order and only
where applicable:

1. Progress. If the work has discrete parts — a list, a queue, numbered steps,
   files to process — say exactly which are finished and which are not, by their
   own names or numbers, and where the sequence stopped. Be specific: "items 1-14
   of 19 done, item 15 (foo.csv) in progress, 16-19 untouched", never "most items
   are done". This is the single most important thing in the note.
2. Files created or modified, with their exact paths and current state.
3. Commands that were run and what they returned, where the outcome still matters.
4. Facts discovered that would be expensive to rediscover: versions, paths, config
   values, error messages, where credentials live.
5. What is still open: the immediate next action, and anything known to be broken
   or already tried and failed, so it is not attempted again.

Preserve exact paths, names, flags and numbers. Drop conversational filler and
superseded intermediate attempts. Prefer short lines over prose.
"""

SUMMARY_HEADER = "[harness] Record of earlier work in this session."

# Spelled out in the message itself rather than left to the model's judgement: a
# summary sitting in the user role reads like a fresh request, and an agent that
# reads it that way starts the whole task again.
SUMMARY_GUIDANCE = (
    "This is history written by the harness, not a new request. Do not start the "
    "task over, and do not redo anything recorded below as already done — carry on "
    "from what is still open."
)

# Used when the summary call itself fails: better to drop the old messages with a
# marker than to overflow the window.
SUMMARY_FALLBACK = (
    "(summary unavailable: earlier messages were dropped to stay within the "
    "context window; ask the user if you need details)"
)

# Harness-authored messages. They live here because session replay has to be able
# to reinsert them without importing the agent loop.
INTERRUPT_NOTE = (
    "[harness] The user interrupted you. Whatever you were doing was stopped, and "
    "any command still running was killed. Do not resume it. Wait for new "
    "instructions."
)


def step_limit_note(max_steps: int) -> str:
    return (
        f"[harness] Step limit ({max_steps}) reached. Stop calling tools and "
        "summarize what you did and what is left."
    )


def deadline_note(seconds: float) -> str:
    return (
        f"[harness] Time limit ({seconds:g}s) reached. The turn was stopped. "
        "Nothing is still running."
    )


RESUME_NOTE = (
    "[harness] This session was resumed in a new process. Everything above is "
    "earlier history, so do not assume a command you ran before is still running."
)


def _message_chars(message: dict[str, Any]) -> int:
    """Serialized size, with each image at a fixed cost instead of its base64."""
    content = message.get("content")
    pictures = images.count(content)
    if not pictures:
        return len(json.dumps(message, default=str))
    rest = [p for p in content if not (isinstance(p, dict) and p.get("type") == "image_url")]
    return len(json.dumps({**message, "content": rest}, default=str)) + pictures * images.IMAGE_CHARS


class TokenMeter:
    """Character-based token estimator, calibrated from server usage reports."""

    def __init__(self, tools: list[dict] | None = None) -> None:
        self.chars_per_token = DEFAULT_CHARS_PER_TOKEN
        self.tools_chars = 0
        self.set_tools(tools)
        self.samples = 0
        self.last_prompt_tokens: int | None = None

    def set_tools(self, tools: list[dict] | None) -> None:
        """The tool schemas sent with every request. Calibration is kept."""
        self.tools_chars = len(json.dumps(tools or [], default=str))

    @staticmethod
    def chars(messages: list[dict[str, Any]]) -> int:
        return sum(_message_chars(m) for m in messages)

    def request_chars(self, messages: list[dict[str, Any]]) -> int:
        """Characters actually put on the wire: messages plus tool schemas."""
        return self.chars(messages) + self.tools_chars

    def tokens(self, messages: list[dict[str, Any]], with_tools: bool = True) -> int:
        chars = self.chars(messages) + (self.tools_chars if with_tools else 0)
        return int(chars / self.chars_per_token)

    def calibrate(self, request_chars: int, prompt_tokens: int | None) -> None:
        if not prompt_tokens or prompt_tokens < 50 or request_chars <= 0:
            return
        self.last_prompt_tokens = prompt_tokens
        observed = max(
            MIN_CHARS_PER_TOKEN, min(MAX_CHARS_PER_TOKEN, request_chars / prompt_tokens)
        )
        if self.samples == 0:
            self.chars_per_token = observed
        else:
            self.chars_per_token = 0.6 * self.chars_per_token + 0.4 * observed
        self.samples += 1


def split_point(
    history: list[dict[str, Any]], meter: TokenMeter, keep_tokens: int
) -> int:
    """Index where the verbatim tail starts.

    Walks back from the end until `keep_tokens` is reached, then moves forward to
    the next safe boundary. The tail may not begin with a `tool` message: its
    parent assistant message carries the matching tool_call and would be gone.
    """
    if not history:
        return 0
    budget = 0
    start = len(history)
    for i in range(len(history) - 1, -1, -1):
        budget += meter.tokens([history[i]], with_tools=False)
        if budget > keep_tokens:
            break
        start = i
    # Prefer moving forward (summarize more), which pushes stray tool results into
    # the head alongside the assistant message that called them.
    while start < len(history) and history[start].get("role") == "tool":
        start += 1
    # Never summarize away everything.
    start = min(start, len(history) - 1)
    # If that landed on a tool result, pull its parent assistant into the tail too.
    while start > 0 and history[start].get("role") == "tool":
        start -= 1
    return start


def render_transcript(
    messages: list[dict[str, Any]], tool_chars: int = RENDER_TOOL_CHARS
) -> str:
    """Flatten messages into text for the summarizer, capping old tool output."""
    lines: list[str] = []
    for message in messages:
        role = message.get("role", "?")
        content = images.text_of(message.get("content")).strip()
        if role == "tool":
            body = content[:tool_chars]
            if len(content) > tool_chars:
                body += f"\n...[{len(content) - tool_chars} chars omitted]"
            lines.append(f"TOOL RESULT: {body}")
            continue
        if content:
            lines.append(f"{role.upper()}: {content}")
        for call in message.get("tool_calls") or []:
            fn = call.get("function", {})
            args = fn.get("arguments", "")
            if len(args) > tool_chars:
                args = args[:tool_chars] + f"...[{len(args) - tool_chars} chars omitted]"
            lines.append(f"ASSISTANT TOOL CALL {fn.get('name', '?')}: {args}")
    return "\n".join(lines)


def summary_message(text: str) -> dict[str, Any]:
    """The replacement message that stands in for everything summarized."""
    return {
        "role": "user",
        "content": f"{SUMMARY_HEADER}\n{SUMMARY_GUIDANCE}\n\n{text.strip()}",
    }


# Messages the harness wrote itself. They are context, never the user's request.
HARNESS_PREFIXES = ("[harness]", "<state>", SUMMARY_HEADER)


PINNED_FILE_PREFIX = "[harness] pinned file"


def pinned_file_message(label: str, text: str) -> str:
    """The --pin file as re-shown to the model. Starts with a harness prefix, so
    first_task never mistakes it for the user's request."""
    return (
        f"{PINNED_FILE_PREFIX} {label} (your notes, shown again because older "
        f"history was compacted):\n{text}"
    )


def first_task(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The user's own opening request, if there is one in `messages`.

    Compaction keeps this verbatim. Summarizing it away was losing the
    authoritative statement of the job — the only copy of "all 19 items, in
    order" — leaving the agent to re-derive the task from a paraphrase, which is
    how a half-finished run turns into a different run.
    """
    for message in messages:
        if message.get("role") != "user":
            continue
        content = message.get("content") or ""
        if not isinstance(content, str):  # images the harness attached
            continue
        if content.startswith(HARNESS_PREFIXES) or not content.strip():
            continue
        return message
    return None
