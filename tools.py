"""The tool set: shell, read_file, write_file, edit_file.

Each tool is one function plus the schema the model sees, declared together, with
`TOOLS` at the bottom as the single list both exports derive from — so a tool
cannot be registered under one name and advertised under another.

Every tool returns a plain string for the model. Raise ToolError for failures the
model should see and recover from. Tools return the *full* text; truncation happens
in the agent loop so the log can keep the untruncated version.

Two path rules, which the <state> block also states to the model:
- file paths always resolve from the workspace root, never from the shell's cwd
- the shell keeps its own working directory between calls
"""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import images
from config import Config
from session import Session
from util import ToolError, ToolInterrupted, display_path, resolve_in_workspace

MAX_READ_BYTES = 20 * 1024 * 1024
# Least time a shell call gets when --max-seconds is nearly spent.
DEADLINE_FLOOR = 5.0

PATH_ARGUMENT = {
    "type": "string",
    "description": (
        "File path, always relative to the workspace root and never to the "
        "shell's current directory. It may not escape the workspace root."
    ),
}

# Appended to every shell command so the final working directory can be read back
# and carried into the next call, the way a real shell session behaves.
CWD_MARKER = "__harness_cwd_6b1f__:"
# The leading newline matters: without it the marker is glued to the last line of
# output whenever a command does not end with one (`printf` without \n).
# POSIX shell syntax, so it is only appended where /bin/sh runs the command. On
# Windows the command goes to cmd.exe, which would choke on it, so the probe is
# skipped there and the directory simply stays at the workspace root.
POSIX_SHELL = os.name != "nt"
CWD_PROBE = (
    (
        f'\n__harness_rc=$?\nprintf "\\n%s%s\\n" "{CWD_MARKER}" "$(pwd)"\n'
        "exit $__harness_rc\n"
    )
    if POSIX_SHELL
    else ""
)


# -- shared helpers ---------------------------------------------------------
def _require_str(args: dict, key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise ToolError(f"argument {key!r} must be a string")
    return value


def _read_text(path: Path, cfg: Config | None = None, strict: bool = False) -> str:
    """Read a text file for a tool.

    `strict` is for callers that write the text back. Replacing undecodable
    bytes is harmless when the text is only shown, but an edit would save the
    replacement characters over every one of them, far from the edited spot.
    """
    if not path.exists():
        # State the resolved path. The rule that produced it is in the per-request
        # state block, so the model never has to infer it from an error message.
        where = (
            f"{display_path(cfg.workspace, path)} (resolved to {path})" if cfg else path
        )
        raise ToolError(f"no such file: {where}")
    if path.is_dir():
        raise ToolError(f"{path} is a directory, not a file")
    size = path.stat().st_size
    if size > MAX_READ_BYTES:
        raise ToolError(
            f"file is {size} bytes, too large to read (limit {MAX_READ_BYTES})"
        )
    data = path.read_bytes()
    if b"\x00" in data[:8192]:
        raise ToolError(f"{path} looks like a binary file; use shell tools instead")
    if not strict:
        return data.decode("utf-8", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        where = display_path(cfg.workspace, path) if cfg else path
        raise ToolError(
            f"{where} is not valid UTF-8 (byte {exc.start}); edit_file would "
            "corrupt it. Edit it with shell tools (sed, python) instead."
        ) from None


def _write_atomic(path: Path, text: str) -> None:
    """Replace a file's contents so it is never seen half written.

    A kill partway through (timeout, Ctrl-C, docker stop) leaves the old file
    intact instead of a truncated one. The existing mode is kept, so an edited
    script stays executable.
    """
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = None
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        # newline="" writes the text exactly as given, the same as write_text
        # on POSIX; no platform newline translation.
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        if mode is None:
            # mkstemp creates 0600; a new file gets the usual umask-based mode.
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _kill_group(proc: subprocess.Popen) -> None:
    """Kill the command and everything it spawned.

    Process groups are POSIX-only: os.killpg and SIGKILL do not exist on Windows,
    where killing the direct child is the best we can do.
    """
    killpg = getattr(os, "killpg", None)
    getpgid = getattr(os, "getpgid", None)
    sigkill = getattr(signal, "SIGKILL", None)
    if killpg and getpgid and sigkill is not None:
        try:
            killpg(getpgid(proc.pid), sigkill)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


# -- shell ------------------------------------------------------------------
SHELL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "shell",
        "description": (
            "Run a shell command (/bin/sh -c). Returns the exit code, the current "
            "directory, and combined stdout/stderr. Use it for listing, searching, "
            "git, running tests, installing packages, and anything else system "
            "level. The working directory persists between calls: `cd sub` in one "
            "call applies to every later call. It starts at the workspace root "
            "and cannot leave it. Note that read_file, write_file and edit_file "
            "ignore it: their paths are always relative to the workspace root, "
            "the same way every tool result prints them. Commands get no stdin, "
            "so anything interactive fails at once: pass -y / --yes style flags. "
            "A background job (`cmd &`) must redirect its output to a file, or "
            "this call waits for it until the timeout. Every call costs one step "
            "of a limited budget, however long it runs, so to wait for something "
            "block in a single call (`until <check>; do sleep 5; done`) with a "
            "large enough `timeout` rather than checking again over many calls."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Command line to execute.",
                },
                "timeout": {
                    "type": "number",
                    "description": "Optional timeout in seconds for this command.",
                },
            },
            "required": ["command"],
        },
    },
}


def tool_shell(args: dict, cfg: Config, session: Session) -> str:
    command = _require_str(args, "command")
    requested = args.get("timeout")
    timeout = cfg.shell_timeout
    if isinstance(requested, (int, float)) and requested > 0:
        timeout = min(float(requested), cfg.max_shell_timeout)
    # --max-seconds is checked between steps only; without this a long wait
    # started just before the deadline would overrun it by its whole timeout.
    clamped = False
    if session.deadline is not None:
        left = max(DEADLINE_FLOOR, session.deadline - time.monotonic())
        if left < timeout:
            timeout, clamped = left, True

    if not session.cwd.is_dir():
        # The directory was removed underneath us. Fall back to the root *and*
        # record it, so the reported cwd matches where the command really ran.
        session.cwd = session.root
    proc = subprocess.Popen(
        command + CWD_PROBE,
        shell=True,
        cwd=str(session.cwd),
        env=cfg.child_env(),
        # Never the terminal. A command that reads input (a confirmation prompt,
        # `read`, an editor) would otherwise compete with the REPL for keystrokes
        # or hang until the timeout; with no input it fails at once instead.
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        # Own process group, so timeouts and Ctrl-C kill children too. Silently
        # ignored on Windows, where only the direct child can be killed.
        start_new_session=POSIX_SHELL,
    )
    timed_out = False
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_group(proc)
        output, _ = proc.communicate()
    except KeyboardInterrupt:
        # The child has its own process group, so the terminal's Ctrl-C never
        # reached it. Kill it here or it keeps running after the turn is gone.
        _kill_group(proc)
        output, _ = proc.communicate()
        partial, _ = _take_cwd(output or "", session)
        raise ToolInterrupted(partial=partial.rstrip("\n")) from None

    output, notes = _take_cwd(output or "", session)
    if timed_out:
        status = (
            f"timed out after {timeout:.0f}s (killed; --max-seconds deadline)"
            if clamped
            else f"timed out after {timeout:g}s (killed)"
        )
    else:
        status = f"exit code: {proc.returncode}"
    body = output.rstrip("\n") if output.strip() else "(no output)"
    extra = f" ({'; '.join(notes)})" if notes else ""
    return f"{status} · cwd: {session.cwd_label}{extra}\n--- output ---\n{body}"


def _take_cwd(output: str, session: Session) -> tuple[str, list[str]]:
    """Strip the cwd probe from the output and apply it to the session.

    The probe is missing when the command exits early (`exit 1`), was killed, or
    failed to parse. In that case the directory simply does not change.
    """
    notes: list[str] = []
    at = output.rfind(CWD_MARKER)
    if at == -1:
        return output, notes
    head = output[:at]
    if head.endswith("\n"):  # the newline the probe itself printed
        head = head[:-1]
    reported = output[at + len(CWD_MARKER) :].split("\n", 1)[0].strip()
    if reported and not session.set_cwd(Path(reported)):
        notes.append("left the workspace, directory reset to the root")
    return head, notes


# -- read_file --------------------------------------------------------------
READ_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": (
            "Read a UTF-8 text file from the workspace. Output is line numbered. "
            "Use offset/limit to page through large files."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": PATH_ARGUMENT,
                "offset": {
                    "type": "integer",
                    "description": "1-based first line to read (default 1).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of lines to read.",
                },
            },
            "required": ["path"],
        },
    },
}


def _read_image(path: Path, cfg: Config, session: Session) -> str | None:
    """Queue an image file to be shown to the model; None if it is not one."""
    if not path.is_file():
        return None
    with path.open("rb") as handle:
        mime = images.sniff(handle.read(16))
    if mime is None:
        return None
    label = display_path(cfg.workspace, path)
    if not cfg.vision:
        raise ToolError(
            f"{label} is an image ({mime}), and this model is not set up to see "
            "images (--vision is off). Do not retry; use shell tools for what "
            "they can tell you (file, identify, exiftool)."
        )
    image = images.check(label, mime, path.read_bytes())
    session.attachments.append(image)
    return images.attached_note(image)


def tool_read_file(args: dict, cfg: Config, session: Session) -> str:
    path = resolve_in_workspace(cfg.workspace, _require_str(args, "path"))
    shown = _read_image(path, cfg, session)
    if shown is not None:
        return shown
    text = _read_text(path, cfg)
    lines = text.splitlines()

    offset = args.get("offset") or 1
    if not isinstance(offset, int) or offset < 1:
        raise ToolError("offset must be an integer >= 1")
    limit = args.get("limit")
    if limit is not None and (not isinstance(limit, int) or limit < 1):
        raise ToolError("limit must be an integer >= 1")

    if offset > len(lines) and lines:
        raise ToolError(f"offset {offset} is past end of file ({len(lines)} lines)")
    end = len(lines) if limit is None else min(len(lines), offset - 1 + limit)
    window = lines[offset - 1 : end]

    if not window:
        return f"{display_path(cfg.workspace, path)} is empty"
    numbered = "\n".join(f"{offset + i:6d}\t{line}" for i, line in enumerate(window))
    header = (
        f"{display_path(cfg.workspace, path)} (lines {offset}-{end} of {len(lines)})"
    )
    return f"{header}\n{numbered}"


# -- write_file -------------------------------------------------------------
WRITE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "write_file",
        "description": (
            "Create a file or overwrite it completely. Parent directories are "
            "created automatically. For changing part of an existing file, prefer "
            "edit_file."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": PATH_ARGUMENT,
                "content": {
                    "type": "string",
                    "description": "Full file contents to write.",
                },
            },
            "required": ["path", "content"],
        },
    },
}


def tool_write_file(args: dict, cfg: Config, session: Session) -> str:
    path = resolve_in_workspace(cfg.workspace, _require_str(args, "path"))
    content = _require_str(args, "content")
    if path.is_dir():
        raise ToolError(f"{path} is a directory")
    existed = path.exists()
    made = [p for p in path.parents if not p.exists() and cfg.workspace in p.parents]
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(path, content)
    verb = "Overwrote" if existed else "Created"
    note = ""
    if made:
        fresh = ", ".join(sorted(display_path(cfg.workspace, p) for p in made))
        note = f"; new directory created: {fresh}"
    return (
        f"{verb} {display_path(cfg.workspace, path)} "
        f"({len(content)} chars, {len(content.splitlines())} lines){note}"
    )


# -- edit_file --------------------------------------------------------------
EDIT_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "edit_file",
        "description": (
            "Find and replace an exact substring in a file. old_string must occur "
            "exactly once unless replace_all is true; include surrounding context "
            "to make it unique. Whitespace and indentation must match exactly."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": PATH_ARGUMENT,
                "old_string": {
                    "type": "string",
                    "description": "Exact text to find.",
                },
                "new_string": {
                    "type": "string",
                    "description": "Replacement text (empty string deletes).",
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "Replace every occurrence (default false).",
                },
            },
            "required": ["path", "old_string", "new_string"],
        },
    },
}


def tool_edit_file(args: dict, cfg: Config, session: Session) -> str:
    path = resolve_in_workspace(cfg.workspace, _require_str(args, "path"))
    old = _require_str(args, "old_string")
    new = _require_str(args, "new_string")
    replace_all = bool(args.get("replace_all", False))

    if not old:
        raise ToolError("old_string must not be empty; use write_file to create a file")
    if old == new:
        raise ToolError("old_string and new_string are identical; nothing to do")

    text = _read_text(path, cfg, strict=True)
    count = text.count(old)
    if count == 0:
        raise ToolError(
            "old_string not found. It must match the file byte for byte, including "
            "indentation and line breaks. Re-read the file and copy the exact text."
        )
    if count > 1 and not replace_all:
        raise ToolError(
            f"old_string occurs {count} times. Add surrounding context to make it "
            "unique, or pass replace_all=true."
        )

    _write_atomic(path, text.replace(old, new))
    where = f"{count} occurrences" if count > 1 else "1 occurrence"
    return f"Edited {display_path(cfg.workspace, path)} ({where} replaced)"


# -- registry ---------------------------------------------------------------
@dataclass(frozen=True)
class Tool:
    schema: dict[str, Any]
    run: Callable[[dict, Config, Session], str]

    @property
    def name(self) -> str:
        return self.schema["function"]["name"]


# The one place a tool is declared. Both exports below derive from it, so the
# advertised name and the dispatched name cannot drift apart.
TOOLS: list[Tool] = [
    Tool(SHELL_SCHEMA, tool_shell),
    Tool(READ_SCHEMA, tool_read_file),
    Tool(WRITE_SCHEMA, tool_write_file),
    Tool(EDIT_SCHEMA, tool_edit_file),
]

TOOL_SCHEMAS: list[dict[str, Any]] = [tool.schema for tool in TOOLS]
REGISTRY: dict[str, Callable[[dict, Config, Session], str]] = {
    tool.name: tool.run for tool in TOOLS
}


def execute(name: str, args: dict, cfg: Config, session: Session) -> str:
    fn = REGISTRY.get(name)
    if fn is None:
        raise ToolError(f"unknown tool {name!r}; available: {', '.join(REGISTRY)}")
    if not isinstance(args, dict):
        raise ToolError("tool arguments must be a JSON object")
    return fn(args, cfg, session)
