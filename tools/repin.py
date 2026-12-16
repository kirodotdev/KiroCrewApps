#!/usr/bin/env python3
"""Propose a re-pin for each official app row that has a newer installable version.

Run daily by `.github/workflows/repin.yml`. For every official `git` row that
pins a commit, it finds the newest version a stable Kiro Crew can install and,
with ``--open-prs``, opens one pull request moving that row's `ref` to it.
Without the flag it is a dry run: it reads everything, runs every check, and
prints what it would open.

*Official* is decided by the row's source: a canonical
``https://github.com/<owner>/<repo>`` url whose owner is kirodotdev or
KiroCrewCaptain. The catalog has no field that marks a row official, so the
source is the only mark there is. This decides only which rows the tool looks
at; it attributes nothing.

*The candidate* comes from one of two places:

- A row Kiro Crew adopts (its name is in `src/kiro_crew/apps/adoption-pins.json`
  of the newest stable Kiro Crew release) moves to exactly the commit that
  release pins, and never past it. Such a row's `note` already asks for `ref`
  to equal that pin, and the pin is the only place that records the App Kit
  level an app needs: a `minKiroCrewVersion` can be too low (dev-fleet 1.0.2
  declares 0.12.0 and needs 0.15.0, #137), so reading only the manifest would
  re-propose a version a maintainer moved the row off on purpose, every day.
  The row then moves forward when the next stable Kiro Crew ships a newer pin.
- Any other official row reads `app.json` on its repository's default branch,
  newest commit first, and takes the commit where the newest version whose
  `minKiroCrewVersion` the newest stable Kiro Crew meets first appears.

Either way the move must be forward: the new version is higher than the
current one, and the GitHub compare from the current ref to the new one says
`ahead`. A version is three plain numbers; a prerelease version is never a
candidate. The newest stable Kiro Crew release and the minimum are read by
`tools/validate.py`'s own functions, so this tool and the PR gate cannot
disagree about either.

*Before opening*, the edited catalog goes through the same checks
`validate.yml` runs: the offline validator, the stable-release rule for the
moved row, and the format check. A pull request opened with the workflow's
GITHUB_TOKEN does not trigger `validate.yml`, so this is the gate those pull
requests get until a maintainer re-runs it. Nothing is ever merged.

`app.json` and the pin table come from repositories outside this one, so every
value read from them is checked by shape before use, and none of it reaches a
shell: git is driven through `publish.py`'s hardened helpers, GitHub through
its REST API.

Exit code is 0 only when every official row was read and every pull request
that was due was opened (or, in a dry run, would be).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import publish  # noqa: E402
import validate  # noqa: E402
from validate import Findings  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CATALOG_DIR = ROOT / "catalog"
REGISTRY_REL = "catalog/official-registry.json"

OFFICIAL_OWNERS = frozenset({"kirodotdev", "kirocrewcaptain"})
KIRO_CREW_REPO = "kirodotdev/KiroCrew"
PINS_PATH = "src/kiro_crew/apps/adoption-pins.json"
API = "https://api.github.com"
BRANCH_PREFIX = "auto/repin-"
_TIMEOUT = 30
# Bounds the history walk of one app: the walk stops at the current version
# long before this on any real repository.
_HISTORY_MAX_COMMITS = 200

_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
# An app version this tool will pin: three plain numbers, no leading zeros, no
# prerelease or build suffix. Matched whole.
_VERSION_RE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")

Version = tuple[int, int, int]


def app_version(value: Any) -> Version | None:
    """A plain `X.Y.Z` app version, or None for anything else (rc, junk, non-string)."""
    if not isinstance(value, str):
        return None
    match = _VERSION_RE.fullmatch(value)
    if not match:
        return None
    return int(match[1]), int(match[2]), int(match[3])


def dotted(version: Version) -> str:
    return ".".join(str(part) for part in version)


def official_repo(entry: Any) -> tuple[str, str] | None:
    """(owner, repo) of an official git row that pins a commit, else None."""
    if not isinstance(entry, dict):
        return None
    source = entry.get("source")
    if not isinstance(source, dict) or source.get("type") != "git":
        return None
    url = source.get("url")
    if not isinstance(url, str):
        return None
    match = publish.GITHUB_REPO_RE.fullmatch(url)
    if not match:
        return None
    owner, repo = match[1], match[2]
    # `..` matches the repo pattern, and git would resolve it to another path.
    if repo in {".", ".."} or owner.casefold() not in OFFICIAL_OWNERS:
        return None
    return owner, repo


@dataclass
class Bump:
    name: str
    owner: str
    repo: str
    old_ref: str
    new_ref: str
    old_version: Version
    new_version: Version
    minimum: Any
    basis: str  # one line: where the candidate came from

    @property
    def branch(self) -> str:
        return f"{BRANCH_PREFIX}{self.name}-{dotted(self.new_version)}"

    @property
    def title(self) -> str:
        return f"chore(catalog): re-pin {self.name} to {dotted(self.new_version)}"


@dataclass
class Plan:
    stable: Version | None = None
    bumps: list[Bump] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)  # one per official row
    findings: Findings = field(default_factory=Findings)


# --------------------------------------------------------------------------
# Reading the outside world. Each reader is injected, so tests reach no network.
# --------------------------------------------------------------------------


class GitHub:
    """A minimal GitHub REST client. The token goes only to api.github.com."""

    def __init__(
        self,
        token: str | None,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.token = token
        self.opener = opener

    def call(self, method: str, path: str, body: Any = None, raw: bool = False) -> Any:
        request = urllib.request.Request(
            f"{API}{path}",
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
                "User-Agent": "KiroCrewApps-repin",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        if body is not None:
            request.add_header("Content-Type", "application/json")
        if self.token:
            # Unredirected: urllib does not copy it to a redirect target.
            request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        with self.opener(request, timeout=_TIMEOUT) as response:
            data = response.read()
        if raw:
            return data
        return json.loads(data) if data else None


def q(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def read_pins(gh: GitHub, stable: Version) -> dict[str, dict[str, str]]:
    """The adoption pins of the stable release, keyed by app name.

    Raises on an unreadable table: without it no adopted row can be judged.
    A row of the wrong shape is dropped, so it can never become a target.
    """
    raw = gh.call(
        "GET",
        f"/repos/{KIRO_CREW_REPO}/contents/{PINS_PATH}?ref={q('v' + dotted(stable))}",
        raw=True,
    )
    doc = json.loads(raw)
    pins: dict[str, dict[str, str]] = {}
    for row in doc.get("pins") if isinstance(doc, dict) and isinstance(doc.get("pins"), list) else []:
        if not isinstance(row, dict):
            continue
        name, repo, commit, version = (row.get(k) for k in ("name", "repository", "commit", "version"))
        if (
            isinstance(name, str) and _NAME_RE.fullmatch(name)
            and isinstance(repo, str) and isinstance(commit, str)
            and _COMMIT_RE.fullmatch(commit) and app_version(version)
        ):
            pins[name] = {"repository": repo, "commit": commit, "version": version}
    return pins


def app_json_history(gh: GitHub, owner: str, repo: str, subdir: str | None) -> list[str]:
    """Commits on the default branch that touched app.json, newest first."""
    path = f"{subdir}/app.json" if subdir else "app.json"
    shas: list[str] = []
    page = 1
    while len(shas) < _HISTORY_MAX_COMMITS:
        batch = gh.call(
            "GET", f"/repos/{q(owner)}/{q(repo)}/commits?path={q(path)}&per_page=100&page={page}"
        )
        if not isinstance(batch, list):
            raise ValueError("commit list is not a JSON array")
        for item in batch:
            sha = item.get("sha") if isinstance(item, dict) else None
            if isinstance(sha, str) and _COMMIT_RE.fullmatch(sha):
                shas.append(sha)
        if len(batch) < 100:
            break
        page += 1
    return shas[:_HISTORY_MAX_COMMITS]


def compare_status(gh: GitHub, owner: str, repo: str, base: str, head: str) -> str:
    data = gh.call("GET", f"/repos/{q(owner)}/{q(repo)}/compare/{base}...{head}")
    status = data.get("status") if isinstance(data, dict) else None
    return status if isinstance(status, str) else "unknown"


@dataclass
class Readers:
    """Everything the planner reads. Tests replace each one."""

    manifest: Callable[[str, str, str | None], dict[str, Any]]
    history: Callable[[str, str, str | None], list[str]]
    compare: Callable[[str, str, str, str], str]


def github_readers(gh: GitHub) -> Readers:
    return Readers(
        manifest=publish.fetch_manifest,
        history=lambda owner, repo, subdir: app_json_history(gh, owner, repo, subdir),
        compare=lambda owner, repo, base, head: compare_status(gh, owner, repo, base, head),
    )


# --------------------------------------------------------------------------
# Planning: pure given its readers
# --------------------------------------------------------------------------


def _same_repo(a: str, b: str) -> bool:
    def norm(url: str) -> str:
        url = url.strip().rstrip("/")
        return (url[:-4] if url.endswith(".git") else url).casefold()

    return norm(a) == norm(b)


def _read(readers: Readers, url: str, commit: str, subdir: str | None) -> tuple[Version | None, Any, str]:
    """(version, minKiroCrewVersion, problem) of app.json at commit. Never raises."""
    try:
        manifest = readers.manifest(url, commit, subdir)
    except (publish.PublishError, ValueError) as exc:
        return None, None, f"cannot read app.json at {commit[:12]} ({str(exc)[:200]})"
    version = app_version(manifest.get("version"))
    if version is None:
        return None, None, f"app.json at {commit[:12]} has no plain X.Y.Z version"
    return version, manifest.get("minKiroCrewVersion"), ""


def _installable(minimum: Any, stable: Version) -> bool:
    floor = validate.min_kiro_crew_floor(minimum)
    return floor is None or floor <= stable


def plan_row(
    entry: dict[str, Any],
    owner: str,
    repo: str,
    stable: Version,
    pins: dict[str, dict[str, str]],
    readers: Readers,
    findings: Findings,
) -> tuple[Bump | None, str]:
    """Decide one official row. Returns the bump (or None) and a report line."""
    name = entry["name"]
    source = entry["source"]
    url, ref, subdir = source["url"], source["ref"], source.get("subdir")
    if not _COMMIT_RE.fullmatch(ref):
        return None, f"{name}: skip, ref {ref!r} is not a commit"

    current, _, problem = _read(readers, url, ref, subdir)
    if current is None:
        findings.error(f"app {name!r}: current ref: {problem}")
        return None, f"{name}: ERROR, current ref: {problem}"

    if name in pins:
        pin = pins[name]
        if not _same_repo(pin["repository"], url):
            findings.error(f"app {name!r}: stable pin names {pin['repository']}, the row {url}")
            return None, f"{name}: ERROR, stable pin names another repository"
        if pin["commit"] == ref:
            return None, f"{name}: up to date, {dotted(current)} is the v{dotted(stable)} adoption pin"
        candidates = [pin["commit"]]
        basis = f"the commit Kiro Crew v{dotted(stable)} pins in `{PINS_PATH}`"
    else:
        try:
            candidates = readers.history(owner, repo, subdir)
        except Exception as exc:  # noqa: BLE001 - one app's API failure is one row's error
            findings.error(f"app {name!r}: cannot list app.json history ({str(exc)[:200]})")
            return None, f"{name}: ERROR, cannot list app.json history"
        basis = (
            "the commit on the default branch where this version first appears in `app.json`"
        )

    # version -> (oldest commit carrying it, its minimum). Walked newest first;
    # stops at the first commit no newer than the current version.
    found: dict[Version, tuple[str, Any]] = {}
    for commit in candidates:
        version, minimum, problem = _read(readers, url, commit, subdir)
        if version is None:
            findings.warn(f"app {name!r}: {problem}; not a candidate")
            continue
        if name in pins and dotted(version) != pins[name]["version"]:
            findings.error(
                f"app {name!r}: the v{dotted(stable)} pin says {pins[name]['version']}, "
                f"app.json at {commit[:12]} says {dotted(version)}"
            )
            return None, f"{name}: ERROR, pin and app.json disagree on the version"
        if version <= current:
            break
        found[version] = (commit, minimum)

    waiting = []
    for version in sorted(found, reverse=True):
        commit, minimum = found[version]
        if not _installable(minimum, stable):
            waiting.append(f"{dotted(version)} needs {dotted(validate.min_kiro_crew_floor(minimum))}")
            continue
        try:
            status = readers.compare(owner, repo, ref, commit)
        except Exception as exc:  # noqa: BLE001
            findings.error(f"app {name!r}: cannot compare {ref[:12]}...{commit[:12]} ({str(exc)[:200]})")
            return None, f"{name}: ERROR, cannot compare refs"
        if status != "ahead":
            waiting.append(f"{dotted(version)} is {status} of the current ref")
            continue
        bump = Bump(name, owner, repo, ref, commit, current, version, minimum, basis)
        tail = f" (newer, not installable: {'; '.join(waiting)})" if waiting else ""
        return bump, f"{name}: re-pin {dotted(current)} -> {dotted(version)} at {commit}{tail}"

    if waiting:
        return None, f"{name}: stays at {dotted(current)}; {'; '.join(waiting)}"
    if name in pins:
        return None, (
            f"{name}: stays at {dotted(current)}; the v{dotted(stable)} pin "
            f"{pins[name]['version']} is not newer (never downgrade)"
        )
    return None, f"{name}: up to date at {dotted(current)}"


def plan(
    registry: dict[str, Any],
    releases: list[Any] | None,
    pins_reader: Callable[[Version], dict[str, dict[str, str]]],
    readers: Readers,
    unreadable: str = "",
) -> Plan:
    out = Plan()
    out.stable = validate.newest_stable_release(releases) if releases is not None else None
    if out.stable is None:
        # Fail closed, as the gate does: nothing shows a stable host can install anything.
        out.findings.error(
            "newest stable Kiro Crew release unknown: "
            + (unreadable or "no stable Kiro Crew release was found")
        )
        return out
    try:
        pins = pins_reader(out.stable)
    except Exception as exc:  # noqa: BLE001
        out.findings.error(f"cannot read the v{dotted(out.stable)} adoption pins ({str(exc)[:200]})")
        return out
    for entry in registry.get("apps") or []:
        located = official_repo(entry)
        if located is None:
            continue
        bump, line = plan_row(entry, *located, out.stable, pins, readers, out.findings)
        out.lines.append(line)
        if bump:
            out.bumps.append(bump)
    return out


# --------------------------------------------------------------------------
# The edit and its gate
# --------------------------------------------------------------------------


def repinned_text(registry_text: str, bump: Bump) -> str:
    """The registry with only that row's ref moved, in `tools/format.py` form."""
    doc = json.loads(registry_text)
    hits = [
        e for e in doc["apps"]
        if isinstance(e, dict) and e.get("name") == bump.name
        and e.get("source", {}).get("ref") == bump.old_ref
    ]
    if len(hits) != 1:
        raise ValueError(f"{bump.name}: expected one row at {bump.old_ref}, found {len(hits)}")
    hits[0]["source"]["ref"] = bump.new_ref
    return json.dumps(doc, indent=2) + "\n"


def gate(
    text: str,
    bump: Bump,
    releases: list[Any],
    reader: Callable[..., dict[str, Any]] | None = None,
) -> Findings:
    """What validate.yml would say about the edited catalog, for the moved row."""
    with tempfile.TemporaryDirectory(prefix="kcapps-repin-") as tmp:
        path = Path(tmp) / "official-registry.json"
        path.write_text(text, encoding="utf-8")
        findings = validate.validate(
            path,
            CATALOG_DIR / "editorial.json",
            CATALOG_DIR / "category-order.json",
            CATALOG_DIR / "usage-scores.json",
        )
    if not findings.ok:
        return findings
    if text != json.dumps(json.loads(text), indent=2) + "\n":
        findings.error("edited registry is not in tools/format.py form")
    entry = next(e for e in json.loads(text)["apps"] if e.get("name") == bump.name)
    minimums = validate.read_min_kiro_crew_versions(
        {"apps": [entry]}, findings, fetcher=reader
    )
    validate.check_stable_kiro_crew(minimums, releases, findings)
    return findings


def pr_body(bump: Bump, stable: Version, findings: Findings, run_url: str) -> str:
    # Every value here is a validated name, version or commit id, never free
    # text from a manifest, so nothing read from an app repository is rendered.
    minimum = validate.min_kiro_crew_floor(bump.minimum)
    need = dotted(minimum) if minimum else "none stated"
    repo_url = f"https://github.com/{bump.owner}/{bump.repo}"
    return f"""## What

Moves the `ref` of the `{bump.name}` row in `{REGISTRY_REL}`. No other field or row changes.

| App | From | To | Version | `minKiroCrewVersion` at the new ref |
|---|---|---|---|---|
| `{bump.name}` | `{bump.old_ref}` | `{bump.new_ref}` | {dotted(bump.old_version)} to {dotted(bump.new_version)} | {need} |

The new ref is {bump.basis}. Newest stable Kiro Crew release: {dotted(stable)}.

## Checks the tool ran

- [Compare]({repo_url}/compare/{bump.old_ref}...{bump.new_ref}) from the old ref to the new one: `ahead`, so the move is forward only.
- `tools/validate.py` on the edited catalog: OK ({len(findings.warnings)} warning(s)).
- The stable-release rule (`--stable-kiro-crew`) for this row: OK.
- `tools/format.py --check` form: OK.

This pull request was opened with the workflow's `GITHUB_TOKEN`, so `validate.yml`
and the app-readiness review did not start on it. Close and reopen it to run them.

Opened by the daily re-pin workflow ([run]({run_url})). It is not set to auto-merge.
"""


# --------------------------------------------------------------------------
# Opening pull requests
# --------------------------------------------------------------------------

_ACTIONS_PR_REFUSED = "not permitted to create or approve pull requests"


def open_pull_request(
    gh: GitHub,
    repository: str,
    base_sha: str,
    bump: Bump,
    text: str,
    body: str,
    open_prs: list[dict[str, Any]],
) -> str:
    """Open the PR. Returns a report line; raises RuntimeError when it must go red."""
    for pr in open_prs:
        head = (pr.get("head") or {}).get("ref")
        if head == bump.branch or pr.get("title") == bump.title:
            return f"{bump.name}: skip, #{pr.get('number')} already proposes {dotted(bump.new_version)}"
    repo = "/".join(q(part) for part in repository.split("/", 1))
    try:
        gh.call("POST", f"/repos/{repo}/git/refs", {"ref": f"refs/heads/{bump.branch}", "sha": base_sha})
    except urllib.error.HTTPError as exc:
        if exc.code == 422:
            # A branch with no open PR: an earlier proposal a maintainer closed.
            # Deleting the branch is how to have it proposed again.
            return f"{bump.name}: skip, branch {bump.branch} exists with no open PR (delete it to re-propose)"
        raise RuntimeError(f"{bump.name}: cannot create branch {bump.branch}: HTTP {exc.code}") from exc
    except Exception as exc:  # noqa: BLE001 - a timeout or reset fails this re-pin, not the run
        raise RuntimeError(f"{bump.name}: cannot create branch {bump.branch}: {str(exc)[:200]}") from exc
    try:
        blob = gh.call("GET", f"/repos/{repo}/contents/{REGISTRY_REL}?ref={base_sha}")
        gh.call(
            "PUT",
            f"/repos/{repo}/contents/{REGISTRY_REL}",
            {
                "message": bump.title,
                "content": base64.b64encode(text.encode()).decode(),
                "sha": blob["sha"],
                "branch": bump.branch,
            },
        )
        pr = gh.call(
            "POST",
            f"/repos/{repo}/pulls",
            {"title": bump.title, "head": bump.branch, "base": "main", "body": body, "draft": False},
        )
    except Exception as exc:  # noqa: BLE001 - every failure gets the same cleanup
        # Remove the branch this run just made, so tomorrow's run proposes it again
        # instead of reading it as a closed proposal. If a timeout hid a PR that
        # was in fact opened, deleting its branch closes it, and tomorrow's run
        # opens it again.
        try:
            gh.call("DELETE", f"/repos/{repo}/git/refs/heads/{q(bump.branch)}")
        except Exception:  # noqa: BLE001 - the original error is the diagnosis
            pass
        if not isinstance(exc, urllib.error.HTTPError):
            raise RuntimeError(f"{bump.name}: cannot open the pull request: {str(exc)[:200]}") from exc
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            detail = ""
        if exc.code == 403 and _ACTIONS_PR_REFUSED in detail:
            raise RuntimeError(
                f"{bump.name}: GitHub refused to let this workflow open a pull request. "
                "A maintainer turns on Settings > Actions > General > Workflow permissions > "
                "'Allow GitHub Actions to create and approve pull requests'."
            ) from exc
        raise RuntimeError(f"{bump.name}: cannot open the pull request: HTTP {exc.code}: {detail}") from exc
    return f"{bump.name}: opened #{pr.get('number')} {pr.get('html_url')}"


def list_open_prs(gh: GitHub, repository: str) -> list[dict[str, Any]]:
    repo = "/".join(q(part) for part in repository.split("/", 1))
    prs: list[dict[str, Any]] = []
    for page in range(1, 11):
        batch = gh.call("GET", f"/repos/{repo}/pulls?state=open&per_page=100&page={page}")
        prs.extend(p for p in batch if isinstance(p, dict))
        if len(batch) < 100:
            break
    return prs


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--open-prs", action="store_true", help="open the pull requests (default: dry run)")
    args = parser.parse_args(argv[1:])

    token = os.environ.get("GITHUB_TOKEN") or None
    gh = GitHub(token)
    registry_path = CATALOG_DIR / "official-registry.json"
    text = registry_path.read_text(encoding="utf-8")

    releases = None
    unreadable = ""
    try:
        releases = validate.fetch_kiro_crew_releases(token)
    except Exception as exc:  # noqa: BLE001
        unreadable = f"cannot read the releases of {KIRO_CREW_REPO}: {exc}"
    result = plan(json.loads(text), releases, lambda v: read_pins(gh, v), github_readers(gh), unreadable)

    if result.stable:
        print(f"newest stable Kiro Crew release: {dotted(result.stable)}")
    for line in result.lines:
        print(line)

    findings = result.findings
    repository = os.environ.get("GITHUB_REPOSITORY", "kirodotdev/KiroCrewApps")
    run_url = (
        f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{repository}"
        f"/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
    )
    base_sha = os.environ.get("GITHUB_SHA", "")
    can_open = args.open_prs
    if args.open_prs:
        # Only main opens pull requests: a dispatch on any other ref would base
        # a proposal on a catalog that is not the one being served.
        if os.environ.get("GITHUB_REF") != "refs/heads/main":
            findings.error(f"--open-prs runs on refs/heads/main only, not {os.environ.get('GITHUB_REF')!r}")
            can_open = False
        if not _COMMIT_RE.fullmatch(base_sha):
            findings.error("--open-prs needs GITHUB_SHA, the commit the catalog was read at")
            can_open = False
    open_prs: list[dict[str, Any]] = []
    if can_open and result.bumps:
        try:
            open_prs = list_open_prs(gh, repository)
        except Exception as exc:  # noqa: BLE001
            findings.error(f"cannot list open pull requests, so none is opened ({str(exc)[:200]})")
            can_open = False

    for bump in result.bumps:
        edited = repinned_text(text, bump)
        checked = gate(edited, bump, releases or [])
        for error in checked.errors:
            findings.error(f"{bump.name} {dotted(bump.new_version)} refused by the gate: {error}")
        if not checked.ok:
            continue
        if not args.open_prs:
            print(f"dry run: would open {bump.branch!r}: {bump.title}")
            continue
        if not can_open:
            continue
        try:
            body = pr_body(bump, result.stable, checked, run_url)
            print(open_pull_request(gh, repository, base_sha, bump, edited, body, open_prs))
        except RuntimeError as exc:
            findings.error(str(exc))

    for warning in findings.warnings:
        print(f"warning: {warning}")
    for error in findings.errors:
        print(f"error: {error}")
    if findings.ok:
        print(f"OK: {len(result.bumps)} re-pin(s) due")
        return 0
    print(f"FAILED: {len(findings.errors)} error(s)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
