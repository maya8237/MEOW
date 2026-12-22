"""One command migrates remembered projects, with safe previews and partial failures."""

import subprocess
from pathlib import Path

import pytest

from meow.cli.cli import cli_main
from meow.project.custom.migration import detected_projects
from meow.project.repos import remember


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def project(path):
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    write(path / ".meow/config.toml", "# keep config\n")
    remember(path)
    return path


def definitions(root):
    write(root / ".meow/agents/helper.toml", 'description="Help"\nprompt="Help."\n')
    write(root / ".meow/workflows/custom.toml", 'description="Custom"\nsteps=[]\n')
    write(
        root / ".meow/hooks/done.toml",
        'description="Done"\nevent="Stop"\ncommand="echo done"\n',
    )


def run(root, *args, code=0):
    with pytest.raises(SystemExit) as result:
        cli_main(["migrate", *args, "--work-dir", str(root)])
    assert result.value.code == code


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_migrates_all_projects_user_definitions_and_layout_idempotently(
    tmp_path, capsys
):
    projects = [project(tmp_path / name) for name in ("first", "second")]
    for root in [Path.home(), *projects]:
        definitions(root)
    old = projects[0] / ".claude/skills/meow-project/skills/team/SKILL.md"
    write(old, "---\nname: team\ndescription: Team\n---\nInstructions\n")
    lifecycle = projects[1] / ".meow/hooks/delivered.toml"
    write(
        lifecycle,
        'description="Delivered"\nevent="sprint_end"\ncommand="echo delivered"\n',
    )
    run(tmp_path)
    for root in [Path.home(), *projects]:
        for folder, name, suffix in (
            ("agents", "helper", "md"),
            ("workflows", "custom", "js"),
            ("hooks", "done", "json"),
        ):
            assert (root / f".meow/{folder}/{name}.{suffix}").is_file()
            assert not (root / f".meow/{folder}/{name}.toml").exists()
    assert lifecycle.exists()
    assert not old.exists()
    assert (projects[0] / ".claude/skills/team/SKILL.md").exists()
    assert (Path.home() / ".claude/agents/helper.md").exists()
    assert (projects[0] / ".meow/config.toml").read_text() == "# keep config\n"
    assert "2 MEOW project(s)" in capsys.readouterr().out
    before = snapshot(tmp_path), snapshot(Path.home())
    run(tmp_path)
    assert before == (snapshot(tmp_path), snapshot(Path.home()))


def test_preview_is_read_only_including_registry_and_claude_settings(tmp_path, capsys):
    root = project(tmp_path / "repo")
    definitions(root)
    definitions(Path.home())
    write(root / ".claude/skills/meow-local/skills/team/SKILL.md", "Private\n")
    before = snapshot(tmp_path), snapshot(Path.home())
    run(root, "--check")
    assert before == (snapshot(tmp_path), snapshot(Path.home()))
    output = capsys.readouterr().out
    assert "will migrate" in output
    assert "obsolete wrapper" in output


def test_bad_project_does_not_stop_other_projects(tmp_path, capsys):
    bad = project(tmp_path / "bad")
    good = project(tmp_path / "good")
    write(bad / ".meow/agents/broken.toml", "not valid TOML !")
    definitions(good)
    run(tmp_path, code=1)
    assert (good / ".meow/agents/helper.md").exists()
    assert (bad / ".meow/agents/broken.toml").exists()
    assert "INCOMPLETE" in capsys.readouterr().out


def test_existing_destination_is_preserved_and_reported(tmp_path, capsys):
    root = project(tmp_path / "repo")
    definitions(root)
    target = root / ".meow/agents/helper.md"
    write(target, "---\nname: helper\ndescription: Mine\n---\nKeep me.\n")
    original = target.read_bytes()
    run(root, code=1)
    assert target.read_bytes() == original
    assert (root / ".meow/agents/helper.toml").exists()
    assert "already exists" in capsys.readouterr().out


def test_current_unregistered_project_is_detected_from_subdirectory(tmp_path):
    root = tmp_path / "repo"
    write(root / ".meow/config.toml", "")
    nested = root / "src/deep"
    nested.mkdir(parents=True)
    assert detected_projects(nested) == [root]
    assert detected_projects(tmp_path) == []


def test_linked_worktrees_collapse_to_the_owning_checkout(tmp_path):
    root = project(tmp_path / "repo")
    for args in (
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test"],
        ["add", "."],
        ["commit", "-qm", "Initial"],
        ["worktree", "add", "--detach", str(tmp_path / "linked")],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    linked = tmp_path / "linked"
    remember(linked)
    assert detected_projects(linked) == [root]
