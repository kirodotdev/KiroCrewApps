"""The daily re-pin: which row moves, to what, and when it must not.

Every reader is injected (manifests, app.json history, compare, pins, the HTTP
opener), so nothing here reaches the network.

Run: pytest tests/ -q
"""

from __future__ import annotations

import io
import json
import re
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import publish  # noqa: E402
import repin  # noqa: E402
from repin import Readers, app_version, official_repo, plan  # noqa: E402

URL = "https://github.com/KiroCrewCaptain/kirocrew-app-demo"
OLD = "a" * 40


def sha(n: int) -> str:
    return f"{n:040x}"


def release(tag: str, prerelease: bool = False) -> dict:
    return {"tag_name": tag, "prerelease": prerelease, "draft": False}


# v0.15.0 is the newest stable release; the 0.16.0 line has release candidates only.
RELEASES = [release("v0.16.0-rc.3", True), release("v0.15.0"), release("v0.15.0-rc.9", True)]


def row(name: str = "demo", url: str = URL, ref: str = OLD) -> dict:
    return {"name": name, "source": {"type": "git", "url": url, "ref": ref}, "categories": ["other"]}


class Upstream:
    """A fake app repository: app.json per commit, history newest first."""

    def __init__(self, manifests: dict, history: list[str], behind: set[str] = frozenset()):
        self.manifests = manifests
        self.order = history
        self.behind = behind
        self.history_calls = 0

    def manifest(self, url, commit, subdir):
        value = self.manifests[commit]
        if isinstance(value, Exception):
            raise value
        return value

    def history(self, owner, repo, subdir):
        self.history_calls += 1
        return list(self.order)

    def compare(self, owner, repo, base, head):
        return "behind" if head in self.behind else "ahead"

    def readers(self) -> Readers:
        return Readers(self.manifest, self.history, self.compare)


def run(upstream: Upstream, entries=None, pins=None, releases=RELEASES):
    registry = {"apps": entries if entries is not None else [row()]}
    return plan(registry, releases, lambda stable: pins or {}, upstream.readers())


def app(version, minimum=None) -> dict:
    out = {"name": "demo", "version": version}
    if minimum is not None:
        out["minKiroCrewVersion"] = minimum
    return out


# --------------------------------------------------------------------------
# Choosing the version
# --------------------------------------------------------------------------


def test_takes_the_newest_version_the_stable_release_can_install():
    """Three newer versions, each asking for a different Kiro Crew. 1.3.0 needs
    0.16.0 (release candidates only), so 1.2.0 wins, at the commit where 1.2.0
    first appears. Catches picking the newest version instead of the newest
    installable one, and pinning a later commit that still says 1.2.0."""
    up = Upstream(
        {
            sha(5): app("1.3.0", "0.16.0"),
            sha(4): app("1.2.0", "0.15.0"),  # later commit, same version
            sha(3): app("1.2.0", "0.15.0"),  # where 1.2.0 first appears
            sha(2): app("1.1.0"),
            OLD: app("1.0.0", "0.12.0"),
        },
        [sha(5), sha(4), sha(3), sha(2), OLD],
    )
    result = run(up)
    assert result.findings.ok, result.findings.errors
    [bump] = result.bumps
    assert (bump.new_version, bump.new_ref, bump.old_version) == ((1, 2, 0), sha(3), (1, 0, 0))
    assert "1.3.0 needs 0.16.0" in result.lines[0]


def test_a_release_candidate_does_not_count_as_stable():
    """The only newer version needs 0.16.0; v0.16.0-rc.3 is out but v0.16.0 is
    not, so nothing moves. Catches counting a release candidate as its line."""
    up = Upstream({sha(2): app("1.1.0", "0.16.0"), OLD: app("1.0.0")}, [sha(2), OLD])
    result = run(up)
    assert result.bumps == []
    assert result.findings.ok
    assert "stays at 1.0.0; 1.1.0 needs 0.16.0" in result.lines[0]
    # With v0.16.0 released, the same row moves.
    assert len(run(up, releases=RELEASES + [release("v0.16.0")]).bumps) == 1


def test_a_prerelease_app_version_is_never_a_candidate():
    up = Upstream(
        {sha(3): app("1.1.0-rc.1"), sha(2): app("1.0.1"), OLD: app("1.0.0")},
        [sha(3), sha(2), OLD],
    )
    [bump] = run(up).bumps
    assert bump.new_version == (1, 0, 1)


def test_already_on_the_newest_version_opens_nothing():
    up = Upstream({sha(2): app("1.0.0"), OLD: app("1.0.0")}, [sha(2), OLD])
    result = run(up)
    assert result.bumps == [] and result.findings.ok
    assert result.lines == ["demo: up to date at 1.0.0"]


def test_never_downgrades_when_upstream_is_older_than_the_catalog():
    """The default branch carries a lower version than the row (it was reset,
    or the row was pinned ahead). Catches proposing a move that would downgrade."""
    up = Upstream({sha(2): app("0.9.0"), OLD: app("1.0.0")}, [sha(2)])
    result = run(up)
    assert result.bumps == [] and result.findings.ok


def test_a_version_not_ahead_of_the_current_ref_is_skipped():
    """A higher version on a commit that is not a descendant of the current ref
    (compare says behind) is not a forward move."""
    up = Upstream(
        {sha(3): app("1.2.0"), sha(2): app("1.1.0"), OLD: app("1.0.0")},
        [sha(3), sha(2), OLD],
        behind={sha(3)},
    )
    [bump] = run(up).bumps
    assert bump.new_version == (1, 1, 0)


@pytest.mark.parametrize(
    "broken",
    [
        publish.PublishError("app.json is not valid JSON"),
        ValueError("cannot be decoded"),
        {"name": "demo", "version": 7},
        {"name": "demo", "version": "1.2.0\nINJECT"},
        {"name": "demo"},
    ],
)
def test_a_broken_app_json_upstream_is_skipped_not_fatal(broken):
    """A candidate commit whose app.json cannot be read, or whose version is not
    a plain X.Y.Z, is passed over with a warning and the next one is used."""
    up = Upstream({sha(3): broken, sha(2): app("1.1.0"), OLD: app("1.0.0")}, [sha(3), sha(2), OLD])
    result = run(up)
    assert result.findings.ok and len(result.findings.warnings) == 1
    [bump] = result.bumps
    assert bump.new_version == (1, 1, 0)


def test_a_broken_app_json_at_the_current_ref_fails_the_row():
    up = Upstream({OLD: publish.PublishError("gone"), sha(2): app("1.1.0")}, [sha(2)])
    result = run(up)
    assert result.bumps == []
    assert any("'demo'" in e for e in result.findings.errors)


def test_fails_closed_when_no_stable_release_is_known():
    up = Upstream({sha(2): app("1.1.0"), OLD: app("1.0.0")}, [sha(2)])
    result = run(up, releases=[release("v0.16.0-rc.3", True)])
    assert result.bumps == [] and not result.findings.ok
    result = plan({"apps": [row()]}, None, lambda s: {}, up.readers(), "HTTP 403")
    assert result.bumps == [] and "HTTP 403" in result.findings.errors[0]


# --------------------------------------------------------------------------
# Adopted rows follow the stable release's adoption pin
# --------------------------------------------------------------------------

PIN = {"demo": {"repository": URL + ".git", "commit": sha(9), "version": "1.0.1"}}


def test_an_adopted_row_at_the_stable_pin_stays_even_with_newer_upstream():
    """dev-fleet's case: the row is at the commit v0.15.0 pins (1.0.1), and the
    default branch has 1.0.2 declaring a minimum of 0.12.0 that it does not
    really meet. The upstream history is never read, so the deliberate rollback
    is not undone every day."""
    up = Upstream({sha(9): app("1.0.1", "0.12.0"), sha(10): app("1.0.2", "0.12.0")}, [sha(10)])
    result = run(up, entries=[row(ref=sha(9))], pins=PIN)
    assert result.bumps == [] and result.findings.ok
    assert up.history_calls == 0
    assert "is the v0.15.0 adoption pin" in result.lines[0]


def test_an_adopted_row_moves_to_exactly_the_newer_stable_pin():
    up = Upstream({OLD: app("1.0.0"), sha(9): app("1.0.1", "0.12.0")}, [sha(10)])
    result = run(up, pins=PIN)
    [bump] = result.bumps
    assert (bump.new_ref, bump.new_version) == (sha(9), (1, 0, 1))
    assert up.history_calls == 0


def test_an_adopted_row_ahead_of_the_stable_pin_is_not_moved_back():
    up = Upstream({OLD: app("1.0.4"), sha(9): app("1.0.1")}, [])
    result = run(up, pins=PIN)
    assert result.bumps == [] and result.findings.ok
    assert "never downgrade" in result.lines[0]


def test_a_pin_for_another_repository_is_refused():
    pins = {"demo": dict(PIN["demo"], repository="https://github.com/someone/else")}
    up = Upstream({OLD: app("1.0.0"), sha(9): app("1.0.1")}, [])
    result = run(up, pins=pins)
    assert result.bumps == [] and not result.findings.ok


def test_pin_rows_of_the_wrong_shape_are_dropped():
    doc = {"pins": [
        {"name": "ok", "repository": URL, "commit": sha(1), "version": "1.0.0"},
        {"name": "short", "repository": URL, "commit": "abc", "version": "1.0.0"},
        {"name": "rc", "repository": URL, "commit": sha(2), "version": "1.0.0-rc.1"},
        {"name": "Bad Name", "repository": URL, "commit": sha(3), "version": "1.0.0"},
        "junk",
    ]}

    class FakeGH:
        def call(self, method, path, body=None, raw=False):
            assert "ref=v0.15.0" in path
            return json.dumps(doc).encode()

    assert list(repin.read_pins(FakeGH(), (0, 15, 0))) == ["ok"]


# --------------------------------------------------------------------------
# Which rows are official
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "entry, official",
    [
        (row(url="https://github.com/KiroCrewCaptain/kirocrew-app-x"), True),
        (row(url="https://github.com/kirodotdev/x.git"), True),
        (row(url="https://github.com/someone/x"), False),
        (row(url="https://github.com/KiroCrewCaptain/.."), False),
        (row(url="https://github.com/KiroCrewCaptain/x/../y"), False),
        (row(url="https://gitlab.com/KiroCrewCaptain/x"), False),
        ({"name": "b", "source": {"type": "builtin", "manifestFrom": {"url": "https://github.com/kirodotdev/KiroCrew.git"}}}, False),
    ],
)
def test_official_rows_are_the_kiro_crew_owned_sources(entry, official):
    assert (official_repo(entry) is not None) == official


def test_a_row_on_a_branch_is_left_alone():
    up = Upstream({}, [])
    result = run(up, entries=[row(ref="main")])
    assert result.bumps == [] and "not a commit" in result.lines[0]


def test_third_party_rows_are_never_read():
    up = Upstream({}, [])
    result = run(up, entries=[row(url="https://github.com/someone/x")])
    assert result.lines == [] and up.history_calls == 0


@pytest.mark.parametrize("value", ["1.2.3", "0.0.0"])
def test_plain_versions_parse(value):
    assert app_version(value) is not None


@pytest.mark.parametrize("value", ["1.2", "01.2.3", "1.2.3-rc.1", "1.2.3\n", " 1.2.3", 1, None, "v1.2.3"])
def test_other_versions_do_not(value):
    assert app_version(value) is None


# --------------------------------------------------------------------------
# The edit, the gate, and opening the pull request
# --------------------------------------------------------------------------


def bump(name="dev-fleet"):
    registry = json.loads((ROOT / "catalog" / "official-registry.json").read_text())
    entry = next(e for e in registry["apps"] if e["name"] == name)
    return repin.Bump(name, "KiroCrewCaptain", "x", entry["source"]["ref"], sha(7), (1, 0, 1), (1, 0, 2), "0.12.0", "basis")


def test_the_edit_moves_only_that_rows_ref():
    text = (ROOT / "catalog" / "official-registry.json").read_text()
    b = bump()
    edited = repin.repinned_text(text, b)
    before, after = text.splitlines(), edited.splitlines()
    assert len(before) == len(after)
    changed = [(x, y) for x, y in zip(before, after) if x != y]
    assert changed == [(f'        "ref": "{b.old_ref}"', f'        "ref": "{sha(7)}"')]


def test_the_gate_refuses_a_ref_the_stable_release_cannot_install():
    """The tool's own pre-open check runs the stable-release rule on the moved
    row. Catches a gate that only runs the offline validator."""
    text = repin.repinned_text((ROOT / "catalog" / "official-registry.json").read_text(), bump())
    b = bump()
    ok = repin.gate(text, b, RELEASES, reader=lambda url, commit, subdir: {"minKiroCrewVersion": "0.15.0"})
    assert ok.ok, ok.errors
    refused = repin.gate(text, b, RELEASES, reader=lambda url, commit, subdir: {"minKiroCrewVersion": "0.16.0"})
    assert not refused.ok and any("0.16.0" in e for e in refused.errors)


class RecordingGH:
    def __init__(self, fail: dict | None = None):
        self.calls: list[tuple[str, str]] = []
        self.fail = fail or {}

    def call(self, method, path, body=None, raw=False):
        self.calls.append((method, path))
        for (m, p), failure in self.fail.items():
            if m == method and p in path:
                if isinstance(failure, Exception):
                    raise failure
                code, msg = failure
                raise urllib.error.HTTPError(path, code, "x", {}, io.BytesIO(msg.encode()))
        if method == "GET":
            return {"sha": "b" * 40}
        return {"number": 7, "html_url": "https://github.com/x/y/pull/7"}


def test_an_open_pull_request_for_the_same_re_pin_is_not_duplicated():
    b = bump()
    gh = RecordingGH()
    line = repin.open_pull_request(gh, "kirodotdev/KiroCrewApps", sha(1), b, "{}", "body",
                                   [{"number": 3, "head": {"ref": b.branch}, "title": "x"}])
    assert "#3 already proposes" in line and gh.calls == []
    line = repin.open_pull_request(gh, "kirodotdev/KiroCrewApps", sha(1), b, "{}", "body",
                                   [{"number": 4, "head": {"ref": "other"}, "title": b.title}])
    assert "#4" in line and gh.calls == []


def test_opens_one_branch_one_commit_one_pull_request():
    gh = RecordingGH()
    line = repin.open_pull_request(gh, "kirodotdev/KiroCrewApps", sha(1), bump(), "{}", "body", [])
    assert "opened #7" in line
    assert [m for m, _ in gh.calls] == ["POST", "GET", "PUT", "POST"]
    assert all("merge" not in p for _, p in gh.calls)


def test_refused_pull_request_creation_goes_red_and_names_the_setting():
    """GitHub's 403 when the repository does not let Actions open pull requests.
    The run must fail with the setting's name, and the branch it made is removed
    so the next run proposes the re-pin again."""
    gh = RecordingGH({("POST", "/pulls"): (403, "GitHub Actions is not permitted to create or approve pull requests.")})
    with pytest.raises(RuntimeError, match="Allow GitHub Actions to create and approve pull requests"):
        repin.open_pull_request(gh, "kirodotdev/KiroCrewApps", sha(1), bump(), "{}", "body", [])
    assert gh.calls[-1][0] == "DELETE"


@pytest.mark.parametrize(
    "where", [("PUT", "/contents/"), ("POST", "/pulls"), ("GET", "/contents/")]
)
@pytest.mark.parametrize("error", [TimeoutError("timed out"), urllib.error.URLError("reset")])
def test_a_transport_failure_after_the_branch_exists_removes_it(where, error):
    """A timeout after the branch was made must not leave it behind: a leftover
    branch reads as a closed proposal, and every later run would skip the re-pin."""
    gh = RecordingGH({where: error})
    with pytest.raises(RuntimeError, match="cannot open the pull request"):
        repin.open_pull_request(gh, "kirodotdev/KiroCrewApps", sha(1), bump(), "{}", "body", [])
    assert gh.calls[-1][0] == "DELETE"


def test_a_transport_failure_creating_the_branch_fails_only_that_re_pin():
    gh = RecordingGH({("POST", "/git/refs"): TimeoutError("timed out")})
    with pytest.raises(RuntimeError, match="cannot create branch"):
        repin.open_pull_request(gh, "kirodotdev/KiroCrewApps", sha(1), bump(), "{}", "body", [])


def test_an_existing_branch_without_an_open_pull_request_is_skipped():
    """A closed proposal leaves its branch: the tool does not re-open it daily."""
    gh = RecordingGH({("POST", "/git/refs"): (422, "Reference already exists")})
    line = repin.open_pull_request(gh, "kirodotdev/KiroCrewApps", sha(1), bump(), "{}", "body", [])
    assert "exists with no open PR" in line


def test_the_pr_body_holds_only_validated_values():
    body = repin.pr_body(bump(), (0, 15, 0), repin.Findings(), "https://example.invalid/run")
    assert "0.12.0" in body and "1.0.1 to 1.0.2" in body and "not set to auto-merge" in body


# --------------------------------------------------------------------------
# The workflow
# --------------------------------------------------------------------------

WORKFLOW = (ROOT / ".github" / "workflows" / "repin.yml").read_text()


def workflow_job(name):
    match = re.search(rf"^  {name}:\n((?:    .*\n|\n)+)", WORKFLOW, re.M)
    assert match, name
    return match.group(1)


def test_the_workflow_grants_write_to_its_one_job_only():
    assert re.search(r"^permissions: \{\}$", WORKFLOW, re.M)
    grant = r"^\s+(contents|pull-requests|issues|actions|id-token): (\w+)$"
    assert sorted(re.findall(grant, WORKFLOW, re.M)) == [
        ("contents", "read"),
        ("contents", "write"),
        ("pull-requests", "write"),
    ]
    assert re.findall(grant, workflow_job("check"), re.M) == [("contents", "read")]
    assert sorted(re.findall(grant, workflow_job("repin"), re.M)) == [
        ("contents", "write"),
        ("pull-requests", "write"),
    ]


def test_the_write_job_installs_only_hash_locked_packages():
    job = workflow_job("repin")
    assert "needs: check" in job
    installs = re.findall(r"pip install (.*)", job)
    assert installs == ["--require-hashes --no-deps -r tools/requirements-repin.lock"]
    assert "pytest" not in job
    lock = (ROOT / "tools" / "requirements-repin.lock").read_text()
    pins = re.findall(r"^([\w.-]+)==\S+ \\$", lock, re.M)
    assert "jsonschema" in pins and "pytest" not in pins
    assert lock.count("--hash=sha256:") >= len(pins)


def test_every_action_is_pinned_to_a_commit():
    uses = re.findall(r"uses: (\S+)", WORKFLOW)
    assert uses and all(re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", u) for u in uses)
    assert "persist-credentials: false" in WORKFLOW


def test_no_expression_is_spliced_into_a_shell_line():
    run_blocks = re.findall(r"run: \|\n((?:\s{10}.*\n)+)|run: (.*)", WORKFLOW)
    text = "".join(a + b for a, b in run_blocks)
    assert text and "${{" not in text
