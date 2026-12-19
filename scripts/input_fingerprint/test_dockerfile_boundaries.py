"""Offline Dockerfile and ignore-rule boundaries for Git path selection."""

from __future__ import annotations

import pytest

from .constants import Unknown
from .dockerfile import parse_dockerfile, selected
from .ignore import IgnoreRules


@pytest.mark.parametrize(
    ("instruction", "reason"),
    [
        ('COPY ["src",', "unparseable JSON-form instruction"),
        ('ADD ["src", null, "/out"]', "non-string JSON-form argument"),
        ("COPY <<EOF /out\nbody", "unterminated heredoc EOF"),
    ],
)
def test_invalid_instruction_cannot_leave_a_partial_input_set(
    instruction: str, reason: str
):
    with pytest.raises(Unknown, match=reason):
        parse_dockerfile(f"FROM scratch\nCOPY valid /app/\n{instruction}\n")


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_copy_and_ignore_share_normalized_git_paths(newline: str):
    dockerfile = newline.join(
        [
            "# escape=`",
            "FROM scratch",
            "COPY /src//tmp/.././lib/ `",
            "# continuation",
            "    /app/",
            "",
        ]
    )
    facts = parse_dockerfile(dockerfile)
    assert not facts.problems
    assert facts.sources == ["src/lib"]
    rules = IgnoreRules.parse(
        newline.join(["/src//tmp/.././lib/", "!./src/lib/keep/", ""])
    )
    assert selected("src/lib/drop", facts.sources)
    assert rules.ignored("src/lib/drop")
    assert selected("src/lib/keep/file", facts.sources)
    assert not rules.ignored("src/lib/keep/file")
    assert not selected("src/library/file", facts.sources)
    assert not rules.ignored("src/library/file")
