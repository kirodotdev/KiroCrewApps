#!/usr/bin/env python3
"""Validate the authored catalog against the contract.

This is the PR gate. By default it is deliberately OFFLINE and hermetic: it
clones nothing, resolves nothing, and reaches no network. Everything it checks
is a property of the files in this repository, so a curator gets the same
verdict locally, in milliseconds.

The checks fall into two offline layers and one online one:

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

*Stable Kiro Crew release* -- with ``--stable-kiro-crew``, which CI passes, each
git and release entry's ``app.json`` is read at its ref and refused when its
``minKiroCrewVersion`` is newer than the newest stable Kiro Crew release. Its
inputs live in other repositories, which is why it is the one check that goes
online.

Exit code is 0 only when the catalog is publishable.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import urllib.request
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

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


# --------------------------------------------------------------------------
# Stable Kiro Crew release: the one ONLINE check, run with --stable-kiro-crew
# --------------------------------------------------------------------------
#
# A client offers an update from an entry's `version`, and the install then
# refuses when the app's `minKiroCrewVersion` is newer than the client. A ref
# whose app.json asks for a Kiro Crew newer than the newest STABLE release is
# therefore an Update button that fails for everyone on a stable build. A
# release candidate does not count: the commit a stable release pins is one a
# stable host is proven to run, and a release candidate proves nothing for the
# hosts that wait for the stable one. Both inputs live outside this repository:
# the manifest in the app's repository, the releases in Kiro Crew's.

KIRO_CREW_RELEASES_API = "https://api.github.com/repos/kirodotdev/KiroCrew/releases"
STABLE_KIRO_CREW_FLAG = "--stable-kiro-crew"
_RELEASES_PER_PAGE = 100
# Kiro Crew has a few hundred releases. The cap bounds a server that keeps
# returning full pages, so the walk cannot outlive the CI job.
_RELEASES_MAX_PAGES = 50
_RELEASES_TIMEOUT = 30

# A stable Kiro Crew release tag: `v` and three numbers, nothing after. Matched
# whole, so a release of another product in the same repository
# (`ffmpeg-decoder-7.1.1-r1`) never names a Kiro Crew version, and neither does a
# release candidate's tag on a release that was published without the
# prerelease flag.
_STABLE_TAG_RE = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")

# Kiro Crew's own install check (`kiro_crew.apps.version.parse_version`) reads
# the leading numeric release, after an optional `v`, and ignores the rest. This
# is its pattern verbatim: the check that refuses an install decides what a
# minimum means, not the published schema.
_MIN_VERSION_RE = re.compile(r"^\s*v?(\d+(?:\.\d+)*)")

Version = tuple[int, int, int]


def min_kiro_crew_floor(value: Any) -> Version | None:
    """The Kiro Crew release *value* asks for, or None when it asks for none.

    Read the way Kiro Crew's install check reads it: a number is read as its
    string, any other non-string is no minimum, and so is a string with no
    leading number (`latest`). At most three parts, padded with zeros, so `0.16`
    and `0.16.0-rc.1` both ask for 0.16.0.

    Total, because the value comes from a manifest we do not control: a number
    too long for `int()` is no minimum here, as it is to the install check,
    whose parse fails the same way.
    """
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            value = str(value)
        if not isinstance(value, str):
            return None
        match = _MIN_VERSION_RE.match(value)
        if not match:
            return None
        parts = [int(part) for part in match.group(1).split(".")[:3]]
    except ValueError:
        return None
    parts += [0] * (3 - len(parts))
    return parts[0], parts[1], parts[2]


def newest_stable_release(releases: Iterable[Any]) -> Version | None:
    """The newest stable Kiro Crew release, or None if there is none.

    Stable means a published GitHub release that is not a prerelease: a draft or
    a release candidate does not count, so with v0.14.3 the newest stable
    release, an app that needs 0.15.0 waits even while v0.15.0-rc.6 exists. A
    flag that is absent rather than false does not count either.
    """
    versions = [
        (int(match[1]), int(match[2]), int(match[3]))
        for release in releases
        if isinstance(release, dict)
        and release.get("draft") is False
        and release.get("prerelease") is False
        and isinstance(release.get("tag_name"), str)
        and (match := _STABLE_TAG_RE.fullmatch(release["tag_name"]))
    ]
    return max(versions, default=None)


def _dotted(version: Version) -> str:
    return ".".join(str(part) for part in version)


def check_stable_kiro_crew(
    minimums: dict[str, Any],
    releases: Sequence[Any] | None,
    findings: Findings,
    unreadable: str = "",
) -> Version | None:
    """Refuse an app whose minKiroCrewVersion no stable Kiro Crew release meets.

    ``minimums`` maps each installable app to the raw `minKiroCrewVersion` its
    app.json states at its ref (None when absent). ``releases`` is Kiro Crew's
    release list, or None when it could not be read, and ``unreadable`` then
    says why.

    Fails CLOSED: with no stable release to compare against, every app that
    states a minimum is refused, because nothing shows a stable Kiro Crew can
    install it. Returns the stable release it compared against.
    """
    stable = newest_stable_release(releases) if releases is not None else None
    if stable is None:
        findings.error(
            "newest stable Kiro Crew release unknown: "
            + (unreadable or "no stable Kiro Crew release was found")
        )
    for name, value in minimums.items():
        floor = min_kiro_crew_floor(value)
        if floor is None:
            continue
        if stable is None:
            findings.error(
                f"app {name!r}: waits for Kiro Crew {_dotted(floor)}, and the newest "
                f"stable Kiro Crew release is unknown, so nothing shows a stable "
                f"Kiro Crew can install it"
            )
        elif floor > stable:
            findings.error(
                f"app {name!r}: app.json at its ref sets minKiroCrewVersion "
                f"{_dotted(floor)}, newer than the newest stable Kiro Crew release "
                f"{_dotted(stable)}, so it waits for Kiro Crew {_dotted(floor)}. Pin "
                f"a ref Kiro Crew {_dotted(stable)} can install, and move it forward "
                f"once Kiro Crew {_dotted(floor)} ships as a stable release"
            )
    return stable


def fetch_kiro_crew_releases(
    token: str | None = None,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> list[dict[str, Any]]:
    """Every release of kirodotdev/KiroCrew, read from the GitHub releases API.

    Each release keeps only the fields the rule reads. Walks pages by number
    rather than by the `Link` header, and sends the token as an unredirected
    header, which urllib's redirect handler does not copy to the next request,
    so the token is only ever sent to the one URL named here. Raises on any
    failure; the caller turns that into a fail-closed finding.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "KiroCrewApps-validate",
    }
    releases: list[dict[str, Any]] = []
    for page in range(1, _RELEASES_MAX_PAGES + 1):
        request = urllib.request.Request(
            f"{KIRO_CREW_RELEASES_API}?per_page={_RELEASES_PER_PAGE}&page={page}",
            headers=headers,
        )
        if token:
            request.add_unredirected_header("Authorization", f"Bearer {token}")
        with opener(request, timeout=_RELEASES_TIMEOUT) as response:
            batch = json.loads(response.read())
        if not isinstance(batch, list):
            raise ValueError(f"releases page {page} is not a JSON array")
        releases.extend(
            {key: release.get(key) for key in ("tag_name", "draft", "prerelease")}
            for release in batch
            if isinstance(release, dict)
        )
        if len(batch) < _RELEASES_PER_PAGE:
            return releases
    raise ValueError(f"more than {_RELEASES_MAX_PAGES} pages of releases")


def read_min_kiro_crew_versions(
    registry: dict[str, Any],
    findings: Findings,
    resolver: Callable[[str, str], Any] | None = None,
    fetcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Each installable app's raw minKiroCrewVersion, read at the ref it pins.

    Read through publish's own resolver and fetcher, so the manifest checked is
    the one publish bakes, fetched with the same git hardening. A built-in is
    skipped: it installs from the client's own release, never from this catalog.
    An app whose manifest cannot be read is refused, since nothing then shows a
    stable Kiro Crew can install it. That includes a manifest that is not valid
    UTF-8 or holds a number too long to parse: both surface as `ValueError`
    rather than `PublishError`, and one hostile repository must not halt the
    gate for every other app.
    """
    import publish  # call-time: publish imports this module at load

    resolve = resolver or publish.resolve_pin
    fetch = fetcher or publish.fetch_manifest
    minimums: dict[str, Any] = {}
    for entry in registry.get("apps") or []:
        source = entry["source"]
        if source["type"] == "builtin":
            continue
        # A release entry's app.json is read at the release tag, as publish does.
        ref = source["tag"] if source["type"] == "release" else source["ref"]
        try:
            resolved = resolve(source["url"], ref)
            commit = getattr(resolved, "commit", resolved)
            manifest = fetch(source["url"], commit, source.get("subdir"))
        except (publish.PublishError, ValueError) as exc:
            findings.error(
                f"app {entry['name']!r}: cannot read app.json at {ref!r} "
                f"({str(exc)[:300]}), "
                f"so nothing shows a stable Kiro Crew can install it"
            )
            continue
        minimums[entry["name"]] = manifest.get("minKiroCrewVersion")
    return minimums


def check_stable_kiro_crew_online(
    registry_path: Path, findings: Findings
) -> Version | None:
    """Read both inputs over the network and apply the stable-release rule."""
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    releases: list[dict[str, Any]] | None = None
    unreadable = ""
    try:
        releases = fetch_kiro_crew_releases(os.environ.get("GITHUB_TOKEN"))
    except Exception as exc:
        # Every failure means the same thing: the stable release is unknown, and
        # the rule then fails closed on it.
        unreadable = f"cannot read the releases of kirodotdev/KiroCrew: {exc}"
    minimums = read_min_kiro_crew_versions(registry, findings)
    return check_stable_kiro_crew(minimums, releases, findings, unreadable)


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
    online = STABLE_KIRO_CREW_FLAG in argv[1:]
    paths = [arg for arg in argv[1:] if arg != STABLE_KIRO_CREW_FLAG]
    registry_path = Path(paths[0]) if len(paths) > 0 else CATALOG_DIR / "official-registry.json"
    editorial_path = Path(paths[1]) if len(paths) > 1 else CATALOG_DIR / "editorial.json"
    order_path = (
        Path(paths[2]) if len(paths) > 2 else CATALOG_DIR / "category-order.json"
    )

    scores_path = CATALOG_DIR / "usage-scores.json"
    findings = validate(
        registry_path,
        editorial_path,
        order_path,
        scores_path,
    )
    # Online only after the offline gate passed: the rule reads each entry's
    # source fields, which only the schema check vouches for.
    if online and findings.ok:
        stable = check_stable_kiro_crew_online(registry_path, findings)
        if stable is not None:
            print(f"newest stable Kiro Crew release: {_dotted(stable)}")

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
