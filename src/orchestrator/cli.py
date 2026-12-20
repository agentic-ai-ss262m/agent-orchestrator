"""Command line entry point.

    orchestrator run --issue 42 [--repo .] [--no-push]
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from .agents import ClaudeCoder
from .config import ProjectConfig
from .events import EventLog
from .git_ops import GhCli
from .workflow import run_issue


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="Work on one GitHub issue and open a PR")
    run.add_argument("--issue", type=int, required=True)
    run.add_argument("--repo", type=Path, default=Path.cwd())
    run.add_argument("--no-push", action="store_true", help="Do everything except push and open the PR")
    args = parser.parse_args(argv)

    repo_dir = args.repo.resolve()
    config = ProjectConfig.load(repo_dir)
    project = os.environ.get("GITHUB_REPOSITORY", repo_dir.name)
    events = EventLog(project, args.issue)

    outcome = asyncio.run(
        run_issue(args.issue, repo_dir, config, ClaudeCoder(config), GhCli(repo_dir), events, push=not args.no_push)
    )
    print(f"\nResult: {outcome.status} · attempts={outcome.attempts} · cost=${outcome.cost_usd:.2f}")
    if outcome.pr_url:
        print(f"PR: {outcome.pr_url}")
    if outcome.reason:
        print(f"Reason: {outcome.reason}")
    return 0 if outcome.status == "succeeded" else 1


if __name__ == "__main__":
    sys.exit(main())
