"""Workflow tests: a real temporary git repo, a fake coder and a fake GitHub."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from orchestrator.agents import AgentResult
from orchestrator.config import ProjectConfig
from orchestrator.events import EventLog
from orchestrator.workflow import run_issue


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
    def __init__(self):
        self.comments: list[str] = []
        self.labels: list[str] = []
        self.prs: list[dict] = []

    def get_issue(self, number):
        return {"number": number, "title": "Fix add()", "body": "add() subtracts"}

    def open_pr(self, branch, base, title, body):
        self.prs.append({"branch": branch, "title": title, "body": body})
        return "https://github.com/x/y/pull/1"

    def comment(self, issue, body):
        self.comments.append(body)

    def add_label(self, issue, label):
        self.labels.append(label)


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


TEST_CMD = "python -B -c \"import calc; assert calc.add(2, 3) == 5\""
GOOD = {"calc.py": "def add(a, b):\n    return a + b\n"}
STILL_BAD = {"calc.py": "def add(a, b):\n    return a * b\n"}


def make(repo, tmp_path, **overrides):
    cfg = ProjectConfig(test_command=TEST_CMD, **overrides)
    events = EventLog("x/y", 7, path=tmp_path / "events.jsonl", webhook_url="")
    return cfg, events


async def test_happy_path_opens_pr(repo, tmp_path):
    cfg, events = make(repo, tmp_path)
    gh, coder = FakeGitHub(), ScriptedCoder([GOOD])
    out = await run_issue(7, repo, cfg, coder, gh, events, push=False)
    assert out.status == "succeeded" and out.attempts == 1
    steps = [(e.step, e.status) for e in events.events]
    assert ("test", "succeeded") in steps and steps[-1] == ("run", "needs_review")
    # events file is valid JSON lines with a shared run id
    lines = [json.loads(l) for l in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert len({l["run_id"] for l in lines}) == 1


async def test_retries_with_test_output_then_succeeds(repo, tmp_path):
    cfg, events = make(repo, tmp_path)
    coder = ScriptedCoder([STILL_BAD, GOOD])
    out = await run_issue(7, repo, cfg, coder, FakeGitHub(), events, push=False)
    assert out.status == "succeeded" and out.attempts == 2
    assert "tests failing" in coder.prompts[1]


async def test_gives_up_after_max_attempts(repo, tmp_path):
    cfg, events = make(repo, tmp_path, max_attempts=2)
    gh = FakeGitHub()
    out = await run_issue(7, repo, cfg, ScriptedCoder([STILL_BAD, STILL_BAD]), gh, events, push=False)
    assert out.status == "failed" and "after 2 attempts" in out.reason
    assert "agent-failed" in gh.labels


async def test_budget_cap_stops_run(repo, tmp_path):
    cfg, events = make(repo, tmp_path, max_budget_usd=1.0, max_attempts=5)
    out = await run_issue(7, repo, cfg, ScriptedCoder([STILL_BAD] * 5, cost=0.6), FakeGitHub(), events, push=False)
    assert out.status == "failed" and "Budget" in out.reason
    assert out.attempts == 2


async def test_blocks_protected_paths(repo, tmp_path):
    cfg, events = make(repo, tmp_path)
    edit = {**GOOD, ".github/workflows/ci.yml": "hacked: true\n"}
    out = await run_issue(7, repo, cfg, ScriptedCoder([edit]), FakeGitHub(), events, push=False)
    assert out.status == "failed" and "protected" in out.reason


async def test_blocks_oversized_change(repo, tmp_path):
    cfg, events = make(repo, tmp_path, max_changed_lines=10)
    edit = {**GOOD, "big.py": "x = 1\n" * 50}
    out = await run_issue(7, repo, cfg, ScriptedCoder([edit]), FakeGitHub(), events, push=False)
    assert out.status == "failed" and "too large" in out.reason


async def test_agent_error_fails_fast(repo, tmp_path):
    cfg, events = make(repo, tmp_path)
    out = await run_issue(7, repo, cfg, ScriptedCoder([{}], error=True), FakeGitHub(), events, push=False)
    assert out.status == "failed" and out.attempts == 1


def test_config_rejects_unknown_keys(tmp_path):
    (tmp_path / "orchestrator.yaml").write_text("test_comand: pytest\n")
    with pytest.raises(ValueError, match="test_comand"):
        ProjectConfig.load(tmp_path)
