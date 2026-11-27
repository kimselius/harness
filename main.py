#!/usr/bin/env python3
"""Entry point: interactive prompt (or -p for one shot)."""

from __future__ import annotations

import atexit
import json
import os
import signal
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import context
import images
import markdown
import sessions
import steer
import ui
from agent import (
    ERROR,
    INTERRUPTED,
    MAX_STEPS,
    OK,
    TIMEOUT,
    TRUNCATED,
    Agent,
    Outcome,
)
from config import (
    Config,
    anchor,
    build_parser,
    config_from_args,
    load_dotenv,
    normalize_effort,
)
from logbook import Logbook
from toolset import ToolSet

# Which signal ended the run, if any, so the exit code can say which.
_SIGNAL: int | None = None

# Exit codes a calling script can branch on. 2 belongs to argparse.
EXIT_CODES = {OK: 0, ERROR: 1, MAX_STEPS: 3, TIMEOUT: 4, TRUNCATED: 5}
EXIT_SIGINT = 130
EXIT_SIGTERM = 143


def _on_terminate(signum: int, frame: object) -> None:
    """Turn SIGTERM into the interrupt path the harness already handles well.

    `docker stop` and `timeout` both send SIGTERM, and PID 1 ignores it by
    default — so without this a container waits out the ten second grace period
    and is then killed mid-write, leaving no session_end record and orphaning the
    shell tool's children (they run in their own process group on purpose).
    """
    global _SIGNAL
    _SIGNAL = signum
    raise KeyboardInterrupt


def install_signal_handlers() -> None:
    if hasattr(signal, "SIGTERM"):
        try:
            signal.signal(signal.SIGTERM, _on_terminate)
        except (OSError, ValueError):
            pass  # not the main thread, or a platform that refuses


def exit_code(outcome: Outcome) -> int:
    if outcome.status == INTERRUPTED:
        terminated = _SIGNAL is not None and _SIGNAL == getattr(
            signal, "SIGTERM", None
        )
        return EXIT_SIGTERM if terminated else EXIT_SIGINT
    return EXIT_CODES.get(outcome.status, 1)


def end_stats(agent: Agent) -> dict:
    """Token totals plus how hard the run pushed the context window.

    A driver deciding whether a task should have been split needs the last
    three: how often history was compacted, and the largest prompt against the
    window it had to fit in.
    """
    return {
        **agent.session.totals(),
        "compactions": agent.compactions,
        "peak_context_tokens": agent.peak_context(),
        "context_tokens": agent.cfg.context_tokens,
    }


def write_result(cfg: Config, agent: Agent, code: int) -> None:
    """Record how the run ended, for a script that should not parse stdout.

    Written atomically so a driver polling the file never sees half of it, and
    scrubbed like the session log, because it is an artifact that leaves the
    container.
    """
    if not cfg.result_file:
        return
    outcome = agent.outcome
    payload = {
        "status": outcome.status,
        "exit_code": code,
        "text": outcome.text,
        "steps": outcome.steps,
        "tool_calls": outcome.tool_calls,
        "error": outcome.error,
        "session": agent.log.session_id,
        "label": cfg.label,
        **end_stats(agent),
    }
    body = json.dumps(
        cfg.redactor().scrub_log(payload), ensure_ascii=False, indent=2, default=str
    )
    path = cfg.result_file
    temp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(body + "\n", encoding="utf-8")
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        temp.replace(path)
    except OSError as exc:
        ui.error(f"! could not write --result-file {path}: {exc.strerror}")


def history_file(cfg: Config) -> Path:
    """REPL history, kept beside the session logs rather than in $HOME.

    The log directory is writable by definition, so this still works when the
    source tree is mounted read-only.
    """
    return cfg.log_path.parent / ".harness_history"

# --- terminal input --------------------------------------------------------
def setup_readline(path: Path) -> None:
    try:
        import readline
    except ImportError:
        return
    # Zero-width prompt markers, but only if this editor understands them.
    ui.enable_readline_prompts(readline)
    try:
        readline.read_history_file(path)
    except OSError:
        pass
    readline.set_history_length(2000)
    atexit.register(lambda: _save_history(readline, path))


def _save_history(readline, path: Path) -> None:
    try:
        readline.write_history_file(path)
    except OSError:
        pass


# Terminals send a paste as one burst, so anything still buffered when input()
# returns is the rest of that paste rather than a new message.
PASTE_SETTLE = 0.05
BRACKET_START = "\x1b[200~"
BRACKET_END = "\x1b[201~"


def drain_buffered(fd: int, settle: float = PASTE_SETTLE) -> str:
    """Read input that is already waiting on fd. Empty string if there is none."""
    return steer.read_pending(fd, settle)


def clean_paste(text: str) -> str:
    """Normalise a pasted burst: no bracket markers, LF line endings."""
    for marker in (BRACKET_START, BRACKET_END):
        text = text.replace(marker, "")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def assemble_paste(first: str, rest: str) -> str:
    """Join the line input() consumed with the rest of the burst.

    Any trailing newline is kept: whether the paste ended on a line boundary
    decides where text typed afterwards goes.
    """
    return clean_paste(f"{first}\n{rest}")


def trim_blank_tail(text: str) -> str:
    """Drop the trailing blank lines a paste almost always carries."""
    lines = text.split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


# How much of a held paste to show back. The terminal has already echoed the raw
# text as it arrived, so this is a confirmation of what was captured rather than
# the only chance to read it — a few lines at each end is enough to recognise.
PREVIEW_HEAD = 5
PREVIEW_TAIL = 2


def show_paste(text: str) -> None:
    """Report what is held and waiting, so Enter is an informed keystroke."""
    lines = text.split("\n")
    ui.info(
        f"⏎ {len(lines)} lines pasted, {len(text)} chars — "
        "Enter to send, keep typing to add, Ctrl-C to discard:"
    )
    if len(lines) > PREVIEW_HEAD + PREVIEW_TAIL + 1:
        hidden = len(lines) - PREVIEW_HEAD - PREVIEW_TAIL
        lines = [
            *lines[:PREVIEW_HEAD],
            f"… {hidden} more lines …",
            *lines[-PREVIEW_TAIL:],
        ]
    for line in lines:
        ui.info(f"  │ {ui.one_line(line)}")


def hold_paste(text: str, prompt: str = "… ") -> str:
    """Show a pasted block and wait for Enter rather than sending it.

    A terminal delivers a paste as one burst, and `input()` returns at the first
    newline — so the remaining lines arrive unechoed and the harness used to send
    them straight to the model. That fired off a message the user had neither
    finished composing nor seen. Bracketed paste would let the line editor hold
    it instead, but libedit (every macOS Python) does not implement it, so the
    confirmation lives here, where it works the same everywhere.
    """
    show_paste(trim_blank_tail(text))
    while True:
        try:
            typed = input(ui.input_prompt(ui.dim(prompt)))
        except EOFError:
            break
        except KeyboardInterrupt:
            ui.info("(paste discarded)")
            return ""
        extra = clean_paste(drain_buffered(sys.stdin.fileno()))
        if not typed and not extra.strip():
            break  # a bare Enter sends it
        if typed:
            # No separator: if the paste ended mid-line this continues that line,
            # and if it ended on a newline this starts the next one.
            text += typed + "\n"
        if extra.strip():
            text += extra
            show_paste(trim_blank_tail(text))
    return trim_blank_tail(text)


def read_message(prompt: str) -> str:
    """One message from the user, pasted multi-line text included."""
    first = input(prompt)
    if first.strip() == "<<<" or not sys.stdin.isatty():
        return first
    rest = drain_buffered(sys.stdin.fileno())
    if not rest.strip():
        return first
    return hold_paste(assemble_paste(first, rest))


def read_multiline() -> str:
    ui.info("multi-line mode: finish with a line containing only >>>")
    lines: list[str] = []
    while True:
        try:
            line = input("… ")
        except EOFError:
            break
        if line.strip() == ">>>":
            break
        lines.append(line)
    return "\n".join(lines)



# --- commands --------------------------------------------------------------
# One table per command: help text, handler and argument completions together.
# Adding a command means adding one entry here and nothing else.


@dataclass(frozen=True)
class Command:
    name: str
    args: str  # argument hint shown in /help
    help: str
    run: Callable[[Agent, str], object]  # return False to leave the REPL
    complete: Callable[[Agent], list[str]] | None = None
    aliases: tuple[str, ...] = ()


THINK_LEVELS = ["minimal", "low", "medium", "high", "off"]


def cmd_help(agent: Agent, rest: str) -> None:
    print(HELP, end="")


def cmd_tools(agent: Agent, rest: str) -> None:
    groups = agent.tools.groups()
    for source, entries in groups.items():
        if len(groups) > 1:
            cost = ToolSet.schema_chars(entries)
            ui.info(f"{source} · {len(entries)} tools · {cost} chars per request")
        for entry in entries:
            props = entry.schema["function"].get("parameters", {}).get("properties", {})
            print(f"  {ui.bold(entry.name):<24} {ui.dim(', '.join(props))}")


def cmd_model(agent: Agent, rest: str) -> None:
    cfg = agent.cfg
    if rest.strip():
        cfg.model = rest.strip()
        agent.model_changed()  # a new tokenizer invalidates the calibration
        agent.log.event("model_changed", model=cfg.model)
    ui.info(f"model: {cfg.model}  base_url: {cfg.base_url or 'api.openai.com'}")


def cmd_prompt(agent: Agent, rest: str) -> None:
    ui.info(f"source: {agent.cfg.prompt_source}")
    print(agent.cfg.system_prompt(agent.tools.names(), agent.tools.notes))


def cmd_history(agent: Agent, rest: str) -> None:
    ui.info(f"{len(agent.history)} messages in context")
    if not agent.history:
        return
    argument = rest.strip().lower()
    if argument in ("all", "full"):
        print_transcript(agent, limit=None)
    elif argument.isdigit():
        print_transcript(agent, limit=max(1, int(argument)))
    else:
        print_transcript(agent)


def cmd_cwd(agent: Agent, rest: str) -> None:
    cfg, session = agent.cfg, agent.session
    if rest.strip():
        target = (session.root / rest.strip()).resolve()
        if not target.is_dir():
            ui.warn(f"no such directory: {rest.strip()}")
        else:
            if not session.set_cwd(target):
                ui.warn("outside the workspace, reset to the root")
            agent.log.event("cwd_set", cwd=str(session.cwd))
    ui.info(f"{session.cwd}  (workspace root: {cfg.workspace})")


def complete_cwd(agent: Agent) -> list[str]:
    root = agent.session.root
    return sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_dir() and not path.name.startswith(".")
    )[:200]


def cmd_context(agent: Agent, rest: str) -> None:
    cfg = agent.cfg
    used = agent.used_tokens()
    measured = agent.meter.last_prompt_tokens
    ui.info(
        f"~{used} / {cfg.context_tokens} tokens "
        f"({100 * used / cfg.context_tokens:.0f}%) · "
        f"{len(agent.history)} messages · {agent.compactions} compactions"
    )
    ui.info(
        f"compact at {cfg.compact_threshold if cfg.compact else 'disabled'} · "
        f"keep {cfg.compact_keep_tokens} · "
        f"{agent.meter.chars_per_token:.2f} chars/token"
        + (
            f" (calibrated, last prompt {measured} tokens)"
            if measured
            else " (estimate)"
        )
    )
    ui.info(
        "summaries: "
        + (
            f"{cfg.summary_model} (--summary-model)"
            if cfg.summary_model
            else f"{cfg.model}, the same model (--summary-model to change)"
        )
    )
    ui.info(f"session total: {agent.session.totals_line()}")


def cmd_compact(agent: Agent, rest: str) -> None:
    if not agent.compact(reason="manual"):
        ui.info("nothing to compact yet")


def cmd_think(agent: Agent, rest: str) -> None:
    cfg = agent.cfg
    if rest.strip():
        cfg.reasoning_effort = normalize_effort(rest)
        agent.log.event("reasoning_effort_changed", value=cfg.reasoning_effort)
        agent.llm.supports_effort = True  # a new value gets a fresh chance
    ui.info(
        f"reasoning_effort: {cfg.reasoning_effort or 'off (model default)'}"
        + ("" if rest.strip() else "   (/think high, /think off)")
    )


def cmd_limits(agent: Agent, rest: str) -> None:
    cfg = agent.cfg
    ui.info(
        f"output: {cfg.max_output_chars} chars / {cfg.max_output_lines} lines · "
        f"shell timeout: {cfg.shell_timeout:g}s (max {cfg.max_shell_timeout:g}s) · "
        f"max steps: {cfg.max_steps} · "
        f"max seconds: {f'{cfg.max_seconds:g}' if cfg.max_seconds else 'unlimited'}"
    )
    ui.info(
        f"reasoning_effort: {cfg.reasoning_effort or 'off (model default)'} · "
        f"show thinking: {'yes' if cfg.show_thinking else 'no'}"
        + (f" · extra body: {cfg.extra_body}" if cfg.extra_body else "")
    )


def cmd_reset(agent: Agent, rest: str) -> None:
    agent.reset()
    ui.info("history cleared")


def cmd_log(agent: Agent, rest: str) -> None:
    ui.info(f"{agent.cfg.log_path}  (session {agent.log.session_id})")


def cmd_sessions(agent: Agent, rest: str) -> None:
    list_sessions(agent.cfg.log_path.parent)


def cmd_resume(agent: Agent, rest: str) -> None:
    cfg = agent.cfg
    if not rest.strip():
        ui.warn("usage: /resume <session-id|last>")
        return
    try:
        path = sessions.resolve(
            cfg.log_path.parent, rest.strip(), exclude=cfg.log_path
        )
    except sessions.SessionError as exc:
        ui.warn(str(exc))
        return
    if path == cfg.log_path:
        ui.info("already in that session")
        return
    agent.attach_log(Logbook(path, scrub=cfg.scrub_log))
    cfg.log_path = path
    agent.log.session_start(cfg, resumed=True)
    report_resume(agent, restore(agent))


def complete_resume(agent: Agent) -> list[str]:
    return ["last"] + [
        path.stem
        for path in sessions.session_files(
            agent.cfg.log_path.parent, exclude=agent.cfg.log_path
        )
    ]


def cmd_exit(agent: Agent, rest: str) -> bool:
    return False


def cmd_mcp(agent: Agent, rest: str) -> None:
    import mcp_cli  # only when used: the MCP SDK is slow to import

    mcp_cli.command(agent, rest)


def complete_mcp(agent: Agent) -> list[str]:
    import mcp_cli

    return mcp_cli.complete_command(agent)


COMMANDS: list[Command] = [
    Command("help", "", "this list", cmd_help, aliases=("h", "?")),
    Command("tools", "", "list available tools", cmd_tools),
    Command("model", "[name]", "show or switch model", cmd_model,
            lambda agent: [agent.cfg.model]),
    Command("prompt", "", "show the active system prompt", cmd_prompt),
    Command("history", "[n|all]",
            "replay the conversation (default: last 12 messages)", cmd_history,
            lambda agent: ["all"]),
    Command("cwd", "[dir]", "show or set the shell's working directory", cmd_cwd,
            complete_cwd),
    Command("context", "", "token usage vs the context window", cmd_context),
    Command("compact", "", "summarize history now", cmd_compact),
    Command("think", "[level]", "show or set reasoning_effort (high, low, off, ...)",
            cmd_think, lambda agent: THINK_LEVELS),
    Command("limits", "", "current output/timeout limits and reasoning settings",
            cmd_limits),
    Command("reset", "", "clear conversation history", cmd_reset),
    Command("log", "", "path to the JSONL session log", cmd_log),
    Command("sessions", "", "list recorded sessions", cmd_sessions),
    Command("resume", "<id>", 'load an earlier session (id, prefix, or "last")',
            cmd_resume, complete_resume),
    Command("mcp", "[help|…]", "MCP servers: status, tools, login (/mcp help)",
            cmd_mcp, complete_mcp),
    Command("exit", "", "leave (also /quit, /q, or Ctrl-D)", cmd_exit,
            aliases=("quit", "q")),
]

BY_NAME: dict[str, Command] = {
    alias: command
    for command in COMMANDS
    for alias in (command.name, *command.aliases)
}

HELP = (
    "commands\n"
    + "".join(
        f"  /{command.name + (' ' + command.args if command.args else ''):<18} "
        f"{command.help}\n"
        for command in COMMANDS
    )
    + """input
  type while busy    messages are queued and picked up at the next step
  paste              shown for review and held; Enter sends, Ctrl-C discards
  <<<                type a multi-line message, end with a line containing >>>
  Tab                complete command names and their arguments
  Ctrl-C             interrupt the running turn (kills any running command)
"""
)


def completions(buffer: str, text: str, agent: Agent) -> list[str]:
    """Tab completions for the current line. Only commands, never prose."""
    line = buffer.lstrip()
    if not line.startswith("/"):
        return []
    head, space, _ = line.partition(" ")
    if head.startswith("/mcp__") and agent.mcp is not None:
        import mcp_cli

        return mcp_cli.complete(agent.mcp, buffer, text)
    if not space:  # still typing the command itself
        prefix = head[1:].lower()
        return [f"/{command.name}" for command in COMMANDS
                if command.name.startswith(prefix)]

    command = BY_NAME.get(head[1:].lower())
    if command is None or command.complete is None:
        return []
    return [option for option in command.complete(agent) if option.startswith(text)]


def setup_completion(agent: Agent) -> bool:
    """Bind Tab to the command completer. False if readline cannot do it."""
    try:
        import readline
    except ImportError:
        return False

    def complete(text: str, state: int):
        try:
            matches = completions(readline.get_line_buffer(), text, agent)
        except Exception:
            return None  # never let completion break the prompt
        return matches[state] if state < len(matches) else None

    readline.set_completer(complete)
    # Keep "/" and "-" out of the delimiters so whole commands and session ids
    # are offered as single words.
    readline.set_completer_delims(" \t\n")
    try:
        if getattr(readline, "backend", "") == "editline":
            readline.parse_and_bind("bind ^I rl_complete")  # libedit syntax
        else:
            readline.parse_and_bind("tab: complete")
    except Exception:
        return False
    return True


def handle_command(line: str, agent: Agent) -> bool:
    """Run a slash command. Returns False when the REPL should exit."""
    name, _, rest = line[1:].strip().partition(" ")
    command = BY_NAME.get(name.lower())
    if command is None:
        ui.warn(f"unknown command /{name} — try /help")
        return True
    return command.run(agent, rest) is not False


def run_turn(agent: Agent, message: str) -> Outcome:
    """One turn. Always leaves agent.outcome describing how it ended."""
    # Watch stdin for the duration of the turn so typing is queued, not lost.
    if agent.inbox:
        agent.inbox.start()
    try:
        agent.run(message)
    except KeyboardInterrupt:
        # Backstop: the agent handles interrupts per step, this catches the gaps.
        ui.narrate("\n")
        agent.note_interrupt("turn")
        agent.outcome = Outcome(
            status=INTERRUPTED, text="", tokens=agent.session.totals()
        )
    except Exception as exc:
        # An error has to survive as the turn's outcome, not just as a printed
        # line: a run that could not reach the model must not look successful.
        detail = f"{type(exc).__name__}: {exc}"
        ui.error(f"! {detail}")
        agent.repair_history(reason=f"harness error: {exc}")
        agent.log.event("turn_error", error=detail)
        agent.outcome = Outcome(
            status=ERROR, text="", error=detail, tokens=agent.session.totals()
        )
    finally:
        if agent.inbox:
            agent.inbox.stop()
    cfg = agent.cfg
    parts = []
    if agent.last_usage:
        usage = agent.last_usage
        detail = (
            f"tokens in={usage.get('prompt_tokens', '?')} "
            f"out={usage.get('completion_tokens', '?')}"
        )
        thought = agent.last_reasoning_tokens
        if thought:
            detail += f" (thinking {thought})"
        parts.append(detail)
    used = agent.used_tokens()
    parts.append(f"ctx ~{used}/{cfg.context_tokens} ({100 * used / cfg.context_tokens:.0f}%)")
    if agent.outcome.status != OK:
        parts.append(agent.outcome.status)
    ui.info(f"  [{cfg.model}] " + " · ".join(parts))
    return agent.outcome


def list_sessions(log_dir: Path, limit: int = 20) -> None:
    files = sessions.session_files(log_dir)
    if not files:
        ui.info(f"no sessions in {log_dir}")
        return
    for path in files[:limit]:
        print(sessions.format_row(sessions.summarize(path)))
    if len(files) > limit:
        ui.info(f"… and {len(files) - limit} older")


TRANSCRIPT_TAIL = 12


def print_transcript(agent: Agent, limit: int | None = TRANSCRIPT_TAIL) -> None:
    """Replay history to the terminal in the same shapes as a live turn."""
    history = agent.history
    shown = history if limit is None else history[-limit:]
    hidden = len(history) - len(shown)
    if hidden > 0:
        ui.info(f"… {hidden} earlier messages not shown (/history all for everything)")
    for message in shown:
        role = message.get("role")
        content = images.text_of(message.get("content")).strip()
        if role == "user":
            # Harness-authored messages are context, not something you typed.
            if content.startswith(("[harness]", "<state>", context.SUMMARY_HEADER)):
                ui.info("  " + ui.one_line(content))
            else:
                print(ui.cyan("> ") + content)
        elif role == "assistant":
            if content:
                ui.assistant_prefix()
                print(markdown.render(content, style=ui.colors_enabled()))
            for call in message.get("tool_calls") or []:
                fn = call.get("function", {})
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {"raw_arguments": fn.get("arguments", "")}
                ui.tool_call(fn.get("name", "?"), args if isinstance(args, dict) else {})
        elif role == "tool":
            ui.tool_result(content, is_error=content.startswith("ERROR"))


def restore(agent: Agent) -> dict:
    """Load an earlier session's conversation into the agent. Prints nothing."""
    cfg = agent.cfg
    history, stats = sessions.load_history(
        cfg.log_path, cfg.max_output_chars, cfg.max_output_lines
    )
    agent.history = history
    # A killed process can leave tool calls unanswered; make the history valid.
    agent.repair_history(reason="not recorded in the session log")
    if history:
        agent.history.append({"role": "user", "content": context.RESUME_NOTE})
    agent.log.event(
        "session_restored",
        messages=len(agent.history),
        tokens=agent.used_tokens(),
        **stats,
    )
    # After the event: replay puts RESUME_NOTE where session_restored is, and
    # the notes after it, in the same order as here.
    if history:
        agent.pin_on_resume()
    return stats


def report_resume(agent: Agent, stats: dict, transcript: bool = True) -> None:
    """Say what was loaded, and show it. Called after the banner."""
    ui.info(
        f"resumed {agent.cfg.log_path.stem}: {len(agent.history)} messages, "
        f"~{agent.used_tokens()} tokens"
        + (
            f", {stats['compactions_applied']} compactions replayed"
            if stats["compactions_applied"]
            else ""
        )
    )
    if transcript and agent.history:
        print_transcript(agent)


def main() -> int:
    load_dotenv()
    args = build_parser().parse_args()
    if args.sessions:
        list_sessions(anchor(args.log_dir))
        return 0
    if args.mcp_login or args.mcp_logout or args.mcp_list:
        import mcp_cli

        install_signal_handlers()
        return mcp_cli.manage(args) or 0
    cfg = config_from_args(args)
    ui.set_quiet(cfg.quiet)
    install_signal_handlers()
    log = Logbook(cfg.log_path, scrub=cfg.scrub_log)
    log.session_start(cfg, resumed=cfg.resumed)
    agent = Agent(cfg, log)
    try:
        return session(cfg, args, log, agent)
    finally:
        if agent.mcp is not None:
            agent.mcp.shutdown()


def fail_oneshot(cfg: Config, agent: Agent, log: Logbook, message: str) -> int:
    """End an unattended run before it started, the way every failure ends."""
    ui.error(f"! {message}")
    agent.outcome = Outcome(status=ERROR, error=message)
    log.event("session_end", mode="oneshot", status=ERROR, exit_code=1,
              error=message, **end_stats(agent))
    write_result(cfg, agent, 1)
    return 1


def session(cfg: Config, args, log: Logbook, agent: Agent) -> int:
    resume_stats = restore(agent) if cfg.resumed else None

    # One-shot: -p flag, or a message piped on stdin.
    oneshot = args.prompt
    interactive = sys.stdin.isatty()
    if oneshot is None and not interactive:
        piped = sys.stdin.read().strip()
        oneshot = piped or None

    if cfg.mcp_enabled:
        import mcp_cli

        try:
            mcp_cli.start(cfg, agent, log, interactive=not oneshot and interactive)
        except SystemExit as exc:  # a broken mcp.json
            if oneshot:
                return fail_oneshot(cfg, agent, log, str(exc))
            ui.error(f"! {exc}")
        if oneshot and agent.mcp is not None:
            # A step written to use a server must not run without it and
            # quietly do something else.
            reason = mcp_cli.unavailable(agent.mcp)
            if reason:
                return fail_oneshot(cfg, agent, log, f"MCP unavailable: {reason}")

    if oneshot:
        if resume_stats is not None:
            report_resume(agent, resume_stats, transcript=False)
        if oneshot.startswith("/mcp__"):
            import mcp_cli

            try:
                oneshot = mcp_cli.expand_prompt(agent.mcp, oneshot) or oneshot
            except Exception as exc:
                return fail_oneshot(cfg, agent, log, f"MCP prompt: {exc}")
        outcome = run_turn(agent, oneshot)
        code = exit_code(outcome)
        log.event("session_end", mode="oneshot", status=outcome.status,
                  exit_code=code, **end_stats(agent))
        write_result(cfg, agent, code)
        return code
    if not interactive:
        # An unattended run with nothing to do used to print the banner, hit EOF
        # and exit 0 — so a misconfigured cron job reported success every night
        # while doing nothing at all.
        ui.error(
            "No prompt. Pass -p 'your instruction', or pipe one on stdin. "
            "A terminal is required for the interactive prompt."
        )
        log.event("session_end", mode="oneshot", status=ERROR,
                  exit_code=1, **end_stats(agent))
        agent.outcome = Outcome(status=ERROR, error="no prompt and stdin is not a tty")
        write_result(cfg, agent, 1)
        return 1

    setup_readline(history_file(cfg))
    setup_completion(agent)
    agent.inbox = steer.InputQueue()
    agent.inbox.on_queued = lambda text: ui.info("» queued, will be sent next step")
    ui.plain(
        ui.bold("harness")
        + ui.dim(" — /help for commands, Ctrl-C to interrupt, Ctrl-D to exit")
    )
    ui.info(
        f"model {cfg.model} · workspace {cfg.workspace} · prompt {cfg.prompt_source}"
        + (f" · label {cfg.label}" if cfg.label else "")
    )
    ui.info(
        f"context {cfg.context_tokens} tokens · "
        + (f"compact at {cfg.compact_threshold}" if cfg.compact else "compaction off")
    )
    ui.info(f"log {cfg.log_path}")
    if resume_stats is not None:
        report_resume(agent, resume_stats)

    prefix = ""  # text typed without Enter while the agent was working
    while True:
        try:
            # Show the shell's directory when it is not the workspace root, so
            # the state the model sees is visible to you as well.
            where = ("" if agent.session.cwd == agent.session.root
                     else ui.dim(f"{agent.session.cwd_label} "))
            line = prefix + read_message(ui.input_prompt(where + ui.cyan("> ")))
            prefix = ""
        except EOFError:
            ui.narrate("\n")
            break
        except KeyboardInterrupt:
            ui.narrate("\n")
            if _SIGNAL is not None:
                break  # SIGTERM: shut down, unlike Ctrl-C
            # Ctrl-C interrupts work, it does not quit the session.
            ui.info("(interrupted — Ctrl-D or /exit to quit)")
            continue
        line = line.strip()
        if not line:
            continue
        # A multi-line paste is a message, never a command, even if it opens with /.
        if line.startswith("/mcp__") and "\n" not in line and agent.mcp is not None:
            import mcp_cli

            try:
                line = mcp_cli.expand_prompt(agent.mcp, line) or line
            except Exception as exc:
                ui.warn(f"! {exc}")
                continue
        elif line.startswith("/") and "\n" not in line:
            if not handle_command(line, agent):
                break
            continue
        if line == "<<<":
            line = read_multiline()
            if not line.strip():
                continue
        run_turn(agent, line)
        # Anything typed during the final step of the turn runs as the next turn.
        while agent.inbox and agent.inbox.pending():
            queued = "\n".join(agent.inbox.drain())
            ui.info("» sending the message you typed while it was working")
            run_turn(agent, queued)
        if agent.inbox:
            prefix = agent.inbox.take_leftover()

    code = EXIT_SIGTERM if _SIGNAL is not None else 0
    log.event("session_end", mode="interactive", messages=len(agent.history),
              exit_code=code, **end_stats(agent))
    ui.info(f"session total: {agent.session.totals_line()}")
    ui.info("bye")
    write_result(cfg, agent, code)
    return code


if __name__ == "__main__":
    sys.exit(main())
