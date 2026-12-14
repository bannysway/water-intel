"""Safe git add/commit/push helper for docs/feed.xml."""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path

from .config import FEED_PATH, PROJECT_ROOT


def _run_git(args: list[str], cwd: Path = PROJECT_ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def commit_and_push_feed(
    feed_path: Path = FEED_PATH,
    repo_root: Path = PROJECT_ROOT,
) -> tuple[bool, str]:
    """Stage, commit, and push feed.xml if inside a git repo and changed.

    Returns (pushed, message).
    """
    inside = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=repo_root)
    if inside.returncode != 0:
        return False, "当前目录尚未初始化 Git 仓库，已跳过 git commit/push。"

    rel_feed = str(feed_path.resolve().relative_to(repo_root.resolve()))
    add_res = _run_git(["add", rel_feed], cwd=repo_root)
    if add_res.returncode != 0:
        return False, f"git add 失败: {add_res.stderr.strip()}"

    diff_res = _run_git(["diff", "--cached", "--quiet", "--", rel_feed], cwd=repo_root)
    if diff_res.returncode == 0:
        return False, "docs/feed.xml 无实质变更，无需提交。"

    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    commit_res = _run_git(["commit", "-m", f"chore(feed): update water-intel feed ({ts})"], cwd=repo_root)
    if commit_res.returncode != 0:
        return False, f"git commit 失败: {commit_res.stderr.strip()}"

    remote_res = _run_git(["remote"], cwd=repo_root)
    if not remote_res.stdout.strip():
        return False, "已完成本地 git commit，但未配置远程仓库 (remote)，已跳过 push。"

    push_res = _run_git(["push"], cwd=repo_root)
    if push_res.returncode != 0:
        return False, f"git commit 成功，但 git push 失败: {push_res.stderr.strip()}"

    return True, "已成功提交并推送 docs/feed.xml。"
