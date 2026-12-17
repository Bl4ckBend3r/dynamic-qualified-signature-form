"""Install Graphify git hooks with a guard that keeps graph updates local.

``graphify hook install`` adds post-commit, post-checkout, post-merge and
post-rewrite hooks. Their rebuild parses code locally, but its code-only scope
depends on a marker in ``graphify-out/`` that a fresh clone does not have. This
script puts a guard in front of each Graphify block. The guard

* disables LLM backends,
* skips the update unless the local graph is marked code-only,
* makes post-commit run a full pass, because the incremental pass of Graphify
  0.9.130 loses INFERRED edges.

Every change is rolled back when a step fails.

Usage (from the repository root):
    python scripts/maintenance/install_graphify_hooks.py
    python scripts/maintenance/install_graphify_hooks.py --check
    python scripts/maintenance/install_graphify_hooks.py --uninstall
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

TESTED_VERSION = "0.9.130"
HOOK_MARKERS = {
    "post-commit": "# graphify-hook-start",
    "post-checkout": "# graphify-checkout-hook-start",
    "post-merge": "# graphify-merge-hook-start",
    "post-rewrite": "# graphify-rewrite-hook-start",
}
GUARD_START = "# graphify-local-guard-start"
GUARD_END = "# graphify-local-guard-end"
GUARD_RE = re.compile(rf"{re.escape(GUARD_START)}.*?{re.escape(GUARD_END)}\n?", re.DOTALL)
SHELL_SHEBANG_RE = re.compile(r"^#!.*\b(sh|bash|dash)\b")
MERGE_KEYS = ("merge.graphify.name", "merge.graphify.driver")
# The whole file has to look like one JSON object: Graphify treats a damaged
# file as "not code-only", so the guard must not accept a matching fragment.
CODE_ONLY_ERE = (
    r'^[[:space:]]*\{(.*,)?[[:space:]]*"code_only"[[:space:]]*:[[:space:]]*true[[:space:]]*(,.*)?\}[[:space:]]*$'
)


class SetupError(RuntimeError):
    """A condition that makes the operation unsafe."""


def build_guard(hook_name: str) -> str:
    # graphify.watch consumes .pending_full and upgrades the run to a full pass.
    full_pass = (
        '    : > "$_GFY_GUARD_OUT/.pending_full" || :\n' if hook_name == "post-commit" else "    :\n"
    )
    return (
        f"{GUARD_START}\n"
        "# Installed by: scripts/maintenance/install_graphify_hooks.py\n"
        "export GRAPHIFY_BACKEND=none\n"
        "unset GRAPHIFY_OUT\n"
        '_GFY_GUARD_OUT="$(git rev-parse --show-toplevel 2>/dev/null)/graphify-out"\n'
        f"if grep -Eq '{CODE_ONLY_ERE}' \\\n"
        '    "$_GFY_GUARD_OUT/.graphify_build.json" 2>/dev/null; then\n'
        f"{full_pass}"
        "else\n"
        "    export GRAPHIFY_SKIP_HOOK=1\n"
        '    echo "[graphify guard] no local code-only graph - update skipped '
        '(see docs/GRAPHIFY_INTEGRATION.md)" >&2\n'
        "fi\n"
        f"{GUARD_END}\n"
    )


def git(*args: str, cwd: Path | None = None) -> str | None:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=False
    )
    return result.stdout.strip() if result.returncode == 0 else None


def locate_repository() -> tuple[Path, Path]:
    top = git("rev-parse", "--show-toplevel")
    if not top:
        raise SetupError("not inside a git repository")
    root = Path(top)
    hooks_path = git("config", "--get", "core.hooksPath", cwd=root)
    if hooks_path is not None:
        raise SetupError(
            f"core.hooksPath is set ({hooks_path!r}); integrate the hooks manually, "
            "see docs/GRAPHIFY_INTEGRATION.md"
        )
    return root, (root / (git("rev-parse", "--git-path", "hooks", cwd=root) or ".git/hooks")).resolve()


def find_graphify() -> str:
    executable = shutil.which("graphify")
    if not executable:
        raise SetupError("graphify is not on PATH; nothing was changed")
    return executable


def warn_about_version(executable: str) -> None:
    result = subprocess.run([executable, "--version"], capture_output=True, text=True, check=False)
    version = result.stdout.strip().removeprefix("graphify").strip()
    if version != TESTED_VERSION:
        print(
            f"warning: Graphify {version or 'unknown'} differs from the tested {TESTED_VERSION}; "
            "repeat the checks in docs/GRAPHIFY_INTEGRATION.md",
            file=sys.stderr,
        )


def read_hook(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def write_hook(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="\n")


def snapshot(paths: list[Path]) -> dict[Path, tuple[bytes, int] | None]:
    return {p: (p.read_bytes(), p.stat().st_mode) if p.exists() else None for p in paths}


def restore(saved: dict[Path, tuple[bytes, int] | None]) -> None:
    for path, state in saved.items():
        if state is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(state[0])
            path.chmod(state[1])


def run_graphify(executable: str, root: Path, action: str) -> None:
    """Run ``graphify hook <action>`` without leaving its graph.json merge driver.

    The graph is not versioned, so the driver and the .gitattributes line that
    Graphify registers would only add noise to the repository.
    """
    attributes = snapshot([root / ".gitattributes"])
    config = {key: git("config", "--local", "--get", key, cwd=root) for key in MERGE_KEYS}
    try:
        subprocess.run([executable, "hook", action], cwd=root, check=True)
    finally:
        restore(attributes)
        for key, value in config.items():
            if value is not None:
                git("config", "--local", key, value, cwd=root)
            else:
                git("config", "--local", "--unset", key, cwd=root)


def install(root: Path, hooks_dir: Path) -> None:
    executable = find_graphify()
    foreign = []
    for name, marker in HOOK_MARKERS.items():
        path = hooks_dir / name
        content = read_hook(path)
        if not content.strip() or marker in content:
            continue
        if not SHELL_SHEBANG_RE.match(content):
            raise SetupError(f"existing {name} hook is not a shell script; nothing was changed")
        foreign.append(path)
    for path in foreign:
        backup = path.with_name(f"{path.name}.pre-graphify.bak")
        if not backup.exists():
            shutil.copy2(path, backup)
            print(f"backup: {backup}")

    warn_about_version(executable)
    saved = snapshot([hooks_dir / name for name in HOOK_MARKERS])
    try:
        run_graphify(executable, root, "install")
        for name, marker in HOOK_MARKERS.items():
            path = hooks_dir / name
            content = GUARD_RE.sub("", read_hook(path))
            if marker not in content:
                raise SetupError(f"Graphify block missing from {name}; changes were rolled back")
            write_hook(path, content.replace(marker, build_guard(name) + marker, 1))
    except BaseException:
        restore(saved)
        raise


def uninstall(root: Path, hooks_dir: Path) -> None:
    executable = find_graphify()
    saved = snapshot([hooks_dir / name for name in HOOK_MARKERS])
    try:
        # Graphify goes first: its blocks must never be left without the guard.
        run_graphify(executable, root, "uninstall")
        for name, marker in HOOK_MARKERS.items():
            path = hooks_dir / name
            content = read_hook(path)
            if marker in content:
                raise SetupError(f"Graphify block still present in {name}; changes were rolled back")
            if GUARD_START not in content:
                continue
            content = GUARD_RE.sub("", content).rstrip() + "\n"
            if content.strip() in ("", "#!/bin/sh", "#!/bin/bash"):
                path.unlink()
            else:
                write_hook(path, content)
    except BaseException:
        restore(saved)
        raise


def is_code_only(root: Path) -> bool:
    try:
        config = json.loads((root / "graphify-out" / ".graphify_build.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(config, dict) and config.get("code_only") is True


def check(root: Path, hooks_dir: Path) -> bool:
    ok = True
    for name, marker in HOOK_MARKERS.items():
        content = read_hook(hooks_dir / name)
        guard_at = content.find(build_guard(name))
        guarded = 0 <= guard_at < content.find(marker)
        print(f"{name}: {'installed, guarded' if guarded else 'NOT installed or NOT guarded'}")
        ok = ok and guarded
    code_only = is_code_only(root)
    print(f"code-only graph: {'present' if code_only else 'MISSING (updates will be skipped)'}")
    return ok and code_only


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install guarded, local-only Graphify git hooks.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="only report the current state")
    mode.add_argument("--uninstall", action="store_true", help="remove Graphify blocks, keep other hooks")
    args = parser.parse_args(argv)
    try:
        root, hooks_dir = locate_repository()
        if args.uninstall:
            uninstall(root, hooks_dir)
            return 0
        if not args.check:
            install(root, hooks_dir)
        return 0 if check(root, hooks_dir) else 1
    except (SetupError, OSError, UnicodeError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
