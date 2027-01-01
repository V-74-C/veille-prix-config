#!/usr/bin/env python3
"""Resilient publisher for veille-prix-config data files.

Stages only the allowed veille data files, commits them, tries a direct push to
the base branch (main), and on HTTP 403 / policy refusal automatically pushes a
`veille/auto-*` branch and opens a Pull Request (with REST fallback) so GitHub
Actions CI can validate and auto-merge it safely.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from common import PARIS_TZ  # noqa: E402

TRACKED_DATA_FILES: tuple[str, ...] = (
    "price_history.csv",
    "components.json",
    "rapport.html",
    "index.html",
    "last_run_state.json",
    "variants_latest.json",
    "runs_log.jsonl",
)

POLICY_ERROR_MARKERS: tuple[str, ...] = (
    "403",
    "not allowed by policy",
    "protected branch",
    "denied",
    "rpc failed",
    "gh006",
    "pre-receive hook declined",
)

NON_FAST_FORWARD_MARKERS: tuple[str, ...] = (
    "fetch first",
    "non-fast-forward",
    "[rejected]",
)

CommandRunner = Callable[[list[str], Path], subprocess.CompletedProcess[str]]


def _default_runner(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)


def parse_github_slug(remote_url: str) -> str | None:
    """Extract `owner/repo` from HTTPS or SSH GitHub remote URLs."""
    url = (remote_url or "").strip()
    if not url:
        return None
    patterns = (
        r"^https?://(?:[^@/]+@)?github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$",
        r"^git@github\.com:([^/\s]+)/([^/\s]+?)(?:\.git)?/?$",
        r"^ssh://git@github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$",
    )
    for pat in patterns:
        m = re.match(pat, url, flags=re.IGNORECASE)
        if m:
            return f"{m.group(1)}/{m.group(2)}"
    return None


def is_policy_push_error(stderr: str) -> bool:
    """Return True when git push failed due to HTTP 403 or branch/sandbox policy."""
    low = (stderr or "").lower()
    return any(marker in low for marker in POLICY_ERROR_MARKERS)


def is_non_fast_forward(stderr: str) -> bool:
    """Return True when git push was rejected for divergence (not policy/403)."""
    if is_policy_push_error(stderr):
        return False
    low = (stderr or "").lower()
    return any(marker in low for marker in NON_FAST_FORWARD_MARKERS)


def extract_pr_url(output: str) -> str | None:
    """Extract the first GitHub Pull Request URL from CLI output."""
    m = re.search(r"https://github\.com/[^\s/]+/[^\s/]+/pull/\d+", output or "")
    return m.group(0) if m else None


def _build_auto_branch(mode: str, run_date: str | None = None, now_dt: datetime | None = None) -> str:
    dt = now_dt.astimezone(PARIS_TZ) if now_dt else datetime.now(PARIS_TZ)
    date_part = run_date or dt.strftime("%Y-%m-%d")
    time_part = dt.strftime("%H%M%S")
    safe_mode = re.sub(r"[^a-z0-9_-]+", "-", (mode or "run").lower()).strip("-") or "run"
    return f"veille/auto-{date_part}-{safe_mode}-{time_part}"


def _build_pr_body(mode: str, date_label: str, commit_sha: str, committed_files: list[str], base: str) -> str:
    files_md = "\n".join(f"- `{f}`" for f in committed_files) if committed_files else "- (aucun fichier listé)"
    return (
        f"Publication automatique de la veille prix PC (`{mode}`, `{date_label}`, commit `{commit_sha}`).\n\n"
        f"Le push direct vers `{base}` n'était pas autorisé (politique / HTTP 403) ; "
        f"cette PR est ouverte sur une branche `veille/auto-*` pour validation CI et auto-merge.\n\n"
        f"Fichiers modifiés :\n{files_md}\n"
    )


def publish_veille(
    mode: str,
    message: str,
    run_date: str | None = None,
    base: str = "main",
    remote: str = "origin",
    repo_dir: str | Path = ".",
    dry_run: bool = False,
    force_pr: bool = False,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Stage, commit and publish veille data files directly or via auto-merged PR."""
    cwd = Path(repo_dir)
    run = runner or _default_runner

    existing_files = [rel for rel in TRACKED_DATA_FILES if (cwd / rel).is_file()]
    if not existing_files:
        return {
            "published": False,
            "reason": "no_changes",
            "method": None,
            "commit": None,
            "branch": None,
            "pr_url": None,
        }

    add_res = run(["git", "add", "--", *existing_files], cwd)
    if add_res.returncode != 0:
        raise RuntimeError(f"git add failed: {(add_res.stderr or add_res.stdout).strip()}")

    diff_quiet = run(["git", "diff", "--cached", "--quiet"], cwd)
    if diff_quiet.returncode == 0:
        return {
            "published": False,
            "reason": "no_changes",
            "method": None,
            "commit": None,
            "branch": None,
            "pr_url": None,
        }
    if diff_quiet.returncode not in (0, 1):
        raise RuntimeError(f"git diff --cached --quiet failed: {(diff_quiet.stderr or diff_quiet.stdout).strip()}")

    if dry_run:
        names_res = run(["git", "diff", "--cached", "--name-only"], cwd)
        if names_res.returncode != 0:
            raise RuntimeError(
                f"git diff --cached --name-only failed: {(names_res.stderr or names_res.stdout).strip()}"
            )
        staged = [line.strip() for line in (names_res.stdout or "").splitlines() if line.strip()]
        return {
            "published": False,
            "reason": "dry_run",
            "staged_files": staged,
        }

    commit_res = run(["git", "commit", "-m", message], cwd)
    if commit_res.returncode != 0:
        raise RuntimeError(f"git commit failed: {(commit_res.stderr or commit_res.stdout).strip()}")

    sha_res = run(["git", "rev-parse", "--short", "HEAD"], cwd)
    commit_sha = (sha_res.stdout or "").strip() if sha_res.returncode == 0 else ""

    files_res = run(["git", "show", "--name-only", "--pretty=format:", "HEAD"], cwd)
    committed_files = [line.strip() for line in (files_res.stdout or "").splitlines() if line.strip()]

    if not force_pr:
        push_res = run(["git", "push", remote, f"HEAD:{base}"], cwd)
        if push_res.returncode == 0:
            return {
                "published": True,
                "method": "direct_main",
                "commit": commit_sha,
                "branch": base,
                "pr_url": None,
            }
        err_combined = "\n".join(part for part in (push_res.stderr, push_res.stdout) if part).strip()
        if is_non_fast_forward(err_combined):
            raise RuntimeError(
                f"Push to {remote}/{base} rejected (non-fast-forward / fetch first). "
                f"Pull/rebase before publishing to avoid opening a PR on an obsolete base.\n{err_combined}"
            )
        if not is_policy_push_error(err_combined):
            raise RuntimeError(f"git push {remote} HEAD:{base} failed:\n{err_combined}")

    now_paris = datetime.now(PARIS_TZ)
    date_label = run_date or now_paris.strftime("%Y-%m-%d")
    branch = _build_auto_branch(mode, run_date=date_label, now_dt=now_paris)

    branch_push = run(["git", "push", "-u", remote, f"HEAD:refs/heads/{branch}"], cwd)
    if branch_push.returncode != 0:
        err_text = (branch_push.stderr or branch_push.stdout or "").strip()
        raise RuntimeError(f"git push fallback branch {branch} failed:\n{err_text}")

    remote_url_res = run(["git", "remote", "get-url", remote], cwd)
    slug = parse_github_slug(remote_url_res.stdout) if remote_url_res.returncode == 0 else None

    pr_body = _build_pr_body(mode, date_label, commit_sha, committed_files, base)
    gh_cmd = ["gh", "pr", "create"]
    if slug:
        gh_cmd.extend(["-R", slug])
    gh_cmd.extend(["--base", base, "--head", branch, "--title", message, "--body", pr_body])

    pr_res = run(gh_cmd, cwd)
    if pr_res.returncode == 0:
        pr_out = "\n".join(part for part in (pr_res.stdout, pr_res.stderr) if part)
        return {
            "published": True,
            "method": "pr_auto_merge",
            "commit": commit_sha,
            "branch": branch,
            "pr_url": extract_pr_url(pr_out),
        }

    gh_err = (pr_res.stderr or pr_res.stdout or "").strip()
    if not slug:
        raise RuntimeError(f"gh pr create failed and GitHub remote slug could not be determined:\n{gh_err}")

    rest_cmd = [
        "gh",
        "api",
        "-X",
        "POST",
        f"repos/{slug}/pulls",
        "-f",
        f"title={message}",
        "-f",
        f"body={pr_body}",
        "-f",
        f"head={branch}",
        "-f",
        f"base={base}",
        "--jq",
        ".html_url",
    ]
    rest_res = run(rest_cmd, cwd)
    if rest_res.returncode == 0:
        rest_out = (rest_res.stdout or "").strip()
        return {
            "published": True,
            "method": "pr_auto_merge",
            "commit": commit_sha,
            "branch": branch,
            "pr_url": extract_pr_url(rest_out) or (rest_out if rest_out.startswith("http") else None),
        }

    rest_err = (rest_res.stderr or rest_res.stdout or "").strip()
    raise RuntimeError(
        f"Failed to open PR via both gh pr create and REST API.\n"
        f"[gh pr create]: {gh_err}\n[gh api REST]: {rest_err}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Stage, commit and publish veille data files directly to main or via auto-merged PR."
    )
    parser.add_argument("--mode", choices=["morning", "midday", "evening"], required=True)
    parser.add_argument("--message", required=True, help="Commit and fallback PR title message")
    parser.add_argument("--date", default=None, help="Optional YYYY-MM-DD date label for branch naming")
    parser.add_argument("--base", default="main", help="Target base branch (default: main)")
    parser.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    parser.add_argument("--repo-dir", default=".", help="Repository directory (default: .)")
    parser.add_argument("--dry-run", action="store_true", help="Stage allowed files and report without commit/push")
    parser.add_argument("--force-pr", action="store_true", help="Skip direct push and always open a veille/auto-* PR")
    args = parser.parse_args(argv)

    try:
        result = publish_veille(
            mode=args.mode,
            message=args.message,
            run_date=args.date,
            base=args.base,
            remote=args.remote,
            repo_dir=args.repo_dir,
            dry_run=args.dry_run,
            force_pr=args.force_pr,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
