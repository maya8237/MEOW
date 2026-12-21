"""Aggregate API of the agent-free helpers behind `meow native ...`.

In native mode the Claude Code session plays planner/generator itself; these
helpers supply the facts it cannot derive reliably from prose: parsed config,
worktree resolution, plan/review lookup, lint, verdicts, round counter,
checkpoints and role prompts. `native_cli` prints their results as JSON.
Nothing here starts the Agent SDK.
"""

import asyncio
import os
import shutil
from dataclasses import asdict
from pathlib import Path

from meow.infrastructure.worktree import _push_branch
from meow.native.native_custom import custom, stage, workflow
from meow.native.native_hooks import HookOptions, hook
from meow.native.native_lint import LintOptions, lint
from meow.native.native_prepare import (
    PrepareOptions,
    latest_plan,
    latest_review,
    prepare,
    verdict,
)
from meow.native.native_prompt import PROMPT_ROLES, role_prompt
from meow.native.native_state import checkpoint, finalize, round_state
from meow.project.command_policy import split_command
from meow.project.config import (
    config_paths,
    config_root,
    load_config,
    user_config_path,
)
from meow.project.config_env import unresolved_environment_references
from meow.project.config_models import resolve_command_cwd
from meow.project.custom.agent_sync import check_agent_registration
from meow.project.custom.hook_sync import check_hook_registration
from meow.project.custom.registration import old_layout
from meow.project.custom.rendering import effective_models
from meow.project.custom.sources import unshared_project_dirs
from meow.project.custom.sync import check_skill_registration
from meow.project.custom.workflow_sync import workflow_registration
from meow.project.onboarding import boundary_ok, feature_gaps, is_onboarded
from meow.project.tester_setup import inferred_tester_lines

__all__ = [
    "PROMPT_ROLES",
    "HookOptions",
    "LintOptions",
    "PrepareOptions",
    "checkpoint",
    "custom",
    "finalize",
    "hook",
    "latest_plan",
    "latest_review",
    "lint",
    "onboard_status",
    "prepare",
    "push",
    "role_prompt",
    "round_state",
    "stage",
    "verdict",
    "verify",
    "workflow",
]


def onboard_status(root: Path) -> dict:
    """Deterministic facts for the `/onboard` add-on check."""
    return {
        "onboarded": is_onboarded(root),
        "config_exists": (root / ".meow" / "config.toml").is_file(),
        "boundary_ok": boundary_ok(root),
        "gaps": feature_gaps(root),
    }


def push(active_dir: Path, branch: str) -> dict:
    _push_branch(active_dir, branch)
    return {"branch": branch, "pushed": True}


def verify(
    working_dir: Path,
    active_dir: Path | None = None,
    *,
    run_lint: bool = True,
    preflight: bool = False,
) -> dict:
    """Validate all supported config sections and their local prerequisites.

    With ``preflight`` the tester setup is also exercised: it starts the dev
    server and a headless browser, which plain verification never does.
    """
    root = config_root(working_dir, active_dir)
    config = load_config(root)
    integrations = {
        "jira": _verify_jira(config),
        "gitlab": _verify_gitlab(config),
        "github": _verify_github(config),
    }
    paths = config_paths(root)
    result = {
        "valid": True,
        "project_dir": str(working_dir.resolve()),
        "config_file": str(paths[0].resolve()) if paths else None,
        "docs_dir": config["docs_dir"],
        "max_rounds": config["max_rounds"],
        "lint_timeout": config["lint_timeout"],
        "lint": [
            {
                "command": command.command,
                "fix_flag": command.fix_flag,
                "per_file": command.per_file,
                "gate": command.gate,
            }
            for command in config["lint"]
        ],
        "models": effective_models(config),
        "tester": _verify_tester(config, active_dir or working_dir),
        "integrations": integrations,
        "skill_registration": check_skill_registration(
            config["customizations"].skills, working_dir, user_config_path().parent
        ),
        "hook_registration": check_hook_registration(
            config["customizations"].hooks, working_dir, user_config_path().parent
        ),
        "agent_registration": check_agent_registration(
            config["customizations"].catalog,
            working_dir,
            user_config_path().parent,
            picks=config["customizations"].claude_builtins,
        ),
        "workflow_registration": workflow_registration(
            config["customizations"].workflows, working_dir
        ),
        "unshared_definitions": unshared_project_dirs(working_dir),
        "old_layout": old_layout(working_dir),
    }
    if preflight:
        from meow.infrastructure import tester_preflight

        checks = asyncio.run(
            tester_preflight.run_preflight(active_dir or working_dir, config)
        )
        result["preflight"] = [asdict(check) for check in checks]
        result["preflight_ok"] = all(check.status != "fail" for check in checks)
        result["inferred"] = inferred_tester_lines(config)
    if run_lint:
        lint_result = lint(
            working_dir,
            active_dir or working_dir,
            LintOptions(all_blocking=False),
        )
        result["lint_result"] = lint_result
        result["lint_passed"] = bool(lint_result.get("clean", False))
    return result


def _verify_tester(config: dict, active_dir: Path) -> dict:
    """Report tester config and local launch prerequisites without execution."""
    tester = config["tester"]
    tests = [_verify_command(item, active_dir) for item in tester["tests"]]
    servers = [_verify_command(item, active_dir) for item in tester["dev_server"]]
    mcp = []
    for entry in tester["mcp"]:
        command = entry["command"]
        unresolved = _unresolved_env(entry["env"])
        mcp.append({
            "name": entry["name"],
            "command": command,
            "args": entry["args"],
            "status": _launcher_status(command, unresolved),
            "unresolved_environment": unresolved,
        })

    architecture_paths = [
        active_dir / "docs" / "ARCHITECTURE.md",
        *(active_dir / path for path in tester["architecture_files"]),
    ]
    unique_paths = list(dict.fromkeys(path.resolve() for path in architecture_paths))
    architecture = []
    for path in unique_paths:
        exists = path.is_file()
        architecture.append({
            "path": str(path),
            "exists": exists,
            "readable": exists and os.access(path, os.R_OK),
        })
    return {
        "configured": bool(
            tests
            or servers
            or mcp
            or tester["test_dirs"]
            or tester["base_url"]
            or tester["architecture_files"]
        ),
        "tests": tests,
        "dev_servers": servers,
        "mcp": mcp,
        "test_dirs": [str(path) for path in tester["test_dirs"]],
        "test_directories": [
            {
                "path": str(path),
                "exists": (active_dir / path).is_dir(),
            }
            for path in tester["test_dirs"]
        ],
        "base_url": tester["base_url"],
        "architecture": architecture,
        "architecture_available": any(item["readable"] for item in architecture),
        "connection_tested": False,
    }


def _verify_command(command, active_dir: Path) -> dict:
    """Check command cwd and launcher without starting the command."""
    unresolved = _unresolved_env(command.env or {})
    try:
        cwd = resolve_command_cwd(active_dir, command.cwd)
        executable = split_command(command.command)[0]
        available = bool(shutil.which(executable))
        status = _launcher_status(executable, unresolved)
    except (OSError, ValueError) as exc:
        cwd = active_dir / command.cwd
        available = False
        status = "invalid_cwd"
        error = str(exc)
    else:
        error = None
    result = {
        "cwd": str(cwd),
        "command": command.command,
        "args": list(command.args),
        "launcher_available": available,
        "status": status,
        "unresolved_environment": unresolved,
    }
    if error:
        result["error"] = error
    if hasattr(command, "gate"):
        result["gate"] = command.gate
    return result


def _unresolved_env(environment: dict[str, str]) -> list[str]:
    """List missing variable names without returning configured values."""
    return unresolved_environment_references(environment)


def _launcher_status(command: str, unresolved: list[str]) -> str:
    if not shutil.which(command):
        return "command_unavailable"
    return "missing_environment" if unresolved else "ready_unchecked"


def _verify_mcp(
    name: str,
    mcp_config: object,
    *,
    required_env: tuple[str, ...] = (),
    config_env: dict | None = None,
) -> dict:
    """Report MCP config and local launch prerequisites without connecting."""
    if not isinstance(mcp_config, dict):
        return _not_configured()

    command, args = mcp_config.get("command"), mcp_config.get("args", [])
    env_config = config_env or {}
    if not isinstance(env_config, dict):
        env_config = {}
    environment = {**os.environ, **env_config}
    config_complete = isinstance(command, str) and bool(command.strip())
    command_available = bool(shutil.which(command)) if config_complete else False
    args_valid = isinstance(args, list) and all(
        isinstance(argument, str) for argument in args
    )
    missing_env = [key for key in required_env if not environment.get(key)]
    unresolved_env = unresolved_environment_references(env_config)

    if not config_complete or not args_valid:
        status = "invalid_config"
    elif not command_available:
        status = "command_unavailable"
    elif missing_env or unresolved_env:
        status = "missing_environment"
    else:
        status = "ready_unchecked"

    return {
        "configured": True,
        "status": status,
        "command": command,
        "command_available": command_available,
        "args_valid": args_valid,
        "args_count": len(args) if isinstance(args, list) else None,
        "environment_keys": sorted(env_config),
        "required_environment_missing": missing_env,
        "referenced_environment_missing": sorted(set(unresolved_env)),
        "connection_tested": False,
        "connection_note": (
            "Configuration and local launch prerequisites were checked. "
            "Remote MCP authentication/connectivity requires an actual MCP "
            "tool call and was not tested by this read-only command."
        ),
    }


def _not_configured() -> dict:
    return {
        "configured": False,
        "status": "not_configured",
        "connection_tested": False,
    }


def _resolved_provider(config: dict, provider: str) -> dict:
    """Resolve a reference or user-scope server without exposing launch data."""
    from meow.project.mcp_registry import provider_mcp_config

    section = config.get(provider)
    section = section if isinstance(section, dict) else {}
    mcp = section.get("mcp")
    if "mcp" in section and not (isinstance(mcp, dict) and "from" in mcp):
        return config
    try:
        resolved = provider_mcp_config(config, provider)
    except ValueError:
        if "mcp" not in section:
            return config  # nothing registered: still "not configured"
        resolved = {}
    return {**config, provider: {**section, "mcp": resolved, "_reference": True}}


def _verify_jira(user_config: dict) -> dict:
    user_config = _resolved_provider(user_config, "jira")
    jira = user_config.get("jira")
    if not isinstance(jira, dict):
        return {
            "configured": False,
            "status": "not_configured",
            "mcp": _not_configured(),
        }
    mcp_config = jira.get("mcp")
    mcp_env = mcp_config.get("env", {}) if isinstance(mcp_config, dict) else {}
    mcp = _verify_mcp(
        "jira",
        mcp_config,
        required_env=() if jira.get("_reference") else ("JIRA_URL",),
        config_env=mcp_env,
    )
    project_key_configured = bool(jira.get("project_key"))
    mcp["project_key_configured"] = project_key_configured
    if jira.get("_reference"):
        mcp.pop("command", None)
    return {
        "configured": bool(jira.get("mcp")),
        "status": mcp["status"],
        "project_key_configured": project_key_configured,
        "branch_prefix": jira.get("branch_prefix", "issue/"),
        "mcp": mcp,
    }


def _verify_gitlab(user_config: dict) -> dict:
    user_config = _resolved_provider(user_config, "gitlab")
    gitlab = user_config.get("gitlab")
    if not isinstance(gitlab, dict):
        return {
            "configured": False,
            "status": "not_configured",
            "mcp": _not_configured(),
        }
    mcp = gitlab.get("mcp")
    mcp_env = mcp.get("env", {}) if isinstance(mcp, dict) else {}
    check = _verify_mcp(
        "gitlab",
        mcp,
        required_env=() if gitlab.get("_reference") else ("GITLAB_URL", "GITLAB_TOKEN"),
        config_env=mcp_env,
    )
    if gitlab.get("_reference"):
        check.pop("command", None)
    return {
        "configured": bool(mcp),
        "status": check["status"],
        "mcp": check,
    }


def _verify_github(user_config: dict) -> dict:
    user_config = _resolved_provider(user_config, "github")
    github = user_config.get("github")
    if not isinstance(github, dict):
        return {
            "configured": False,
            "status": "not_configured",
            "mcp": _not_configured(),
        }
    mcp = github.get("mcp")
    mcp_env = mcp.get("env", {}) if isinstance(mcp, dict) else {}
    check = _verify_mcp(
        "github",
        mcp,
        required_env=()
        if github.get("_reference")
        else ("GITHUB_PERSONAL_ACCESS_TOKEN",),
        config_env=mcp_env,
    )
    if github.get("_reference"):
        check.pop("command", None)
    return {
        "configured": bool(mcp),
        "status": check["status"],
        "mcp": check,
    }
