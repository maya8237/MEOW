"""Publish generated workflow copies where Claude Code discovers them."""

import subprocess
from pathlib import Path

from meow.project.custom.sources import git_ignored
from meow.project.home import is_home_dir

MARKER = "// meow-managed-workflow: "
SCOPES = ("project", "local", "user")
_EXCLUDE_START = "# MEOW local workflows"
_EXCLUDE_END = "# End MEOW local workflows"


def _folder(scope: str, project_dir: Path) -> Path:
    root = Path.home() if scope == "user" else project_dir
    return root / ".claude" / "workflows"


def _owner(path: Path) -> str | None:
    for line in path.read_text(encoding="utf-8").splitlines()[:3]:
        if line.startswith(MARKER):
            return line.removeprefix(MARKER)
    return None


def _exclude(project_dir: Path, names: list[str]) -> None:
    result = subprocess.run(
        ["git", "rev-parse", "--git-path", "info/exclude"],
        cwd=project_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return
    path = project_dir / result.stdout.strip()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    before, found, tail = text.partition(_EXCLUDE_START)
    if found:
        _, end, after = tail.partition(_EXCLUDE_END)
        if not end:
            raise ValueError(f"{path}: unfinished MEOW workflow exclude block")
        text = before + after.lstrip("\n")
    block = (
        "\n".join([
            _EXCLUDE_START,
            *[f"/.claude/workflows/{name}.js" for name in sorted(names)],
            _EXCLUDE_END,
        ])
        if names
        else ""
    )
    wanted = (
        text.rstrip("\n")
        + ("\n" if text and block else "")
        + block
        + ("\n" if block else "")
    )
    if wanted != (path.read_text(encoding="utf-8") if path.exists() else ""):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(wanted, encoding="utf-8")


def _remove_stale(targets, project_dir, scopes, apply):
    messages = []
    for scope in scopes:
        if scope != "user" and is_home_dir(project_dir):
            continue
        for path in _folder(scope, project_dir).glob("*.js"):
            if path not in targets and not path.is_symlink() and _owner(path) == scope:
                outcome = "copy removed" if apply else "stale copy"
                messages.append(f"{scope} workflow {path.stem}: {outcome}")
                if apply:
                    path.unlink()
    return messages


def _publish(path, workflow, project_dir, apply):
    scope = workflow.source.scope
    label = f"{scope} workflow {workflow.name} ({path})"
    if path.is_symlink() or (path.exists() and _owner(path) not in SCOPES):
        return [f"{label}: a user workflow already exists; left unchanged"]
    if scope == "project" and git_ignored(project_dir, path):
        return [f"{label}: ignored by git; project workflows must be shared"]
    first, _, body = workflow.file.read_text(encoding="utf-8").partition("\n")
    text = f"{first}\n{MARKER}{scope}\n{body}"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return []
    if apply:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    return [f"{label}: {'synced' if apply else 'out of date'}"]


def _protect_locals(project_dir, names=None):
    folder = _folder("local", project_dir)
    local = [
        p.stem
        for p in folder.glob("*.js")
        if not p.is_symlink() and _owner(p) == "local"
    ]
    _exclude(
        project_dir,
        local if names is None else [name for name in local if name in names],
    )


def workflow_registration(
    workflows, project_dir: Path, scopes=SCOPES, *, apply=False
) -> list[str]:
    """Report or publish JS workflows, preserving every unmarked user file."""
    project_dir = Path(project_dir)
    targets = {
        _folder(w.source.scope, project_dir) / f"{w.name}.js": w
        for w in workflows
        if w.source.scope in scopes
        and w.file.suffix == ".js"
        and (w.source.scope == "user" or not is_home_dir(project_dir))
    }
    if apply and not is_home_dir(project_dir):
        _protect_locals(
            project_dir, {w.name for w in workflows if w.source.scope == "local"}
        )
    messages = _remove_stale(targets, project_dir, scopes, apply)
    for path, workflow in targets.items():
        messages += _publish(path, workflow, project_dir, apply)
    if apply and not is_home_dir(project_dir):
        _protect_locals(project_dir)
    return messages
