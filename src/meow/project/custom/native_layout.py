"""Retire generated MEOW wrapper directories inside Claude's native folders."""

import shutil
from pathlib import Path

from meow.project.custom.agent_sync import _owner as agent_owner
from meow.project.custom.legacy import _archive
from meow.project.custom.sources import conventional_dir, scope_plugin_dir


def _directory(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink() and not path.is_junction()


def _skills(project_dir: Path, scope: str, apply: bool) -> list[str]:
    from meow.project.custom.legacy import _move_hooks, _move_skills

    old = project_dir / ".claude/skills" / f"meow-{scope}"
    if (
        not old.is_dir()
        or old.is_symlink()
        or old.is_junction()
        or (old / "SKILL.md").exists()
    ):
        return []
    if not apply:
        return [f"{scope} skills ({old}): obsolete wrapper; run meow sync"]
    target = conventional_dir(scope, "skills", project_dir, project_dir)
    kept, archived = _move_skills(old, target, project_dir)
    _move_hooks(old, scope_plugin_dir(scope, project_dir, project_dir))
    backup = _archive(old, project_dir)
    note = (
        f"; conflicts kept in {backup}" if kept else f"; old metadata kept in {backup}"
    )
    if archived:
        note += f"; edited copies archived to {', '.join(map(str, archived))}"
    return [f"{scope} skills: moved into {target}{note}"]


def _linked(project_dir: Path, name: str, apply: bool) -> list[str]:
    old = project_dir / ".claude/skills" / name
    if (
        not old.is_dir()
        or old.is_symlink()
        or old.is_junction()
        or (old / "SKILL.md").exists()
    ):
        return []
    if not apply:
        return [f"linked skills ({old}): obsolete wrapper; run meow sync"]
    return [f"linked skills ({old}): archived to {_archive(old, project_dir)}"]


def _move_agent(path, target, root):
    if target.exists():
        return f"; existing agent kept, old copy archived to {_archive(path, root)}"
    shutil.move(str(path), str(target))
    return ""


def _agents(project_dir: Path, scope: str, apply: bool) -> list[str]:
    root = Path.home() if scope == "user" else project_dir
    old = root / ".claude/agents" / ("meow-local" if scope == "local" else "meow")
    if not _directory(old):
        return []
    found = []
    for path in old.glob("*.md"):
        if path.is_symlink() or agent_owner(path) != scope:
            continue
        target = old.parent / path.name
        message = f"{scope} agent {path.stem}: move from {old} into {old.parent}"
        if apply:
            message += _move_agent(path, target, root)
        found.append(message)
    if apply and not any(old.iterdir()):
        old.rmdir()
    return found


def native_layout(project_dir: Path, apply: bool = False) -> list[str]:
    """Flatten recognized legacy wrappers; user-authored native files stay put."""
    found = []
    for scope in ("project", "local"):
        found += _skills(project_dir, scope, apply)
        found += _linked(project_dir, f"meow-{scope}-linked", apply)
        found += _agents(project_dir, scope, apply)
    return found + _agents(project_dir, "user", apply)
