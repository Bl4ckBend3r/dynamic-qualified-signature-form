"""Tests for the guarded Graphify hook installer.

Graphify is not a project dependency, so a stand-in executable replays its hook
file behaviour. Guard behaviour is checked through real ``git commit`` runs.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.maintenance import install_graphify_hooks as installer


pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CODE_ONLY = '{"code_only": true}'
USER_HOOK = "#!/bin/sh\necho user-hook >> user.log\n"

FAKE_GRAPHIFY = '''
import os, re, subprocess, sys
from pathlib import Path

MARKERS = {
    "post-commit": "graphify-hook",
    "post-checkout": "graphify-checkout-hook",
    "post-merge": "graphify-merge-hook",
    "post-rewrite": "graphify-rewrite-hook",
}
if sys.argv[1] == "--version":
    print("graphify", os.environ.get("FAKE_VERSION", "0.9.130"))
    sys.exit(0)
action, mode = sys.argv[2], os.environ.get("FAKE_MODE", "")
release = os.environ.get("FAKE_VERSION", "0.9.130")
for index, (name, marker) in enumerate(MARKERS.items()):
    if mode == "fail" and index == 2:
        sys.exit(3)
    if mode == "partial" and index == 3:
        continue
    path = Path(".git/hooks") / name
    path.parent.mkdir(exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    pattern = re.compile(rf"# {marker}-start.*?# {marker}-end\\n?", re.S)
    if action == "uninstall":
        text = pattern.sub("", text).strip()
        if text in ("", "#!/bin/sh"):
            path.unlink(missing_ok=True)
        else:
            path.write_text(text + "\\n", encoding="utf-8", newline="\\n")
        continue
    block = (
        f"# {marker}-start\\n# release {release}\\n(\\n"
        '[ "${GRAPHIFY_SKIP_HOOK:-0}" = "1" ] && exit 0\\n'
        'echo "backend=$GRAPHIFY_BACKEND out=${GRAPHIFY_OUT:-default}" >> graphify.log\\n'
        f")\\n# {marker}-end\\n"
    )
    if pattern.search(text):
        text = pattern.sub(lambda _: block, text)
    else:
        text = (text.rstrip() + "\\n\\n" if text else "#!/bin/sh\\n") + block
    path.write_text(text, encoding="utf-8", newline="\\n")
    path.chmod(0o755)
if action == "install":
    subprocess.run(["git", "config", "merge.graphify.driver", "fake"], check=True)
    with open(".gitattributes", "a", encoding="utf-8") as handle:
        handle.write("graphify-out/graph.json merge=graphify\\n")
'''


def run_git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )


def commit(repo, name="change.txt"):
    (repo / name).write_text("content\n", encoding="utf-8")
    run_git(repo, "add", name)
    return run_git(repo, "commit", "-m", name)


def mark_code_only(repo, content=CODE_ONLY):
    output = repo / "graphify-out"
    output.mkdir(exist_ok=True)
    (output / ".graphify_build.json").write_text(content, encoding="utf-8")


def hook_files(repo):
    return {p.name: p.read_bytes() for p in (repo / ".git" / "hooks").iterdir() if p.suffix != ".sample"}


@pytest.fixture()
def path_without_graphify(monkeypatch):
    """Keep git reachable, but hide any Graphify installed on the machine."""
    real_which = shutil.which
    monkeypatch.setattr(installer.shutil, "which", lambda name: None if name == "graphify" else real_which(name))


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    """A repository in a path with spaces; git ignores the developer's own config."""
    for name in list(os.environ):
        if name.startswith(("GIT_", "GRAPHIFY_", "FAKE_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "repo with spaces"
    root.mkdir()
    run_git(root, "init", "-q")
    monkeypatch.chdir(root)
    return root


@pytest.fixture()
def fake_graphify(tmp_path, monkeypatch):
    tools = tmp_path / "tool dir"
    tools.mkdir()
    script = tools / "fake_graphify.py"
    script.write_text(FAKE_GRAPHIFY, encoding="utf-8")
    if os.name == "nt":
        (tools / "graphify.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        launcher = tools / "graphify"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])


def test_install_guards_every_hook_and_leaves_no_merge_driver(repo, fake_graphify):
    mark_code_only(repo)

    assert installer.main([]) == 0
    assert installer.main(["--check"]) == 0

    for name, marker in installer.HOOK_MARKERS.items():
        content = (repo / ".git" / "hooks" / name).read_bytes().decode("utf-8")
        assert content.index(installer.build_guard(name)) < content.index(marker)
        assert "\r" not in content
    assert not (repo / ".gitattributes").exists()
    assert installer.git("config", "--get", "merge.graphify.driver", cwd=repo) is None


def test_existing_gitattributes_and_driver_are_preserved(repo, fake_graphify):
    (repo / ".gitattributes").write_bytes(b"*.png binary\r\n")
    run_git(repo, "config", "merge.graphify.driver", "custom")

    installer.main([])

    assert (repo / ".gitattributes").read_bytes() == b"*.png binary\r\n"
    assert installer.git("config", "--get", "merge.graphify.driver", cwd=repo) == "custom"


def test_repeated_install_is_idempotent(repo, fake_graphify):
    mark_code_only(repo)
    (repo / ".git" / "hooks" / "post-commit").write_text(USER_HOOK, encoding="utf-8", newline="\n")

    assert installer.main([]) == 0
    first = hook_files(repo)
    assert installer.main([]) == 0
    assert installer.main([]) == 0

    assert hook_files(repo) == first


def test_existing_hook_keeps_running_and_survives_uninstall(repo, fake_graphify):
    mark_code_only(repo)
    hook = repo / ".git" / "hooks" / "post-commit"
    hook.write_text(USER_HOOK, encoding="utf-8", newline="\n")
    hook.chmod(0o755)

    assert installer.main([]) == 0
    commit(repo)
    assert (repo / "user.log").read_text(encoding="utf-8").splitlines() == ["user-hook"]
    assert (repo / "graphify.log").exists()
    assert (hook.parent / "post-commit.pre-graphify.bak").read_text(encoding="utf-8") == USER_HOOK

    assert installer.main(["--uninstall"]) == 0
    assert hook.read_text(encoding="utf-8") == USER_HOOK


def test_uninstall_removes_hooks_created_by_install_and_can_repeat(repo, fake_graphify):
    installer.main([])

    assert installer.main(["--uninstall"]) == 0
    assert installer.main(["--uninstall"]) == 0

    assert not set(installer.HOOK_MARKERS) & set(hook_files(repo))
    assert installer.main(["--check"]) == 1


def test_uninstall_without_graphify_keeps_the_guard(repo, fake_graphify, monkeypatch, capsys):
    installer.main([])
    before = hook_files(repo)
    monkeypatch.setattr(installer.shutil, "which", lambda name: None)

    assert installer.main(["--uninstall"]) == 2

    assert hook_files(repo) == before
    assert "graphify is not on PATH" in capsys.readouterr().err


def test_install_without_graphify_changes_nothing(repo, path_without_graphify, capsys):
    before = hook_files(repo)

    assert installer.main([]) == 2

    assert hook_files(repo) == before
    assert "graphify is not on PATH" in capsys.readouterr().err


@pytest.mark.parametrize("value", [".husky", "C:/shared hooks", ""])
def test_custom_hooks_path_is_refused(repo, fake_graphify, value, capsys):
    run_git(repo, "config", "core.hooksPath", value)

    assert installer.main([]) == 2

    assert "core.hooksPath is set" in capsys.readouterr().err
    assert not set(installer.HOOK_MARKERS) & set(hook_files(repo))


def test_non_shell_hook_is_refused_without_changes(repo, fake_graphify, capsys):
    hook = repo / ".git" / "hooks" / "post-merge"
    hook.write_text("#!/usr/bin/env python\nprint('graphify')\n", encoding="utf-8")
    before = hook_files(repo)

    assert installer.main([]) == 2

    assert hook_files(repo) == before
    assert "not a shell script" in capsys.readouterr().err


def test_undecodable_hook_is_reported_without_changes(repo, fake_graphify):
    (repo / ".git" / "hooks" / "post-commit").write_bytes(b"#!/bin/sh\necho \xff\xfe\n")
    before = hook_files(repo)

    assert installer.main([]) == 2
    assert hook_files(repo) == before


@pytest.mark.parametrize("mode", ["fail", "partial"])
def test_failed_install_is_rolled_back(repo, fake_graphify, monkeypatch, mode):
    hook = repo / ".git" / "hooks" / "post-commit"
    hook.write_text(USER_HOOK, encoding="utf-8", newline="\n")
    monkeypatch.setenv("FAKE_MODE", mode)

    assert installer.main([]) == 2

    assert hook.read_text(encoding="utf-8") == USER_HOOK
    assert set(hook_files(repo)) & set(installer.HOOK_MARKERS) == {"post-commit"}
    assert not (repo / ".gitattributes").exists()


def test_outside_repository_is_reported(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    assert installer.main([]) == 2
    assert "not inside a git repository" in capsys.readouterr().err


def test_commit_runs_full_local_update_for_code_only_graph(repo, fake_graphify, monkeypatch):
    mark_code_only(repo)
    installer.main([])
    monkeypatch.setenv("GRAPHIFY_BACKEND", "gemini")
    monkeypatch.setenv("GRAPHIFY_OUT", "elsewhere")

    commit(repo)

    assert (repo / "graphify.log").read_text(encoding="utf-8").splitlines() == ["backend=none out=default"]
    assert (repo / "graphify-out" / ".pending_full").exists()


@pytest.mark.parametrize(
    "content",
    [
        None,
        "",
        "{}",
        '{"code_only": false}',
        '{"code_only": "true"}',
        '{"code_only": trueish}',
        '{"other_code_only": true}',
        '{"code_only": true',
        'garbage "code_only": true garbage',
    ],
)
def test_missing_or_invalid_marker_skips_the_update(repo, fake_graphify, content):
    if content is not None:
        mark_code_only(repo, content)

    assert installer.main([]) == 1
    result = commit(repo)

    assert "update skipped" in result.stderr
    assert not (repo / "graphify.log").exists()
    assert not (repo / "graphify-out" / ".pending_full").exists()


@pytest.mark.parametrize("extra", [{"excludes": ["*.pdf"]}, {"gitignore": True}])
def test_marker_with_other_graphify_options_is_accepted(repo, fake_graphify, extra):
    mark_code_only(repo, json.dumps({**extra, "code_only": True}))
    assert installer.main([]) == 0
    commit(repo, "first.txt")

    mark_code_only(repo, json.dumps({"code_only": True, **extra}))
    commit(repo, "second.txt")

    assert len((repo / "graphify.log").read_text(encoding="utf-8").splitlines()) == 2


def test_graphify_upgrade_refreshes_blocks_and_keeps_the_guard(repo, fake_graphify, monkeypatch, capsys):
    mark_code_only(repo)
    installer.main([])
    assert "warning" not in capsys.readouterr().err

    monkeypatch.setenv("FAKE_VERSION", "1.0.0")
    # A bare `graphify hook install` replaces only Graphify's own blocks.
    subprocess.run([shutil.which("graphify"), "hook", "install"], cwd=repo, check=True)
    assert installer.main(["--check"]) == 0

    assert installer.main([]) == 0
    assert "differs from the tested" in capsys.readouterr().err
    for name in installer.HOOK_MARKERS:
        content = (repo / ".git" / "hooks" / name).read_text(encoding="utf-8")
        assert content.count(installer.GUARD_START) == 1
        assert "# release 1.0.0" in content


def test_check_detects_outdated_guard(repo, fake_graphify):
    mark_code_only(repo)
    installer.main([])
    hook = repo / ".git" / "hooks" / "post-commit"
    hook.write_text(
        hook.read_text(encoding="utf-8").replace("export GRAPHIFY_BACKEND=none\n", ""), encoding="utf-8", newline="\n"
    )

    assert installer.main(["--check"]) == 1


@pytest.mark.skipif(shutil.which("graphify") is None, reason="Graphify is not installed")
def test_real_graphify_install_and_uninstall(repo):
    mark_code_only(repo)

    assert installer.main([]) == 0
    first = hook_files(repo)
    assert installer.main([]) == 0
    assert hook_files(repo) == first
    assert installer.main(["--uninstall"]) == 0
    assert not set(installer.HOOK_MARKERS) & set(hook_files(repo))


def test_project_settings_enforce_local_mode():
    settings = json.loads((PROJECT_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))

    assert settings["disableClaudeAiConnectors"] is True
    assert settings["env"]["GRAPHIFY_BACKEND"] == "none"
    denied = settings["permissions"]["deny"]
    for tool in ("Bash", "PowerShell"):
        for rule in ("graphify label *", "graphify add *", "graphify * --backend*", "graphify * --no-gitignore*"):
            assert f"{tool}({rule})" in denied
