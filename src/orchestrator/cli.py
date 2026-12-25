"""Command line entry point.

    orchestrator dispatch                      # in GitHub Actions: react to the current event
    orchestrator plan --issue 42 [--revise "notes"]
    orchestrator run  --issue 42 [--no-push] [--no-review]
    orchestrator init [--repo .] [--orchestrator-repo you/agent-orchestrator] [--ci] [--force]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from importlib import resources
from pathlib import Path

from .agents import CODER, PLANNER, REVIEWER, ClaudeAgent
from .config import ProjectConfig
from .dispatch import decide
from .events import EventLog
from .git_ops import GhCli
from .workflow import latest_plan, run_issue, run_plan

LABELS = [
    ("agent", "3730A3", "Hand this issue to the agents"),
    ("agent-quick", "6366F1", "Small task: skip the plan and code straight away"),
    ("plan-ready", "B45309", "The planner posted a plan; waiting for /approve"),
    ("plan-approved", "15803D", "Plan approved: coding starts"),
    ("agent-failed", "B91C1C", "The agent could not finish"),
]


def _setup(repo: Path, issue: int):
    repo_dir = repo.resolve()
    config = ProjectConfig.load(repo_dir)
    project = os.environ.get("GITHUB_REPOSITORY", repo_dir.name)
    return repo_dir, config, GhCli(repo_dir), EventLog(project, issue)


def _report(outcome) -> int:
    print(f"\nResult: {outcome.status} · attempts={outcome.attempts} · cost≈${outcome.cost_usd:.2f}")
    if outcome.pr_url:
        print(f"PR: {outcome.pr_url}")
    if outcome.review_verdict:
        print(f"Review: {outcome.review_verdict}")
    if outcome.reason:
        print(f"Reason: {outcome.reason}")
    return 0 if outcome.status in ("succeeded", "planned") else 1


def cmd_plan(args) -> int:
    repo_dir, config, gh, events = _setup(args.repo, args.issue)
    outcome = asyncio.run(run_plan(args.issue, repo_dir, config, ClaudeAgent(config, PLANNER), gh, events,
                                   feedback=args.revise))
    return _report(outcome)


def cmd_run(args) -> int:
    repo_dir, config, gh, events = _setup(args.repo, args.issue)
    reviewer = None if args.no_review else ClaudeAgent(config, REVIEWER)
    outcome = asyncio.run(run_issue(args.issue, repo_dir, config, ClaudeAgent(config, CODER), gh, events,
                                    reviewer=reviewer, push=not args.no_push))
    return _report(outcome)


def cmd_dispatch(args) -> int:
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if not event_path or not Path(event_path).exists():
        print("GITHUB_EVENT_PATH is not set; `dispatch` only runs inside GitHub Actions.")
        return 2
    event = json.loads(Path(event_path).read_text())
    repo_dir = args.repo.resolve()
    config = ProjectConfig.load(repo_dir)
    d = decide(event_name, event, config)
    print(f"Dispatch: {d.action} issue #{d.issue} {('— ' + d.reason) if d.reason else ''}")

    if d.action == "ignore":
        return 0
    _, _, gh, events = _setup(args.repo, d.issue)

    if d.action == "approve":
        if not latest_plan(gh.list_comments(d.issue)):
            gh.comment(d.issue, "🤖 There's no plan to approve yet. Add the `agent` label to get one, "
                                "or comment `/code` to skip the plan.")
            return 0
        gh.comment(d.issue, "🤖 Plan approved. Coding starts now.")
        gh.add_label(d.issue, "plan-approved")  # the label event starts the coding run
        events.emit("plan", "info", "Plan approved")
        return 0

    if d.action in ("plan", "revise"):
        outcome = asyncio.run(run_plan(d.issue, repo_dir, config, ClaudeAgent(config, PLANNER), gh, events,
                                       feedback=d.feedback or None))
        return _report(outcome)

    if d.action == "code":
        outcome = asyncio.run(run_issue(d.issue, repo_dir, config, ClaudeAgent(config, CODER), gh, events,
                                        reviewer=ClaudeAgent(config, REVIEWER)))
        return _report(outcome)

    print(f"Unknown action {d.action}")
    return 1


def _template(name: str) -> str:
    return resources.files("orchestrator").joinpath("templates", name).read_text()


def _write(path: Path, content: str, force: bool) -> None:
    if path.exists() and not force:
        print(f"  skip   {path} (exists; use --force to overwrite)")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="\n", encoding="utf-8") as f:
        f.write(content)
    print(f"  wrote  {path}")


def cmd_init(args) -> int:
    repo_dir = args.repo.resolve()
    if not (repo_dir / ".git").exists():
        print(f"{repo_dir} is not a git repository.")
        return 1
    orch = args.orchestrator_repo or os.environ.get("ORCH_REPO")
    if not orch:
        try:
            owner = subprocess.run(["gh", "api", "user", "-q", ".login"], capture_output=True, text=True,
                                   check=True).stdout.strip()
            orch = f"{owner}/agent-orchestrator"
        except (OSError, subprocess.CalledProcessError):
            print("Pass --orchestrator-repo owner/name (couldn't ask gh who you are).")
            return 1

    print(f"Setting up {repo_dir.name} (orchestrator: {orch})")
    _write(repo_dir / ".github/workflows/agent.yml", _template("agent.yml").replace("__ORCH_REPO__", orch), args.force)
    _write(repo_dir / "orchestrator.yaml", _template("orchestrator.yaml"), args.force)
    if args.ci:
        _write(repo_dir / ".github/workflows/ci.yml", _template("ci.yml"), args.force)

    if not args.no_labels:
        print("Creating labels")
        for name, color, desc in LABELS:
            r = subprocess.run(["gh", "label", "create", name, "--color", color, "--description", desc, "--force"],
                               cwd=repo_dir, capture_output=True, text=True)
            print(f"  {'ok    ' if r.returncode == 0 else 'FAILED'} {name}" + ("" if r.returncode == 0 else f": {r.stderr.strip()}"))

    print("""
Next:
  1. Edit orchestrator.yaml: test_command, setup_command, project_notes.
  2. Add repo secrets CLAUDE_CODE_OAUTH_TOKEN and AGENT_GH_TOKEN:
       gh secret set CLAUDE_CODE_OAUTH_TOKEN
       gh secret set AGENT_GH_TOKEN
  3. Commit and push to main, then label an issue "agent".""")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestrator")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("dispatch", help="React to the current GitHub Actions event")
    p.add_argument("--repo", type=Path, default=Path.cwd())
    p.set_defaults(func=cmd_dispatch)

    p = sub.add_parser("plan", help="Post a plan on an issue")
    p.add_argument("--issue", type=int, required=True)
    p.add_argument("--repo", type=Path, default=Path.cwd())
    p.add_argument("--revise", default=None, help="Feedback for a revised plan")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("run", help="Code, test, review and open a PR for an issue")
    p.add_argument("--issue", type=int, required=True)
    p.add_argument("--repo", type=Path, default=Path.cwd())
    p.add_argument("--no-push", action="store_true", help="Do everything except push and open the PR")
    p.add_argument("--no-review", action="store_true", help="Skip the reviewer agent")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("init", help="Add the agent workflow, config and labels to a repo")
    p.add_argument("--repo", type=Path, default=Path.cwd())
    p.add_argument("--orchestrator-repo", default=None, help="owner/name of your orchestrator repo")
    p.add_argument("--ci", action="store_true", help="Also add a basic Python CI workflow")
    p.add_argument("--no-labels", action="store_true")
    p.add_argument("--force", action="store_true", help="Overwrite existing files")
    p.set_defaults(func=cmd_init)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
