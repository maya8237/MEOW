# Hooks

Use Claude Code's JSON event/matcher/handler format in `<name>.json`, including
`hooks.json`. Whole files resolve local (`.meow/local/hooks/`) > project
(`.meow/hooks/`) > user (`~/.meow/hooks/`). Extra sources use `[custom].hooks`.
An empty higher-scope file (`{"hooks": {}}`) disables that named lower-scope file.

```json
{
  "description": "Check source edits",
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Write|Edit",
        "hooks": [
          {
            "type": "command",
            "command": "python scripts/guard.py",
            "timeout": 30
          }
        ]
      }
    ]
  }
}
```

Each event takes matcher groups with a `hooks` list of command handlers.
Matchers use Claude Code's regex substring matching; omit one to match all.
MEOW supports synchronous `command` handlers with `command` and optional positive
`timeout` seconds (default 30). Prompt/agent/HTTP and asynchronous handlers can
be configured directly in Claude settings; MEOW preserves those entries during
sync, but does not interpret them as its own command hooks.

## Execution and settings

The command receives event JSON on stdin, including `hook_event_name`, and runs
in the active directory. `CLAUDE_PROJECT_DIR`, `MEOW_HOOK`, `MEOW_EVENT`, and
`MEOW_ROLE` are available. `CLAUDE_PLUGIN_ROOT` is the containing plugin root
(the parent of `hooks/`, or the source folder for a flat JSON source).
Exit 2 blocks with stderr; exit 0 continues and may
return Claude hook JSON. In MEOW agents, `continue: false`, `decision: "block"`,
or `permissionDecision: "deny"` restrict the action; `systemMessage` and
`additionalContext` provide feedback. Hook output cannot bypass MEOW's permissions
or delivery gates. Timeouts and other failures are logged.

```bash
meow hooks sync          # register in Claude Code settings
meow hooks sync --check  # report registration problems without writing
meow sync               # skills, hooks, agents, and JS workflows
```

Hooks sync into `.claude/settings.json`, `.claude/settings.local.json`, or
`~/.claude/settings.json`, preserving other settings and user hooks. Generated
commands are marked with `MEOW_HOOK=`. Supported SDK events run through MEOW's
callbacks inside SDK agents; their settings copies skip those agents to avoid
duplicate execution. Native-only events, such as `SessionStart`, run in Claude
Code. The synced command works without MEOW installed.

Project commands run repository code: review them like build/test commands.
`meow native hook EVENT` dispatches command hooks with a payload on stdin;
`--role generator` adds applicable role-limited hooks.

## Existing TOML hooks and explicit migration

TOML hooks continue to load, with their existing whole-tool-name matching and
exit-code behavior:

```toml
description = "Guard generator edits"
event = "PreToolUse"
matcher = "Write|Edit"
command = "python scripts/guard.py"
roles = ["generator"]
```

`meow hooks migrate --check` previews conversion; `meow hooks migrate` applies
it. Conversion anchors old matchers to preserve their behavior and refuses
existing JSON destinations. Ordinary commands and sync do not convert files.

MEOW-only `roles` and `sprint_start`/`sprint_end` have no native Claude Code
counterpart, so their definitions remain TOML and migration reports the skip.
Lifecycle hooks are advisory, receive `run_id`, `request`, `work_dir` (and
`phase` at the end), and accept neither roles nor matchers.

## Remove the worktree only after successful delivery

For CLI runs, add `.meow/hooks/cleanup.toml`:

```toml
description = "Remove a successfully delivered worktree"
event = "sprint_end"
command = "python scripts/cleanup_delivered.py"
```

Create `scripts/cleanup_delivered.py` (Python's standard library is enough):

```python
import json
import re
import subprocess
import sys
from pathlib import Path

end = json.load(sys.stdin)
run_id = end["run_id"]
if end.get("phase") != "complete" or not re.fullmatch(r"[0-9a-f]{32}", run_id):
    sys.exit(0)
repo = Path(end["work_dir"])
record = json.loads((repo / ".meow/runs" / f"{run_id}.json").read_text())
delivery = record.get("delivery") or {}
pipeline = delivery.get("pipeline") or {}
if (
    record.get("phase") == "complete"
    and delivery.get("pushed") is True
    and pipeline.get("status") == "verified"
):
    subprocess.run(
        ["meow", "worktree", "clean", run_id, "--work-dir", str(repo)],
        cwd=repo,
        check=True,
    )
```

This deliberately retains review-only, paused, failed, cancelled, unpushed, and
unverified runs, including deliveries whose pipeline is pending or failed.
`worktree clean` also refuses uncommitted files, unpushed commits, unknown
upstreams, and paths outside MEOW's worktree root. It removes the worktree and
working files, keeping the pushed branch and the main checkout's run journal.

`sprint_end` is a CLI lifecycle event. Native Claude workflows do not fire it;
a native cleanup step must run after successful `meow native finalize`, using
the same journal checks and the project-root `worktree clean` command.
