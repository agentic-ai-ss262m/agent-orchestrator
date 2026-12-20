"""The Phase 1 workflow, as plain code.

    issue -> branch -> setup -> [code -> test] x max_attempts -> guardrails -> PR

The orchestrator decides the order of steps; the agent only does the coding.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .agents import Coder, first_attempt_prompt, retry_prompt
from .config import ProjectConfig
from .events import EventLog
from .git_ops import GitHub, LocalRepo, protected_violations, run_shell


@dataclass
class RunOutcome:
    status: str  # "succeeded" | "failed"
    pr_url: str | None = None
    reason: str = ""
    cost_usd: float = 0.0
    attempts: int = 0


async def run_issue(
    issue_number: int,
    repo_dir: Path,
    config: ProjectConfig,
    coder: Coder,
    github: GitHub,
    events: EventLog,
    push: bool = True,
) -> RunOutcome:
    repo = LocalRepo(repo_dir)
    issue = github.get_issue(issue_number)
    title, body = issue["title"], issue.get("body") or ""
    events.emit("run", "started", f"#{issue_number}: {title}", title=title)

    def fail(step: str, reason: str, cost: float, attempts: int) -> RunOutcome:
        events.emit(step, "failed", reason)
        events.emit("run", "failed", reason, cost_usd=round(cost, 4), attempts=attempts)
        github.comment(issue_number, f"🤖 The agent could not finish this issue.\n\n**Step:** {step}\n**Reason:** {reason}")
        github.add_label(issue_number, "agent-failed")
        return RunOutcome("failed", reason=reason, cost_usd=cost, attempts=attempts)

    branch = f"{config.branch_prefix}{issue_number}"
    repo.create_branch(branch, config.base_branch)
    events.emit("branch", "succeeded", branch)

    if config.setup_command:
        events.emit("setup", "started", config.setup_command)
        ok, out = run_shell(config.setup_command, repo_dir)
        if not ok:
            return fail("setup", "Setup command failed:\n" + out[-2000:], 0.0, 0)
        events.emit("setup", "succeeded")

    spent = 0.0
    summary = ""
    prompt = first_attempt_prompt(issue_number, title, body, config.test_command)
    passed = False
    attempt = 0

    for attempt in range(1, config.max_attempts + 1):
        remaining = config.max_budget_usd - spent
        if remaining <= 0.05:
            return fail("code", f"Budget of ${config.max_budget_usd:.2f} used up", spent, attempt - 1)

        events.emit("code", "started", f"Attempt {attempt}/{config.max_attempts}", attempt=attempt)
        result = await coder.run(prompt, repo_dir, remaining)
        spent += result.cost_usd
        if result.summary:
            summary = result.summary
        events.emit("code", "failed" if result.is_error else "succeeded", result.summary[:500],
                    attempt=attempt, cost_usd=round(result.cost_usd, 4), turns=result.turns)
        if result.is_error:
            return fail("code", "Agent stopped with an error: " + (result.summary or "no details"), spent, attempt)

        events.emit("test", "started", config.test_command, attempt=attempt)
        passed, output = run_shell(config.test_command, repo_dir)
        events.emit("test", "succeeded" if passed else "failed", output[-1500:], attempt=attempt)
        if passed:
            break
        prompt = retry_prompt(config.test_command, output)

    if not passed:
        return fail("test", f"Tests still failing after {config.max_attempts} attempts", spent, attempt)

    stats = repo.diff_stats()
    if not stats.files:
        return fail("guardrails", "The agent made no changes", spent, attempt)
    bad = protected_violations(stats.files, config.protected_paths)
    if bad:
        return fail("guardrails", f"Changed protected files: {', '.join(bad)}", spent, attempt)
    if stats.changed_lines > config.max_changed_lines:
        return fail("guardrails", f"Change too large ({stats.changed_lines} lines, limit {config.max_changed_lines})",
                    spent, attempt)
    events.emit("guardrails", "succeeded", f"{len(stats.files)} files, {stats.changed_lines} lines",
                files=stats.files, changed_lines=stats.changed_lines)

    pr_url = None
    if push:
        repo.commit_and_push(branch, f"Resolve #{issue_number}: {title}")
        pr_body = (
            f"Closes #{issue_number}\n\n{summary}\n\n---\n"
            f"🤖 Opened by the agent orchestrator · {attempt} attempt(s) · ${spent:.2f} · "
            f"`{config.test_command}` passed locally. Review before merging."
        )
        pr_url = github.open_pr(branch, config.base_branch, f"[agent] {title}", pr_body)
        github.comment(issue_number, f"🤖 Pull request ready for review: {pr_url}")
        events.emit("pull_request", "succeeded", pr_url, url=pr_url)

    events.emit("run", "needs_review", "Waiting for human review", cost_usd=round(spent, 4), attempts=attempt,
                pr_url=pr_url)
    return RunOutcome("succeeded", pr_url=pr_url, cost_usd=spent, attempts=attempt)
