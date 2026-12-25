"""Workflow tests: a real temporary git repo, fake agents and a fake GitHub."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from orchestrator.agents import AgentResult, extract_json
from orchestrator.config import ProjectConfig
from orchestrator.events import EventLog
from orchestrator.workflow import PLAN_MARKER, latest_plan, run_issue, run_plan


def git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    d = tmp_path / "project"
    d.mkdir()
    git("init", "-b", "main", cwd=d)
    (d / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    git("add", "-A", cwd=d)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "init", cwd=d)
    return d


class FakeGitHub:
    def __init__(self, comments: list[dict] | None = None):
        self.comments: list[dict] = comments or []
        self.issue_comments: list[str] = []
        self.pr_comments: list[str] = []
        self.labels: set[str] = set()
        self.prs: list[dict] = []

    def get_issue(self, number):
        return {"number": number, "title": "Fix add()", "body": "add() subtracts", "labels": sorted(self.labels)}

    def list_comments(self, number):
        return list(self.comments)

    def open_pr(self, branch, base, title, body):
        self.prs.append({"branch": branch, "title": title, "body": body})
        return "https://github.com/x/y/pull/1"

    def comment(self, issue, body):
        self.issue_comments.append(body)
        self.comments.append({"body": body, "author_association": "OWNER"})

    def comment_pr(self, pr_url, body):
        self.pr_comments.append(body)

    def add_label(self, issue, label):
        self.labels.add(label)

    def remove_label(self, issue, label):
        self.labels.discard(label)


class ScriptedCoder:
    """Applies one file edit per attempt, from a script."""

    def __init__(self, edits: list[dict[str, str]], cost: float = 0.5, error: bool = False):
        self.edits = edits
        self.cost = cost
        self.error = error
        self.prompts: list[str] = []

    async def run(self, prompt, cwd, budget_usd):
        self.prompts.append(prompt)
        if self.edits:
            for name, content in self.edits.pop(0).items():
                (cwd / name).parent.mkdir(parents=True, exist_ok=True)
                (cwd / name).write_text(content)
        return AgentResult(summary="Fixed add()", cost_usd=self.cost, turns=3, is_error=self.error)


class ScriptedReviewer:
    def __init__(self, verdicts: list[dict | None]):
        self.verdicts = verdicts
        self.prompts: list[str] = []

    async def run(self, prompt, cwd, budget_usd):
        self.prompts.append(prompt)
        v = self.verdicts.pop(0) if self.verdicts else None
        return AgentResult(summary=json.dumps(v) if v else "", cost_usd=0.1, structured=v)


class FakePlanner:
    def __init__(self, text="## Summary\nFix the operator.", error=False):
        self.text, self.error = text, error
        self.prompts: list[str] = []

    async def run(self, prompt, cwd, budget_usd):
        self.prompts.append(prompt)
        return AgentResult(summary=self.text, cost_usd=0.05, is_error=self.error)


TEST_CMD = "python -B -c \"import calc; assert calc.add(2, 3) == 5\""
GOOD = {"calc.py": "def add(a, b):\n    return a + b\n"}
STILL_BAD = {"calc.py": "def add(a, b):\n    return a * b\n"}
APPROVE = {"verdict": "approve", "summary": "Looks right.", "findings": []}
BLOCK = {"verdict": "request_changes", "summary": "Missing test.",
         "findings": [{"severity": "blocker", "file": "calc.py", "line": 2, "comment": "Add a test for negatives"}]}


def make(tmp_path, **overrides):
    cfg = ProjectConfig(test_command=TEST_CMD, **overrides)
    events = EventLog("x/y", 7, path=tmp_path / "events.jsonl", webhook_url="")
    return cfg, events


# --------------------------------------------------------------------------- phase 1 behaviour

async def test_happy_path_opens_pr(repo, tmp_path):
    cfg, events = make(tmp_path)
    gh = FakeGitHub()
    out = await run_issue(7, repo, cfg, ScriptedCoder([GOOD]), gh, events, push=False)
    assert out.status == "succeeded" and out.attempts == 1
    steps = [(e.step, e.status) for e in events.events]
    assert ("test", "succeeded") in steps and steps[-1] == ("run", "needs_review")
    lines = [json.loads(l) for l in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert len({l["run_id"] for l in lines}) == 1


async def test_retries_with_test_output_then_succeeds(repo, tmp_path):
    cfg, events = make(tmp_path)
    coder = ScriptedCoder([STILL_BAD, GOOD])
    out = await run_issue(7, repo, cfg, coder, FakeGitHub(), events, push=False)
    assert out.status == "succeeded" and out.attempts == 2
    assert "tests failing" in coder.prompts[1]


async def test_gives_up_after_max_attempts(repo, tmp_path):
    cfg, events = make(tmp_path, max_attempts=2)
    gh = FakeGitHub()
    out = await run_issue(7, repo, cfg, ScriptedCoder([STILL_BAD, STILL_BAD]), gh, events, push=False)
    assert out.status == "failed" and "after 2 tries" in out.reason
    assert "agent-failed" in gh.labels


async def test_budget_cap_stops_run(repo, tmp_path):
    cfg, events = make(tmp_path, max_budget_usd=1.0, max_attempts=5)
    out = await run_issue(7, repo, cfg, ScriptedCoder([STILL_BAD] * 5, cost=0.6), FakeGitHub(), events, push=False)
    assert out.status == "failed" and "Budget" in out.reason
    assert out.attempts == 2


async def test_blocks_protected_paths(repo, tmp_path):
    cfg, events = make(tmp_path)
    edit = {**GOOD, ".github/workflows/ci.yml": "hacked: true\n"}
    out = await run_issue(7, repo, cfg, ScriptedCoder([edit]), FakeGitHub(), events, push=False)
    assert out.status == "failed" and "protected" in out.reason


async def test_blocks_oversized_change(repo, tmp_path):
    cfg, events = make(tmp_path, max_changed_lines=10)
    edit = {**GOOD, "big.py": "x = 1\n" * 50}
    out = await run_issue(7, repo, cfg, ScriptedCoder([edit]), FakeGitHub(), events, push=False)
    assert out.status == "failed" and "too large" in out.reason


async def test_agent_error_fails_fast(repo, tmp_path):
    cfg, events = make(tmp_path)
    out = await run_issue(7, repo, cfg, ScriptedCoder([{}], error=True), FakeGitHub(), events, push=False)
    assert out.status == "failed" and out.attempts == 1


def test_config_rejects_unknown_keys(tmp_path):
    (tmp_path / "orchestrator.yaml").write_text("test_comand: pytest\n")
    with pytest.raises(ValueError, match="test_comand"):
        ProjectConfig.load(tmp_path)


def test_shipped_config_template_loads(tmp_path):
    from importlib import resources
    text = resources.files("orchestrator").joinpath("templates", "orchestrator.yaml").read_text()
    (tmp_path / "orchestrator.yaml").write_text(text)
    cfg = ProjectConfig.load(tmp_path)
    assert cfg.require_plan and cfg.review


# --------------------------------------------------------------------------- planner

async def test_plan_is_posted_and_labelled(repo, tmp_path):
    cfg, events = make(tmp_path)
    gh = FakeGitHub()
    gh.labels.add("plan-approved")
    out = await run_plan(7, repo, cfg, FakePlanner(), gh, events)
    assert out.status == "planned"
    assert gh.issue_comments[-1].startswith(PLAN_MARKER)
    assert "/approve" in gh.issue_comments[-1]
    assert "plan-ready" in gh.labels and "plan-approved" not in gh.labels
    assert latest_plan(gh.comments) == "## Summary\nFix the operator."


async def test_revise_sends_previous_plan_and_feedback(repo, tmp_path):
    cfg, events = make(tmp_path)
    gh = FakeGitHub()
    await run_plan(7, repo, cfg, FakePlanner("## Summary\nPlan v1"), gh, events)
    planner = FakePlanner("## Summary\nPlan v2")
    await run_plan(7, repo, cfg, planner, gh, events, feedback="Also handle floats")
    assert "Plan v1" in planner.prompts[0] and "Also handle floats" in planner.prompts[0]
    assert "(revised)" in gh.issue_comments[-1]
    assert latest_plan(gh.comments) == "## Summary\nPlan v2"


async def test_planner_error_marks_failed(repo, tmp_path):
    cfg, events = make(tmp_path)
    gh = FakeGitHub()
    out = await run_plan(7, repo, cfg, FakePlanner("", error=True), gh, events)
    assert out.status == "failed" and "agent-failed" in gh.labels


async def test_coder_gets_the_approved_plan(repo, tmp_path):
    cfg, events = make(tmp_path)
    gh = FakeGitHub([{"body": f"{PLAN_MARKER}\n### 🗺️ Plan\n\nUse the + operator.\n\n---\n🤖 Reply", "author_association": "OWNER"}])
    coder = ScriptedCoder([GOOD])
    await run_issue(7, repo, cfg, coder, gh, events, push=False)
    assert "Approved plan" in coder.prompts[0] and "Use the + operator." in coder.prompts[0]
    assert "Reply" not in coder.prompts[0]


# --------------------------------------------------------------------------- reviewer

async def test_review_approve_opens_pr_with_review_comment(repo, tmp_path, monkeypatch):
    cfg, events = make(tmp_path)
    gh = FakeGitHub()
    monkeypatch.setattr("orchestrator.git_ops.LocalRepo.commit_and_push", lambda self, b, m: None)
    reviewer = ScriptedReviewer([APPROVE])
    out = await run_issue(7, repo, cfg, ScriptedCoder([GOOD]), gh, events, reviewer=reviewer, push=True)
    assert out.review_verdict == "approve"
    assert "diff" in reviewer.prompts[0] and "return a + b" in reviewer.prompts[0]
    assert gh.prs[0]["title"] == "[agent] Fix add()"
    assert "approved" in gh.pr_comments[0]


async def test_review_blocker_gets_fixed_then_approved(repo, tmp_path):
    cfg, events = make(tmp_path)
    coder = ScriptedCoder([GOOD, {"test_calc.py": "def test_neg():\n    pass\n"}])
    reviewer = ScriptedReviewer([BLOCK, APPROVE])
    out = await run_issue(7, repo, cfg, coder, FakeGitHub(), events, reviewer=reviewer, push=False)
    assert out.status == "succeeded" and out.review_verdict == "approve"
    assert "Add a test for negatives" in coder.prompts[1]
    assert len(reviewer.prompts) == 2


async def test_review_blockers_left_after_rounds_flag_the_pr(repo, tmp_path, monkeypatch):
    cfg, events = make(tmp_path, max_review_rounds=1)
    gh = FakeGitHub()
    monkeypatch.setattr("orchestrator.git_ops.LocalRepo.commit_and_push", lambda self, b, m: None)
    coder = ScriptedCoder([GOOD, {"note.py": "x = 1\n"}])
    out = await run_issue(7, repo, cfg, coder, gh, events, reviewer=ScriptedReviewer([BLOCK, BLOCK]), push=True)
    assert out.status == "succeeded" and out.review_verdict == "request_changes"
    assert "needs attention" in gh.prs[0]["title"]
    assert "blocker" in gh.pr_comments[0]


async def test_unusable_review_does_not_block(repo, tmp_path):
    cfg, events = make(tmp_path)
    out = await run_issue(7, repo, cfg, ScriptedCoder([GOOD]), FakeGitHub(), events,
                          reviewer=ScriptedReviewer([None]), push=False)
    assert out.status == "succeeded" and out.review_verdict is None


async def test_review_off_in_config(repo, tmp_path):
    cfg, events = make(tmp_path, review=False)
    reviewer = ScriptedReviewer([BLOCK])
    out = await run_issue(7, repo, cfg, ScriptedCoder([GOOD]), FakeGitHub(), events, reviewer=reviewer, push=False)
    assert out.status == "succeeded" and reviewer.prompts == []


def test_extract_json_from_text():
    assert extract_json('Here:\n```json\n{"verdict": "approve"}\n```') == {"verdict": "approve"}
    assert extract_json("no json") is None
