"""The three agents — planner, coder, reviewer — built on the Claude Agent SDK.

The workflow depends only on the `Agent` protocol, so tests can swap in fakes.
Each role gets its own system prompt, its own tools and a fresh context:
the reviewer never sees the coder's reasoning, only the issue, plan and diff.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .config import ProjectConfig


@dataclass
class AgentResult:
    summary: str
    cost_usd: float = 0.0
    turns: int = 0
    is_error: bool = False
    structured: dict[str, Any] | None = None


class Agent(Protocol):
    async def run(self, prompt: str, cwd: Path, budget_usd: float) -> AgentResult: ...


# --------------------------------------------------------------------------- prompts

PLANNER_SYSTEM_PROMPT = """You are the planning agent in an automated development pipeline.
You can read the project but not change it. Your plan will be shown to the project owner,
who approves it before a separate coding agent implements it.

Read the relevant code first, then write a plan in Markdown with exactly these sections:

## Summary
One or two sentences: what will change and why.
## Files
A bullet list of files to create or modify, each with a few words on the change.
## Steps
Numbered, concrete implementation steps.
## Tests
Which tests will be added or changed, and what each proves.
## Risks
Anything that could break, and edge cases. Write "None" if there are none.
## Questions
Anything ambiguous in the issue that the owner should answer. Write "None" if there are none.

Keep it short and specific to this codebase. No code blocks longer than a few lines.
Reply with the plan only."""

CODER_SYSTEM_PROMPT = """You are the coding agent in an automated development pipeline.
You work inside a git checkout of the project. Your job is to make the change the
GitHub issue asks for, with tests, and nothing else.

Rules:
- If an approved plan is given, follow it. If you must deviate, say why in your summary.
- Read the relevant code before editing. Follow the project's existing style.
- Add or update tests that prove the change works.
- Run the project's test command yourself before finishing and fix failures.
- Keep the change as small as the issue allows. No drive-by refactors.
- Never run git commit, git push, or gh. The orchestrator handles git and GitHub.
- Never edit CI workflows, secrets, .env files, or orchestrator.yaml.
- If the issue is unclear or impossible, stop and explain why instead of guessing.

When you finish, reply with a short summary for the pull request description:
what changed, why, and how it was tested."""

REVIEWER_SYSTEM_PROMPT = """You are the code review agent in an automated development pipeline.
A different agent wrote the change you are reviewing. You have not seen its reasoning,
and you should not trust its claims: check the code yourself. You can read the project
but not change it.

Review the diff against the issue and the approved plan. Look for:
- bugs and unhandled edge cases
- behaviour the issue asked for that is missing or wrong
- tests that are missing, trivial, or don't test what they claim
- security problems (injection, secrets, unsafe input handling)
- changes unrelated to the issue

Severity:
- "blocker": must be fixed before merging (a bug, missing required behaviour,
  a missing test for required behaviour, a security problem).
- "suggestion": worth considering, not required.

Use verdict "request_changes" only if there is at least one blocker.
Do not invent problems to look thorough; an approve with no findings is fine."""

REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "request_changes"]},
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["blocker", "suggestion"]},
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "comment": {"type": "string"},
                },
                "required": ["severity", "file", "comment"],
            },
        },
    },
    "required": ["verdict", "summary", "findings"],
}

READ_ONLY_TOOLS = ["Read", "Glob", "Grep"]
NO_NETWORK_OR_GIT = [
    "Bash(git commit:*)",
    "Bash(git push:*)",
    "Bash(gh:*)",
    "Bash(curl:*)",
    "Bash(wget:*)",
    "WebFetch",
    "WebSearch",
]


@dataclass
class Role:
    name: str
    system_prompt: str
    allowed_tools: list[str]
    disallowed_tools: list[str] = field(default_factory=list)
    permission_mode: str | None = None
    max_turns_attr: str = "max_turns"
    output_schema: dict[str, Any] | None = None


PLANNER = Role("planner", PLANNER_SYSTEM_PROMPT, READ_ONLY_TOOLS,
               ["Edit", "Write", "Bash", "NotebookEdit", "WebFetch", "WebSearch"],
               max_turns_attr="plan_max_turns")
CODER = Role("coder", CODER_SYSTEM_PROMPT, ["Read", "Edit", "Write", "Glob", "Grep", "Bash"],
             NO_NETWORK_OR_GIT, permission_mode="acceptEdits")
REVIEWER = Role("reviewer", REVIEWER_SYSTEM_PROMPT, READ_ONLY_TOOLS,
                ["Edit", "Write", "Bash", "NotebookEdit", "WebFetch", "WebSearch"],
                max_turns_attr="review_max_turns", output_schema=REVIEW_SCHEMA)


class ClaudeAgent:
    """Runs one agent session with the Claude Agent SDK."""

    def __init__(self, config: ProjectConfig, role: Role):
        self.config = config
        self.role = role

    async def run(self, prompt: str, cwd: Path, budget_usd: float) -> AgentResult:
        from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

        system = self.role.system_prompt
        if self.config.project_notes:
            system += "\n\nProject notes:\n" + self.config.project_notes

        kwargs: dict[str, Any] = dict(
            system_prompt=system,
            cwd=str(cwd),
            model=self.config.model,
            max_turns=getattr(self.config, self.role.max_turns_attr),
            max_budget_usd=budget_usd,
            allowed_tools=self.role.allowed_tools,
            disallowed_tools=self.role.disallowed_tools,
        )
        if self.role.permission_mode:
            kwargs["permission_mode"] = self.role.permission_mode
        if self.role.output_schema:
            kwargs["output_format"] = {"type": "json_schema", "schema": self.role.output_schema}

        result = AgentResult(summary="", is_error=True)
        async for message in query(prompt=prompt, options=ClaudeAgentOptions(**kwargs)):
            if isinstance(message, ResultMessage):
                structured = getattr(message, "structured_output", None)
                text = (message.result or "").strip()
                if self.role.output_schema and not isinstance(structured, dict):
                    structured = extract_json(text)
                result = AgentResult(
                    summary=text,
                    cost_usd=message.total_cost_usd or 0.0,
                    turns=message.num_turns,
                    is_error=message.is_error,
                    structured=structured if isinstance(structured, dict) else None,
                )
        return result


def extract_json(text: str) -> dict | None:
    """Pull the last JSON object out of free text (fallback when structured output is absent)."""
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates = fenced or re.findall(r"(\{.*\})", text, re.S)
    for c in reversed(candidates):
        try:
            return json.loads(c)
        except json.JSONDecodeError:
            continue
    return None


# --------------------------------------------------------------------------- prompt builders

def issue_block(issue_number: int, title: str, body: str) -> str:
    return f"GitHub issue #{issue_number}\nTitle: {title}\n\nDescription:\n{body or '(no description)'}"


def plan_prompt(issue_number: int, title: str, body: str,
                previous_plan: str | None = None, feedback: str | None = None) -> str:
    text = "Write an implementation plan for this issue.\n\n" + issue_block(issue_number, title, body)
    if previous_plan and feedback:
        text += (f"\n\nYour previous plan:\n{previous_plan}\n\n"
                 f"The owner asked for these changes:\n{feedback}\n\nWrite the revised plan.")
    return text


def first_attempt_prompt(issue_number: int, title: str, body: str, test_command: str,
                         plan: str | None = None) -> str:
    text = "Resolve this GitHub issue.\n\n" + issue_block(issue_number, title, body)
    if plan:
        text += f"\n\nApproved plan (follow it):\n{plan}"
    text += f"\n\nThe test command is: {test_command}\nIt must pass when you are done."
    return text


def retry_prompt(test_command: str, test_output: str) -> str:
    tail = test_output[-6000:]
    return f"""Your previous attempt left the tests failing.

Command: {test_command}
Output (last part):
{tail}

Fix the cause. Do not delete or weaken tests to make them pass."""


def review_prompt(issue_number: int, title: str, body: str, plan: str | None, diff: str,
                  test_command: str) -> str:
    max_diff = 60_000
    shown = diff if len(diff) <= max_diff else diff[:max_diff] + "\n\n[diff truncated — read the files directly]"
    return (
        "Review this change.\n\n" + issue_block(issue_number, title, body)
        + (f"\n\nApproved plan:\n{plan}" if plan else "\n\n(No plan was required for this issue.)")
        + f"\n\nThe test command `{test_command}` passes on this change.\n\nDiff:\n```diff\n{shown}\n```"
        + "\n\nReply with JSON: {\"verdict\", \"summary\", \"findings\": [{\"severity\", \"file\", \"line\", \"comment\"}]}."
    )


def fix_review_prompt(findings: list[dict], test_command: str) -> str:
    lines = "\n".join(
        f"- {f.get('file', '?')}{':' + str(f['line']) if f.get('line') else ''}: {f.get('comment', '')}"
        for f in findings
    )
    return f"""A reviewer found these blocking problems in your change:

{lines}

Fix them. Then run `{test_command}` and make sure it passes.
Do not delete or weaken tests. Reply with a short summary of what you changed."""
