import contextlib
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from meow.project.onboarding import BOUNDARY

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "uninstall.py"
CANCELLED_EXIT_CODE = 130


@pytest.mark.parametrize("purge", [False, True])
def test_uninstall_preserves_other_settings_and_is_repeatable(tmp_path, purge):
    module = runpy.run_path(str(SCRIPT))
    root = tmp_path / ".meow"
    for name in (
        "bin/meow",
        "versions/0.1.5/runtime/python",
        "current-version",
        "config.toml",
        "plans/keep.md",
    ):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("keep")
    settings = tmp_path / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps({
            "enabledPlugins": {"meow@meow": True, "other@other": True},
            "extraKnownMarketplaces": {"meow": {}, "other": {}},
            "permissions": {"allow": ["Read"]},
        })
    )
    profile = tmp_path / ".bashrc"
    profile.write_text('echo hello\nexport PATH="$HOME/.meow/bin:$PATH"\n')
    # Exercise profile cleanup on every host without touching the real registry.
    module["uninstall"].__globals__["remove_path"] = module["remove_profiles"]
    module["uninstall"](tmp_path, purge=purge)
    module["uninstall"](tmp_path, purge=purge)
    assert not (root / "bin").exists()
    assert not (root / "versions").exists()
    assert not (root / "current-version").exists()
    assert (root / "config.toml").exists() is not purge
    assert (root / "plans/keep.md").exists() is not purge
    assert profile.read_text() == "echo hello\n"
    assert json.loads(settings.read_text()) == {
        "enabledPlugins": {"other@other": True},
        "extraKnownMarketplaces": {"other": {}},
        "permissions": {"allow": ["Read"]},
    }


def test_uninstall_stops_before_deleting_when_settings_are_invalid(tmp_path):
    module = runpy.run_path(str(SCRIPT))
    binary = tmp_path / ".meow/bin/meow"
    binary.parent.mkdir(parents=True)
    binary.write_text("keep")
    settings = tmp_path / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text("{invalid")
    with pytest.raises(ValueError):
        module["uninstall"](tmp_path)
    assert binary.exists()
    assert settings.read_text() == "{invalid"


def test_un_onboard_removes_project_setup_and_preserves_other_hooks(tmp_path):
    module = runpy.run_path(str(SCRIPT))
    project = tmp_path / "project"
    project.mkdir()
    (project / ".gitignore").write_text("dist/\n" + "\n".join(BOUNDARY) + "\n")
    (project / ".meow").mkdir()
    settings = project / ".claude/settings.local.json"
    settings.parent.mkdir()
    other = {"hooks": [{"type": "command", "command": "echo keep"}]}
    data = {
        "hooks": {"Stop": [other]},
        "enabledPlugins": {"meow-local@meow-local": True, "other@other": True},
    }
    settings.write_text(json.dumps(data))
    (project / ".meow/config.toml").write_text("max_rounds = 8")
    module["un_onboard"](project)
    module["un_onboard"](project)
    assert not (project / ".meow").exists()
    rules = (project / ".gitignore").read_text().splitlines()
    assert {"dist/", ".claude/settings.local.json", "!.claude/skills/"} <= set(rules)
    assert not any("meow" in rule for rule in rules)
    data = json.loads(settings.read_text())
    assert data["hooks"]["Stop"] == [other]
    assert data["enabledPlugins"] == {"other@other": True}


@pytest.mark.skipif(os.name != "nt", reason="Windows registry PATH")
def test_windows_path_preserves_other_entries_and_registry_type(tmp_path, monkeypatch):
    import ctypes

    module = runpy.run_path(str(SCRIPT))
    writes = []
    registry = SimpleNamespace(
        HKEY_CURRENT_USER=1,
        KEY_QUERY_VALUE=1,
        KEY_SET_VALUE=2,
        OpenKey=lambda *_: contextlib.nullcontext("key"),
        QueryValueEx=lambda *_: (f"C:\\other;{tmp_path / '.meow/bin'};C:\\keep", 2),
        SetValueEx=lambda *args: writes.append(args),
    )
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(ctypes.windll.user32, "SendMessageTimeoutW", lambda *_: 1)
    module["remove_path"](tmp_path)
    assert writes == [("key", "Path", 0, 2, "C:\\other;C:\\keep")]


def test_refuses_to_delete_outside_install_root(tmp_path):
    module = runpy.run_path(str(SCRIPT))
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(ValueError, match="outside"):
        module["remove_install"](outside, tmp_path / ".meow")
    assert outside.is_dir()


@pytest.mark.parametrize("extension", ["ps1", "sh"])
def test_script_entry_points_run_without_parameters(tmp_path, extension):
    shell = shutil.which("powershell" if extension == "ps1" else "sh")
    git_bash = (
        Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Git/bin/bash.exe"
    )
    if extension == "sh" and not shell and git_bash.is_file():
        shell = str(git_bash)
    if not shell:
        pytest.skip(f"No shell for {extension}")
    wrapper = tmp_path / f"uninstall.{extension}"
    shutil.copyfile(SCRIPT.with_suffix(f".{extension}"), wrapper)
    (tmp_path / "uninstall.py").write_text(
        "import json, sys; print(json.dumps(sys.argv[1:]))"
    )
    command = [shell, wrapper.as_posix()]
    if extension == "ps1":
        quoted = str(wrapper).replace("'", "''")
        command = [
            shell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            f"& '{quoted}'",
        ]
    result = subprocess.run(
        command,
        env={**os.environ, "MEOW_PYTHON": sys.executable},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "( o.o )   meow" in result.stdout
    assert json.loads(result.stdout.splitlines()[-1]) == []


@pytest.mark.parametrize("confirm", ["y", "n"])
def test_interactive_uninstall_only_changes_files_after_confirmation(
    tmp_path, monkeypatch, confirm
):
    module = runpy.run_path(str(SCRIPT))
    replies = iter(["y", str(tmp_path), "", confirm])
    calls = []
    monkeypatch.setattr("builtins.input", lambda _: next(replies))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    module["main"].__globals__.update(
        uninstall=lambda home, **kw: calls.append(("uninstall", kw["purge"])),
        un_onboard=lambda project: calls.append(("project", project)),
        find_scheduled=lambda: [],
        find_waiters=lambda: [],
    )
    assert module["main"]() == 0
    assert calls == (
        [("project", tmp_path), ("uninstall", True)] if confirm == "y" else []
    )


def test_non_interactive_uninstall_never_prompts_and_keeps_data(tmp_path, monkeypatch):
    module = runpy.run_path(str(SCRIPT))
    calls = []

    def no_input(_prompt):
        raise AssertionError("prompted")

    monkeypatch.setattr("builtins.input", no_input)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    module["main"].__globals__.update(
        uninstall=lambda home, **kw: calls.append(("uninstall", kw["purge"])),
        find_scheduled=lambda: [],
        find_waiters=lambda: [],
    )
    assert module["main"](["--non-interactive"]) == 0
    assert calls == [("uninstall", False)]


@pytest.mark.parametrize("interruption", [EOFError, KeyboardInterrupt])
def test_uninstall_cancellation_has_a_distinct_exit_code(
    monkeypatch, capsys, interruption
):
    module = runpy.run_path(str(SCRIPT))

    def cancel(_prompt):
        raise interruption

    monkeypatch.setattr("builtins.input", cancel)
    assert module["main"]() == CANCELLED_EXIT_CODE
    assert capsys.readouterr().out.strip() == "Cancelled."


@pytest.mark.parametrize("helper_exit", [CANCELLED_EXIT_CODE, 1])
def test_powershell_reports_errors_but_not_cancellation(tmp_path, helper_exit):
    shell = shutil.which("powershell")
    if not shell:
        pytest.skip("PowerShell is not available")
    wrapper = tmp_path / "uninstall.ps1"
    shutil.copyfile(SCRIPT.with_suffix(".ps1"), wrapper)
    (tmp_path / "uninstall.py").write_text(
        f"import sys; print('Cancelled.' if {helper_exit} == 130 else 'Error'); "
        f"sys.exit({helper_exit})"
    )
    quoted = str(wrapper).replace("'", "''")
    result = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            f"& '{quoted}'; exit $LASTEXITCODE",
        ],
        env={**os.environ, "MEOW_PYTHON": sys.executable},
        capture_output=True,
        text=True,
    )
    assert result.returncode == helper_exit
    assert ("MEOW uninstall failed" in result.stdout) is (helper_exit == 1)


def test_checkout_registration_outside_meow_is_kept(tmp_path):
    module = runpy.run_path(str(SCRIPT))
    checkout = tmp_path / "dev/plugin"
    checkout.mkdir(parents=True)
    settings = tmp_path / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps({
            "enabledPlugins": {"meow@meow": True},
            "extraKnownMarketplaces": {
                "meow": {"source": {"source": "directory", "path": str(checkout)}}
            },
        })
    )
    module["uninstall"](tmp_path)
    data = json.loads(settings.read_text())
    assert data["enabledPlugins"] == {"meow@meow": True}


def test_scheduled_runs_are_found_and_cancelled_on_linux(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("systemd units")
    module = runpy.run_path(str(SCRIPT))
    units = tmp_path / "systemd/user"
    units.mkdir(parents=True)
    schedule_id = "a" * 32
    for suffix in ("service", "timer"):
        (units / f"meow-{schedule_id}.{suffix}").write_text("")
    (units / "other.timer").write_text("")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    module["cancel_scheduled"].__globals__["subprocess"] = SimpleNamespace(
        run=lambda *a, **k: None, SubprocessError=Exception
    )
    assert module["find_scheduled"]() == [schedule_id]
    module["cancel_scheduled"]([schedule_id])
    assert sorted(path.name for path in units.iterdir()) == ["other.timer"]


def test_remembered_projects_are_offered(tmp_path, monkeypatch):
    module = runpy.run_path(str(SCRIPT))
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / ".meow").mkdir()
    repos = json.dumps([str(project)])
    (tmp_path / ".meow/repos.toml").write_text(f"repos = {repos}\n")
    replies = iter(["n", "y", ""])
    monkeypatch.setattr("builtins.input", lambda _: next(replies))
    assert module["ask_removal"](tmp_path) == (False, [project.resolve()], False)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('[install]\nlinker = "isolated"\nglobalStore = true\n', None),
        (
            '[install]\nlinker = "isolated"\nglobalStore = true\ncache = "x"\n'
            "[a]\nb = 1\n",
            '[install]\ncache = "x"\n[a]\nb = 1\n',
        ),
        (
            'install.linker = "isolated"\ninstall.globalStore = true\n[a]\nb = 1\n',
            "[a]\nb = 1\n",
        ),
    ],
)
def test_bunfig_shared_store_settings_are_reverted(tmp_path, before, after):
    module = runpy.run_path(str(SCRIPT))
    path = tmp_path / ".bunfig.toml"
    path.write_text(before)
    assert module["bunfig_configured"](path)
    assert module["revert_bunfig"](path)
    if after is None:
        assert not path.exists()
    else:
        assert path.read_text() == after


def test_profile_cleanup_removes_the_installer_blank_line(tmp_path):
    module = runpy.run_path(str(SCRIPT))
    profile = tmp_path / ".profile"
    profile.write_text('echo hi\n\nexport PATH="$HOME/.meow/bin:$PATH"\n')
    module["remove_profiles"](tmp_path)
    assert profile.read_text() == "echo hi\n"


def test_uninstall_refuses_python_inside_meow(tmp_path, monkeypatch):
    module = runpy.run_path(str(SCRIPT))
    monkeypatch.setattr(sys, "executable", str(tmp_path / ".meow/versions/x/python"))
    with pytest.raises(ValueError, match="outside"):
        module["check_python_location"](tmp_path / ".meow")


def test_published_skills_and_hook_entries_are_removed_but_the_users_stay(tmp_path):
    import importlib.util
    import json

    spec = importlib.util.spec_from_file_location(
        "uninstall_script", Path(__file__).parents[2] / "scripts" / "uninstall.py"
    )
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    skills = tmp_path / "skills"
    for name, managed in (("ours", True), ("mine", False)):
        (skills / name).mkdir(parents=True)
        (skills / name / "SKILL.md").write_text("x")
        if managed:
            (skills / name / ".meow-managed").write_text("project\n")
    settings = tmp_path / "settings.json"
    mine = {"hooks": [{"type": "command", "command": "echo mine"}]}
    ours = {"hooks": [{"type": "command", "command": "MEOW_HOOK=g true"}]}
    settings.write_text(
        json.dumps({"model": "x", "hooks": {"Stop": [mine], "PreToolUse": [ours]}})
    )

    script.remove_published_skills(skills)
    script.remove_hook_entries(settings)

    assert not (skills / "ours").exists() and (skills / "mine").is_dir()
    assert json.loads(settings.read_text()) == {"model": "x", "hooks": {"Stop": [mine]}}


def test_schedule_waiters_are_found_and_stopped(monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX ps")
    module = runpy.run_path(str(SCRIPT))
    token, other = "a" * 32, "b" * 32
    listing = (
        f" 11 /venv/bin/python -m meow _scheduled {token} -d /p --wait {other}\n"
        f" 12 /venv/bin/python -m meow _scheduled {token} --work-dir /p\n"
        " 13 vim notes.txt\n"
    )
    killed = []
    globals_ = module["find_waiters"].__globals__
    globals_["subprocess"] = SimpleNamespace(
        run=lambda *a, **k: SimpleNamespace(stdout=listing),
        SubprocessError=Exception,
    )
    globals_["os"] = SimpleNamespace(
        name="posix",
        getuid=os.getuid,
        getpid=os.getpid,
        kill=lambda pid, sig: killed.append(pid),
    )
    assert module["find_waiters"]() == [11]
    module["stop_waiters"]([11])
    assert killed == [11]


def test_uninstall_removes_generated_workflows_and_preserves_native_files(tmp_path):
    module = runpy.run_path(str(SCRIPT))
    folder = tmp_path / ".claude/workflows"
    folder.mkdir(parents=True)
    generated = folder / "meow.js"
    generated.write_text("export const meta = {}\n// meow-managed-workflow: project\n")
    own = folder / "mine.js"
    own.write_text("my workflow")
    module["remove_published_workflows"](folder)
    assert not generated.exists() and own.read_text() == "my workflow"


def test_uninstall_removes_owned_agents_but_preserves_user_prompts(tmp_path):
    module = runpy.run_path(str(SCRIPT))
    root = tmp_path / "agents"
    root.mkdir()
    owned = root / "copy.md"
    owned.write_text("---\nname: copy\nmeow-managed: project\n---\nBody\n")
    user = root / "mine.md"
    text = "---\nname: mine\ndescription: Mine\n---\nExample:\nmeow-managed: project\n"
    user.write_text(text)
    module["remove_published_agents"](root)
    assert not owned.exists() and user.read_text() == text
