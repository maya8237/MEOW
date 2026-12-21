"""Native hook config discovery, precedence, execution, and explicit migration."""

import asyncio
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from meow.cli.cli import cli_main
from meow.infrastructure.user_hooks import matching, run_hook, sdk_hooks
from meow.project.config import load_config
from meow.project.custom.hook_sync import sync_hook_plugins


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def document(*commands):
    return {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Write",
                    "hooks": [
                        {"type": "command", "command": command} for command in commands
                    ],
                }
            ]
        }
    }


@pytest.fixture
def project(tmp_path):
    project = tmp_path / "repo"
    project.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    return project


def resolved(project):
    return load_config(project)["customizations"].hooks


def test_native_config_runs_all_handlers_and_uses_substring_matchers(project):
    write(project / ".meow/hooks/guard.json", document("echo first", "echo second"))
    hooks = resolved(project)
    assert [h.command for h in hooks] == ["echo first", "echo second"]
    assert matching(hooks, {"tool_name": "NotebookWrite"}) == list(hooks)


def test_local_json_replaces_the_entire_project_definition(project):
    write(project / ".meow/hooks/guard.json", document("echo a", "echo b"))
    write(project / ".meow/local/hooks/guard.json", document("echo local"))
    assert [h.command for h in resolved(project)] == ["echo local"]


@pytest.mark.parametrize(
    "bad",
    [
        {"hooks": []},
        {"hooks": {"PreToolUse": [{}]}},
        {"hooks": {"PreToolUse": [{"matcher": "(", "hooks": []}]}},
        document(""),
        {
            "hooks": {
                "PreToolUse": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": "echo x",
                                "timeout": float("nan"),
                            }
                        ]
                    }
                ]
            }
        },
    ],
)
def test_malformed_native_config_fails_before_any_command(project, bad):
    write(project / ".meow/hooks/guard.json", bad)
    with pytest.raises(ValueError):
        resolved(project)


def test_sync_preserves_claude_hooks_and_native_matcher(project):
    own = {
        "model": "sonnet",
        "hooks": {"Stop": [{"hooks": [{"type": "prompt", "prompt": "Check work"}]}]},
    }
    path = project / ".claude/settings.json"
    write(path, own)
    write(project / ".meow/hooks/guard.json", document("echo ok"))
    sync_hook_plugins(resolved(project), project, Path.home() / ".meow", ("project",))
    saved = json.loads(path.read_text())
    assert saved["model"] == own["model"]
    assert saved["hooks"]["Stop"] == own["hooks"]["Stop"]
    assert saved["hooks"]["PreToolUse"][0]["matcher"] == "Write"


def command_for(output):
    return shlex.join([
        sys.executable,
        "-c",
        f"import json; print(json.dumps({output!r}))",
    ])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell quoting")
def test_native_command_output_denies_in_sdk_and_cannot_auto_approve(project):
    denied = {
        "hookSpecificOutput": {
            "permissionDecision": "deny",
            "permissionDecisionReason": "Generated file",
        }
    }
    write(project / ".meow/hooks/guard.json", document(command_for(denied)))
    (hook,) = resolved(project)
    result = asyncio.run(run_hook(hook, {}, project))
    assert result.blocking and result.stderr == "Generated file"
    allowed = {
        "hookSpecificOutput": {
            "permissionDecision": "allow",
            "additionalContext": "Reviewed",
        }
    }
    write(project / ".meow/hooks/guard.json", document(command_for(allowed)))
    hooks = sdk_hooks(resolved(project), project, "generator")
    callback = hooks["PreToolUse"][0].hooks[0]
    output = asyncio.run(callback({"tool_name": "Write"}, None, None))
    assert output == {"systemMessage": "Reviewed"}


def test_migration_is_explicit_dry_run_and_does_not_overwrite(project):
    path = project / ".meow/hooks/guard.toml"
    path.parent.mkdir(parents=True)
    text = (
        'description="Guard"\nevent="PreToolUse"\nmatcher="Write"\ncommand="echo ok"\n'
    )
    path.write_text(text)
    cli_main(["hooks", "migrate", "--check", "-d", str(project)])
    assert path.read_text() == text and not path.with_suffix(".json").exists()
    cli_main(["hooks", "migrate", "-d", str(project)])
    assert not path.exists()
    (hook,) = resolved(project)
    assert hook.matcher == "^(?:Write)$"
    assert matching([hook], {"tool_name": "NotebookWrite"}) == []
    path.write_text(text.replace("ok", "changed"))
    before = path.with_suffix(".json").read_bytes()
    cli_main(["hooks", "migrate", "-d", str(project)])
    assert path.exists() and path.with_suffix(".json").read_bytes() == before


def test_empty_local_hook_file_disables_the_project_file(project):
    write(project / ".meow/hooks/guard.json", document("echo project"))
    write(project / ".meow/local/hooks/guard.json", {"hooks": {}})
    assert resolved(project) == ()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell quoting")
def test_native_command_receives_source_root_and_event_payload(project):
    script = (
        "import os,json,sys; p=json.load(sys.stdin); "
        "print(json.dumps({'systemMessage': "
        "os.environ['CLAUDE_PLUGIN_ROOT']+'|'+p['hook_event_name']}))"
    )
    command = shlex.join([sys.executable, "-c", script])
    write(project / ".meow/hooks/guard.json", document(command))
    (hook,) = resolved(project)
    result = asyncio.run(run_hook(hook, {"tool_name": "Write"}, project))
    assert result.output == {"systemMessage": str(project / ".meow") + "|PreToolUse"}
