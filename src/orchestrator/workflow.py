"""The workflows, as plain code.

Plan (Phase 2):
    issue labeled "agent" -> planner (read-only) -> plan comment + "plan-ready" label -> wait for you

Code:
    "plan-approved" label (or an "agent-quick" issue)
    -> branch -> setup -> [code -> test] x max_attempts -> guardrails
    -> [review -> fix -> test -> guardrails] x max_review_rounds
    -> PR + review comment

The orchestrator decides the order of steps; agents only plan, code or review.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .agents import (
    Agent,
    first_attempt_prompt,
    fix_review_prompt,
    plan_prompt,
    retry_prompt,
    review_prompt,
)
from .config import ProjectConfig
from .events import EventLog
from .git_ops import GitHub, LocalRepo, protected_violations, run_shell

PLAN_MARKER = "<!-- agent-plan -->"
PLAN_FOOTER = (
    "\n\n---\n🤖 **Reply `/approve`** (or add the `plan-approved` label) to start coding. "
    "**Reply `/revise <what to change>`** for a new plan."
)


@dataclass
class RunOutcome:
    status: str  # "succeeded" | "failed" | "planned"
    pr_url: str | None = None
    reason: str = ""
    cost_usd: float = 0.0
    attempts: int = 0
    review_verdict: str | None = None


def latest_plan(comments: list[dict]) -> str | None:
    """The newest plan the orchestrator posted on the issue, without its marker and footer."""
    for c in reversed(comments):
        body = c.get("body") or ""
        if body.startswith(PLAN_MARKER):
            text = body[len(PLAN_MARKER):]
            text = text.split("\n\n---\n🤖", 1)[0]
            lines = text.strip().splitlines()
            if lines and lines[0].startswith("### 🗺️ Plan"):
                lines = lines[1:]
            return "\n".join(lines).strip()
    return None


# --------------------------------------------------------------------------- plan

async def run_plan(
    issue_number: int,
    repo_dir: Path,
    config: ProjectConfig,
    planner: Agent,
    github: GitHub,
    events: EventLog,
    feedback: str | None = None,
) -> RunOutcome:
    issue = github.get_issue(issue_number)
    previous = latest_plan(github.list_comments(issue_number)) if feedback else None
    events.emit("run", "started", f"#{issue_number}: {issue['title']}", title=issue["title"], kind="plan")
    events.emit("plan", "started", "Revising plan" if feedback else "Writing plan")

    result = await planner.run(
        plan_prompt(issue_number, issue["title"], issue.get("body") or "", previous, feedback),
        repo_dir,
        config.plan_budget_usd,
    )
    if result.is_error or not result.summary:
        reason = "Planner stopped with an error: " + (result.summary or "no details")
        events.emit("plan", "failed", reason, cost_usd=round(result.cost_usd, 4))
        events.emit("run", "failed", reason, cost_usd=round(result.cost_usd, 4))
        github.comment(issue_number, f"🤖 The planning agent could not write a plan.\n\n**Reason:** {reason}")
        github.add_label(issue_number, "agent-failed")
        return RunOutcome("failed", reason=reason, cost_usd=result.cost_usd)

    header = "### 🗺️ Plan (revised)" if feedback else "### 🗺️ Plan"
    github.comment(issue_number, f"{PLAN_MARKER}\n{header}\n\n{result.summary}{PLAN_FOOTER}")
    github.remove_label(issue_number, "plan-approved")
    github.remove_label(issue_number, "agent-failed")
    github.add_label(issue_number, "plan-ready")
    events.emit("plan", "succeeded", result.summary[:500], cost_usd=round(result.cost_usd, 4))
    events.emit("run", "needs_review", "Plan waiting for approval", cost_usd=round(result.cost_usd, 4))
    return RunOutcome("planned", cost_usd=result.cost_usd)


# --------------------------------------------------------------------------- code + review

async def run_issue(
    issue_number: int,
    repo_dir: Path,
    config: ProjectConfig,
    coder: Agent,
    github: GitHub,
    events: EventLog,
    reviewer: Agent | None = None,
    push: bool = True,
) -> RunOutcome:
    repo = LocalRepo(repo_dir)
    issue = github.get_issue(issue_number)
    title, body = issue["title"], issue.get("body") or ""
    plan = latest_plan(github.list_comments(issue_number))
    events.emit("run", "started", f"#{issue_number}: {title}", title=title, has_plan=bool(plan),
                kind="code")

    spent = 0.0
    attempt = 0

    def fail(step: str, reason: str) -> RunOutcome:
        events.emit(step, "failed", reason)
        events.emit("run", "failed", reason, cost_usd=round(spent, 4), attempts=attempt)
        github.comment(issue_number, f"🤖 The agent could not finish this issue.\n\n**Step:** {step}\n**Reason:** {reason}")
        github.add_label(issue_number, "agent-failed")
        return RunOutcome("failed", reason=reason, cost_usd=spent, attempts=attempt)

    def budget_left() -> float:
        return config.max_budget_usd - spent

    async def code_until_green(prompt: str, label: str) -> tuple[bool, str]:
        """Run the coder, then tests, retrying with test output. Returns (passed, last summary)."""
        nonlocal spent, attempt
        summary = ""
        for i in range(1, config.max_attempts + 1):
            if budget_left() <= 0.05:
                return False, f"Budget of ${config.max_budget_usd:.2f} used up"
            attempt += 1
            events.emit("code", "started", f"{label} · try {i}/{config.max_attempts}", attempt=attempt)
            result = await coder.run(prompt, repo_dir, budget_left())
            spent += result.cost_usd
            if result.summary:
                summary = result.summary
            events.emit("code", "failed" if result.is_error else "succeeded", result.summary[:500],
                        attempt=attempt, cost_usd=round(result.cost_usd, 4), turns=result.turns)
            if result.is_error:
                return False, "Agent stopped with an error: " + (result.summary or "no details")

            events.emit("test", "started", config.test_command, attempt=attempt)
            passed, output = run_shell(config.test_command, repo_dir)
            events.emit("test", "succeeded" if passed else "failed", output[-1500:], attempt=attempt)
            if passed:
                return True, summary
            prompt = retry_prompt(config.test_command, output)
        return False, f"Tests still failing after {config.max_attempts} tries"

    def check_guardrails() -> str | None:
        stats = repo.diff_stats()
        if not stats.files:
            return "The agent made no changes"
        bad = protected_violations(stats.files, config.protected_paths)
        if bad:
            return f"Changed protected files: {', '.join(bad)}"
        if stats.changed_lines > config.max_changed_lines:
            return f"Change too large ({stats.changed_lines} lines, limit {config.max_changed_lines})"
        events.emit("guardrails", "succeeded", f"{len(stats.files)} files, {stats.changed_lines} lines",
                    files=stats.files, changed_lines=stats.changed_lines)
        return None

    # --- branch + setup
    branch = f"{config.branch_prefix}{issue_number}"
    repo.create_branch(branch, config.base_branch)
    events.emit("branch", "succeeded", branch)

    if config.setup_command:
        events.emit("setup", "started", config.setup_command)
        ok, out = run_shell(config.setup_command, repo_dir)
        if not ok:
            return fail("setup", "Setup command failed:\n" + out[-2000:])
        events.emit("setup", "succeeded")

    # --- code
    passed, summary_or_reason = await code_until_green(
        first_attempt_prompt(issue_number, title, body, config.test_command, plan), "Code")
    if not passed:
        return fail("test" if "Tests" in summary_or_reason else "code", summary_or_reason)
    summary = summary_or_reason
    problem = check_guardrails()
    if problem:
        return fail("guardrails", problem)

    # --- review (fresh context) and fix rounds
    review: dict | None = None
    if reviewer is not None and config.review:
        for round_no in range(0, config.max_review_rounds + 1):
            events.emit("review", "started", f"Review round {round_no + 1}")
            result = await reviewer.run(
                review_prompt(issue_number, title, body, plan, repo.diff_text(), config.test_command),
                repo_dir, min(config.review_budget_usd, max(budget_left(), 0.1)))
            spent += result.cost_usd
            review = result.structured
            if result.is_error or not review or review.get("verdict") not in ("approve", "request_changes"):
                events.emit("review", "failed", "Reviewer gave no usable verdict; continuing without it",
                            cost_usd=round(result.cost_usd, 4))
                review = None
                break
            blockers = [f for f in review.get("findings", []) if f.get("severity") == "blocker"]
            events.emit("review", "succeeded", review.get("summary", "")[:500], verdict=review["verdict"],
                        blockers=len(blockers), cost_usd=round(result.cost_usd, 4))
            if review["verdict"] == "approve" or not blockers:
                break
            if round_no == config.max_review_rounds:
                break  # out of fix rounds: open the PR anyway, with the findings shown
            passed, fix_summary = await code_until_green(
                fix_review_prompt(blockers, config.test_command), f"Fix review round {round_no + 1}")
            if not passed:
                return fail("review_fix", fix_summary)
            summary += "\n\n**After review:** " + fix_summary
            problem = check_guardrails()
            if problem:
                return fail("guardrails", problem)

    # --- PR
    verdict = review.get("verdict") if review else None
    pr_url = None
    if push:
        repo.commit_and_push(branch, f"Resolve #{issue_number}: {title}")
        review_line = {
            "approve": "✅ Reviewer agent: approved",
            "request_changes": "⚠️ Reviewer agent: blocking findings remain — see review comment",
            None: "Reviewer agent: not run",
        }[verdict]
        pr_body = (
            f"Closes #{issue_number}\n\n{summary}\n\n---\n"
            f"🤖 Opened by the agent orchestrator · {attempt} coding tr{'y' if attempt == 1 else 'ies'} · "
            f"~${spent:.2f} · `{config.test_command}` passed · {review_line}. Review before merging."
        )
        pr_title = f"[agent] {title}"
        if verdict == "request_changes":
            pr_title = f"[agent][needs attention] {title}"
        pr_url = github.open_pr(branch, config.base_branch, pr_title, pr_body)
        if review:
            github.comment_pr(pr_url, format_review(review))
        github.remove_label(issue_number, "plan-ready")
        github.comment(issue_number, f"🤖 Pull request ready for review: {pr_url}")
        events.emit("pull_request", "succeeded", pr_url, url=pr_url, review=verdict)

    events.emit("run", "needs_review", "Waiting for human review", cost_usd=round(spent, 4), attempts=attempt,
                pr_url=pr_url, review=verdict)
    return RunOutcome("succeeded", pr_url=pr_url, cost_usd=spent, attempts=attempt, review_verdict=verdict)


def format_review(review: dict) -> str:
    icon = "✅" if review.get("verdict") == "approve" else "⚠️"
    verdict = {"approve": "approved", "request_changes": "changes requested"}.get(review.get("verdict"), "?")
    lines = [f"### {icon} Reviewer agent: {verdict}", "", review.get("summary", "")]
    findings = review.get("findings") or []
    if findings:
        lines += ["", "| Severity | Where | Finding |", "|---|---|---|"]
        for f in findings:
            where = f"`{f.get('file', '?')}{':' + str(f['line']) if f.get('line') else ''}`"
            comment = str(f.get("comment", "")).replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {f.get('severity', '?')} | {where} | {comment} |")
    lines += ["", "_This review comes from a separate agent that did not see the coder's reasoning._"]
    return "\n".join(lines)
