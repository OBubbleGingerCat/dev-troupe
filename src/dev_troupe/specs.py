from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import yaml
from markdown_it import MarkdownIt

ID_PATTERN = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*\Z")
FEATURE_HEADING = re.compile(r"Feature `([^`]+)`: (.+)\Z")
GLOBAL_HEADINGS = ("Context", "Goals", "Non-goals", "Design")
FEATURE_REQUIRED_HEADINGS = ("Intent", "Design", "Requirements")
FEATURE_OPTIONAL_HEADINGS = ("Constraints", "Out of scope")


class SpecValidationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class DesignFeature:
    feature_id: str
    title: str
    markdown: str


@dataclass(frozen=True, slots=True)
class DesignSpec:
    spec_id: str
    title: str
    markdown: str
    global_markdown: str
    features: tuple[DesignFeature, ...]


def parse_design_spec(data: bytes, *, expected_spec_id: str) -> DesignSpec:
    if data.startswith(b"\xef\xbb\xbf"):
        raise SpecValidationError("Design Spec must not contain a UTF-8 BOM")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise SpecValidationError("Design Spec must be UTF-8") from error
    if "\r" in text or not text.endswith("\n"):
        raise SpecValidationError("Design Spec must use LF and end with a newline")
    if not text.startswith("---\n"):
        raise SpecValidationError("Design Spec must start with YAML frontmatter")
    frontmatter_end = text.find("\n---\n", 4)
    if frontmatter_end < 0:
        raise SpecValidationError("Design Spec frontmatter is not terminated")

    raw_frontmatter = text[4:frontmatter_end]
    try:
        frontmatter: Any = yaml.safe_load(raw_frontmatter)
    except yaml.YAMLError as error:
        raise SpecValidationError("Design Spec frontmatter is invalid YAML") from error
    if not isinstance(frontmatter, dict) or set(frontmatter) != {"schema", "spec_id"}:
        raise SpecValidationError("frontmatter must contain only schema and spec_id")
    if frontmatter["schema"] != "dev-troupe.design-spec/v1":
        raise SpecValidationError("unsupported Design Spec schema")
    spec_id = frontmatter["spec_id"]
    if not isinstance(spec_id, str) or not ID_PATTERN.fullmatch(spec_id):
        raise SpecValidationError("spec_id must be lowercase kebab-case")
    if spec_id != expected_spec_id:
        raise SpecValidationError("submitted spec_id does not match frontmatter")

    body_start = frontmatter_end + len("\n---\n")
    body = text[body_start:]
    tokens = MarkdownIt("commonmark").parse(body)
    headings: list[tuple[int, str, int, int]] = []
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or token.map is None:
            continue
        inline = tokens[index + 1]
        headings.append((int(token.tag[1:]), inline.content, token.map[0], token.map[1]))

    h1 = [heading for heading in headings if heading[0] == 1]
    if len(h1) != 1:
        raise SpecValidationError("Design Spec must contain exactly one H1")
    title = h1[0][1].strip()
    if not title:
        raise SpecValidationError("Design Spec title must not be empty")

    h2 = [heading for heading in headings if heading[0] == 2]
    if len(h2) < len(GLOBAL_HEADINGS) + 1:
        raise SpecValidationError("Design Spec must contain global sections and a Feature")
    if tuple(value[1] for value in h2[:4]) != GLOBAL_HEADINGS:
        raise SpecValidationError("global sections are missing or out of order")
    feature_index = 4
    if len(h2) > feature_index and h2[feature_index][1] == "Global constraints":
        feature_index += 1

    body_lines = body.splitlines(keepends=True)
    features: list[DesignFeature] = []
    seen: set[str] = set()
    for h2_index in range(feature_index, len(h2)):
        level, heading_text, start_line, _ = h2[h2_index]
        del level
        match = FEATURE_HEADING.fullmatch(heading_text)
        if match is None:
            raise SpecValidationError(f"invalid Feature heading: {heading_text}")
        feature_id, feature_title = match.groups()
        if not ID_PATTERN.fullmatch(feature_id) or feature_id in seen:
            raise SpecValidationError("Feature IDs must be unique lowercase kebab-case")
        seen.add(feature_id)
        end_line = h2[h2_index + 1][2] if h2_index + 1 < len(h2) else len(body_lines)
        child_headings = [
            value[1]
            for value in headings
            if value[0] == 3 and start_line < value[2] < end_line
        ]
        if tuple(child_headings[:3]) != FEATURE_REQUIRED_HEADINGS:
            raise SpecValidationError(
                f"Feature {feature_id} must contain Intent, Design, Requirements in order"
            )
        if any(value not in FEATURE_OPTIONAL_HEADINGS for value in child_headings[3:]):
            raise SpecValidationError(f"Feature {feature_id} has an unsupported H3")
        optional = child_headings[3:]
        if len(optional) != len(set(optional)):
            raise SpecValidationError(f"Feature {feature_id} repeats an optional H3")
        features.append(
            DesignFeature(
                feature_id=feature_id,
                title=feature_title.strip(),
                markdown="".join(body_lines[start_line:end_line]),
            )
        )

    if not features:
        raise SpecValidationError("Design Spec must contain at least one Feature")
    first_feature_line = h2[feature_index][2]
    global_body = "".join(body_lines[:first_feature_line])
    global_markdown = text[:body_start] + global_body
    return DesignSpec(
        spec_id=spec_id,
        title=title,
        markdown=text,
        global_markdown=global_markdown,
        features=tuple(features),
    )
