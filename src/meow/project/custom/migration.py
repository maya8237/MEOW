"""Migrate remembered MEOW projects and user definitions without stopping on errors."""

from pathlib import Path

from meow.infrastructure.worktree import main_repo
from meow.project.config import definition_dirs, load_config, user_config_path
from meow.project.custom.agent_markdown import migrate_toml_agents
from meow.project.custom.hook_json import migrate_toml_hooks
from meow.project.custom.registration import (
    check_registration,
    old_layout,
    repair_gitignore,
    sync_registration,
)
from meow.project.custom.workflow_js import migrate_toml_workflows
from meow.project.home import is_home_dir
from meow.project.repos import _saved

_CONVERTERS = {
    "agents": migrate_toml_agents,
    "workflows": migrate_toml_workflows,
    "hooks": migrate_toml_hooks,
}
_KEPT_HOOK = "MEOW role/lifecycle hooks have no Claude Code equivalent"


def detected_projects(working_dir: Path) -> list[Path]:
    """Remembered projects plus the current MEOW checkout; collapse linked worktrees."""
    candidates = [Path(repo) for repo in _saved()]
    for parent in (working_dir.resolve(), *working_dir.resolve().parents):
        if is_home_dir(parent):
            break
        if (parent / ".meow").is_dir():
            candidates.append(parent)
            break
    projects = []
    for candidate in candidates:
        root = _checkout(candidate)
        if root not in projects and not is_home_dir(root):
            projects.append(root)
    return projects


def _checkout(path: Path) -> Path:
    try:
        return main_repo(path).resolve()
    except (OSError, RuntimeError):
        return path.resolve()


def migrate_project(
    root: Path, seen: dict[str, set[Path]], *, check: bool
) -> tuple[list[str], bool]:
    """Apply layout, formats, and registration; preserve unsupported hooks."""
    lines = old_layout(root, apply=not check)
    failed = False
    for kind, convert in _CONVERTERS.items():
        directories = set(definition_dirs(root, kind)) - seen.setdefault(kind, set())
        converted = convert(sorted(directories), apply=not check)
        seen[kind].update(directories)
        lines.extend(converted)
        failed |= any(
            line.startswith("skipped ") and _KEPT_HOOK not in line for line in converted
        )
    if failed:
        return lines, True
    custom = load_config(root)["customizations"]
    user_dir = user_config_path().parent
    if not check:
        lines += repair_gitignore(root)
        scopes = ("user",) if is_home_dir(root) else ("project", "local")
        lines += sync_registration(custom, root, user_dir, scopes)
        lines += repair_gitignore(root)
    remaining = check_registration(custom, root, user_dir)
    if not is_home_dir(root):
        remaining = [line for line in remaining if not line.startswith("user ")]
    lines += remaining
    return list(dict.fromkeys(lines)), failed or (bool(remaining) and not check)


def migrate_all(working_dir: Path, *, check: bool = False) -> int:
    """Print per-project outcomes; return nonzero if any migration is incomplete."""
    projects = detected_projects(working_dir)
    print(f"Detected {len(projects)} MEOW project(s), plus user definitions.")
    failed = 0
    seen = {}
    for root in [Path.home(), *projects]:
        print(f"\n{'User definitions' if is_home_dir(root) else 'Project'}: {root}")
        try:
            lines, incomplete = migrate_project(root, seen, check=check)
            for line in lines:
                print(f"  {line}")
            failed += int(incomplete)
            print(
                "  INCOMPLETE"
                if incomplete
                else "  Preview complete"
                if check
                else "  OK"
            )
        except (OSError, ValueError, RuntimeError) as exc:
            failed += 1
            print(f"  FAILED: {exc}")
    action = "Preview" if check else "Migration"
    print(f"\n{action} finished: {failed} scope(s) incomplete.")
    return int(bool(failed))
