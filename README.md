# Agent orchestrator: Phase 1

Label a GitHub issue `agent`. A coding agent picks it up, writes the fix plus tests, and gets the tests passing. The orchestrator then checks guardrails and opens a pull request for you to review and merge.

```
issue labeled "agent"
  → branch agent/issue-N
  → setup command
  → [coding agent → run tests] × up to max_attempts (test output fed back on failure)
  → guardrails: protected paths, diff size, non-empty change
  → commit, push, open PR, comment on issue
  → your CI runs on the PR → you review and merge
```

The workflow is plain Python (`src/orchestrator/workflow.py`). The agent only writes code. It can't commit, push, call `gh`, or reach the web. Git and GitHub are handled by the orchestrator.

## Layout

| Path | What it is |
|---|---|
| `src/orchestrator/workflow.py` | The state machine: steps, retries, budget, guardrails |
| `src/orchestrator/agents.py` | Coding agent (Claude Agent SDK), its system prompt, retry prompts |
| `src/orchestrator/git_ops.py` | Git branch/diff/commit and GitHub via `gh` CLI |
| `src/orchestrator/events.py` | Event log: JSONL file + optional webhook (feeds the tracker app later) |
| `src/orchestrator/config.py` | Per-project `orchestrator.yaml` settings |
| `templates/` | Files to copy into each project repo |
| `tests/` | Workflow tests with a fake agent, run with `pytest` |

## Setup (about 15 minutes)

1. **Push this folder** to its own GitHub repo, e.g. `YOUR_USER/agent-orchestrator`.
2. **In each project repo** you want the agent to work on:
   - Copy `templates/agent.yml` to `.github/workflows/agent.yml` and change the `pip install` line to point at your orchestrator repo.
   - Copy `templates/ci.yml` to `.github/workflows/ci.yml` if the project has no CI yet.
   - Copy `templates/orchestrator.yaml` to the repo root and set `test_command`, `setup_command` and `project_notes`.
   - Create labels `agent` and `agent-failed` (Issues → Labels).
3. **Add repo secrets** (Settings → Secrets and variables → Actions):
   - `CLAUDE_CODE_OAUTH_TOKEN`: run `claude setup-token` on your computer (needs a Pro, Max, Team or Enterprise plan). Agent runs count against your plan's usage limits. On a subscription, `max_budget_usd` is only an estimate, so `max_attempts` and `max_turns` are the real brakes. (To use API billing instead, add `ANTHROPIC_API_KEY` from platform.claude.com and swap the line in `agent.yml`. Never set both.)
   - `AGENT_GH_TOKEN`: a fine-grained personal access token for that repo with *Contents*, *Pull requests* and *Issues* read/write. It's needed because PRs opened with the default `GITHUB_TOKEN` don't trigger your CI.
   - Optional for later: `TRACKER_WEBHOOK_URL`, `TRACKER_WEBHOOK_SECRET`.
4. **Protect `main`** (Settings → Branches): require a PR, require the `ci` check to pass, and require one approval. Then nothing the agent does reaches `main` without you.

## Try it

Open an issue with a small, concrete task, for example "Add a `slugify(title)` helper in utils.py with tests". Add the `agent` label and watch the Actions tab. The event log is attached to each run as an artifact.

Run locally against a checkout, without pushing:

```bash
pip install -e ".[dev]"
export CLAUDE_CODE_OAUTH_TOKEN=...  # and be logged in with `gh auth login`
orchestrator run --issue 12 --repo ../my-project --no-push
```

Run the orchestrator's own tests:

```bash
pytest -q
```

## Writing issues the agent can finish

- One change per issue. Say what "done" looks like.
- Name the files or modules if you know them.
- Put bug reproduction steps and expected vs actual behaviour in the issue.
- Put lasting conventions in `project_notes` in `orchestrator.yaml`, not in every issue.

## Safety settings (in `orchestrator.yaml`)

- `max_budget_usd`: hard spend cap per issue (default $5).
- `max_attempts` / `max_turns`: stop a stuck agent.
- `protected_paths`: the run fails if the agent edits CI, secrets, `.env` or its own config.
- `max_changed_lines`: refuses oversized PRs (default 800).

## Event format (contract for the tracker app)

Each line of `agent-events.jsonl` (and each webhook POST):

```json
{"run_id": "a1b2c3d4e5f6", "project": "user/repo", "issue": 12,
 "step": "test", "status": "failed", "message": "...", "data": {"attempt": 1},
 "ts": 1766234400.0, "id": "..."}
```

Steps: `run`, `branch`, `setup`, `code`, `test`, `guardrails`, `pull_request`.
The last `run` event's status is the run's final state: `needs_review` or `failed`.

## Next phases

- **Phase 2:** planner agent posts a plan on the issue and waits for your approval. A separate reviewer agent comments on the PR from a fresh context.
- **Phase 3:** the webhook writes to Supabase, and the tracker app shows runs live with Approve/Reject buttons.
- **Phase 4:** multiple projects, a scheduled daily backlog pick, automated deploy with rollback.
