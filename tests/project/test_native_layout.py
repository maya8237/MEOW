"""Native Claude sources work in place; legacy wrappers migrate without data loss."""

import subprocess
from pathlib import Path

import pytest

from meow.project.config import load_config
from meow.project.custom.registration import old_layout, sync_registration


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def skill(root, body="Body"):
    write(root / "SKILL.md", f"---\nname: team\ndescription: Team\n---\n{body}\n")


def sync(root):
    custom = load_config(root)["customizations"]
    return sync_registration(custom, root, Path.home() / ".meow")


def test_native_definitions_are_discovered_and_toml_references_still_work(project):
    skill(project / ".claude/skills/team")
    agent = project / ".claude/agents/helper.md"
    text = (
        "---\nname: helper\ndescription: Helps\ntools: Read, Grep\n---\n"
        "Help the user.\n"
    )
    write(agent, text)
    write(
        project / ".meow/config.toml",
        '[agent_skills]\ndefault=["team"]\n[models]\nhelper="sonnet"\n',
    )
    config = load_config(project)
    custom = config["customizations"]
    assert [s.name for s in custom.skills] == ["team"]
    assert custom.agent("helper").file == agent
    assert "helper" in [a.name for a in custom.agents_for("planner")]
    assert config["models"]["helper"] == "sonnet"
    assert config["agent_skills"]["default"] == ["team"]
    sync(project)
    assert agent.read_text() == text
    assert not (project / ".claude/skills/team/.meow-managed").exists()
    assert not any(
        p.name.startswith("meow")
        for p in (project / ".claude").rglob("*")
        if p.is_dir()
    )


def test_local_sources_publish_flat_and_remain_private(project):
    skill(project / ".meow/local/skills/team")
    sync(project)
    assert (project / ".claude/skills/team/SKILL.md").is_file()
    assert not (project / ".claude/skills/meow-local").exists()
    assert (
        subprocess.run(
            ["git", "check-ignore", "-q", ".claude/skills/team/SKILL.md"], cwd=project
        ).returncode
        == 0
    )


def test_migration_promotes_authored_skill_over_its_identical_generated_copy(project):
    old = project / ".claude/skills/meow-project"
    skill(old / "skills/team")
    skill(project / ".claude/skills/team")
    write(project / ".claude/skills/team/.meow-managed", "project\n")
    write(
        project / ".meow/config.toml",
        '# keep comment\n[custom]\nskills=[".claude/skills/meow-project/skills"]\n',
    )
    assert old_layout(project, apply=True)
    assert not old.exists()
    assert not (project / ".claude/skills/team/.meow-managed").exists()
    assert "# keep comment" in (project / ".meow/config.toml").read_text()
    assert old_layout(project, apply=True) == []
    sync(project)
    assert not old.exists()
    assert [s.name for s in load_config(project)["customizations"].skills] == ["team"]


def test_conflicting_user_skill_survives_and_original_is_archived(project):
    old = project / ".claude/skills/meow-project"
    skill(old / "skills/team", "Old source")
    skill(project / ".claude/skills/team", "User source")
    old_layout(project, apply=True)
    assert "User source" in (project / ".claude/skills/team/SKILL.md").read_text()
    archived = list((project / ".meow/migrations").rglob("SKILL.md"))
    assert any("Old source" in p.read_text() for p in archived)
    assert not old.exists()


def test_edited_generated_skill_is_archived_before_original_is_promoted(project):
    old = project / ".claude/skills/meow-project"
    skill(old / "skills/team", "Original source")
    target = project / ".claude/skills/team"
    skill(target, "Edited generated copy")
    write(target / ".meow-managed", "project\n")
    notices = old_layout(project, apply=True)
    assert any("edited copies archived" in line for line in notices)
    assert not (target / ".meow-managed").exists()
    sync(project)
    sync(project)
    assert "Original source" in (target / "SKILL.md").read_text()
    archived = list((project / ".meow/migrations").rglob("SKILL.md"))
    assert any("Edited generated copy" in p.read_text() for p in archived)


def test_only_generated_legacy_agents_are_moved(project):
    old = project / ".claude/agents/meow"
    write(
        old / "copy.md",
        "---\nname: copy\ndescription: Copy\nmeow-managed: project\n---\nBody\n",
    )
    write(old / "user.md", "---\nname: user\ndescription: User\n---\nMine\n")
    old_layout(project, apply=True)
    assert (project / ".claude/agents/copy.md").is_file()
    assert (old / "user.md").is_file()
    assert not (old / "copy.md").exists()


def test_native_skill_with_an_old_wrapper_name_is_never_removed_or_untracked(project):
    from meow.project.onboarding import protect_generated, repair_boundary

    path = project / ".claude/skills/meow-local/SKILL.md"
    skill(path.parent / "skills/team")
    protect_generated(project)
    old_layout(project, apply=True)
    write(path, "---\nname: meow-local\ndescription: Mine\n---\nMy own skill.\n")
    protect_generated(project)
    repair_boundary(project)
    subprocess.run(
        ["git", "add", ".claude/skills/meow-local/SKILL.md"], cwd=project, check=True
    )
    assert old_layout(project, apply=True) == []
    assert protect_generated(project) == []
    assert subprocess.check_output(
        ["git", "ls-files", "--", ".claude/skills/meow-local/SKILL.md"],
        cwd=project,
        text=True,
    ).strip()
    assert path.read_text().endswith("My own skill.\n")


def test_ownership_text_in_an_agent_body_does_not_make_it_generated(project):
    from meow.project.custom.agent_files import is_generated

    path = project / ".claude/agents/helper.md"
    text = (
        "---\nname: helper\ndescription: Mine\n---\n"
        "Example metadata:\nmeow-managed: project\n"
    )
    write(path, text)
    assert not is_generated(path)
    assert load_config(project)["customizations"].agent("helper").file == path
    sync(project)
    assert path.read_text() == text


def test_local_agent_override_does_not_rewrite_a_tracked_project_copy(project):
    text = 'description="Project"\nclaude_agent=true\nprompt="Project prompt"\n'
    write(project / ".meow/agents/scout.toml", text)
    sync(project)
    target = project / ".claude/agents/scout.md"
    shared = target.read_bytes()
    subprocess.run(["git", "add", ".claude/agents/scout.md"], cwd=project, check=True)
    write(project / ".meow/local/agents/scout.toml", text.replace("Project", "Private"))
    custom = load_config(project)["customizations"]
    assert custom.agent("scout").source.scope == "local"
    sync_registration(custom, project, Path.home() / ".meow")
    assert target.read_bytes() == shared
    assert b"Private" not in subprocess.check_output(
        ["git", "show", ":.claude/agents/scout.md"], cwd=project
    )


def test_bare_skill_config_names_are_deduplicated_and_keep_role_filters(project):
    from meow.agents.base import Agent, ProjectContext

    skill(project / ".claude/skills/team")
    write(
        project / ".meow/config.toml",
        '[agent_skills]\ndefault=["team"]\n'
        '[custom]\nskills=[{path=".claude/skills", roles=["generator"]}]\n',
    )
    config = load_config(project)
    agent = Agent(ProjectContext(project, config))
    assert agent.skills("generator") == ["meow-custom:team"]
    assert agent.skills("reviewer") == []


def test_local_skill_override_does_not_rewrite_a_tracked_project_copy(project):
    skill(project / "tools/skills/team", "Shared source")
    write(project / ".meow/config.toml", '[custom]\nskills=["tools/skills"]\n')
    sync(project)
    target = project / ".claude/skills/team/SKILL.md"
    shared = target.read_bytes()
    subprocess.run(["git", "add", str(target)], cwd=project, check=True)
    skill(project / ".meow/local/skills/team", "Private source")
    sync(project)
    sync(project)
    assert target.read_bytes() == shared
    assert b"Private" not in subprocess.check_output(
        ["git", "show", ":.claude/skills/team/SKILL.md"], cwd=project
    )
    assert (
        subprocess.run(
            ["git", "check-ignore", "--no-index", "-q", str(target)], cwd=project
        ).returncode
        == 1
    )


def test_legacy_agent_config_reference_survives_flattening(project):
    path = project / ".claude/agents/meow/helper.md"
    write(
        path,
        "---\nname: helper\ndescription: Generated\nmeow-managed: project\n---\nBody\n",
    )
    write(project / ".meow/config.toml", '[custom]\nagents=[".claude/agents/meow"]\n')
    old_layout(project, apply=True)
    assert load_config(project)["customizations"]
    assert not path.parent.exists()
