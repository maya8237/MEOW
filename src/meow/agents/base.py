"""Shared setup and one-shot execution for MEOW agents."""

import asyncio
import copy
import os
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLIConnectionError,
    CLINotFoundError,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    ProcessError,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    query,
)

from meow.agents.api_errors import (
    DEFAULT_MAX_WAIT,
    ApiError,
    ApiRetries,
    classify_api_error,
    is_context_overflow,
    redact,
)
from meow.common.process import kill_process_tree
from meow.execution.run_failures import AgentStalled, TransientRunError
from meow.infrastructure.logging import get_logger
from meow.infrastructure.usage import record_result
from meow.infrastructure.user_hooks import (
    SDK_AGENT_ENV,
    feedback,
    merge_hooks,
    sdk_hooks,
)
from meow.project import merge_guard
from meow.project.config_models import LintCommand
from meow.project.custom import CustomAgent, Customizations, skill_plugin_dir
from meow.project.custom.agent_sync import synced_agent_names
from meow.project.custom.rendering import builtin_agent, render_agent
from meow.project.permissions import (
    PATH_KEYS,
    PermissionPolicy,
    make_permission_callback,
)
from meow.project.prompts import DEPENDENCY_GUIDANCE

logger = get_logger(__name__)

_PREVIEW_LEN = 200
_BASH_TIMEOUT_ENV = {
    "BASH_DEFAULT_TIMEOUT_MS": str(30 * 60 * 1000),
    "BASH_MAX_TIMEOUT_MS": str(2 * 60 * 60 * 1000),
    # First rung of the API retry ladder: the CLI retries internally first.
    "CLAUDE_CODE_MAX_RETRIES": "8",
    "API_TIMEOUT_MS": "600000",
}
_SDK_CRASH_RETRY_ATTEMPTS = 3
_SDK_CRASH_RETRY_BACKOFF = 1.0
_NTSTATUS_SEVERITY_BIT = 0x80000000
_OUTPUT_UNLINK_ATTEMPTS = 3
_OUTPUT_UNLINK_BACKOFF = 0.2
# How long an SDK stream may stay silent before the CLI's liveness is checked.
_STREAM_POLL_SECONDS = 30.0
# Minimum seconds between journal stamps of an agent's latest activity.
_ACTIVITY_INTERVAL = 10.0
_DEFAULT_IDLE_TIMEOUT = 900.0
_DEFAULT_RESULT_GRACE = 120.0
# LiteLLM (and Anthropic) 400s for a message history the API refuses.
_SEQUENCE_ERROR = re.compile(
    r"unexpected role ['\"`]?user['\"`]? after role ['\"`]?tool|"
    r"roles must alternate|tool_use ids were found without .?tool_result|"
    r"unexpected .?tool_use_id",
    re.I,
)
_CLOSE_RACE = re.compile(r"asynchronous generator is already running", re.I)
_SEQUENCE_REBUILDS = 2
_SEQUENCE_RECAP_REASON = "had an invalid message history"


class _InvalidSequence(Exception):
    """The API rejected the session's message history (tool/user ordering)."""


def _raise_if_invalid_sequence(*texts: object, assistant: str = "") -> None:
    """Raise `_InvalidSequence` for an error detail that names a sequence
    fault, or for assistant text that is itself the LiteLLM 400 notice (prose
    that merely mentions the phrase does not count)."""
    if any(_SEQUENCE_ERROR.search(str(text or "")) for text in texts) or (
        "API Error: 400" in assistant
        and "litellm" in assistant.lower()
        and _SEQUENCE_ERROR.search(assistant)
    ):
        raise _InvalidSequence


def _sequence_giveup(role: str) -> TransientRunError:
    return TransientRunError(
        f"{role} kept hitting an invalid message history",
        cause="invalid_sequence",
    )


def _overflow_giveup(role: str) -> RuntimeError:
    return RuntimeError(
        f"{role} exceeded its context window even on a fresh session; "
        "the prompt itself is too large"
    )


def _fresh_options(options: ClaudeAgentOptions) -> ClaudeAgentOptions:
    """A copy of `options` that starts a new conversation (no `resume`)."""
    fresh = copy.copy(options)
    for name in ("resume", "continue_conversation"):
        if hasattr(fresh, name):
            setattr(fresh, name, None if name == "resume" else False)
    for name in ("_meow_session_callback", "_meow_activity_callback"):
        callback = getattr(options, name, None)
        if callback is not None:
            setattr(fresh, name, callback)
    return fresh


_RETRY_RECAP_LEAD = "Your previous attempt was cut off by "


def _retry_recap(cause: str = "an invalid message history") -> str:
    return f"{_RETRY_RECAP_LEAD}{cause}; start over and complete the task below.\n\n"


def _recapped(prompt: str, cause: str = "an invalid message history") -> str:
    """`prompt` behind a retry recap, never behind two."""
    if prompt.startswith(_RETRY_RECAP_LEAD):
        return prompt
    return _retry_recap(cause) + prompt


def _restart_recap(reason: str) -> str:
    return (
        f"Your previous session {reason} and was replaced. "
        "Re-read the plan and inspect the working tree (git status, git diff) "
        "to see what is already done; do not redo finished work.\n\n"
    )


def _is_os_failure(exc: BaseException) -> bool:
    """True for an operating-system failure (a `WinError`, a locked or
    denied file, a process that could not start), which a short wait and a
    fresh attempt often clears: a plain `OSError`, or an SDK connection error
    other than a missing CLI. Everything else is a real failure."""
    if isinstance(exc, CLINotFoundError):
        return False
    return isinstance(exc, OSError | CLIConnectionError)


def _looks_like_a_crash(exit_code: int | None) -> bool:
    """True if `exit_code` looks like the process crashed or was killed
    rather than exiting normally with a chosen status: negative (POSIX:
    killed by signal, e.g. -11 for SIGSEGV; Windows: subprocess/asyncio
    commonly sign-extends a fast-fail NTSTATUS code like 0xC0000409 into a
    large negative number), or, if reported as the raw unsigned NTSTATUS
    value instead, a number with the top bit of a 32-bit word set. A
    well-behaved CLI never returns a negative or huge-unsigned exit code,
    so this reliably separates "crashed" from "exited with a chosen
    nonzero status" on both platforms without OS-specific branching."""
    if exit_code is None:
        return False
    return exit_code < 0 or exit_code >= _NTSTATUS_SEVERITY_BIT


def tool_input_path(tool_input: dict[str, Any], project_dir: Path) -> Path | None:
    """The resolved file a tool call targets, relative paths from `project_dir`."""
    raw = next((tool_input[key] for key in PATH_KEYS if key in tool_input), None)
    if not isinstance(raw, str) or not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = project_dir / candidate
    try:
        return candidate.resolve()
    except (OSError, RuntimeError):
        return None


def guard_tools(
    options: ClaudeAgentOptions,
    tools: set[str],
    deny_reason: Callable[[dict[str, Any]], str | None],
    *,
    interrupt: bool = False,
) -> None:
    """Route `tools` through `deny_reason` before any earlier callback.

    The SDK auto-approves whole-tool `allowed_tools` entries without calling
    `can_use_tool`, so guarded tools are dropped from that list; they stay
    available and fall through to the callback instead.
    """
    options.allowed_tools = [t for t in options.allowed_tools if t not in tools]
    previous = options.can_use_tool

    async def can_use_tool(tool: str, tool_input: dict[str, Any], context: object):
        if tool in tools:
            try:
                reason = deny_reason(tool_input)
            except OSError as exc:  # cannot verify the target: refuse, don't crash
                reason = f"Could not check this call ({exc}); try another approach"
            if reason:
                return PermissionResultDeny(message=reason, interrupt=interrupt)
        if previous is not None:
            return await previous(tool, tool_input, context)
        return PermissionResultAllow()

    options.can_use_tool = can_use_tool


def restrict_writes(
    options: ClaudeAgentOptions, output_file: Path, project_dir: Path
) -> None:
    """Let a fetcher write only its own output file."""
    target = output_file.resolve()
    guard_tools(
        options,
        {"Write"},
        lambda tool_input: (
            None
            if tool_input_path(tool_input, project_dir) == target
            else f"Only the output file {target} may be written"
        ),
        interrupt=True,
    )


def forbid_merges(options: ClaudeAgentOptions, protected: set[str]) -> None:
    """Refuse every PR/MR merge and every push to a protected branch.

    A `PreToolUse` hook, not `can_use_tool`: the SDK consults hooks before
    permission modes, `allowed_tools` and settings-file allow rules, so nothing
    can approve a merge past it. It runs first, ahead of user hooks.
    """

    async def deny_merges(input_data, _tool_use_id, _context):  # ruff: ignore[unused-async] -- SDK hooks are coroutines
        tool_input = input_data.get("tool_input")
        why = merge_guard.reason(
            str(input_data.get("tool_name") or ""),
            tool_input if isinstance(tool_input, dict) else {},
            protected,
        )
        return feedback("PreToolUse", why) if why else {}

    hooks = dict(options.hooks or {})
    hooks["PreToolUse"] = [
        HookMatcher(hooks=[deny_merges]),
        *hooks.get("PreToolUse", []),
    ]
    options.hooks = hooks


def allow_only_tools(
    options: ClaudeAgentOptions, permitted: Callable[[str], bool], reason: str
) -> None:
    """Deny every tool call `permitted` rejects, before any earlier callback.

    `guard_tools` only gates the tools it names and lets the rest through,
    which does not help when tool names differ per MCP server. Here the
    default is deny: wildcard `allowed_tools` entries (which the SDK
    auto-approves without calling `can_use_tool`) are dropped so the callback
    sees every call.
    """
    options.allowed_tools = [t for t in options.allowed_tools if "*" not in t]
    previous = options.can_use_tool

    async def can_use_tool(tool: str, tool_input: dict[str, Any], context: object):
        if not permitted(tool):
            return PermissionResultDeny(message=reason)
        if previous is not None:
            return await previous(tool, tool_input, context)
        return PermissionResultAllow()

    options.can_use_tool = can_use_tool


def prepare_output_file(output_file: Path) -> None:
    """Remove a prior output so a later existence check cannot accept stale data.

    A file another process briefly holds open (a `WinError` sharing violation)
    is retried; if it stays locked it is emptied instead. If neither succeeds,
    stop before an old artifact can be mistaken for the new agent's output.
    """
    for attempt in range(_OUTPUT_UNLINK_ATTEMPTS):
        try:
            output_file.unlink(missing_ok=True)
            return
        except OSError as exc:
            reason = str(exc)
            time.sleep(_OUTPUT_UNLINK_BACKOFF * (attempt + 1))
    try:
        output_file.write_text("", encoding="utf-8")
    except OSError:
        logger.warning("output_not_cleared", file=str(output_file), reason=reason)
        raise


def _preview(text: str) -> str:
    text = redact(text).strip().replace("\n", " ")
    return text if len(text) <= _PREVIEW_LEN else text[:_PREVIEW_LEN] + "..."


def _log_assistant_block(role: str, block: object) -> None:
    if isinstance(block, TextBlock):
        logger.info("agent_text", role=role, text=_preview(block.text))
    elif isinstance(block, ToolUseBlock):
        logger.info("agent_tool_use", role=role, tool=block.name)
    elif isinstance(block, ThinkingBlock):
        logger.debug("agent_thinking", role=role, text=_preview(block.thinking))


def _log_user_block(role: str, block: object) -> None:
    if isinstance(block, ToolResultBlock):
        logger.debug("agent_tool_result", role=role, is_error=bool(block.is_error))


def _message_session_id(message: object) -> str | None:
    if isinstance(message, ResultMessage):
        return message.session_id or None
    if isinstance(message, SystemMessage):
        session_id = message.data.get("session_id")
        return session_id if isinstance(session_id, str) and session_id else None
    return None


def _remember_session(options: object, message: object) -> None:
    callback = getattr(options, "_meow_session_callback", None)
    session_id = _message_session_id(message)
    if callable(callback) and session_id:
        try:
            callback(session_id)
        except Exception as exc:  # a journal write must not abort the turn
            logger.warning("session_not_recorded", reason=str(exc))


def _activity_event(message: object) -> str | None:
    """A short label for what a streamed message shows the agent doing."""
    if isinstance(message, AssistantMessage):
        tools = [b.name for b in message.content if isinstance(b, ToolUseBlock)]
        return tools[-1] if tools else "text"
    return {ResultMessage: "result", UserMessage: "tool_result"}.get(type(message))


def _note_activity(options: object, message: object) -> None:
    callback = getattr(options, "_meow_activity_callback", None)
    event = _activity_event(message)
    if callable(callback) and event:
        try:
            callback(event)
        except Exception as exc:  # a journal write must not abort the turn
            logger.warning("activity_not_recorded", reason=str(exc))


def log_stream_message(  # ruff: ignore[complex-structure]
    role: str, message: object, *, options: ClaudeAgentOptions | object | None = None
) -> None:
    """Log one SDK message as it streams in, so a long-running turn stays
    visibly alive instead of going silent until the final result."""
    if options is not None:
        _remember_session(options, message)
        _note_activity(options, message)
    if isinstance(message, AssistantMessage):
        for block in message.content:
            _log_assistant_block(role, block)
    elif isinstance(message, UserMessage):
        for block in message.content if isinstance(message.content, list) else []:
            _log_user_block(role, block)
    elif isinstance(message, ResultMessage):
        record_result(role, message)
        logger.info(
            "agent_result",
            role=role,
            subtype=message.subtype,
            num_turns=message.num_turns,
            duration_ms=message.duration_ms,
        )


class AgentContext(Protocol):
    """Project configuration every agent role needs, independent of sprint
    lifecycle -- what `Agent.options()` reads, nothing role-specific."""

    @property
    def config(self) -> dict: ...

    @property
    def repo_dir(self) -> Path: ...

    @property
    def use_worktree(self) -> bool: ...

    def model(self, role: str, agent: CustomAgent | None = None) -> str | None: ...

    def lint_commands(self) -> list[LintCommand]: ...

    def active_working_dir(self) -> Path: ...


class GeneratorContext(AgentContext, Protocol):
    """`AgentContext` plus the pre-wired explorer and lint hook only the
    generator role needs (it hands both to the SDK directly)."""

    @property
    def explorer(self) -> AgentDefinition: ...

    @property
    def lint_hook(self) -> object: ...


def _transport_alive(client: object) -> bool:
    """False only when the SDK's `claude` subprocess has visibly exited.

    Reads SDK internals defensively: anything unknown counts as alive.
    """
    process = getattr(getattr(client, "_transport", None), "_process", None)
    return process is None or getattr(process, "returncode", None) is None


async def _next_item(iterator: AsyncIterator) -> object:
    return await anext(iterator)


async def _stop_iteration(pending: asyncio.Task | None, iterator: AsyncIterator):
    """Stop the task iterating `iterator`, then close the iterator itself.

    Closing a generator another task is still running raises "already running"."""
    if pending is not None:
        pending.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await pending
    aclose = getattr(iterator, "aclose", None)
    if aclose is not None:
        with suppress(Exception):
            await aclose()


@dataclass
class _Watchdog:
    """Idle and result-grace limits for one SDK stream.

    `pids()` names the `claude` CLI process to kill when a limit trips; only
    an unambiguous single PID is killed. `on_first` runs at the first item and
    `on_close` when the stream ends.
    """

    role: str
    idle: float
    grace: float
    pids: Callable[[], list[int]]
    on_first: Callable[[], None] | None = None
    on_close: Callable[[], None] | None = None
    last: float = field(default_factory=time.monotonic)
    result_at: float | None = None
    result_ok: bool = False
    accepted: bool = False
    seen: bool = False

    def note(self, item: object) -> None:
        if not self.seen:
            self.seen = True
            if self.on_first is not None:
                self.on_first()
        self.last = time.monotonic()
        if isinstance(item, ResultMessage):
            self.result_at = self.last
            self.result_ok = (
                not item.is_error and getattr(item, "subtype", "success") == "success"
            )

    def remaining(self) -> float:
        if self.result_at is not None:
            return self.result_at + self.grace - time.monotonic()
        return self.last + self.idle - time.monotonic()

    def fire(self) -> None:
        """Kill the CLI tree; accept a good result, else raise `AgentStalled`."""
        pids = self.pids()
        if len(pids) == 1:
            kill_process_tree(pids[0])
        else:
            # Ambiguous: closing the stream still ends this query's own CLI.
            logger.warning("agent_stall_pid_unknown", role=self.role, pids=pids)
        if self.result_at is not None:
            logger.warning("agent_result_grace_expired", role=self.role)
            if self.result_ok:
                self.accepted = True
                return
            limit, key = self.grace, "agent_result_grace"
            what = "sent a failed result but its stream did not close"
        else:
            limit, key = self.idle, "agent_idle_timeout"
            what = "sent no SDK message"
        logger.error("agent_stalled", role=self.role, limit=limit)
        raise AgentStalled(
            f"{self.role} {what} for {limit:g}s ([run].{key}); its claude CLI was "
            "killed. Resume the run to retry."
        )


def _sdk_children() -> dict[int, object]:
    """The SDK's live `claude` subprocesses by PID (SDK internals, read
    defensively: unknown means none)."""
    try:
        from claude_agent_sdk._internal.transport import subprocess_cli

        children = list(subprocess_cli._ACTIVE_CHILDREN)
    except Exception:
        return {}
    return {
        pid: child
        for child in children
        if isinstance(pid := getattr(child, "pid", None), int)
    }


_CLAIMED_PIDS: set[int] = set()


class _QueryPids:
    """`query()` exposes no transport: its CLI is the SDK child that appeared
    between this query's start and its first message, unclaimed by any other
    watched stream. Concurrent queries make later attribution unsafe, so it is
    fixed at the first message and released when the stream ends."""

    def __init__(self) -> None:
        self.before = set(_sdk_children())
        self.found: list[int] = []

    def attribute(self) -> None:
        self.found = [
            pid for pid in _sdk_children() if pid not in self.before | _CLAIMED_PIDS
        ]
        _CLAIMED_PIDS.update(self.found)

    def release(self) -> None:
        _CLAIMED_PIDS.difference_update(self.found)

    def __call__(self) -> list[int]:
        return self.found


def _client_pids(client: object) -> list[int]:
    process = getattr(getattr(client, "_transport", None), "_process", None)
    pid = getattr(process, "pid", None)
    return [pid] if isinstance(pid, int) and not isinstance(pid, bool) else []


def _run_setting(config: object, cwd: object, key: str, default: float) -> float:
    """`[run] <key>`: from loaded config, else the project at `cwd`."""
    run = config.get("run") if isinstance(config, dict) else None
    if isinstance(run, dict) and key in run:
        return float(run[key])
    try:
        from meow.project.config import run_config

        return float(run_config(Path(str(cwd)))[key])
    except Exception:
        return default


def _watchdog(
    config: object, cwd: object, role: str, pids: Callable[[], list[int]]
) -> _Watchdog:
    return _Watchdog(
        role,
        _run_setting(config, cwd, "agent_idle_timeout", _DEFAULT_IDLE_TIMEOUT),
        _run_setting(config, cwd, "agent_result_grace", _DEFAULT_RESULT_GRACE),
        pids,
    )


async def _wait_item(
    pending: asyncio.Task,
    alive: Callable[[], bool],
    poll: float,
    guard: _Watchdog | None,
) -> bool:
    """Wait for `pending`; False when the guard ended the stream by accepting
    a good result (it raises when it does not)."""
    while True:
        wait = poll if guard is None else min(poll, max(guard.remaining(), 0))
        if (await asyncio.wait({pending}, timeout=wait))[0]:
            return True
        if guard is not None and guard.remaining() <= 0:
            guard.fire()
            return False
        if not alive():
            raise CLIConnectionError("claude CLI exited mid-turn")


async def _watch_stream(
    stream: AsyncIterator,
    alive: Callable[[], bool],
    poll: float,
    guard: _Watchdog | None = None,
) -> AsyncIterator:
    """Yield `stream`'s items; fail a turn whose CLI died without ending it.

    When `poll` seconds pass with no item and `alive()` is False, raises
    `CLIConnectionError`, which the session/query retry paths replay. A
    `guard` also bounds silence and the wait for the stream to close after
    its result (see `_Watchdog`); `guard.accepted` marks a good result taken
    without the stream closing.
    """
    iterator = aiter(stream)
    pending: asyncio.Task | None = None
    try:
        while True:
            pending = asyncio.ensure_future(_next_item(iterator))
            if not await _wait_item(pending, alive, poll, guard):
                return
            done, pending = pending, None
            try:
                item = done.result()
            except StopAsyncIteration:
                return
            if guard is not None:
                guard.note(item)
            yield item
    finally:
        await _stop_iteration(pending, iterator)
        if guard is not None and guard.on_close is not None:
            guard.on_close()


def _last_text_block(message: AssistantMessage) -> str:
    """The text of the final `TextBlock` in an assistant message, or ""."""
    texts = [b.text for b in message.content if isinstance(b, TextBlock)]
    return texts[-1] if texts else ""


def _overflowed(status: int | None, *texts: object) -> bool:
    """True when a failed result, stderr or assistant notice reports a context
    overflow (HTTP 413, a LiteLLM `ContextWindowExceededError`, or its text)."""
    return status == _HTTP_TOO_LARGE or is_context_overflow(*texts)


def _api_failure(
    status: int | None, error: str | None, text: str, prose: str = ""
) -> ApiError | None:
    """An `ApiError` for a failure the retry policy handles. `text` is a
    structured detail (result, stderr); `prose` is assistant text, used only
    when it carries the CLI's `API Error:` notice. A sequence fault raises
    `_InvalidSequence`; a context overflow keeps its own recovery path."""
    if "API Error:" in prose:
        text = f"{text} {prose}".strip()
    failure = classify_api_error(status=status, error=error, text=text)
    if failure is None or failure.kind == "overflow":
        return None
    if failure.kind == "sequence":
        raise _InvalidSequence
    return ApiError(failure, text)


def _redact_process_error(exc: ProcessError) -> None:
    """Strip key-like tokens from a process error before it is logged,
    chained or turned into a park reason."""
    if exc.stderr:
        exc.stderr = redact(exc.stderr)
    exc.args = tuple(redact(a) if isinstance(a, str) else a for a in exc.args)


def _max_wait(config: object, cwd: object) -> float:
    """`[run] api_max_wait`: from loaded config, else the project at `cwd`."""
    return _run_setting(config, cwd, "api_max_wait", DEFAULT_MAX_WAIT)


def _query_failure(  # ruff: ignore[too-many-arguments, too-many-positional-arguments]
    role: str,
    message: ResultMessage,
    last_text: str,
    assistant: str,
    assistant_error: str | None = None,
) -> Exception:
    _raise_if_invalid_sequence(assistant=message.result or "")
    _raise_if_invalid_sequence(assistant=assistant)
    if _overflowed(
        message.api_error_status, message.result, assistant, assistant_error
    ):
        return _ContextOverflow()
    api = _api_failure(
        message.api_error_status, assistant_error, message.result or "", assistant
    )
    if api is not None:
        logger.warning("agent_api_error", role=role, cause=api.failure.cause)
        return api
    logger.error("agent_query_failed", role=role, subtype=message.subtype)
    return RuntimeError(
        f"{role} failed: {message.subtype}"
        + (f": {redact(last_text)}" if last_text else "")
    )


async def _consume_query(  # ruff: ignore[complex-structure, too-many-branches, too-many-statements, too-many-arguments, too-many-positional-arguments]
    prompt: str,
    options: ClaudeAgentOptions,
    role: str,
    retries: ApiRetries | None = None,
    observe: Callable[[object], None] | None = None,
) -> str:
    """Run `query()` once to completion, raising `RuntimeError` on a
    non-success result. A `ProcessError` (the CLI subprocess crashed or
    otherwise failed) propagates unchanged for `Agent.run_query`'s retry
    loop to handle. `observe`, when given, sees every streamed message."""
    # query() exposes no transport, so liveness defaults to alive here.
    pids = _QueryPids()
    guard = _watchdog({}, getattr(options, "cwd", None), role, pids)
    guard.on_first, guard.on_close = pids.attribute, pids.release
    messages: AsyncIterator = _watch_stream(
        query(prompt=prompt, options=options),
        lambda: True,
        _STREAM_POLL_SECONDS,
        guard,
    )
    last_text = assistant_text = ""
    assistant_error = None
    parts = []
    try:
        async with aclosing(messages):
            async for message in messages:
                log_stream_message(role, message, options=options)
                if retries is not None:
                    retries.note(message)
                if observe is not None:
                    observe(message)
                if isinstance(message, AssistantMessage):
                    assistant_error = message.error or assistant_error
                    last_text = _last_text_block(message) or last_text
                    parts.extend(
                        block.text
                        for block in message.content
                        if isinstance(block, TextBlock)
                    )
                if isinstance(message, ResultMessage):
                    assistant_text, last_text = last_text, message.result or last_text
                    if message.is_error or message.subtype != "success":
                        raise _query_failure(
                            role, message, last_text, assistant_text, assistant_error
                        )
    except ProcessError as exc:
        _raise_if_invalid_sequence(exc.stderr, exc, assistant=last_text)
        if _overflowed(None, exc.stderr, exc, last_text):
            raise _ContextOverflow from exc
        api = _api_failure(None, None, f"{exc.stderr or ''} {exc}", last_text)
        if not exc.stderr and last_text:
            exc.stderr = last_text
        _redact_process_error(exc)
        if api is not None:
            raise api from exc
        raise
    return "\n".join(parts)


async def _consume_rebuilding(  # ruff: ignore[too-many-arguments, too-many-positional-arguments]
    prompt: str,
    options: ClaudeAgentOptions,
    role: str,
    retries: ApiRetries | None = None,
    observe: Callable[[object], None] | None = None,
) -> str:
    """`_consume_query`, retried once on a fresh conversation (no `resume`,
    recap prepended) when the API refuses the message history or the saved
    session no longer fits the context window."""
    cause = "an invalid message history"
    try:
        return await _consume_query(prompt, options, role, retries, observe)
    except _InvalidSequence:
        logger.warning("agent_query_sequence_retry", role=role)
    except _ContextOverflow:
        logger.warning("agent_query_overflow_retry", role=role)
        cause = "a full context window"
    try:
        return await _consume_query(
            _recapped(prompt, cause),
            _fresh_options(options),
            role,
            retries,
            observe,
        )
    except _InvalidSequence as exc:
        raise _sequence_giveup(role) from exc
    except _ContextOverflow as exc:
        raise _overflow_giveup(role) from exc


async def _consume_resilient(
    prompt: str,
    options: ClaudeAgentOptions,
    role: str,
    observe: Callable[[object], None] | None = None,
) -> str:
    """`_consume_rebuilding`, waiting out or backing off API errors (rate
    limits, overload, timeouts) and resending; a fresh session at most once."""
    base_prompt = prompt
    retries = ApiRetries(
        role,
        lambda: _max_wait({}, getattr(options, "cwd", None)),
        model=getattr(options, "model", None),
    )
    while True:
        try:
            return await _consume_rebuilding(prompt, options, role, retries, observe)
        except ApiError as exc:
            if await retries.handle(exc):
                continue
            prompt = _recapped(base_prompt, "an API error")
            options = _fresh_options(options)


def _check_os_retry(exc: BaseException, role: str, attempt: int) -> None:
    """Re-raise `exc` unless another attempt is worthwhile; else log the retry."""
    if not _is_os_failure(exc) or attempt >= _SDK_CRASH_RETRY_ATTEMPTS:
        raise exc
    logger.warning("os_error_retry", role=role, attempt=attempt, reason=str(exc))


def _process_error_message(
    role: str, exc: ProcessError, *, crashed: bool, attempt: int
) -> str:
    stderr_text = exc.stderr or "no stderr captured"
    if crashed:
        return (
            f"{role}'s `claude` CLI subprocess crashed (exit code "
            f"{exc.exit_code}) after {attempt} attempt(s): {stderr_text}"
        )
    return (
        f"{role}'s `claude` CLI subprocess failed (exit code "
        f"{exc.exit_code}): {stderr_text}"
    )


class Agent:
    """Common setup for agent roles using a generic project context."""

    def __init__(self, context: AgentContext):
        self.context = context

    def skills(self, role: str, built_in: list[str] | None = None) -> list[str]:
        """Combine project defaults, role skills, and built-ins once."""
        configured = getattr(self.context, "config", {}).get("agent_skills", {})
        values = []
        if isinstance(configured, dict):
            for key in ("default", role.lower()):
                entries = configured.get(key, [])
                if isinstance(entries, list):
                    values.extend(
                        entry for entry in entries if isinstance(entry, str) and entry
                    )
        values.extend(self.customizations().skills_for(role.lower()))
        values.extend(entry for entry in built_in or [] if entry)
        custom = {
            name: skill
            for skill in self.customizations().skills
            for name in (skill.name, skill.qualified_name)
        }
        return list(
            dict.fromkeys(
                custom[value].qualified_name if value in custom else value
                for value in values
                if value not in custom or custom[value].applies_to(role.lower())
            )
        )

    def _apply_skills(self, role: str, extra_options: dict) -> None:
        """Resolve the role's skills and load the custom-skill plugin if any."""
        extra_options["skills"] = self.skills(role, extra_options.get("skills", []))
        plugin = skill_plugin_dir(self.customizations().skills)
        if plugin is not None:
            extra_options["plugins"] = [
                *extra_options.get("plugins", []),
                {"type": "local", "path": str(plugin)},
            ]

    def _apply_hooks(self, role: str, extra_options: dict) -> None:
        """Add the role's user-defined hooks after the code-owned ones."""
        user = sdk_hooks(
            self.customizations().hooks, self.context.active_working_dir(), role.lower()
        )
        if user:
            extra_options["hooks"] = merge_hooks(extra_options.get("hooks"), user)

    def customizations(self) -> Customizations:
        custom = getattr(self.context, "config", {}).get("customizations")
        return custom if isinstance(custom, Customizations) else Customizations()

    def definition(self, name: str) -> CustomAgent:
        custom = self.customizations()
        if custom.catalog:
            return custom.agent(name)
        return builtin_agent(name)

    def delegates(
        self, agent: CustomAgent, parent_tools: list[str]
    ) -> dict[str, AgentDefinition]:
        definitions = self.custom_agents(agent.role, parent_tools)
        ceiling = [tool for tool in parent_tools if tool != "Agent"]
        for name in agent.agents:
            try:
                child = Agent.definition(self, name)
            except (KeyError, OSError) as exc:
                raise ValueError(f"{agent.file}: unknown delegate {name!r}") from exc
            definitions[name] = AgentDefinition(
                description=" ".join(child.description.split()),
                prompt=render_agent(
                    child, {"active_dir": self.context.active_working_dir()}
                ),
                tools=[
                    tool
                    for tool in (child.tools if child.tools is not None else ceiling)
                    if tool in ceiling
                ],
                model=self.context.model(child.role, child),
                skills=self.skills(child.role, list(child.skills)),
            )
        return definitions

    def definition_options(
        self, agent: CustomAgent, *, system_prompt: str, **extra
    ) -> ClaudeAgentOptions:
        tools = list(agent.tools or ())
        if "allowed_tools" in extra:
            tools = extra.pop("allowed_tools")
        extra.setdefault("tools", tools)
        extra.setdefault("agents", self.delegates(agent, tools))
        extra.setdefault("skills", list(agent.skills))
        return self.options(
            system_prompt=system_prompt,
            allowed_tools=tools,
            role=agent.role,
            definition=agent,
            **extra,
        )

    def custom_agents(
        self, role: str, parent_tools: list[str]
    ) -> dict[str, AgentDefinition]:
        """The role's custom subagents, each capped to the parent's tools.

        A subagent never gains a tool its parent role lacks, and never the
        Agent tool itself, so delegation cannot widen a role's access; the
        parent's permission policy still decides every call.
        """
        ceiling = [tool for tool in parent_tools if tool != "Agent"]
        definitions = {}
        for agent in self.customizations().agents_for(role.lower()):
            tools = ceiling
            if agent.tools is not None:
                tools = [tool for tool in agent.tools if tool in ceiling]
                dropped = sorted(set(agent.tools) - set(tools))
                if dropped:
                    logger.warning(
                        "custom_agent_tools_dropped",
                        agent=agent.name,
                        role=role,
                        tools=dropped,
                    )
            definitions[agent.name] = AgentDefinition(
                description=agent.description,
                prompt=agent.prompt,
                tools=tools,
                model=agent.model,
                skills=list(agent.skills),
            )
        return definitions

    def _apply_policy(
        self, role: str, allowed_tools: list[str], extra_options: dict
    ) -> list[str]:
        """Attach the role's permission callback; return the narrowed tools."""
        policy = self.context.config.get("permissions")
        if not isinstance(policy, PermissionPolicy):
            return allowed_tools
        role_policy = policy.for_role(role)
        if not role_policy.rules:
            return allowed_tools
        extra_options["can_use_tool"] = make_permission_callback(
            role_policy,
            project_root=self.context.active_working_dir(),
        )
        # dontAsk pre-approves tools without consulting the callback, so the
        # policy must decide every call under the default mode instead.
        if extra_options.get("permission_mode") == "dontAsk":
            extra_options["permission_mode"] = "default"
        gated = role_policy.gated_tools()
        # Wildcard approvals also bypass the callback for explicitly gated tools.
        return [tool for tool in allowed_tools if tool not in gated and "*" not in tool]

    def _deny_synced_agents(self, extra_options: dict) -> None:
        """Keep a run off the agents MEOW synced for Claude Code.

        Once `skills` is set the SDK reads user and project settings, which
        include `.claude/agents/`; a synced copy would become a delegate the
        role's definition never listed. Agents the run passes itself stay.
        """
        own = set(extra_options.get("agents") or {})
        names = synced_agent_names(Path(self.context.active_working_dir())) - own
        if names:
            extra_options["disallowed_tools"] = [
                *(extra_options.get("disallowed_tools") or []),
                *(f"Agent({name})" for name in sorted(names)),
            ]

    def options(  # ruff: ignore[complex-structure, too-many-statements, too-many-branches]
        self,
        *,
        system_prompt: str,
        allowed_tools: list[str],
        role: str,
        definition: CustomAgent | None = None,
        **extra_options,
    ) -> ClaudeAgentOptions:
        """Build SDK options from project context and agent-specific values."""
        if "Bash" in allowed_tools and isinstance(system_prompt, str):
            system_prompt = f"{system_prompt}\n\n{DEPENDENCY_GUIDANCE}"
        self._apply_skills(role, extra_options)
        self._deny_synced_agents(extra_options)
        allowed_tools = self._apply_policy(role, allowed_tools, extra_options)
        self._apply_hooks(role, extra_options)
        journal = self.context.config.get("_run_journal")
        if journal is not None:
            store, run_id = journal
            record = store.load(run_id)
            role_key = role.lower()
            session_id = record.sessions.get(role_key)
            # Only `meow resume` continues a saved session, and only for the
            # role's first query: later rounds (e.g. each review) start fresh.
            if role_key in self.context.config.get("_resume_required_roles", ()):
                resumed = self.context.config.setdefault("_resumed_roles", set())
                if not session_id:
                    # Nothing to continue (never saved): start fresh from the
                    # plan and on-disk verdicts, as `meow resume` does for
                    # roles it knows are missing, rather than strand the run.
                    logger.warning("resume_session_missing", role=role_key)
                    resumed.add(role_key)
                elif role_key not in resumed and "resume" not in extra_options:
                    extra_options["resume"] = session_id
                    resumed.add(role_key)
        # Long builds and test suites must not be killed by the CLI's default
        # two-minute Bash timeout; explicit user/env settings still win.
        env = dict(extra_options.pop("env", None) or {})
        from meow.infrastructure.python_dependencies import python_environment

        env = python_environment(self.context.active_working_dir(), env, inherit=False)
        for name, value in _BASH_TIMEOUT_ENV.items():
            env.setdefault(name, os.environ.get(name, value))
        env.setdefault(SDK_AGENT_ENV, "1")
        options = ClaudeAgentOptions(
            env=env,
            system_prompt=system_prompt,
            allowed_tools=allowed_tools,
            model=(
                self.context.model(role, definition)
                if definition is not None
                else self.context.model(role)
            ),
            cwd=str(self.context.active_working_dir()),
            **extra_options,
        )
        if journal is not None:
            store, run_id = journal
            options._meow_session_callback = lambda session_id: store.set_session(
                run_id, role.lower(), session_id
            )
            last_stamp = [0.0]

            def stamp_activity(event: str) -> None:
                now = time.monotonic()
                if now - last_stamp[0] >= _ACTIVITY_INTERVAL:
                    last_stamp[0] = now
                    store.record_activity(run_id, role.lower(), event)

            options._meow_activity_callback = stamp_activity
        if not merge_guard.merge_allowed(self.context.config):
            forbid_merges(options, merge_guard.protected_branches(self.context.config))
        return options

    @staticmethod
    async def run_query(
        prompt: str,
        options: ClaudeAgentOptions,
        role: str,
        *,
        observe: Callable[[object], None] | None = None,
    ) -> str:
        """Run a one-shot SDK query and raise when the SDK reports failure.

        Retries up to `_SDK_CRASH_RETRY_ATTEMPTS` times, with a short
        exponential backoff, when the underlying `claude` CLI subprocess
        crashes -- a `ProcessError` whose exit code looks like an abnormal
        termination (see `_looks_like_a_crash`) rather than a normal,
        chosen nonzero exit. `query()` is documented as stateless/one-shot
        (no conversation carried over), so retrying by starting a fresh
        query is safe: nothing meow-level has mutated when a crash happens
        mid-query, and a successful retry re-runs the same prompt/options
        from scratch. A non-crash `ProcessError` (the CLI itself exiting
        with a real error) is never retried, but is still wrapped in a
        clear, role-aware message instead of the SDK's own generic one. The
        existing non-success `ResultMessage` path (a graceful SDK-reported
        failure, e.g. max turns reached) is untouched -- that's not a
        crash, and retrying it wouldn't change the outcome.
        """
        delay = _SDK_CRASH_RETRY_BACKOFF
        for attempt in range(1, _SDK_CRASH_RETRY_ATTEMPTS + 1):
            logger.info("agent_query_started", role=role, attempt=attempt)
            try:
                response = await _consume_resilient(prompt, options, role, observe)
                logger.info("agent_query_finished", role=role)
                return response
            except ProcessError as exc:
                crashed = _looks_like_a_crash(exc.exit_code)
                if crashed and attempt < _SDK_CRASH_RETRY_ATTEMPTS:
                    logger.warning(
                        "agent_query_crash_retry",
                        role=role,
                        attempt=attempt,
                        exit_code=exc.exit_code,
                    )
                    await asyncio.sleep(delay)
                    delay *= 2
                    continue
                logger.error(
                    "agent_query_crashed" if crashed else "agent_query_process_error",
                    role=role,
                    attempt=attempt,
                    exit_code=exc.exit_code,
                    stderr=exc.stderr,
                )
                raise RuntimeError(
                    _process_error_message(role, exc, crashed=crashed, attempt=attempt)
                ) from exc
            except (OSError, CLIConnectionError) as exc:
                _check_os_retry(exc, role, attempt)
                await asyncio.sleep(delay)
                delay *= 2

    async def run_definition_query(self, agent, prompt, options, role):
        pool = self.context.config.get("_workflow_pool")
        if agent.session == "persistent" and pool is not None:
            return await pool.run(
                self.context,
                agent.role,
                options,
                f"{options.system_prompt}\n\n{prompt}",
            )
        return await self.run_query(prompt, options, role)


# A persistent SDK session grows with every turn. Past roughly this many input
# tokens the CLI starts failing every turn, so the session is rebuilt first.
_SESSION_TOKEN_LIMIT = 150_000
_TURN_ATTEMPTS = (1, 2)
_HTTP_TOO_LARGE = 413


def _context_tokens(result: object) -> int:
    usage = getattr(result, "usage", None)
    if not isinstance(usage, dict):
        return 0
    return sum(
        value
        for key in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        )
        if isinstance(value := usage.get(key), int) and not isinstance(value, bool)
    )


class SessionAgent(Agent):
    """A role that keeps one `ClaudeSDKClient` session across rounds, so later
    turns remember what earlier ones already tried.

    When the session nears the context limit (or a turn fails because it hit
    it), the client is rebuilt and the turn is replayed with a recap, so a long
    automatic run never dies on a full context window."""

    role = ""
    _entered = False
    _context_size = 0
    _recap = ""
    _stalled = False

    def _open_session(self, options: ClaudeAgentOptions) -> None:
        self._session_options = options
        self._client = ClaudeSDKClient(options=options)

    def open(self, options: ClaudeAgentOptions) -> None:
        """Prepare the session for callers outside the agent hierarchy."""
        self._open_session(options)

    async def send(self, message: str) -> str:
        """One turn for callers outside the agent hierarchy."""
        return await self._turn(message)

    async def __aenter__(self):
        await self._client.__aenter__()
        self._entered = True
        return self

    async def __aexit__(self, *exc):
        self._entered = False
        await self._close(self._client, *exc)

    async def _close(self, client: object, *exc: object) -> None:
        """Close `client`; a close that fails must not mask the real error.

        Callers have already closed the receive iterator (`aclosing` in
        `_run_turn`), so an "already running" race only means a stray task."""
        try:
            await client.__aexit__(*exc)
        except RuntimeError as error:
            event = (
                "session_close_race"
                if _CLOSE_RACE.search(str(error))
                else "session_close_failed"
            )
            logger.warning(event, role=self.role, reason=str(error))
        except Exception as error:  # the process may already be gone
            logger.warning("session_close_failed", role=self.role, reason=str(error))

    async def _restart(self, reason: str = "reached its context limit") -> None:
        """Replace the full session with a fresh one carrying a short recap."""
        logger.warning(
            "session_recycled", role=self.role, context_tokens=self._context_size
        )
        old = self._client
        options = _fresh_options(self._session_options)
        self._session_options = options
        self._client = ClaudeSDKClient(options=options)
        if self._entered:
            await self._close(old, None, None, None)
            await self._client.__aenter__()
        self._context_size = 0
        self._recap = _restart_recap(reason)

    async def _turn(  # ruff: ignore[too-many-statements, too-many-branches, complex-structure]
        self, message: str
    ) -> str:
        """Send one message and return the assistant's text for that turn.

        A full context window or a crashed CLI process replaces the session and
        replays the turn, the same recovery one-shot queries get for crashes."""
        await self._restart_if_full()
        overflows = crashes = rebuilds = 0
        retries = ApiRetries(
            self.role,
            lambda: _max_wait(
                self.context.config, getattr(self._session_options, "cwd", None)
            ),
            model=getattr(self._session_options, "model", None),
        )
        while True:
            logger.info("session_turn_started", role=self.role)
            try:
                text = await self._run_turn(self._recap + message, retries)
            except _ContextOverflow:
                overflows += 1
                await self._recover_overflow(overflows)
                continue
            except _InvalidSequence as exc:
                rebuilds += 1
                await self._recover_sequence(exc, rebuilds)
                continue
            except ApiError as exc:
                if not await retries.handle(exc):
                    await self._restart("hit an API error")
                continue
            except (ProcessError, OSError, CLIConnectionError) as exc:
                crashes += 1
                if isinstance(exc, ProcessError):
                    await self._recover_crash(exc, crashes)
                else:
                    await self._recover_os_error(exc, crashes)
                continue
            self._recap = ""
            if self._stalled:
                self._stalled = False
                await self._restart("was closed after its result")
            logger.info("session_turn_finished", role=self.role)
            return text

    async def _restart_if_full(self) -> None:
        if self._entered and self._context_size > _SESSION_TOKEN_LIMIT:
            await self._restart()

    async def _recover_overflow(self, overflows: int) -> None:
        """Replace a session that ran out of context, or give up."""
        if overflows >= len(_TURN_ATTEMPTS) or not self._entered:
            raise RuntimeError(
                f"{self.role} session exceeded its context window"
            ) from None
        await self._restart()

    async def _recover_os_error(self, exc: BaseException, crashes: int) -> None:
        _check_os_retry(exc, self.role, crashes)
        await asyncio.sleep(_SDK_CRASH_RETRY_BACKOFF * 2 ** (crashes - 1))
        await self._restart("hit an operating-system error")

    async def _recover_sequence(self, exc: Exception, rebuilds: int) -> None:
        """Rebuild a session whose history the API refused, or park the run."""
        if rebuilds > _SEQUENCE_REBUILDS or not self._entered:
            raise _sequence_giveup(self.role) from exc
        await self._restart(_SEQUENCE_RECAP_REASON)

    async def _recover_crash(self, exc: ProcessError, crashes: int) -> None:
        """Replace a crashed session, or report a terminal process failure."""
        if (
            not _looks_like_a_crash(exc.exit_code)
            or not self._entered
            or crashes >= _SDK_CRASH_RETRY_ATTEMPTS
        ):
            raise RuntimeError(
                _process_error_message(
                    self.role,
                    exc,
                    crashed=_looks_like_a_crash(exc.exit_code),
                    attempt=crashes,
                )
            ) from exc
        logger.warning(
            "session_crash_retry",
            role=self.role,
            attempt=crashes,
            exit_code=exc.exit_code,
        )
        await asyncio.sleep(_SDK_CRASH_RETRY_BACKOFF * 2 ** (crashes - 1))
        await self._restart("ended unexpectedly")

    async def _run_turn(  # ruff: ignore[complex-structure, too-many-statements]
        self, message: str, retries: ApiRetries | None = None
    ) -> str:
        text = []
        last_call = 0
        api_error = None
        try:
            await self._client.query(message)
            guard = _watchdog(
                getattr(getattr(self, "context", None), "config", {}),
                getattr(self._session_options, "cwd", None),
                self.role,
                lambda: _client_pids(self._client),
            )
            stream = _watch_stream(
                self._client.receive_response(),
                lambda: _transport_alive(self._client),
                _STREAM_POLL_SECONDS,
                guard,
            )
            async with aclosing(stream):
                async for item in stream:
                    log_stream_message(self.role, item, options=self._session_options)
                    if retries is not None:
                        retries.note(item)
                    if isinstance(item, AssistantMessage):
                        api_error = item.error or api_error
                        text.extend(
                            block.text
                            for block in item.content
                            if isinstance(block, TextBlock)
                        )
                        if item.parent_tool_use_id is None:
                            last_call = _context_tokens(item) or last_call
                    elif isinstance(item, ResultMessage):
                        # The result's usage totals every API call of the turn; the
                        # last call alone is what the next turn's context starts at.
                        self._context_size = (
                            last_call or _context_tokens(item) or self._context_size
                        )
                        self._check_result(item, text[-1] if text else "", api_error)
        except ProcessError as exc:
            _classify_process_error(exc, text)
            raise
        self._stalled = guard.accepted  # CLI killed: the next turn needs a new one
        return "\n".join(text)

    def _check_result(
        self,
        result: ResultMessage,
        last_text: str = "",
        api_error: str | None = None,
    ) -> None:
        """A failed turn must fail, not hand its partial text back as success."""
        failed = getattr(result, "is_error", False) is True
        if not failed and getattr(result, "subtype", "success") == "success":
            return
        detail = str(getattr(result, "result", "") or "")
        _raise_if_invalid_sequence(assistant=detail)
        _raise_if_invalid_sequence(assistant=last_text)
        if _overflowed(
            getattr(result, "api_error_status", None), detail, last_text, api_error
        ):
            raise _ContextOverflow
        status = getattr(result, "api_error_status", None)
        if (api := _api_failure(status, api_error, detail, last_text)) is not None:
            raise api
        raise RuntimeError(
            f"{self.role} failed: {result.subtype}"
            + (f": {redact(detail)}" if detail else "")
        )


def _classify_process_error(exc: ProcessError, text: list[str]) -> None:
    """Raise the typed recovery signal a failed CLI process calls for, if any."""
    _raise_if_invalid_sequence(exc.stderr, exc, assistant=text[-1] if text else "")
    api = _api_failure(
        None, None, f"{exc.stderr or ''} {exc}", text[-1] if text else ""
    )
    if not exc.stderr and text:
        exc.stderr = text[-1]
    _redact_process_error(exc)
    if _overflowed(None, exc.stderr, exc, text[-1] if text else ""):
        raise _ContextOverflow from exc
    if api is not None:
        raise api from exc


class _ContextOverflow(Exception):
    """The SDK session ran out of context window."""


class ConfigLookups:
    """Model and lint lookups every `AgentContext` derives from `config`."""

    config: dict

    def model(self, role: str, agent: CustomAgent | None = None) -> str | None:
        """`[models].<role>` if set, else the definition's model, else the
        role's configured default (None: engine default) or the reviewer's."""
        models = self.config["models"]
        configured = models.get(role)
        if configured is not None:
            return configured
        if agent is not None and agent.model:
            return agent.model
        return models.get(role, models.get("reviewer"))

    def lint_commands(self) -> list[LintCommand]:
        return self.config["lint"]


class ProjectContext(ConfigLookups):
    """Config- and directory-only `AgentContext` for non-sprint flows.

    Built from project configuration and a directory alone, with no sprint
    object, plan file, or contract dependency -- used by review operations
    that don't loop a generator against a Sprint Contract, such as `cr`.
    """

    def __init__(self, repo_dir: Path, config: dict, *, use_worktree: bool = False):
        self.repo_dir = repo_dir
        self.config = config
        self.use_worktree = use_worktree

    def active_working_dir(self) -> Path:
        return self.repo_dir
