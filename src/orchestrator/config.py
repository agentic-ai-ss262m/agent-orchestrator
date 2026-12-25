"""Per-project settings, read from orchestrator.yaml in the target repo."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class ProjectConfig:
    # Shell command that must pass before a PR is opened, e.g. "pytest -q" or "npm test".
    test_command: str = "pytest -q"
    # Optional setup run once before the agent starts, e.g. "pip install -e .[dev]".
    setup_command: str | None = None
    # How many times the coder may try to get the tests green.
    max_attempts: int = 3
    # Hard cap on coding + review spend per issue, in US dollars (an estimate on a subscription).
    max_budget_usd: float = 5.0
    # Hard cap on agent turns per attempt.
    max_turns: int = 40
    model: str | None = None
    # Refuse to open a PR that touches more lines than this.
    max_changed_lines: int = 800
    # Paths the agent must never change (glob patterns).
    protected_paths: list[str] = field(
        default_factory=lambda: [".github/workflows/*", ".env*", "**/secrets/**", "orchestrator.yaml"]
    )
    base_branch: str = "main"
    branch_prefix: str = "agent/issue-"
    # Free-text notes for the agents: conventions, architecture, gotchas.
    project_notes: str = ""

    # --- Phase 2 ---
    # Post a plan and wait for your approval before writing code.
    require_plan: bool = True
    # Issues with this label skip the plan and go straight to coding.
    quick_label: str = "agent-quick"
    plan_budget_usd: float = 1.0
    plan_max_turns: int = 25
    # Run a separate reviewer agent on the change before the PR opens.
    review: bool = True
    # How many times the coder may fix blocking review findings.
    max_review_rounds: int = 1
    review_budget_usd: float = 1.0
    review_max_turns: int = 20

    @classmethod
    def load(cls, repo_dir: Path) -> "ProjectConfig":
        path = repo_dir / "orchestrator.yaml"
        if not path.exists():
            return cls()
        data = yaml.safe_load(path.read_text()) or {}
        known = {f for f in cls.__dataclass_fields__}
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"Unknown keys in orchestrator.yaml: {sorted(unknown)}")
        return cls(**data)
