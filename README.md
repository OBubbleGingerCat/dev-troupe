# dev-troupe

dev-troupe is a long-running Troupe Production for Git-backed, agent-driven
development. An external Agent submits finalized Design Specs through MCP. One
Project Manager per repository maintains a multi-root execution DAG; short-lived
Step Groups build and review candidates; the PM integrates accepted commits into
one development frontier. PM-created PR checkpoint nodes publish stage Pull
Requests.

The product contract is [`docs/design/dev-troupe.md`](docs/design/dev-troupe.md).
The first live self-hosted run is recorded in
[`docs/experiments/path-inventory.md`](docs/experiments/path-inventory.md).

## Flow

1. `submit_spec` reads `docs/design/<spec-id>.md` from an exact Git commit.
2. SQLite persists the Project, ordered PM inbox, current Spec registry and
   immutable Spec history.
3. The PM adds bounded Steps, per-Step Acceptance Criteria, and PR checkpoints to
   the Project DAG. A revision retains valid history and replaces only obsolete
   unfinished work.
4. Ready Steps run concurrently in isolated worktrees. Builder, deterministic
   gate, and Reviewer loop until every AC passes or the Step raises an ask.
5. PM clarification starts a new Step generation. A genuine missing product
   decision remains as durable Attention until a Spec revision resolves it.
6. The PM serially integrates accepted candidates into the current frontier; the
   Controller independently validates and gates each integration.
7. A ready checkpoint freezes the frontier, pushes a stable branch, and creates
   or locates its Pull Request idempotently.

Actor sessions are disposable. Git stores Specs and code objects; SQLite stores
runtime authority. Restart recovery requeues interrupted PM turns, replaces
interrupted Step sessions with a new generation, and resumes persisted integration
and publication intents.

## Install

Python 3.11+, Git, Troupe 0.1.0, and GitHub CLI are required. Agent provider CLIs
and `gh` must already be authenticated.

```bash
python -m pip install -e .
codex login status
gh auth status
```

## Run the Production

Set a bearer token for MCP and choose the deterministic gate that defines a valid
candidate for the submitted repository. The gate command is parsed as an argument
vector without a shell.

```bash
export DEV_TROUPE_MCP_TOKEN='<random-secret>'

troupe --production src/dev_troupe -- \
  --data-root .dev-troupe \
  --host 127.0.0.1 \
  --port 8765 \
  --default-branch main \
  --gate-command 'python -m pytest -q'
```

The MCP endpoint is `http://127.0.0.1:8765/mcp`. Clients send
`Authorization: Bearer <random-secret>`. `--insecure-no-auth` is available only
for isolated local development.

All roles default to Codex with `gpt-5.6-sol`. Override roles independently with
`--pm-agent`, `--pm-model`, `--pm-effort`, and the corresponding `builder` and
`reviewer` options.

The live publisher currently supports GitHub repositories reachable by both Git
and `gh`. The configured credential needs branch push and Pull Request access.

## MCP Surface

Resources:

- `dev-troupe://schemas/design-spec/v1/template`
- `dev-troupe://schemas/design-spec/v1/guide`

Tools:

- Authoring and submission: `validate_design_spec`, `submit_spec`
- Queries: `list_projects`, `project_status`, `project_graph`, `step_status`,
  `attention_inbox`, `audit_events`
- Project control: `pause_project`, `resume_project`, `cancel_project`,
  `retry_project`
- Work control: `control_step`, `retry_checkpoint`

A changed version of an existing Spec requires `expected_current_blob_oid`. An
identical blob is idempotent and does not require the field. Graph, AC, Review,
checkpoint, and frontier state cannot be directly modified through MCP.

## Deterministic Development Mode

The standalone command uses scripted Actor adapters and an in-memory fake Pull
Request publisher. It exercises the same Controller, SQLite, and Git paths without
model turns or remote side effects:

```bash
dev-troupe --data-root /tmp/dev-troupe-demo \
  submit-spec /path/to/repository <full-commit-oid> <spec-id>

dev-troupe --data-root /tmp/dev-troupe-demo status <project-id>
```

## Verify

```bash
python -m pytest -q
ruff check src tests
python -m compileall -q src tests
git diff --check
```

The suite covers single and parallel Step Groups, real Git worktrees, Spec CAS
and revisions, Builder ask and PM clarification, independent failure and retry,
SQLite migration and restart recovery, publication idempotency, authenticated
Streamable HTTP, MCP protocol calls, Troupe Effect decoding, Review pushback, and
gate diagnostics.

## First-Version Boundaries

- One Project owns one repository locator; URL aliases are not deduplicated.
- The live Pull Request publisher supports GitHub only and treats submitted, not
  merged, as checkpoint completion.
- The built-in static bearer token grants operator access to all Projects in one
  Production. Deploy separate Productions where principals need different Project
  scopes.
- Filesystem and process isolation ultimately depend on the host and the selected
  Agent provider sandbox. dev-troupe never places delivery credentials in Actor
  cues or structured Effects, but stronger secret isolation requires an OS-level
  execution boundary.
