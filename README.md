# Agent orchestrator

Label a GitHub issue `agent`. A **planner** reads the code and posts a plan on the issue. You reply `/approve`. A **coder** then implements the plan with tests and gets them passing. A separate **reviewer**, which never sees the coder's reasoning, checks the diff. If it finds blocking problems, the coder fixes them. Finally a pull request opens with the review attached, and you merge it.

```
label "agent"
  → planner (read-only) posts plan, label "plan-ready"          ← you: /approve · /revise <notes> · /code
/approve → label "plan-approved"
  → branch → setup → [coder → tests] × max_attempts → guardrails
  → reviewer (fresh context, read-only)
      blockers? → coder fixes → tests → guardrails → reviewer again   (× max_review_rounds)
  → PR + review comment → your CI → you merge
```

Small jobs can skip the plan: add the `agent-quick` label together with `agent`, or comment `/code`.

## Commands on an issue

Only the repo owner, members and collaborators can run these.

| You do | What happens |
|---|---|
| Add label `agent` | Planner posts a plan (or coder starts, if the issue also has `agent-quick`) |
| Comment `/approve` or add label `plan-approved` | Coding starts from the latest plan |
| Comment `/revise <what to change>` | Planner writes a new plan using your notes. Multi-line is fine |
| Comment `/code` | Skip the plan and code now |

These all work from the GitHub mobile app.

## Add it to a project (any number of projects)

Run once on your computer:

```powershell
pip install "git+https://github.com/YOUR_USER/agent-orchestrator.git@main"
```

Then, in each project folder:

```powershell
orchestrator init            # writes .github/workflows/agent.yml + orchestrator.yaml, creates labels
#   --ci                     also add a basic Python CI workflow
#   --orchestrator-repo you/agent-orchestrator   if your repo has another name
gh secret set CLAUDE_CODE_OAUTH_TOKEN
gh secret set AGENT_GH_TOKEN
```

Edit `orchestrator.yaml` (`test_command`, `setup_command`, `project_notes`), then commit and push to `main`.

For a project that isn't Python, add its toolchain step in `agent.yml` (there's a commented Node example) and set `test_command` / `setup_command`, e.g. `npm ci` and `npm test`.

**Fine-grained `AGENT_GH_TOKEN`:** give it access to each repo you add.

## Settings (`orchestrator.yaml`)

| Key | Default | What it does |
|---|---|---|
| `test_command` | `pytest -q` | Must pass before a PR opens |
| `setup_command` | none | Run once before coding |
| `require_plan` | `true` | Plan first and wait for `/approve` |
| `quick_label` | `agent-quick` | Label that skips the plan |
| `review` | `true` | Run the reviewer agent |
| `max_review_rounds` | `1` | Times the coder may fix blocking findings |
| `max_attempts` | `3` | Coding tries to get tests green |
| `max_budget_usd` | `5.0` | Spend cap per issue (an estimate on a Claude subscription) |
| `plan_budget_usd` / `review_budget_usd` | `1.0` | Caps for planner / each review |
| `max_turns` / `plan_max_turns` / `review_max_turns` | 40 / 25 / 20 | Turn caps per session |
| `max_changed_lines` | `800` | Refuse bigger PRs |
| `protected_paths` | CI, `.env*`, secrets, this file | Run fails if the agent edits these |
| `project_notes` | empty | Read by every agent: conventions, architecture, gotchas |

If blocking review findings remain after the last fix round, the PR still opens, but its title says **[needs attention]** and the review comment lists the findings.

## Upgrading a repo from Phase 1

Run `orchestrator init --force` in the project to replace `agent.yml` and `orchestrator.yaml`. Re-apply your `test_command`/`setup_command` afterwards, or skip `--force` and copy the new `agent.yml` from `src/orchestrator/templates/` by hand. The old `orchestrator run --issue N` workflow still works; it just skips the plan.

## Run locally

```powershell
orchestrator plan --issue 12 --repo ..\my-project
orchestrator run  --issue 12 --repo ..\my-project --no-push
```

Needs `CLAUDE_CODE_OAUTH_TOKEN` set and `gh auth login`.

## Event format (contract for the tracker app)

Each line of `agent-events.jsonl` (and each webhook POST):

```json
{"run_id": "a1b2c3d4e5f6", "project": "user/repo", "issue": 12,
 "step": "review", "status": "succeeded", "message": "...", "data": {"verdict": "approve", "blockers": 0},
 "ts": 1766234400.0, "id": "..."}
```

Steps: `run`, `plan`, `branch`, `setup`, `code`, `test`, `guardrails`, `review`, `review_fix`, `pull_request`.
A run's last `run` event is `needs_review` (plan or PR waiting for you) or `failed`.

## Tests

```powershell
pip install -e ".[dev]"
pytest -q
```

## Layout

| Path | What it is |
|---|---|
| `src/orchestrator/dispatch.py` | Turns a GitHub event into plan / revise / approve / code |
| `src/orchestrator/workflow.py` | Plan workflow and code → test → guardrails → review → PR |
| `src/orchestrator/agents.py` | Planner, coder and reviewer: prompts, tools, review schema |
| `src/orchestrator/git_ops.py` | Git and GitHub (`gh`) operations |
| `src/orchestrator/events.py` | Event log for the tracker |
| `src/orchestrator/templates/` | Files `orchestrator init` writes |
