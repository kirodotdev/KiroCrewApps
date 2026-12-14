"""The usage-scores document: what the gate accepts, refuses and warns about.

Run: pytest tests/ -q
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import publish  # noqa: E402
from validate import check_schema, Findings, validate  # noqa: E402

from test_contract import app, base_editorial, base_registry, write_docs  # noqa: E402

SCHEMA = ROOT / "schema" / "usage-scores.schema.json"


def scores_doc(scores: dict, **extra) -> dict:
    return {
        "schemaVersion": 1,
        "source": "test",
        "window": {"from": "2026-12-01", "to": "2026-12-07", "days": 7},
        "scores": scores,
        **extra,
    }


def run(tmp_path: Path, doc: dict, *apps: dict) -> Findings:
    reg, ed, co = write_docs(tmp_path, base_registry(*(apps or (app("demo-app"),))), base_editorial())
    path = tmp_path / "usage-scores.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return validate(reg, ed, co, path)


def test_valid_scores_pass(tmp_path: Path) -> None:
    findings = run(tmp_path, scores_doc({"demo-app": 0.08}))
    assert findings.errors == []
    assert not [w for w in findings.warnings if w.startswith("usage-scores")]


@pytest.mark.parametrize("score", [-0.01, 1.01, "0.5", None, True])
def test_a_score_outside_zero_to_one_or_not_a_number_is_refused(tmp_path: Path, score) -> None:
    findings = run(tmp_path, scores_doc({"demo-app": score}))
    assert any(e.startswith("usage-scores:") for e in findings.errors), findings.errors


@pytest.mark.parametrize("name", ["Demo", "demo_app", "-demo", "a" * 65])
def test_a_name_that_is_not_an_app_id_is_refused(tmp_path: Path, name: str) -> None:
    findings = run(tmp_path, scores_doc({name: 0.1}))
    assert any(e.startswith("usage-scores:") for e in findings.errors), findings.errors


def test_more_than_2000_scores_is_refused(tmp_path: Path) -> None:
    many = {f"app-{i}": 0.1 for i in range(2001)}
    findings = run(tmp_path, scores_doc(many))
    assert any(e.startswith("usage-scores:") for e in findings.errors), findings.errors


def test_2000_scores_is_accepted(tmp_path: Path) -> None:
    many = {f"app-{i}": 0.1 for i in range(2000)}
    findings = run(tmp_path, scores_doc(many))
    assert not [e for e in findings.errors if e.startswith("usage-scores:")], findings.errors


def test_an_invalid_registry_skips_the_cross_check_instead_of_crashing(tmp_path: Path) -> None:
    # `apps: null` fails the registry schema; the scores cross-check must not
    # then walk it.
    reg, ed, co = write_docs(tmp_path, {"schemaVersion": 1, "apps": None}, base_editorial())
    path = tmp_path / "usage-scores.json"
    path.write_text(json.dumps(scores_doc({"demo-app": 0.1})), encoding="utf-8")
    findings = validate(reg, ed, co, path)
    assert findings.errors, "the invalid registry is still reported"
    assert not [w for w in findings.warnings if w.startswith("usage-scores")]


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_a_non_finite_score_is_refused(tmp_path: Path, token: str) -> None:
    # Python's JSON reader accepts these tokens and JSON Schema's range checks
    # let NaN through; the gate must refuse them before they are signed.
    reg, ed, co = write_docs(tmp_path, base_registry(app("demo-app")), base_editorial())
    path = tmp_path / "usage-scores.json"
    path.write_text(
        '{"schemaVersion": 1, "scores": {"demo-app": %s}}' % token, encoding="utf-8"
    )
    findings = validate(reg, ed, co, path)
    assert any(e.startswith("usage-scores:") for e in findings.errors), findings.errors


@pytest.mark.parametrize("missing", ["schemaVersion", "scores"])
def test_a_missing_required_key_is_refused(tmp_path: Path, missing: str) -> None:
    doc = scores_doc({"demo-app": 0.1})
    del doc[missing]
    findings = run(tmp_path, doc)
    assert any(e.startswith("usage-scores:") for e in findings.errors), findings.errors


@pytest.mark.parametrize("version", [2, 0, "1"])
def test_an_unsupported_schema_version_is_refused(tmp_path: Path, version) -> None:
    findings = run(tmp_path, scores_doc({"demo-app": 0.1}, schemaVersion=version))
    assert any(e.startswith("usage-scores:") for e in findings.errors), findings.errors


def test_counts_are_not_a_field(tmp_path: Path) -> None:
    findings = run(tmp_path, scores_doc({"demo-app": 0.1}, counts={"demo-app": 300}))
    assert any(e.startswith("usage-scores:") for e in findings.errors), findings.errors


def test_a_score_for_an_unlisted_app_warns_but_publishes(tmp_path: Path) -> None:
    findings = run(tmp_path, scores_doc({"demo-app": 0.1, "gone-app": 0.2}))
    assert findings.errors == []
    assert any("gone-app" in w for w in findings.warnings), findings.warnings


def test_the_core_documents_still_validate_alone(tmp_path: Path) -> None:
    reg, ed, co = write_docs(tmp_path, base_registry(app("demo-app")), base_editorial())
    assert validate(reg, ed, co).errors == []


def test_publish_stamps_over_authored_values_and_meets_the_schema() -> None:
    now = datetime(2026, 12, 8, 6, 0, 0, tzinfo=timezone.utc)
    doc = publish.build_usage_scores(
        scores_doc({"demo-app": 0.1}, generatedAt="1999-01-01T00:00:00Z", revision="forged"), now
    )
    assert doc["generatedAt"] == "2026-12-08T06:00:00Z"
    assert doc["revision"].startswith("2026-12-08T06:00:00Z-")
    assert "forged" not in doc["revision"]
    findings = Findings()
    check_schema(doc, SCHEMA, "published usage-scores", findings)
    assert findings.errors == []


@pytest.mark.parametrize("with_scores", [True, False], ids=["with-scores", "without-scores"])
def test_publish_requires_the_document(tmp_path: Path, monkeypatch, with_scores) -> None:
    """A missing file refuses the publish: the upload syncs without deleting, so
    leaving it out would keep serving the previous scores, not withdraw them."""
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    for name in ("official-registry.json", "editorial.json", "category-order.json"):
        (catalog / name).write_text((ROOT / "catalog" / name).read_text(encoding="utf-8"), encoding="utf-8")
    if with_scores:
        (catalog / "usage-scores.json").write_text(json.dumps(scores_doc({"demo-app": 0.1})), encoding="utf-8")
    monkeypatch.setattr(publish, "CATALOG_DIR", catalog)
    # The gate names files relative to the repository root; point it at the
    # scratch tree so a missing file can be named.
    import validate as validate_mod

    monkeypatch.setattr(validate_mod, "ROOT", tmp_path)
    out = tmp_path / "dist"
    findings = publish.publish(out, dry_run=True, key_id=None)
    if not with_scores:
        assert any("usage-scores.json" in e and "missing" in e for e in findings.errors), findings.errors
        assert not (out / "usage-scores.json").exists()
        return
    assert findings.errors == [], findings.errors
    if with_scores:
        published = json.loads((out / "usage-scores.json").read_text(encoding="utf-8"))
        assert published["scores"] == {"demo-app": 0.1}
        assert "generatedAt" in published


def test_the_committed_document_is_valid() -> None:
    path = ROOT / "catalog" / "usage-scores.json"
    assert path.exists(), "publishing requires catalog/usage-scores.json"
    findings = Findings()
    check_schema(json.loads(path.read_text(encoding="utf-8")), SCHEMA, "usage-scores", findings)
    assert findings.errors == []
