"""Claude Code hooks.json files: event/matcher groups of command handlers."""

import json
import math
import re
from pathlib import Path

from meow.project.custom.hook_files import DEFAULT_TIMEOUT, SDK_EVENTS, read_hook_toml

NATIVE_EVENTS = (
    *SDK_EVENTS,
    "SessionStart",
    "SessionEnd",
    "SubagentStart",
    "PreCompact",
    "PostCompact",
    "Notification",
    "PermissionRequest",
    "TeammateIdle",
    "TaskCompleted",
    "ConfigChange",
    "WorktreeCreate",
    "WorktreeRemove",
    "InstructionsLoaded",
    "Elicitation",
    "ElicitationResult",
)
_HANDLER_KEYS = {"type", "command", "timeout"}


def _handler(data: object, path: Path) -> dict:
    if not isinstance(data, dict) or data.get("type") != "command":
        raise ValueError(
            f"{path}: MEOW hook handlers require type 'command'; "
            "configure prompt/agent handlers in Claude settings"
        )
    if extra := set(data) - _HANDLER_KEYS:
        raise ValueError(f"{path}: unsupported command handler fields: {sorted(extra)}")
    command = data.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError(f"{path}: command must be non-empty text")
    timeout = data.get("timeout", DEFAULT_TIMEOUT)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int | float)
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError(f"{path}: timeout must be a positive finite number")
    return {"command": command, "timeout": float(timeout)}


def _matcher(value: object, path: Path) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{path}: matcher must be text")
    try:
        re.compile(value)
    except re.error as exc:
        raise ValueError(f"{path}: invalid matcher: {exc}") from exc
    return value or None


def _group(group: object, path: Path) -> tuple[str | None, list]:
    if (
        not isinstance(group, dict)
        or set(group) - {"matcher", "hooks"}
        or not isinstance(group.get("hooks"), list)
    ):
        raise ValueError(f"{path}: entries need a hooks list and optional matcher")
    return _matcher(group.get("matcher"), path), group["hooks"]


def _document(path: Path) -> tuple[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if (
        not isinstance(data, dict)
        or set(data) - {"description", "hooks"}
        or not isinstance(data.get("hooks"), dict)
    ):
        raise ValueError(f"{path}: expected 'hooks' and optional 'description'")
    description = data.get("description", path.stem)
    if not isinstance(description, str) or not description.strip():
        raise ValueError(f"{path}: description must be non-empty text")
    return description, data["hooks"]


def read_hook_json(path: Path) -> list[dict]:
    """Flatten a Claude hooks document into resolved command hooks."""
    description, events = _document(path)
    found = []
    for event, groups in events.items():
        if event not in NATIVE_EVENTS or not isinstance(groups, list):
            raise ValueError(f"{path}: unsupported hook event or matcher list: {event}")
        event_slug = re.sub(r"(?<!^)(?=[A-Z])", "-", event).lower()
        for index, group in enumerate(groups, 1):
            matcher, handlers = _group(group, path)
            for number, handler in enumerate(handlers, 1):
                found.append({
                    "name": f"{path.stem}-{event_slug}-{index}-{number}",
                    "description": description,
                    "event": event,
                    "matcher": matcher,
                    "native_matcher": True,
                    **_handler(handler, path),
                })
    return found


def _converted(path: Path) -> str:
    data = read_hook_toml(path)
    if data["roles"] or data["event"] not in SDK_EVENTS:
        raise ValueError("MEOW role/lifecycle hooks have no Claude Code equivalent")
    handler = {
        "type": "command",
        "command": data["command"],
        "timeout": data["timeout"],
    }
    group = {"hooks": [handler]}
    if data["matcher"]:
        group["matcher"] = f"^(?:{data['matcher']})$"
    return (
        json.dumps(
            {"description": data["description"], "hooks": {data["event"]: [group]}},
            indent=2,
        )
        + "\n"
    )


def migrate_toml_hooks(directories: list[Path], apply: bool = True) -> list[str]:
    """Convert command hooks explicitly; MEOW-only lifecycle/role hooks stay TOML."""
    lines = []
    for directory in dict.fromkeys(directories):
        for path in sorted(directory.glob("*.toml")):
            target = path.with_suffix(".json")
            try:
                if target.exists():
                    raise ValueError(f"{target.name} already exists")
                text = _converted(path)
                if apply:
                    with target.open("x", encoding="utf-8", newline="\n") as handle:
                        handle.write(text)
                    path.unlink()
                lines.append(
                    f"{'migrated' if apply else 'will migrate'} {path} -> {target.name}"
                )
            except (OSError, ValueError) as exc:
                lines.append(f"skipped {path}: {exc}")
    return lines
