"""Native workflow publishing preserves user files and local git exclusions."""

import subprocess

from meow.project.config import load_config
from meow.project.custom.workflow_js import to_js
from meow.project.custom.workflow_sync import workflow_registration


def setup(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root


def write(root, scope="project"):
    folder = root / (".meow/local/workflows" if scope == "local" else ".meow/workflows")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "audit.js"
    path.write_text(
        to_js("audit", {"description": "Audit", "steps": []}), encoding="utf-8"
    )
    return path


def sync(root):
    return workflow_registration(
        load_config(root)["customizations"].workflows, root, apply=True
    )


def test_publishes_updates_and_removes_only_generated_workflows(tmp_path):
    root = setup(tmp_path)
    source = write(root)
    assert sync(root)
    target = root / ".claude/workflows/audit.js"
    assert "meow-managed-workflow: project" in target.read_text()
    assert sync(root) == []
    own = target.with_name("mine.js")
    own.write_text("my workflow")
    source.unlink()
    sync(root)
    assert not target.exists() and own.read_text() == "my workflow"


def test_never_overwrites_a_normal_claude_workflow(tmp_path):
    root = setup(tmp_path)
    write(root)
    target = root / ".claude/workflows/audit.js"
    target.parent.mkdir(parents=True)
    target.write_text("mine")
    assert any("left unchanged" in line for line in sync(root))
    assert target.read_text() == "mine"


def test_local_copy_is_ignored_and_project_copy_is_shared(tmp_path):
    root = setup(tmp_path)
    local = write(root, "local")
    sync(root)
    target = ".claude/workflows/audit.js"
    assert (
        subprocess.run(["git", "check-ignore", "-q", target], cwd=root).returncode == 0
    )
    write(root)
    local.unlink()
    sync(root)
    assert (
        subprocess.run(["git", "check-ignore", "-q", target], cwd=root).returncode == 1
    )
    assert "meow-managed-workflow: project" in (root / target).read_text()


def test_onboarded_project_still_ignores_local_workflows(tmp_path):
    from meow.project.onboarding import repair_boundary

    root = setup(tmp_path)
    repair_boundary(root)
    write(root, "local")
    sync(root)
    assert (
        subprocess.run(
            ["git", "check-ignore", "-q", ".claude/workflows/audit.js"], cwd=root
        ).returncode
        == 0
    )
