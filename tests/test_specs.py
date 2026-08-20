from pathlib import Path

import pytest

from dev_troupe.specs import SpecValidationError, parse_design_spec


def test_formal_design_spec_matches_its_own_contract() -> None:
    path = Path("docs/design/dev-troupe.md")

    spec = parse_design_spec(path.read_bytes(), expected_spec_id="dev-troupe")

    assert spec.spec_id == "dev-troupe"
    assert spec.title == "dev-troupe"
    assert [feature.feature_id for feature in spec.features] == [
        "design-spec-contract",
        "project-submission-and-runtime",
        "project-manager-and-execution-graph",
        "step-group-execution",
        "integration-and-pr-checkpoints",
        "durability-and-control",
        "external-control-plane",
        "security-and-observability",
    ]


def test_parser_ignores_headings_inside_fenced_code() -> None:
    content = b"""---
schema: dev-troupe.design-spec/v1
spec_id: sample
---

# Sample

## Context

Context.

## Goals

- Goal.

## Non-goals

- Non-goal.

## Design

```markdown
## Not a real section
### Not a real subsection
```

## Feature `first`: First

### Intent

Intent.

### Design

Design.

### Requirements

- Requirement.
"""

    spec = parse_design_spec(content, expected_spec_id="sample")

    assert [feature.feature_id for feature in spec.features] == ["first"]


def test_parser_rejects_extra_frontmatter_fields() -> None:
    content = b"""---
schema: dev-troupe.design-spec/v1
spec_id: sample
revision: 1
---

# Sample
"""

    with pytest.raises(SpecValidationError, match="frontmatter"):
        parse_design_spec(content, expected_spec_id="sample")
