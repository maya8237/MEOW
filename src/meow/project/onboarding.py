"""Repeatable base onboarding and read-only feature discovery for a project.

Sets up the shared MEOW boundary without any agent or prompt: the `.gitignore`
rules that keep `.meow/config.toml` trackable while ignoring runtime state, and
a minimal `.meow/config.toml`. Optional integrations are never configured here;
the `/onboard` skill offers those. Only the filesystem and `git` are touched.
"""

import hashlib
import json
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

import tomlkit

from meow.infrastructure.worktree import default_target_branch
from meow.project.command_detection import (
    detect_commands,
    setup_defaults,
)
from meow.project.config import _merge_config, config_paths
from meow.project.config_files import GENERATED_SKILL_PATHS
from meow.project.custom.flat_skills import local_skill_paths, write_exclude_block
from meow.project.custom.legacy import legacy_layout
from meow.project.home import is_home_dir
from meow.project.repos import remember

BOUNDARY = (
    ".meow/*",
    "!.meow/",
    "!.meow/config.toml",
    "!.meow/skills/",
    "!.meow/agents/",
    "!.meow/workflows/",
    "!.meow/hooks/",
    "!.claude/",
    "!.claude/skills/",
    "!.claude/agents/",
    "!.claude/commands/",
    "!.claude/rules/",
    "!.claude/workflows/",
    "!.claude/settings.json",
    ".claude/settings.local.json",
)
# Rules earlier versions wrote; dropped when the boundary is repaired (their
# folders are migrated by `custom.legacy`).
_LEGACY_RULES = (
    "!.meow/plugin/",
    "!.meow/.claude-plugin/",
    "!.meow/linked/",
    ".claude/agents/meow-local/",
    ".claude/skills/meow-local/",
    ".claude/skills/meow-project-linked/",
    ".claude/skills/meow-local-linked/",
)

CONFIG_RELPATH = ".meow/config.toml"
LOCAL_CONFIG_RELPATH = ".meow/config.local.toml"

SKIPPED_FEATURES = (
    "Jira",
    "GitLab",
    "GitHub",
    "Tester mode",
    "Worktree setup",
)

_BROAD = frozenset({".meow", ".meow/", "/.meow", "/.meow/"})
_STALE = _BROAD | frozenset(BOUNDARY) | frozenset(_LEGACY_RULES)
_EXPECTED_IGNORED = {
    ".meow/config.toml": False,
    ".meow/config.local.toml": True,
    ".meow/kits.lock": True,
    ".meow/local/kits.lock": True,
    ".meow/skills/x/SKILL.md": False,
    ".meow/agents/x.md": False,
    ".meow/workflows/x.js": False,
    ".meow/hooks/x.toml": False,
    ".meow/local/hooks/x.toml": True,
    ".meow/local/skills/x/SKILL.md": True,
    ".meow/runs/x.json": True,
    ".claude/settings.local.json": True,
    ".claude/settings.json": False,
    ".claude/skills/team/SKILL.md": False,
    ".claude/skills/team/scripts/check.py": False,
    ".claude/agents/team.md": False,
    ".claude/commands/team.md": False,
    ".claude/rules/team.md": False,
    ".claude/workflows/team.js": False,
    ".meow/hooks/hooks.json": False,
}


@dataclass(frozen=True)
class OnboardingReport:
    """What one onboarding pass changed and what it deliberately left alone."""

    files: tuple[str, ...]
    lint: str | None
    skipped: tuple[str, ...]
    error: str | None = None
    detected: tuple[tuple[str, str], ...] = ()
    ambiguous: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "files": list(self.files),
            "lint": self.lint,
            "skipped": list(self.skipped),
            "error": self.error,
            "detected": dict(self.detected),
            "ambiguous": list(self.ambiguous),
        }


def _git(root: Path, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, check=False
        )
    except OSError:
        return None


def _in_git_repo(root: Path) -> bool:
    result = _git(root, "rev-parse", "--is-inside-work-tree")
    return result is not None and result.returncode == 0


def _ignored(root: Path, relpath: str) -> bool | None:
    result = _git(root, "check-ignore", "-q", relpath)
    if result is None or result.returncode not in {0, 1}:
        return None
    return result.returncode == 0


def _text_boundary_ok(root: Path) -> bool:
    path = root / ".gitignore"
    if not path.is_file():
        return False
    rules = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if BOUNDARY[0] not in rules:
        return False
    start = len(rules) - 1 - rules[::-1].index(BOUNDARY[0])
    if tuple(rules[start : start + len(BOUNDARY)]) != BOUNDARY:
        return False
    return not _BROAD & set(rules[start + len(BOUNDARY) :])


def _git_boundary_ok(root: Path) -> bool:
    return all(_ignored(root, rel) is want for rel, want in _EXPECTED_IGNORED.items())


def boundary_ok(root: Path) -> bool:
    """True when the ignore boundary is present and (inside git) verified."""
    root = Path(root)
    if not _text_boundary_ok(root):
        return False
    return _git_boundary_ok(root) if _in_git_repo(root) else True


def repair_boundary(root: Path) -> bool:
    """Make `.gitignore` carry the ordered boundary; True if the file changed."""
    root = Path(root)
    if _text_boundary_ok(root):
        return False
    path = root / ".gitignore"
    raw = path.read_bytes().decode("utf-8") if path.is_file() else ""
    newline = "\r\n" if "\r\n" in raw else "\n"
    kept = [line for line in raw.splitlines() if line.strip() not in _STALE]
    path.write_bytes((newline.join([*kept, *BOUNDARY]) + newline).encode("utf-8"))
    return True


def _legacy_generated_paths(root: Path) -> tuple[str, ...]:
    return tuple(
        rel for rel in GENERATED_SKILL_PATHS if not (root / rel / "SKILL.md").is_file()
    )


def generated_paths(root: Path) -> tuple[str, ...]:
    """Legacy wrappers and owned local copies, never native user skill sources."""
    return (*_legacy_generated_paths(root), *local_skill_paths(Path(root)))


def _legacy_present(root: Path) -> bool:
    return any((root / rel).exists() for rel in _legacy_generated_paths(root))


def untrack_generated(root: Path) -> list[str]:
    """Stop tracking generated skill folders (files stay on disk); names removed."""
    root = Path(root)
    listed = _git(root, "ls-files", "-z", "--", *generated_paths(root))
    if listed is None or listed.returncode or not listed.stdout:
        return []
    names = [name for name in listed.stdout.split("\0") if name]
    removed = _git(root, "rm", "-q", "--cached", "--", *names)
    return names if removed is not None and removed.returncode == 0 else []


def _unignored_locals(root: Path) -> list[str]:
    return [
        f"local skill {rel} is not ignored by git; run: meow sync"
        for rel in local_skill_paths(root)
        if _ignored(root, f"{rel}/.meow-managed") is False
    ]


def generated_problems(root: Path) -> list[str]:
    """Read-only twin of `protect_generated`: what it would fix."""
    root = Path(root)
    if not any((root / rel).exists() for rel in generated_paths(root)):
        return []
    if not _in_git_repo(root):
        return []
    found = _unignored_locals(root)
    if _legacy_present(root) and not _text_boundary_ok(root):
        found.append(".gitignore: MEOW's rules for personal/linked skills are missing")
    listed = _git(root, "ls-files", "--", *generated_paths(root))
    if listed is not None and listed.stdout.strip():
        found.append("generated skill folders are tracked by git; run: meow sync")
    return found


def protect_generated(root: Path) -> list[str]:
    """Keep personal/generated skill folders out of git; returns what changed.

    Refresh legacy exclusions even after migration removes their folders;
    sync calls it again after creating private copies.
    """
    root = Path(root)
    if not _in_git_repo(root):
        return []
    changed = []
    write_exclude_block(
        root,
        "# >>> MEOW legacy generated folders",
        "# <<< MEOW legacy generated folders",
        [f"/{rel}/" for rel in _legacy_generated_paths(root) if (root / rel).exists()],
    )
    if not any((root / rel).exists() for rel in generated_paths(root)):
        return []
    if _legacy_present(root) and repair_boundary(root):
        changed.append(".gitignore: restored MEOW's rules (personal and linked skills)")
    untracked = untrack_generated(root)
    if untracked:
        changed.append(
            f"stopped tracking {len(untracked)} generated skill file(s) under "
            ".claude/skills/ (kept on disk)"
        )
    return changed


def detect_lint(root: Path) -> tuple[str, str] | None:
    """Return the project's established lint (command, fix flag), if any."""
    entries = detect_commands(Path(root)).defaults.get("lint", [])
    if not entries:
        return None
    return _lint_label(entries[0]), entries[0].get("fix_flag", "")


def _lint_label(entry: dict) -> str:
    command = " ".join([entry["command"], *entry.get("args", [])])
    return command.replace("npx --no-install eslint", "npx eslint")


def is_onboarded(root: Path) -> bool:
    """A project is onboarded with a shared config and a correct boundary."""
    root = Path(root)
    return (root / CONFIG_RELPATH).is_file() and boundary_ok(root)


def _config_text(
    lint: tuple[str, str] | None, existing: set[str], target: str | None
) -> str:
    """Minimal shared config, leaving out anything local/user config already sets."""
    lines = [
        "# Created automatically by meow on the first run.",
        "# This shared file is safe to commit; keep private values in the local",
        "# config or environment variables. See templates/meow-config.toml.example",
        "# for every option and the Integrations guide in `meow ui` or at "
        "https://maya8237.github.io/MEOW/ for feature setup.",
    ]
    if "max_rounds" not in existing:
        lines += [
            "",
            "# Maximum generator/reviewer rounds before MEOW pauses for review.",
            "max_rounds = 8",
        ]
    if "docs_dir" not in existing:
        lines += [
            "",
            "# Directory for MEOW-generated plans, reviews, and evidence.",
            'docs_dir = ".meow/plans"',
        ]
    if target is not None:
        lines += [
            "",
            "# Default PR/MR target; override per run with --target BRANCH.",
            "[delivery]",
            f'target_branch = "{target}"',
        ]
    return "\n".join(lines) + "\n"


def _local_config_text() -> str:
    """Documentation-only local config template; every setting stays commented."""
    return "\n".join([
        "# Optional machine- and user-specific MEOW settings for this project.",
        "# This file is ignored by Git and overrides .meow/config.toml locally.",
        "# Keep credentials in environment variables or this ignored file,",
        "# never in the shared project config.",
        "#",
        "# Examples (uncomment only what you need):",
        "# [agent_skills]",
        '# default = ["my-installed-skill"]',
        "# [custom]",
        '# skills = ["~/my-meow/skills"]',
        '# agents = ["~/my-meow/agents"]',
        "# [tester.mcp.env]",
        '# TOKEN = "$TOKEN"',
        "#",
        "# See templates/meow-config.toml.example and the Integrations guide in "
        "`meow ui` or at https://maya8237.github.io/MEOW/.",
        "",
    ])


def _verify(root: Path) -> str | None:
    if not _git_boundary_ok(root):
        return ".meow ignore boundary failed git check-ignore verification"
    return None


def _ignore_python_metadata(root: Path) -> None:
    """Keep editable-install artifacts out of commits without a tracked edit."""
    if not any((root / name).is_file() for name in ("pyproject.toml", "setup.py")):
        return
    result = _git(root, "rev-parse", "--git-path", "info/exclude")
    if result is None or result.returncode:
        return
    exclude = root / result.stdout.strip()
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if "*.egg-info/" not in existing.splitlines():
        exclude.parent.mkdir(parents=True, exist_ok=True)
        prefix = "" if not existing or existing.endswith("\n") else "\n"
        exclude.write_text(f"{existing}{prefix}*.egg-info/\n", encoding="utf-8")


def _apply(
    root: Path, lint: tuple[str, str] | None, files: list[str], *, write_config: bool
) -> str | None:
    if not _in_git_repo(root):
        return "not inside a git repository; ignore boundary could not be verified"
    _ignore_python_metadata(root)
    if repair_boundary(root):
        files.append(".gitignore")
    if legacy_layout(root, apply=True):
        files.append(".claude/skills")
    error = _verify(root)
    config = root / CONFIG_RELPATH
    if error is None and write_config and not config.is_file():
        tables = _config_tables(root)
        existing = {key for table in tables for key in table}
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            _config_text(
                lint,
                existing,
                None
                if any(
                    _present(table, ("delivery", "target_branch")) for table in tables
                )
                else default_target_branch(root),
            ),
            encoding="utf-8",
        )
        files.append(CONFIG_RELPATH)
    local = root / LOCAL_CONFIG_RELPATH
    if error is None and not local.is_file():
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text(_local_config_text(), encoding="utf-8")
        files.append(LOCAL_CONFIG_RELPATH)
    return error


def onboard_project(root: Path, *, write_config: bool = True) -> OnboardingReport:
    """Refresh the boundary and missing configs; preserve existing config files."""
    root = Path(root)
    if is_home_dir(root):
        raise ValueError(
            f"{root} is your home directory, not a project; run meow in a project "
            "folder (user-wide settings live in ~/.meow/config.toml)"
        )
    explicit: dict = {}
    for table in reversed(_config_tables(root)):
        explicit = _merge_config(explicit, table)
    detected = setup_defaults(root, explicit)
    lint_entries = detected.defaults.get("lint", [])
    lint = _lint_label(lint_entries[0]) if lint_entries else None
    files: list[str] = []
    try:
        error = _apply(root, None, files, write_config=write_config)
        if error is None:
            _bind_providers(root, detected.defaults, files)
    except (OSError, ValueError) as exc:
        error = str(exc)
    return OnboardingReport(
        tuple(files),
        lint,
        SKIPPED_FEATURES,
        error,
        tuple(detected.origins.items()),
        detected.ambiguous,
    )


def _bind_providers(root: Path, defaults: dict, files: list[str]) -> None:
    """Persist only missing references once; preserve TOML comments and settings."""
    references = {
        key: value
        for key, value in defaults.items()
        if key in {"jira", "gitlab", "github"}
    }
    if not references:
        return
    path = root / LOCAL_CONFIG_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    document = tomlkit.parse(
        path.read_text(encoding="utf-8") if path.is_file() else _local_config_text()
    )
    for provider, value in references.items():
        if provider not in document:
            document[provider] = tomlkit.table()
        document[provider]["mcp"] = value["mcp"]
    path.write_text(tomlkit.dumps(document), encoding="utf-8")
    state = _receipt_state(root)
    bindings = state.get("bindings", {})
    bindings.update({
        provider: _reference_hash(value["mcp"]["from"])
        for provider, value in references.items()
    })
    state["bindings"] = bindings
    (root / ".meow/setup-receipt.json").write_text(
        json.dumps(state, sort_keys=True), encoding="utf-8"
    )
    if LOCAL_CONFIG_RELPATH not in files:
        files.append(LOCAL_CONFIG_RELPATH)


def bind_provider_references(root: Path, providers: tuple[str, ...]) -> None:
    """Bind `providers` before their intake without creating tracked setup files.

    Best effort: when binding fails, the caller's config load reports the
    provider as not configured.
    """
    try:
        _bind_requested(Path(root), providers)
    except (OSError, ValueError):
        return


def _bind_requested(root: Path, providers: tuple[str, ...]) -> None:
    explicit: dict = {}
    for table in reversed(_config_tables(root)):
        explicit = _merge_config(explicit, table)
    detected = setup_defaults(root, explicit)
    references = {
        key: value for key, value in detected.defaults.items() if key in providers
    }
    if not references:
        return
    result = _git(root, "rev-parse", "--git-path", "info/exclude")
    if result is None or result.returncode:
        return
    exclude = root / result.stdout.strip()
    current = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    missing = [
        name
        for name in (LOCAL_CONFIG_RELPATH, ".meow/setup-receipt.json")
        if name not in current.splitlines()
    ]
    if missing:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(
            current.rstrip("\n") + "\n" + "\n".join(missing) + "\n", encoding="utf-8"
        )
    _bind_providers(root, references, [])


def _reference_hash(reference: str) -> str:
    return hashlib.sha256(reference.encode()).hexdigest()


def _receipt_state(root: Path) -> dict:
    try:
        state = json.loads(
            (root / ".meow/setup-receipt.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(state, dict):
        return {}
    if not isinstance(state.get("bindings"), dict):
        state["bindings"] = {}
    return state


def _reference_origins(root: Path, config: dict) -> dict:
    bindings = _receipt_state(root).get("bindings", {})
    origins = {}
    for provider in ("jira", "gitlab", "github"):
        table = config.get(provider, {})
        mcp = table.get("mcp", {}) if isinstance(table, dict) else {}
        reference = mcp.get("from") if isinstance(mcp, dict) else None
        if isinstance(reference, str) and bindings.get(provider) == _reference_hash(
            reference
        ):
            origins[provider] = "Claude MCP registration"
    return origins


def _receipt(root: Path, report: OnboardingReport) -> bool:
    explicit: dict = {}
    for table in reversed(_config_tables(root)):
        explicit = _merge_config(explicit, table)
    detected = setup_defaults(root, explicit)
    references = {
        provider: explicit.get(provider, {}).get("mcp", {}).get("from")
        for provider in ("jira", "gitlab", "github")
        if isinstance(explicit.get(provider), dict)
        and isinstance(explicit[provider].get("mcp"), dict)
    }
    fingerprint = hashlib.sha256(
        json.dumps([detected.defaults, references], sort_keys=True).encode()
    ).hexdigest()
    snapshot = {
        "fingerprint": fingerprint,
        "origins": detected.origins,
        "ambiguous": detected.ambiguous,
        "bindings": _receipt_state(root).get("bindings", {}),
    }
    encoded = json.dumps(snapshot, sort_keys=True)
    receipt = root / ".meow/setup-receipt.json"
    previous = receipt.read_text(encoding="utf-8") if receipt.is_file() else None
    changed = previous != encoded and bool(
        detected.defaults or detected.ambiguous or references or previous
    )
    if changed:
        receipt.write_text(encoded, encoding="utf-8")
        details = ", ".join(f"{key} ({origin})" for key, origin in report.detected)
        print(f"MEOW setup: {details or 'manifest checks refreshed'}", file=sys.stderr)
    return changed


def _receipt_changed(root: Path, report: OnboardingReport) -> bool:
    try:
        return _receipt(root, report)
    except OSError:
        return False


def onboard_if_needed(active_dir: Path, config_dir: Path) -> dict | None:
    """Onboard the config checkout without adding tracked edits to a task branch.

    `config_dir` is the checkout MEOW reads config from (the main checkout for a
    linked worktree). A config already there is never duplicated. Returns a dict
    (with `error` set on failure), or None when nothing needed doing.
    """
    active_dir, config_dir = Path(active_dir), Path(config_dir)
    if is_home_dir(config_dir) or is_home_dir(active_dir):
        return None  # the home directory is the user scope, never a project
    if not is_onboarded(config_dir) and is_onboarded(active_dir):
        config_dir = active_dir
    write_config = not (config_dir / CONFIG_RELPATH).is_file()
    try:
        report = onboard_project(config_dir, write_config=write_config)
    except (OSError, ValueError, RuntimeError) as exc:
        return {"files": [], "lint": None, "skipped": [], "error": str(exc)}
    if report.error is None:
        remember(config_dir)
        changed = _receipt_changed(config_dir, report)
        if not report.files and not changed:
            return None
    return report.to_dict()


_GUIDE = "the Integrations guide in `meow ui` or at https://maya8237.github.io/MEOW/"
# Add optional capabilities here when introducing them, so installer and skill
# reruns discover the same current options without storing an onboarding version.
# Then decide in `announcements.py` whether `meow --update` announces each one;
# announce only steps `/meow:onboard` walks through, updating the skill with it.
_GAPS: dict[str, tuple[tuple[str, ...], str]] = {
    "jira": (
        ("jira",),
        f"Run `meow onboard --mcp atlassian` once per user ({_GUIDE}), set [jira] "
        "project_key, run `meow native verify`, then `meow run --jira ISSUE-KEY`.",
    ),
    "gitlab": (
        ("gitlab",),
        f"Run `meow onboard --mcp gitlab` once per user ({_GUIDE}), "
        "then `meow review --gitlab <url>`.",
    ),
    "github": (
        ("github",),
        f"Register a GitHub MCP server for your user in Claude ({_GUIDE}), "
        "then `meow review --github <url>`.",
    ),
    "tester_tests": (
        ("tester", "tests"),
        "Add [[tester.tests]] commands, verify with `meow native verify`, "
        "and note that explicit tests enable Tester mode unless auto_test = false; "
        "detected tests run deterministic checks only.",
    ),
    "tester_write_tests": (
        ("tester", "write_tests"),
        "Set write_tests = true under [tester] so the tester adds new tests "
        "for the change (off by default).",
    ),
    "tester_mcp": (
        ("tester", "mcp"),
        "Add [[tester.mcp]] launchers for the tester role, then `meow native verify`.",
    ),
    "tester_browser": (
        ("tester", "browser"),
        f"Add [tester.browser] ({_GUIDE}) for browser-driven checks.",
    ),
    "tester_dev_server": (
        ("tester", "dev_server"),
        f"Add [[tester.dev_server]] ({_GUIDE}) with {{port}} in the command and "
        "ready_url (MEOW picks a free port; pass it with your framework's port "
        "flag), then run `meow native verify --preflight`.",
    ),
    "tester_browser_launch": (
        ("tester", "browser_channel"),
        "Select the tester's browser: browser_channel (e.g. chrome), "
        "browser_executable, or browser_playwright = true, then run "
        "`meow native verify --preflight`.",
    ),
    "build": (("build",), "Add [[build]] commands that must pass before delivery."),
    "lint": (
        ("lint",),
        "Add [[lint]] using the project's established command and real fix flag.",
    ),
    "models": (("models",), f"Configure role-specific [models] ({_GUIDE})."),
    "workflow": (
        ("workflow",),
        "Select [workflow].default or use `/meow:customize` (see the Workflows "
        "guide in `meow ui` or at https://maya8237.github.io/MEOW/).",
    ),
    "orchestrator": (
        ("orchestrator",),
        "Configure [orchestrator] for multi-sprint runs (see the Orchestration "
        "guide in `meow ui` or at https://maya8237.github.io/MEOW/).",
    ),
    "delivery": (
        ("delivery", "target_branch"),
        "Choose [delivery].target_branch (existing dev, otherwise master by default); "
        "--target overrides it per run.",
    ),
    "worktree_setup": (
        ("worktree_setup",),
        "Add [worktree_setup] copy/commands, verified in a disposable worktree.",
    ),
    "permissions": (
        ("permissions",),
        "Add [permissions] rules to constrain what roles may run.",
    ),
    "agent_skills": (
        ("agent_skills",),
        "Add [agent_skills] to give roles extra installed skills.",
    ),
    "custom": (
        ("custom",),
        "Add [custom] skill and agent directories (`/meow:customize`).",
    ),
}


def _nonempty(value: object) -> bool:
    if isinstance(value, dict):
        return any(_nonempty(item) for item in value.values())
    return bool(value)


def _present(table: dict, path: tuple[str, ...]) -> bool:
    value: object = table
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return _nonempty(value)


def _config_tables(root: Path) -> list[dict]:
    tables = []
    for path in config_paths(root):
        try:
            tables.append(tomllib.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return tables


def _user_scope_providers() -> set[str]:
    """Providers with exactly one server registered at Claude's user scope."""
    from meow.project.mcp_registry import _provider_matches, user_scope_servers

    matches = _provider_matches(user_scope_servers())
    return {provider for provider, names in matches.items() if len(names) == 1}


def feature_gaps(root: Path) -> dict[str, dict]:
    """Report which optional capabilities the project has configured.

    Merge explicit settings with normal config priority, including appended
    skills. Presence is not verification; secret values never enter the result.
    """
    root = Path(root)
    tables = _config_tables(root)
    config: dict = {}
    for table in reversed(tables):
        config = _merge_config(config, table)
    detected = setup_defaults(root, config)
    config = _merge_config(detected.defaults, config)
    references = _reference_origins(root, config)
    user_scope = _user_scope_providers()
    gaps = {
        key: {
            "configured": _present(config, path),
            "enable": enable,
            "detected": ".".join(path) in detected.origins
            or key in references
            or key in user_scope
            or f"{key}.mcp" in detected.origins,
            "verified": False,
            "ambiguous": [
                hint for hint in detected.ambiguous if hint.startswith(f"{key}:")
            ],
        }
        for key, (path, enable) in _GAPS.items()
    }
    gaps["tester_browser_launch"]["configured"] = any(
        _present(config, ("tester", key))
        for key in ("browser_channel", "browser_executable", "browser_playwright")
    )
    # Runtime accumulates custom sources from every layer before merging config.
    gaps["custom"]["configured"] = any(_present(table, ("custom",)) for table in tables)
    return gaps
