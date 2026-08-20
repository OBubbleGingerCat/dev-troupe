# Path Inventory Self-Hosted Experiment

This experiment used a live dev-troupe Production to implement a small project in
the dev-troupe repository itself. It exercised the external MCP boundary, real
Troupe Actors, managed Git worktrees, SQLite recovery, GitHub branch publication,
and a PR checkpoint.

## Inputs

- Repository: `https://github.com/OBubbleGingerCat/dev-troupe.git`
- Source branch: `experiment/path-inventory-spec`
- Source commit: `6a4348fbfe0cb849a53c5867f2c2e085399ef1a8`
- Design Spec: `docs/design/path-inventory.md`
- Spec ID: `path-inventory`
- Spec blob: `9df94a492b71cd49179871a18f9a1c4d81779afc`

The external client first read the Design Spec template, validated the document,
and submitted the exact Git commit through authenticated Streamable HTTP MCP.

## Execution

Project `4e567e2b796043d3ad1fb7acf5c8dcaa` produced a two-node graph:

1. Step `f7b3da00989545cea09f1613b68d9eec` implemented the command, tests,
   and documentation as three declared artifacts.
2. PR checkpoint `f4f5d718177846d19a57a836be63940c` depended on that Step.

The Builder produced candidate `876d2d1b16bd20804ff53551cc6262cb494d197a`.
The deterministic path boundary and project gate passed, the Reviewer accepted all
seven Acceptance Criteria, and the PM integrated the candidate. The ready
checkpoint froze the same commit and published
[Pull Request #1](https://github.com/OBubbleGingerCat/dev-troupe/pull/1).

The remote PR contains exactly these declared artifacts:

- `examples/path_inventory/path_inventory.py`
- `examples/path_inventory/test_path_inventory.py`
- `examples/path_inventory/README.md`

## Verification

A clean clone of the remote checkpoint branch produced these results:

- `python3.11 -m unittest examples/path_inventory/test_path_inventory.py`: 7 passed.
- `python -m pytest -q`: 32 passed.
- `git diff --check origin/experiment/path-inventory-spec...HEAD`: passed.
- A direct CLI invocation classified one source, test, documentation,
  configuration, and other path and emitted the expected deterministic JSON.
- An invalid absolute path exited with status 2 and emitted no successful summary.

The Production was then stopped and restarted with the same SQLite database and
managed Git repository. It recovered directly to idle. Repeating the identical
Spec submission returned the same Project and frontier; request count remained
three, audit count remained 19, and no second Pull Request was created.

## Findings

The first live attempt exposed two controller boundaries that scripted tests had
not revealed:

- An MCP-created background task did not inherit Troupe's active Scene context.
  Project scheduling now crosses a dispatcher created inside `Production.scene()`.
- A Builder implemented files assigned to a later Step. Candidate validation now
  compares the complete base-to-candidate diff with the Step's declared artifact
  paths and rejects empty or out-of-scope changes before gate and Review.

The failed first runtime was not reused. The successful experiment started from a
fresh data root after both fixes and their regression tests were committed.
