"""The stable-release rule: an entry must not ask for a Kiro Crew that is not out.

A released client offers an update from an entry's `version`, then refuses the
install when the app's `minKiroCrewVersion` is newer than it. A ref whose
app.json needs more than the newest STABLE Kiro Crew release is therefore an
Update button that fails for every user on a stable build. Every input is
injected below (the release list, the manifest reader, the HTTP opener), so
nothing here reaches the network.

Run: pytest tests/ -q
"""

from __future__ import annotations

import io
import json
import sys
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import publish  # noqa: E402
import validate  # noqa: E402
from validate import (  # noqa: E402
    Findings,
    check_stable_kiro_crew,
    fetch_kiro_crew_releases,
    min_kiro_crew_floor,
    newest_stable_release,
    read_min_kiro_crew_versions,
)


def release(tag: str, prerelease: bool = False, draft: bool = False) -> dict:
    return {"tag_name": tag, "prerelease": prerelease, "draft": draft}


# The release shapes kirodotdev/KiroCrew carries: v0.14.3 is the newest stable
# release, the 0.15.0 line has release candidates only, and one release belongs
# to a bundled tool rather than to Kiro Crew.
RELEASES = [
    release("v0.15.0-rc.6", prerelease=True),
    release("v0.14.3"),
    release("v0.14.3-rc.1", prerelease=True),
    release("v0.15.0-rc.5", prerelease=True),
    release("v0.14.2"),
    release("ffmpeg-decoder-7.1.1-r1"),
]


def errors(minimums: dict, releases=RELEASES, unreadable: str = "") -> list[str]:
    findings = Findings()
    check_stable_kiro_crew(minimums, releases, findings, unreadable)
    return findings.errors


# --------------------------------------------------------------------------
# The newest stable release
# --------------------------------------------------------------------------


def test_the_newest_stable_release_ignores_release_candidates():
    assert newest_stable_release(RELEASES) == (0, 14, 3)


@pytest.mark.parametrize(
    "app", ["auto-improvement", "design-critique", "issue-radar", "spec-builder"]
)
def test_a_release_candidate_of_a_newer_line_does_not_admit_it(app):
    """v0.15.0-rc.6 exists and the newest stable release is v0.14.3, so an app
    that needs 0.15.0 waits. Catches a rule that counts a release candidate as
    its line, which admitted these four entries while stable hosts were refused
    the install. The refusal names the app and the version it waits for."""
    found = errors({app: "0.15.0"})
    assert len(found) == 1, found
    assert f"{app!r}" in found[0]
    assert "waits for Kiro Crew 0.15.0" in found[0]


@pytest.mark.parametrize("value", ["0.14.3", "0.14.0", "0.12.0"])
def test_a_minimum_the_stable_release_meets_passes(value):
    """The other direction: up to and including the stable release itself."""
    assert errors({"demo-app": value}) == []


def test_a_patch_past_the_stable_release_is_refused():
    """The comparison is the full release, not major.minor: 0.14.4 is not out
    because 0.14.3 is."""
    assert errors({"demo-app": "0.14.4"}) != []


def test_the_first_stable_release_of_the_next_line_admits_it():
    """What lets a held-back ref move forward: 0.15.0 ships as a stable
    release, and an app that needs it passes."""
    assert errors({"demo-app": "0.15.0"}, RELEASES + [release("v0.15.0")]) == []


@pytest.mark.parametrize(
    "newer",
    [
        release("v0.16.0", draft=True),
        release("v0.16.0", prerelease=True),
        {"tag_name": "v0.16.0", "draft": False},
        {"tag_name": "v0.16.0", "prerelease": False},
        release("v0.16.0-rc.1"),
        release("lts-v1.0.0"),
        release("v0.16"),
        "v0.16.0",
    ],
)
def test_only_a_published_stable_kiro_crew_release_counts(newer):
    """A draft, a prerelease, a release whose flags are missing, a release
    candidate's tag published without the prerelease flag, another edition's
    tag and a malformed entry each leave the newest stable release at 0.14.3.
    Catches a rule that reads the flags loosely or searches the tag instead of
    matching it whole: any of these would admit an app that needs 0.16.0."""
    assert newest_stable_release(RELEASES + [newer]) == (0, 14, 3)
    assert errors({"demo-app": "0.16.0"}, RELEASES + [newer]) != []


def test_versions_compare_as_numbers_not_strings():
    """As text, `v0.9.0` sorts after `v0.14.3`. A string comparison would take
    0.9.0 as the newest stable release and refuse every app that needs 0.10 or
    later."""
    releases = [release("v0.9.0"), release("v0.14.3"), release("v0.10.2")]
    assert newest_stable_release(releases) == (0, 14, 3)


# --------------------------------------------------------------------------
# Failing closed
# --------------------------------------------------------------------------


def test_fails_closed_when_the_releases_cannot_be_read():
    """A network failure must not read as "nothing to refuse". The reason is
    reported, and each app that states a minimum is refused by name with the
    version it waits for; an app with no minimum is not blamed."""
    found = errors(
        {"aws-control": "0.13.0", "no-minimum": None},
        releases=None,
        unreadable="cannot read the releases of kirodotdev/KiroCrew: HTTP Error 503",
    )
    assert any("HTTP Error 503" in e for e in found), found
    assert any("'aws-control'" in e and "Kiro Crew 0.13.0" in e for e in found), found
    assert not any("'no-minimum'" in e for e in found), found


@pytest.mark.parametrize(
    "releases",
    [[], [release("v0.15.0-rc.6", prerelease=True), release("ffmpeg-decoder-7.1.1-r1")]],
)
def test_fails_closed_when_no_stable_release_is_found(releases):
    """A list with no stable Kiro Crew release in it is a broken read, not a
    catalog without a constraint, so the gate refuses even when no app states a
    minimum."""
    assert errors({}, releases) != []
    assert errors({"demo-app": "0.1.0"}, releases) != []


# --------------------------------------------------------------------------
# Reading the minimum
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, floor",
    [
        ("0.16.0", (0, 16, 0)),
        ("0.16", (0, 16, 0)),
        ("v0.16.0", (0, 16, 0)),
        ("0.16.0-rc.1", (0, 16, 0)),
        ("0.16.0rc1", (0, 16, 0)),
        ("0.16.0.1", (0, 16, 0)),
        (" 0.16.0", (0, 16, 0)),
        (16, (16, 0, 0)),
        (0.16, (0, 16, 0)),
    ],
)
def test_reads_a_minimum_the_way_kiro_crew_install_does(value, floor):
    """The install refuses on Kiro Crew's own reading of the field, so that
    reading decides what the rule compares. `0.16` is outside the published
    schema and publish drops it, yet the install still refuses on it, which is
    why the rule reads the raw manifest value and not the published one."""
    assert min_kiro_crew_floor(value) == floor
    assert errors({"demo-app": value}) != []


@pytest.mark.parametrize("value", [None, "", "latest", True, ["0.16.0"], {"min": "0.16.0"}])
def test_a_value_kiro_crew_reads_as_no_minimum_passes(value):
    """Kiro Crew's install check treats each of these as no minimum and
    installs, so refusing one would block an app every client can install."""
    assert min_kiro_crew_floor(value) is None
    assert errors({"demo-app": value}) == []


def test_a_minimum_too_long_to_parse_is_no_minimum():
    """`int()` refuses a number past the interpreter's digit limit, and so does
    the install check, which then treats the field as no minimum. The gate reads
    it the same way and, above all, does not raise: a raise here would halt the
    check for every app over one manifest. The limit is pinned so the case does
    not depend on how the interpreter was started."""
    old = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        value = "9" * 4301
        assert min_kiro_crew_floor(value) is None
        assert errors({"demo-app": value}) == []
    finally:
        sys.set_int_max_str_digits(old)


@pytest.mark.parametrize(
    "failure",
    [
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        ValueError("Exceeds the limit (4300 digits) for integer string conversion"),
    ],
)
def test_a_manifest_that_cannot_be_decoded_fails_closed(failure):
    """A manifest that is not UTF-8, or holds a number too long to parse, makes
    the read raise `ValueError` rather than `PublishError`. Catches a reader that
    lets it escape: one hostile repository would then halt the gate for every
    other app. The app is refused by name, and the next entry is still read."""
    registry = {
        "apps": [
            {
                "name": "hostile-app",
                "source": {"type": "git", "url": "https://example.com/h.git", "ref": "main"},
            },
            {
                "name": "next-app",
                "source": {"type": "git", "url": "https://example.com/n.git", "ref": "main"},
            },
        ]
    }

    def fetcher(url, commit, subdir=None):
        if url.endswith("h.git"):
            raise failure
        return {"minKiroCrewVersion": "0.13.0"}

    findings = Findings()
    minimums = read_min_kiro_crew_versions(
        registry, findings, lambda url, ref: "c" * 40, fetcher
    )
    assert minimums == {"next-app": "0.13.0"}
    assert len(findings.errors) == 1, findings.errors
    assert "'hostile-app'" in findings.errors[0]


def test_reads_each_installable_entry_at_the_ref_it_pins():
    """The manifest checked is the one publish bakes: a branch resolves to a
    commit and is read there with its subdir, a release entry is read at its
    tag, and a built-in, which installs from the client's own release, is never
    fetched. Catches a reader that checks a built-in's `manifestFrom` or skips a
    release entry."""
    registry = {
        "apps": [
            {
                "name": "git-app",
                "source": {
                    "type": "git",
                    "url": "https://example.com/g.git",
                    "ref": "main",
                    "subdir": "app",
                },
            },
            {
                "name": "release-app",
                "source": {
                    "type": "release",
                    "url": "https://github.com/o/r",
                    "tag": "v1.2.0",
                    "asset": "r.zip",
                },
            },
            {
                "name": "builtin-app",
                "source": {
                    "type": "builtin",
                    "manifestFrom": {"url": "https://example.com/k.git", "ref": "main"},
                },
            },
        ]
    }
    resolved: list[tuple] = []
    fetched: list[tuple] = []

    def resolver(url, ref):
        resolved.append((url, ref))
        return publish.ResolvedPin("c" * 40)

    def fetcher(url, commit, subdir=None):
        fetched.append((url, commit, subdir))
        return {"minKiroCrewVersion": "0.16.0"} if url.endswith("g.git") else {}

    findings = Findings()
    minimums = read_min_kiro_crew_versions(registry, findings, resolver, fetcher)
    assert findings.errors == []
    assert minimums == {"git-app": "0.16.0", "release-app": None}
    assert resolved == [
        ("https://example.com/g.git", "main"),
        ("https://github.com/o/r", "v1.2.0"),
    ]
    assert fetched == [
        ("https://example.com/g.git", "c" * 40, "app"),
        ("https://github.com/o/r", "c" * 40, None),
    ]


def test_an_unreadable_manifest_fails_closed():
    """A ref that no longer resolves leaves nothing to compare, so the app is
    refused by name rather than silently passing."""
    registry = {
        "apps": [
            {
                "name": "gone-app",
                "source": {"type": "git", "url": "https://example.com/g.git", "ref": "main"},
            }
        ]
    }

    def resolver(url, ref):
        raise publish.PublishError(f"ref {ref!r} not found at {url}")

    findings = Findings()
    assert read_min_kiro_crew_versions(registry, findings, resolver, lambda *a: {}) == {}
    assert len(findings.errors) == 1, findings.errors
    assert "'gone-app'" in findings.errors[0]


# --------------------------------------------------------------------------
# Reading the releases
# --------------------------------------------------------------------------


def test_reads_every_page_of_releases():
    """The API returns at most 100 releases a page and Kiro Crew has more, so
    the newest stable release can sit on any page. Catches a reader that stops
    after the first. The token goes only to the releases API, and each release
    keeps only the fields the rule reads."""
    pages = {
        1: [{"tag_name": f"v0.1.{n}", "prerelease": True, "draft": False} for n in range(100)],
        2: [{"tag_name": "v0.14.3", "prerelease": False, "draft": False, "body": "notes"}, "junk"],
    }
    seen = []

    def opener(request, timeout):
        seen.append(request)
        page = int(request.full_url.rsplit("page=", 1)[1])
        return io.BytesIO(json.dumps(pages.get(page, [])).encode())

    releases = fetch_kiro_crew_releases("t0ken", opener=opener)
    assert len(releases) == 101
    assert releases[-1] == {"tag_name": "v0.14.3", "draft": False, "prerelease": False}
    assert newest_stable_release(releases) == (0, 14, 3)
    assert len(seen) == 2
    assert all(
        r.full_url.startswith("https://api.github.com/repos/kirodotdev/KiroCrew/releases?")
        for r in seen
    )
    assert seen[0].get_header("Authorization") == "Bearer t0ken"


def test_the_token_is_never_copied_to_a_redirect():
    """urllib's redirect handler copies a request's ordinary headers to the
    redirect target, so a token set as one would follow a redirect to any host.
    Sent as an unredirected header, it reaches only the releases API. Catches a
    fetcher that puts the token in the ordinary headers; the redirect is built
    by urllib's own handler, without the network."""
    seen = []

    def opener(request, timeout):
        seen.append(request)
        return io.BytesIO(b"[]")

    assert fetch_kiro_crew_releases("t0ken", opener=opener) == []
    (request,) = seen
    assert request.unredirected_hdrs.get("Authorization") == "Bearer t0ken"
    assert "Authorization" not in request.headers
    redirected = urllib.request.HTTPRedirectHandler().redirect_request(
        request, None, 302, "Found", {}, "https://elsewhere.example/releases"
    )
    assert not redirected.has_header("Authorization")


def test_a_response_that_is_not_a_release_list_raises():
    """Read as an empty list, an error object would only surface as "no stable
    release"; raising keeps the server's reason in the fail-closed message."""

    def opener(request, timeout):
        return io.BytesIO(b'{"message": "Not Found"}')

    with pytest.raises(ValueError):
        fetch_kiro_crew_releases(opener=opener)


# --------------------------------------------------------------------------
# The command line
# --------------------------------------------------------------------------


def _empty_catalog(tmp_path: Path) -> list[str]:
    docs = {
        "official-registry.json": {"schemaVersion": 1, "apps": []},
        "editorial.json": {"schemaVersion": 1},
        "category-order.json": {"schemaVersion": 1, "categories": ["other"]},
    }
    paths = []
    for name, doc in docs.items():
        path = tmp_path / name
        path.write_text(json.dumps(doc), encoding="utf-8")
        paths.append(str(path))
    return paths


def test_the_default_run_never_goes_online(monkeypatch, tmp_path):
    """Without the flag the gate stays hermetic, so a curator's local run needs
    no network. Catches a main() that runs the online rule unconditionally."""

    def went_online(*args, **kwargs):
        raise AssertionError("the default run went online")

    monkeypatch.setattr(validate, "check_stable_kiro_crew_online", went_online)
    assert validate.main(["validate.py", *_empty_catalog(tmp_path)]) == 0


def test_the_flag_runs_the_rule_and_its_refusal_fails_the_run(monkeypatch, tmp_path):
    """The flag comes after the paths here, so a parser that ignored it would
    leave the run green; recording the call makes the case independent of where
    the flag sits."""
    calls = []

    def refuse(registry_path, findings):
        calls.append(registry_path)
        findings.error("app 'demo-app': waits for Kiro Crew 9.0.0")
        return (0, 14, 3)

    monkeypatch.setattr(validate, "check_stable_kiro_crew_online", refuse)
    paths = _empty_catalog(tmp_path)
    assert validate.main(["validate.py", *paths, "--stable-kiro-crew"]) == 1
    assert calls == [Path(paths[0])]
