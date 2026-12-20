"""The coding agent, built on the Claude Agent SDK.

The workflow only depends on the `Coder` protocol, so tests can swap in a fake
and later phases can add planner/reviewer agents the same way.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .config import ProjectConfig


@dataclass
class AgentResult:
    summary: str
    cost_usd: float = 0.0
    turns: int = 0
    is_error: bool = False


class Coder(Protocol):
    async def run(self, prompt: str, cwd: Path, budget_usd: float) -> AgentResult: ...


CODER_SYSTEM_PROMPT = """You are the coding agent in an automated development pipeline.
You work inside a git checkout of the project. Your job is to make the change the
GitHub issue asks for, with tests, and nothing else.

Rules:
- Read the relevant code before editing. Follow the project's existing style.
- Add or update tests that prove the change works.
- Run the project's test command yourself before finishing and fix failures.
- Keep the change as small as the issue allows. No drive-by refactors.
- Never run git commit, git push, or gh. The orchestrator handles git and GitHub.
- Never edit CI workflows, secrets, .env files, or orchestrator.yaml.
- If the issue is unclear or impossible, stop and explain why instead of guessing.

When you finish, reply with a short summary for the pull request description:
what changed, why, and how it was tested."""


class ClaudeCoder:
    """Runs one coding attempt with the Claude Agent SDK."""

    def __init__(self, config: ProjectConfig):
        self.config = config

    async def run(self, prompt: str, cwd: Path, budget_usd: float) -> AgentResult:
        from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

        system = CODER_SYSTEM_PROMPT
        if self.config.project_notes:
            system += "\n\nProject notes:\n" + self.config.project_notes

        options = ClaudeAgentOptions(
            system_prompt=system,
            cwd=str(cwd),
            model=self.config.model,
            max_turns=self.config.max_turns,
            max_budget_usd=budget_usd,
            permission_mode="acceptEdits",
            allowed_tools=["Read", "Edit", "Write", "Glob", "Grep", "Bash"],
            disallowed_tools=[
                "Bash(git commit:*)",
                "Bash(git push:*)",
                "Bash(gh:*)",
                "Bash(curl:*)",
                "Bash(wget:*)",
                "WebFetch",
            ],
        )

        result = AgentResult(summary="", is_error=True)
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, ResultMessage):
                result = AgentResult(
                    summary=(message.result or "").strip(),
                    cost_usd=message.total_cost_usd or 0.0,
                    turns=message.num_turns,
                    is_error=message.is_error,
                )
        return result


def first_attempt_prompt(issue_number: int, title: str, body: str, test_command: str) -> str:
    return f"""Resolve GitHub issue #{issue_number}.

Title: {title}

Description:
{body or "(no description)"}

The test command is: {test_command}
It must pass when you are done."""


def retry_prompt(test_command: str, test_output: str) -> str:
    tail = test_output[-6000:]
    return f"""Your previous attempt left the tests failing.

Command: {test_command}
Output (last part):
{tail}

Fix the cause. Do not delete or weaken tests to make them pass."""
