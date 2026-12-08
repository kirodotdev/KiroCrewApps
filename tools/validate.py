#!/usr/bin/env python3
"""Validate the authored catalog against the contract.

This is the PR gate, and it is deliberately OFFLINE and hermetic: it clones
nothing, resolves nothing, and reaches no network. Everything it checks is a
property of the files in this repository, so a curator gets the same verdict
locally that CI gives, in milliseconds.

The checks fall into two layers:

*Schema* -- each document against its own JSON Schema. The authored registry is
checked against ``authored-registry.schema.json`` (NOT the published one): a
curator writes a branch or tag and no generated fields, so validating authored
input against the wire contract would reject perfectly good input and, worse,
would accept hand-written presentation fields.

*Cross-document* -- the invariants no single schema can express, because they
span the three files or compare elements to each other. These are the ones worth
having: a dangling ``appRefs`` entry or an app silently landing in two
categories is exactly the sort of thing that validates fine per-document and
then renders wrong in the store.

The three documents are not peers in this graph. Both leaves point at the
registry: an app entry names a category id, and a section names an app. The rail
order and the featured layout never reference each other, which is why they are
separate documents -- and why this is the only place their two reference chains
are checked together.

Exit code is 0 only when the catalog is publishable.
"""

from __future__ import annotations

import json
import math
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

try:
    from jsonschema import Draft202012Validator, FormatChecker
except ImportError:  # pragma: no cover - surfaced as a clear operator error
    sys.stderr.write(
        "error: jsonschema is required.\n"
        "       pip install -r tools/requirements.txt\n"
    )
    raise SystemExit(2)

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_DIR = ROOT / "schema"
CATALOG_DIR = ROOT / "catalog"


class Findings:
    """Accumulates every problem so one run reports all of them.

    Failing on the first error would make a curator re-run the gate once per
    mistake; a catalog edit that breaks three references should report three.
    """

    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    @property
    def ok(self) -> bool:
        return not self.errors


def load_json(path: Path, findings: Findings) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        findings.error(f"{path.relative_to(ROOT)}: missing")
    except json.JSONDecodeError as exc:
        findings.error(f"{path.relative_to(ROOT)}: invalid JSON: {exc}")
    return None


def check_schema(doc: Any, schema_path: Path, label: str, findings: Findings) -> None:
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    # FormatChecker must be passed explicitly: jsonschema treats `format` as an
    # annotation by default, so without this a `since` of "NOT-A-DATE" validates
    # cleanly -- and then flows into date comparison below.
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    # Sort so the report is stable across runs; unsorted errors come back in
    # whatever order the validator walked the tree, which makes CI diffs noisy.
    for err in sorted(validator.iter_errors(doc), key=lambda e: list(e.absolute_path)):
        loc = "/".join(str(p) for p in err.absolute_path) or "<root>"
        findings.error(f"{label}: {loc}: {err.message}")


def parse_day(value: Any) -> date | None:
    """Parse an ISO date, or None if it is not one.

    Comparing these as STRINGS is not safe even though ISO dates sort lexically:
    a malformed value like "9999-99-99" compares greater than every real date,
    so a bogus reinstatement would outrank a tombstone and silently bring a
    withdrawn app back. Parsing makes that input unrepresentable instead.
    """
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def latest_by_name(
    records: Any, kind: str, findings: Findings
) -> dict[str, date]:
    """Collapse append-only records to the newest valid date per app name."""
    latest: dict[str, date] = {}
    for record in records or []:
        if not isinstance(record, dict):
            continue
        name = record.get("name")
        if not isinstance(name, str):
            continue
        day = parse_day(record.get("since"))
        if day is None:
            # Fail closed and loudly: a record whose date cannot be ordered
            # cannot be resolved against its counterpart, and guessing which
            # one wins is exactly the ambiguity worth refusing.
            findings.error(
                f"registry: {kind} for {name!r} has an invalid 'since' "
                f"({record.get('since')!r}); expected an ISO date (YYYY-MM-DD)"
            )
            continue
        if name not in latest or day > latest[name]:
            latest[name] = day
    return latest


def check_cross_document(
    registry: dict[str, Any],
    editorial: dict[str, Any],
    category_order: dict[str, Any],
    findings: Findings,
) -> None:
    """Enforce the invariants that span the three documents."""
    apps = registry.get("apps") or []
    names = [a.get("name") for a in apps if isinstance(a, dict)]

    # An app declared twice is ambiguous: the two entries can name different
    # sources, and which one wins would come down to merge order.
    for name, count in Counter(names).items():
        if count > 1:
            findings.error(f"registry: app {name!r} declared {count} times")

    declared = set(names)

    # Effective removal state, NOT the raw `removed` list. Both lists are
    # append-only history, so a name can legitimately appear in each: removed,
    # then later reinstated. A reinstatement is the only thing that clears a
    # persisted tombstone, so whichever record is NEWER decides whether the app
    # is live. Treating `removed` as the answer would wrongly reject every
    # reference to a reinstated app.
    removals = latest_by_name(registry.get("removed"), "tombstone", findings)
    reinstatements = latest_by_name(registry.get("reinstated"), "reinstatement", findings)

    # A reinstatement for a name that was never tombstoned is almost certainly a
    # typo -- and a silent one, because clearing nothing looks like success.
    for name in reinstatements:
        if name not in removals:
            findings.error(
                f"registry: reinstatement for {name!r} has no "
                f"matching tombstone in 'removed'"
            )

    tombstoned = {
        name
        for name, removed_on in removals.items()
        # Live again only if the reinstatement is strictly newer than the
        # removal it clears. Equal dates keep the app removed: a same-day pair
        # is ambiguous, and failing closed is the safe reading for a record
        # that may exist because an app was pulled for cause.
        if not (
            name in reinstatements and reinstatements[name] > removed_on
        )
    }

    # Rail order is array position, so there is no rank to check for
    # uniqueness and no tie-break to document -- both invariants the numeric
    # `order` field used to need. `uniqueItems` in the schema covers a repeated
    # id, which leaves EXISTENCE as the only cross-document question here.
    declared_categories = [
        cid for cid in (category_order.get("categories") or []) if isinstance(cid, str)
    ]

    # Membership is stated on each app, so the vocabulary has exactly one home:
    # the ids listed in the order document. A schema cannot reference another
    # document, so the id PATTERN is checked there and EXISTENCE is checked here
    # -- duplicating the list into a schema enum would be a second source of
    # truth that drifts.
    known = set(declared_categories)
    used: set[str] = set()
    for entry in registry.get("apps") or []:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        listed = entry.get("categories") or []
        for cid in listed:
            if cid not in known:
                findings.error(
                    f"app {name!r}: category {cid!r} is not declared in "
                    f"category-order.json (known: {', '.join(sorted(known)) or 'none'})"
                )
            else:
                used.add(cid)
        # The rails are a partition, so only the FIRST entry places the app. A
        # second is discovery-only, and a third would mean the placement rule
        # had stopped being obvious -- the schema caps the list at two.
        if len(listed) > 1 and name not in tombstoned:
            findings.warn(
                f"app {name!r}: primary category is {listed[0]!r}; {listed[1]!r} "
                f"widens search only and does not place the app in that rail"
            )

    # Every reference must resolve through the registry. Editorial only ever
    # REFERENCES apps, which is what stops it inventing a phantom entry.
    def check_refs(refs: list[Any], where: str) -> None:
        for ref, count in Counter(refs).items():
            if count > 1:
                # Renders the app twice in one rail. A slip rather than a
                # decision, and the only place duplicates can still arise now
                # that membership is single-valued on the entry.
                findings.error(f"{where}: appRef {ref!r} is listed {count} times")
        for ref in refs:
            if ref not in declared:
                findings.error(f"{where}: appRef {ref!r} is not declared in the registry")
            elif ref in tombstoned:
                findings.error(f"{where}: appRef {ref!r} refers to a tombstoned app")

    for idx, section in enumerate(editorial.get("sections") or []):
        if not isinstance(section, dict):
            continue
        # References live one level down now: a section arranges items, and each
        # item is what names apps. Walking `sections[]` alone would silently
        # check nothing and report a clean document.
        for jdx, item in enumerate(section.get("items") or []):
            if not isinstance(item, dict):
                continue
            where = (
                f"editorial: section[{idx}] ({section.get('form')})"
                f" item[{jdx}] ({item.get('type')})"
            )
            if isinstance(item.get("appRef"), str):
                check_refs([item["appRef"]], where)
            check_refs(item.get("appRefs") or [], where)

    # Not fatal: a declared app in no category is legitimate and lands in the
    # default bucket rather than disappearing. Worth saying out loud, because
    # the usual cause is a forgotten membership edit.
    uncategorized = sorted(
        e.get("name")
        for e in registry.get("apps") or []
        if isinstance(e, dict) and not e.get("categories") and e.get("name") not in tombstoned
    )
    if uncategorized:
        findings.warn(
            f"{len(uncategorized)} app(s) in no category, will render in the "
            f"default bucket: {', '.join(uncategorized)}"
        )

    # An empty rail is a curation smell, not an error: a category may exist
    # ahead of the app that will fill it.
    if empty := sorted(known - used):
        findings.warn(
            f"{len(empty)} category(ies) with no apps: {', '.join(empty)}"
        )


def check_finite_scores(scores_doc: Any, findings: Findings) -> None:
    """A NaN or infinite score is an error the schema cannot see.

    Python's JSON reader accepts the bare `NaN` / `Infinity` tokens, and JSON
    Schema's `minimum` / `maximum` do not reject NaN, so such a score would pass
    the schema and then be published as non-standard JSON that strict clients
    refuse to parse.
    """
    scores = scores_doc.get("scores") if isinstance(scores_doc, dict) else None
    if not isinstance(scores, dict):
        return
    bad = sorted(
        name
        for name, value in scores.items()
        if isinstance(value, float) and not math.isfinite(value)
    )
    if bad:
        findings.error(f"usage-scores: non-finite score for {', '.join(bad)}")


def check_usage_scores(
    scores_doc: dict[str, Any], registry: dict[str, Any], findings: Findings
) -> None:
    """A score for a name the registry does not list is dead weight, not harm.

    The client only scores rows it lists, so such an entry is never read. It is a
    warning rather than an error because the scores are measured, not authored:
    an app removed from the catalog after the measurement window keeps its entry
    until the next rebuild, and that must not block an unrelated publish.
    """
    listed = {
        entry.get("name") for entry in registry.get("apps", []) if isinstance(entry, dict)
    }
    scores = scores_doc.get("scores")
    if not isinstance(scores, dict):
        return
    if unknown := sorted(name for name in scores if name not in listed):
        findings.warn(
            f"usage-scores: {len(unknown)} score(s) for apps the registry does not "
            f"list: {', '.join(unknown)}"
        )


def validate(
    registry_path: Path,
    editorial_path: Path,
    category_order_path: Path,
    usage_scores_path: Path | None = None,
) -> Findings:
    """Validate the authored documents.

    ``usage_scores_path`` is optional here so a caller can check the three core
    documents alone. The command line and the publish step always pass it: the
    file is required, because publishing syncs without deleting, so a missing
    file could never withdraw scores already served.
    """
    findings = Findings()

    registry = load_json(registry_path, findings)
    editorial = load_json(editorial_path, findings)
    category_order = load_json(category_order_path, findings)
    if registry is None or editorial is None or category_order is None:
        return findings

    check_schema(
        registry, SCHEMA_DIR / "authored-registry.schema.json", "registry", findings
    )
    check_schema(editorial, SCHEMA_DIR / "editorial.schema.json", "editorial", findings)
    check_schema(
        category_order,
        SCHEMA_DIR / "category-order.schema.json",
        "category-order",
        findings,
    )

    # Cross-document checks assume every document is the right SHAPE. Running
    # them on input that failed its schema produces cascading noise about
    # fields that were never valid to begin with.
    if (
        findings.ok
        and isinstance(registry, dict)
        and isinstance(editorial, dict)
        and isinstance(category_order, dict)
    ):
        check_cross_document(registry, editorial, category_order, findings)

    if usage_scores_path is not None:
        scores_doc = load_json(usage_scores_path, findings)
        if scores_doc is not None:
            check_schema(
                scores_doc,
                SCHEMA_DIR / "usage-scores.schema.json",
                "usage-scores",
                findings,
            )
            check_finite_scores(scores_doc, findings)
            # Cross-checks assume every document is the right shape, the registry
            # included: an invalid registry (say `apps: null`) has already been
            # reported, and walking it here would crash instead.
            if findings.ok and isinstance(scores_doc, dict) and isinstance(registry, dict):
                check_usage_scores(scores_doc, registry, findings)

    return findings


def main(argv: list[str]) -> int:
    registry_path = Path(argv[1]) if len(argv) > 1 else CATALOG_DIR / "official-registry.json"
    editorial_path = Path(argv[2]) if len(argv) > 2 else CATALOG_DIR / "editorial.json"
    order_path = (
        Path(argv[3]) if len(argv) > 3 else CATALOG_DIR / "category-order.json"
    )

    scores_path = CATALOG_DIR / "usage-scores.json"
    findings = validate(
        registry_path,
        editorial_path,
        order_path,
        scores_path,
    )

    for warning in findings.warnings:
        print(f"warning: {warning}")
    for error in findings.errors:
        print(f"error: {error}")

    if findings.ok:
        print(f"OK: catalog is valid ({len(findings.warnings)} warning(s))")
        return 0
    print(f"FAILED: {len(findings.errors)} error(s)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
