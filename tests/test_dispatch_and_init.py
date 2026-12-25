from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

from orchestrator.cli import main
from orchestrator.config import ProjectConfig
from orchestrator.dispatch import decide

CFG = ProjectConfig()


def labeled(label, labels=("agent",), **issue):
    return {"action": "labeled", "label": {"name": label},
            "issue": {"number": 5, "state": "open", "labels": [{"name": l} for l in labels], **issue}}


def commented(body, assoc="OWNER", **issue):
    return {"action": "created", "comment": {"body": body, "author_association": assoc},
            "issue": {"number": 5, "state": "open", "labels": [], **issue}}


def test_agent_label_plans_by_default():
    assert decide("issues", labeled("agent"), CFG).action == "plan"


def test_quick_label_codes_straight_away():
    assert decide("issues", labeled("agent", ("agent", "agent-quick")), CFG).action == "code"


def test_plans_off_codes_straight_away():
    assert decide("issues", labeled("agent"), ProjectConfig(require_plan=False)).action == "code"


def test_plan_approved_label_codes():
    assert decide("issues", labeled("plan-approved"), CFG).action == "code"


def test_other_labels_ignored():
    assert decide("issues", labeled("bug"), CFG).action == "ignore"


def test_approve_comment():
    assert decide("issue_comment", commented("/approve"), CFG).action == "approve"


def test_revise_keeps_multiline_feedback():
    d = decide("issue_comment", commented("/revise use a regex\nand handle unicode"), CFG)
    assert d.action == "revise" and d.feedback == "use a regex\nand handle unicode"


def test_revise_without_text_ignored():
    assert decide("issue_comment", commented("/revise"), CFG).action == "ignore"


def test_code_comment_skips_plan():
    assert decide("issue_comment", commented("/code"), CFG).action == "code"


def test_strangers_cannot_command():
    for assoc in ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR"):
        assert decide("issue_comment", commented("/approve", assoc), CFG).action == "ignore"


def test_bot_comments_and_prs_and_closed_ignored():
    assert decide("issue_comment", commented("🤖 Plan approved."), CFG).action == "ignore"
    assert decide("issue_comment", commented("/approve", pull_request={"url": "x"}), CFG).action == "ignore"
    assert decide("issues", labeled("agent", state="closed"), CFG).action == "ignore"


def test_init_writes_files(tmp_path: Path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    rc = main(["init", "--repo", str(tmp_path), "--orchestrator-repo", "me/agent-orchestrator",
               "--ci", "--no-labels"])
    assert rc == 0
    wf = (tmp_path / ".github/workflows/agent.yml").read_text()
    assert "me/agent-orchestrator.git@main" in wf and "__ORCH_REPO__" not in wf
    parsed = yaml.safe_load(wf)
    assert "issue_comment" in parsed[True] and parsed["jobs"]["run"]["steps"][3]["run"] == "orchestrator dispatch"
    assert ProjectConfig.load(tmp_path).require_plan
    assert (tmp_path / ".github/workflows/ci.yml").exists()
    # second run does not overwrite without --force
    (tmp_path / "orchestrator.yaml").write_text("test_command: npm test\n")
    main(["init", "--repo", str(tmp_path), "--orchestrator-repo", "me/x", "--no-labels"])
    assert ProjectConfig.load(tmp_path).test_command == "npm test"
