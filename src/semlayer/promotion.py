# SPDX-License-Identifier: FSL-1.1-ALv2
"""A promotion as one step: promote, check the result, and keep what it changed.

`overlay.promote` edits the layer it is given and stops there. The command
line and the MCP server both need more before they may save: whether the
result still validates, and what is different, object by object. Doing that
here is what makes a promotion from a chat and one from a terminal the same.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass

from semlayer import diff, overlay
from semlayer.errors import SpecError


@dataclass
class Promotion:
    """The layer with the annotations in it, not saved yet, and how it differs."""

    doc: dict
    report: overlay.PromoteReport
    changes: list[diff.Change]

    def as_dict(self) -> dict:
        """The report, with `changes` as `semlayer diff --json` spells them."""
        return {**self.report.as_dict(), "changes": [c.as_dict() for c in self.changes]}

    def cells(self) -> dict[str, int]:
        """How many statements ended how, for telemetry."""
        r = self.report
        return {"applied": len(r.written), "proposal": len(r.proposals_added),
                "refused": len(r.skipped) + len(r.base_missing)}


def run(doc: dict, annotations: dict, by: str | None, path: str) -> Promotion:
    """Promote into `doc`, which is changed in memory. `path` is for the error only.

    Raises when the result has a validation error the layer did not have.
    """
    from semlayer.validate import validate_document

    before = copy.deepcopy(doc)
    report = overlay.promote(doc, annotations, by)
    if not report.changed:
        return Promotion(doc, report, [])
    errors = validate_document(doc).errors
    if errors:
        held = set(validate_document(before).errors)
        fresh = [e for e in errors if e not in held]
        if fresh:
            raise SpecError(f"nothing written: {path} would no longer validate ({fresh[0]})")
    return Promotion(doc, report, diff.diff_layers(before, doc))


def author_of(annotations: dict, by: str | None) -> str | None:
    """Who the promoted rows are signed by: the annotations' author, else `by`."""
    return (annotations["semantic_annotations"].get("author") or {}).get("by") or by
