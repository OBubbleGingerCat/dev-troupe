from __future__ import annotations

import pytest

from dev_troupe.domain import (
    CandidateDelivery,
    FindingStatus,
    RequestKind,
    ReviewDecision,
    UpdateGraph,
)
from dev_troupe.troupe_adapters import (
    ActorAdapterError,
    _builder_schema,
    _graph_schema,
    _reviewer_schema,
    decode_builder_result,
    decode_project_action,
    decode_reviewer_result,
)


def test_pm_graph_effect_decodes_steps_and_pr_checkpoint() -> None:
    payload = {
        "steps": [
            {
                "local_ref": "implement-first",
                "work": "Implement first",
                "artifacts": [
                    {
                        "artifact_id": "source",
                        "path": "src/first.py",
                        "description": "first implementation",
                    }
                ],
                "feature_refs": [
                    {
                        "spec_id": "sample",
                        "feature_id": "first",
                        "spec_blob_oid": "b" * 40,
                    }
                ],
                "acceptance_criteria": [
                    {"ac_id": "works", "assertion": "the first behavior works"}
                ],
                "dependencies": [],
            }
        ],
        "checkpoints": [
            {
                "local_ref": "first-pr",
                "title": "Deliver first",
                "goal": "Ship the first stage",
                "dependencies": ["implement-first"],
            }
        ],
    }

    action = decode_project_action(RequestKind.SPEC, payload)

    assert isinstance(action, UpdateGraph)
    assert action.steps[0].feature_refs[0].feature_id == "first"
    assert action.checkpoints[0].dependencies == ("implement-first",)
    assert sorted(_graph_schema()) == [
        "checkpoints",
        "kind",
        "reason",
        "resolved_attention_ids",
        "steps",
        "terminate_node_ids",
    ]


def test_builder_and_reviewer_effects_preserve_pushback_finding_table() -> None:
    finding = {
        "finding_id": "finding-1",
        "ac_ids": ["works"],
        "problem": "Requested change is outside the Feature",
        "status": "pushback",
        "builder_response": "The Spec explicitly excludes this behavior.",
    }
    candidate = decode_builder_result(
        {
            "kind": "candidate",
            "commit_oid": "c" * 40,
            "artifact_evidence": [
                {
                    "artifact_id": "source",
                    "claim": "source exists",
                    "paths": ["src/first.py"],
                }
            ],
            "acceptance_evidence": [
                {
                    "ac_id": "works",
                    "claim": "behavior is tested",
                    "paths": ["tests/test_first.py"],
                }
            ],
            "findings": [finding],
        }
    )
    review = decode_reviewer_result(
        {
            "kind": "review",
            "verdicts": [
                {
                    "ac_id": "works",
                    "accepted": True,
                    "evidence": {
                        "claim": "test passes",
                        "paths": ["tests/test_first.py"],
                    },
                    "finding_ids": [],
                }
            ],
            "findings": [{**finding, "status": "withdrawn"}],
        }
    )

    assert isinstance(candidate, CandidateDelivery)
    assert candidate.findings[0].status is FindingStatus.PUSHBACK
    assert isinstance(review, ReviewDecision)
    assert review.findings[0].status is FindingStatus.WITHDRAWN
    assert "kind" in _builder_schema()
    assert "kind" in _reviewer_schema()


def test_adapter_rejects_untyped_reviewer_verdict() -> None:
    with pytest.raises(ActorAdapterError, match="boolean"):
        decode_reviewer_result(
            {
                "kind": "review",
                "verdicts": [
                    {
                        "ac_id": "works",
                        "accepted": "yes",
                        "evidence": {"claim": "claim", "paths": ["test.py"]},
                        "finding_ids": [],
                    }
                ],
                "findings": [],
            }
        )
