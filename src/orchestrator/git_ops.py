"""Git and GitHub operations. The agents never touch these; the orchestrator does."""

from __future__ import annotations

import fnmatch
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


def sh(cmd: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, check=check, capture_output=True, text=True)


def run_shell(command: str, cwd: Path, timeout: int = 1800) -> tuple[bool, str]:
    """Run a project command (tests, setup). Returns (passed, combined output)."""
    try:
        p = subprocess.run(command, cwd=cwd, shell=True, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        return False, f"Timed out after {timeout}s\n{e.stdout or ''}{e.stderr or ''}"
    return p.returncode == 0, (p.stdout or "") + (p.stderr or "")


@dataclass
class DiffStats:
    files: list[str]
    changed_lines: int


class LocalRepo:
    def __init__(self, path: Path):
        self.path = path

    def create_branch(self, name: str, base: str) -> None:
        sh(["git", "checkout", base], self.path)
        sh(["git", "checkout", "-B", name], self.path)

    def diff_stats(self) -> DiffStats:
        sh(["git", "add", "-A"], self.path)
        names = sh(["git", "diff", "--cached", "--name-only"], self.path).stdout.split()
        numstat = sh(["git", "diff", "--cached", "--numstat"], self.path).stdout
        lines = 0
        for row in numstat.splitlines():
            added, deleted, _ = row.split("\t", 2)
            if added != "-":  # binary files show "-"
                lines += int(added) + int(deleted)
        return DiffStats(files=names, changed_lines=lines)

    def diff_text(self) -> str:
        sh(["git", "add", "-A"], self.path)
        return sh(["git", "diff", "--cached"], self.path).stdout

    def commit_and_push(self, branch: str, message: str) -> None:
        sh(["git", "add", "-A"], self.path)
        sh(["git", "-c", "user.name=agent-orchestrator", "-c", "user.email=agent@users.noreply.github.com",
            "commit", "-m", message], self.path)
        sh(["git", "push", "--force-with-lease", "-u", "origin", branch], self.path)


def protected_violations(files: list[str], patterns: list[str]) -> list[str]:
    return [f for f in files if any(fnmatch.fnmatch(f, p) for p in patterns)]


class GitHub(Protocol):
    def get_issue(self, number: int) -> dict: ...
    def list_comments(self, number: int) -> list[dict]: ...
    def open_pr(self, branch: str, base: str, title: str, body: str) -> str: ...
    def comment(self, issue: int, body: str) -> None: ...
    def comment_pr(self, pr_url: str, body: str) -> None: ...
    def add_label(self, issue: int, label: str) -> None: ...
    def remove_label(self, issue: int, label: str) -> None: ...


class GhCli:
    """GitHub via the gh CLI (preinstalled on GitHub Actions runners)."""

    def __init__(self, repo_dir: Path):
        self.dir = repo_dir

    def get_issue(self, number: int) -> dict:
        out = sh(["gh", "issue", "view", str(number), "--json", "number,title,body,labels"], self.dir).stdout
        data = json.loads(out)
        data["labels"] = [l["name"] for l in data.get("labels", [])]
        return data

    def list_comments(self, number: int) -> list[dict]:
        out = sh(["gh", "api", "--paginate", f"repos/{{owner}}/{{repo}}/issues/{number}/comments",
                  "--jq", ".[] | {body, author_association, created_at}"], self.dir).stdout
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    def open_pr(self, branch: str, base: str, title: str, body: str) -> str:
        existing = sh(["gh", "pr", "list", "--head", branch, "--json", "url"], self.dir).stdout
        urls = json.loads(existing or "[]")
        if urls:
            sh(["gh", "pr", "edit", branch, "--body", body], self.dir)
            return urls[0]["url"]
        out = sh(["gh", "pr", "create", "--head", branch, "--base", base, "--title", title, "--body", body,
                  "--label", "agent"], self.dir).stdout
        return out.strip().splitlines()[-1]

    def comment(self, issue: int, body: str) -> None:
        sh(["gh", "issue", "comment", str(issue), "--body", body], self.dir)

    def comment_pr(self, pr_url: str, body: str) -> None:
        sh(["gh", "pr", "comment", pr_url, "--body", body], self.dir)

    def add_label(self, issue: int, label: str) -> None:
        sh(["gh", "issue", "edit", str(issue), "--add-label", label], self.dir, check=False)

    def remove_label(self, issue: int, label: str) -> None:
        sh(["gh", "issue", "edit", str(issue), "--remove-label", label], self.dir, check=False)
