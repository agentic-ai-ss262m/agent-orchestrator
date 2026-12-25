"""Turn a GitHub event into one action. Pure logic, so it is easy to test.

Triggers:
    label "agent" added         -> plan        (or code, if the issue also has the quick label
                                                 or require_plan is off)
    label "plan-approved" added -> code        (only if a plan exists)
    comment "/approve"          -> approve     (adds the plan-approved label, which starts coding)
    comment "/revise <text>"    -> revise      (new plan using your feedback)
    comment "/code"             -> code        (skip the plan for this issue)
Only comments from the repo owner, members and collaborators count.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import ProjectConfig

TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}


@dataclass
class Decision:
    action: str  # "plan" | "revise" | "approve" | "code" | "ignore"
    issue: int = 0
    feedback: str = ""
    reason: str = ""


def decide(event_name: str, event: dict, config: ProjectConfig) -> Decision:
    issue = event.get("issue") or {}
    number = int(issue.get("number") or 0)
    labels = {l.get("name") for l in issue.get("labels", [])}

    if not number:
        return Decision("ignore", reason="No issue in event")
    if issue.get("pull_request"):
        return Decision("ignore", number, reason="Comment is on a pull request")
    if issue.get("state") == "closed":
        return Decision("ignore", number, reason="Issue is closed")

    if event_name == "issues" and event.get("action") == "labeled":
        label = (event.get("label") or {}).get("name")
        if label == "agent":
            if not config.require_plan or config.quick_label in labels:
                return Decision("code", number, reason="Quick issue or plans turned off")
            return Decision("plan", number)
        if label == "plan-approved":
            return Decision("code", number, reason="Plan approved")
        return Decision("ignore", number, reason=f"Label '{label}' is not a trigger")

    if event_name == "issue_comment" and event.get("action") == "created":
        comment = event.get("comment") or {}
        if comment.get("author_association") not in TRUSTED:
            return Decision("ignore", number, reason="Commenter is not a collaborator")
        text = (comment.get("body") or "").strip()
        first, _, rest = text.partition(" ")
        cmd = first.lower()
        if cmd == "/approve":
            return Decision("approve", number)
        if cmd == "/revise":
            # Keep everything after the command, including following lines.
            feedback = text[len(first):].strip()
            if not feedback:
                return Decision("ignore", number, reason="/revise needs feedback text")
            return Decision("revise", number, feedback=feedback)
        if cmd == "/code":
            return Decision("code", number, reason="Owner asked to skip the plan")
        return Decision("ignore", number, reason="Not a command")

    return Decision("ignore", number, reason=f"Event {event_name}/{event.get('action')} is not handled")
