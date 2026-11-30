"""Focused end-to-end tests for app/review.py endpoints using an isolated temporary DB."""
from pathlib import Path
import sqlite3
import sys
from unittest.mock import Mock
import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app import db, pictures, review


def _seed_review_db(tmp_path, monkeypatch):
    db_path = tmp_path / "review.db"
    pics_dir = tmp_path / "pics"
    sugs_dir = tmp_path / "sugs"
    pics_dir.mkdir()
    sugs_dir.mkdir()

    monkeypatch.setattr(review, "DB_PATH", str(db_path))
    monkeypatch.setattr(pictures, "IMAGES_DIR", str(pics_dir))
    monkeypatch.setattr(pictures, "SUGGESTIONS_DIR", sugs_dir)

    db.init_db(str(db_path))
    with db.connect(str(db_path)) as conn:
        now = "2026-11-23T00:00:00Z"
        conn.execute(
            """INSERT INTO plugins (id, name, normalized_name, vendor, vendor_source, format, host_path, status, plugin_type, scanned_at)
               VALUES
               (1, 'NoVendorEQ', 'novendoreq', NULL, NULL, 'VST3', 'C:\\VST3\\NoVendorEQ.vst3', 'ok', 'effect', ?),
               (2, 'InferredComp', 'inferredcomp', 'Acme', 'inferred', 'VST3', 'C:\\VST3\\InferredComp.vst3', 'ok', NULL, ?),
               (3, 'CompleteSynth', 'completesynth', 'KnownCo', 'manual', 'CLAP', 'C:\\CLAP\\CompleteSynth.clap', 'ok', 'synth', ?)""",
            (now, now, now),
        )
        conn.execute(
            """INSERT INTO enrichment_suggestions
               (plugin_id, vendor, vendor_url, vendor_status, plugin_type, store_url, categories, links_checked, sources, notes, confidence, created_at)
               VALUES
               (1, 'NewVendor', 'https://newvendor.example', 'active', NULL, 'https://store.example/eq', 'eq', 1, 'web', 'found', 'high', ?),
               (2, 'Acme Confirmed', NULL, NULL, 'effect', NULL, '', 0, 'web', 'ok', 'medium', ?)""",
            (now, now),
        )
        conn.execute("INSERT OR IGNORE INTO plugin_types (name) VALUES ('effect'), ('synth')")
        conn.execute(
            """INSERT INTO vendor_suggestions (vendor, url, status, status_note, kvr_url, equipboard_url, sources, notes, created_at)
               VALUES ('NewVendor', 'https://newvendor.example', 'active', '', NULL, NULL, '["web"]', 'verified', ?)""",
            (now,),
        )
        # Candidate picture file + suggestion row for plugin 1
        cand_file = sugs_dir / "cand1.png"
        cand_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        conn.execute(
            """INSERT INTO picture_suggestions (id, plugin_id, n, file, origin, image_url, tier, note, created_at)
               VALUES (10, 1, 1, 'cand1.png', 'web', 'https://img.example/1.png', 'verified', 'official', ?)""",
            (now,),
        )
        conn.commit()
    return db_path, pics_dir, sugs_dir


def test_review_lists_summary_vendor_sites_and_candidates(tmp_path, monkeypatch):
    _seed_review_db(tmp_path, monkeypatch)
    monkeypatch.setattr(review.plugin_host, "_shell_names_cache", lambda: {})
    monkeypatch.setattr(review.plugin_host, "host_issue", lambda r, q, n: None)

    with pytest.raises(HTTPException) as exc:
        review.review_list("invalid_kind")
    assert exc.value.status_code == 400

    # Summary counts across every review tab
    summary = review.review_summary()
    assert summary["vendor"]["total"] == 1 and summary["vendor"]["pending"] == 1
    assert summary["inferred_vendor"]["total"] == 1 and summary["inferred_vendor"]["pending"] == 1
    assert summary["type"]["total"] == 1 and summary["type"]["pending"] == 1
    assert summary["picture"]["pending"] == 1
    assert summary["vendor_sites"]["pending"] == 1

    # List endpoints for text kinds and picture kind
    vlist = review.review_list("vendor")
    assert len(vlist) == 1 and vlist[0]["suggestion"] == "NewVendor"
    plist = review.review_list("picture")
    assert any(p["id"] == 1 and p["suggestion"] for p in plist)

    # Vendor sites review
    vs = review.review_vendor_sites()
    assert len(vs["pending"]) == 1 and vs["pending"][0]["vendor"] == "NewVendor"

    # Picture index, candidates, and candidate image route
    assert review.picture_index() == {}
    cand = review.picture_candidates(1)
    assert cand["id"] == 1 and len(cand["suggestion"]) == 1
    with pytest.raises(HTTPException) as exc:
        review.picture_candidates(999)
    assert exc.value.status_code == 404

    with pytest.raises(HTTPException) as exc:
        review.picture_suggestion_image(10, variant="bad_variant")
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        review.picture_suggestion_image(999)
    assert exc.value.status_code == 404
    resp = review.picture_suggestion_image(10)
    assert resp.media_type == "image/png"


def test_review_apply_discard_confirm_and_picture_apply(tmp_path, monkeypatch):
    db_path, _pics_dir, _sugs_dir = _seed_review_db(tmp_path, monkeypatch)

    # Confirm inferred vendor without AI
    conf = review.review_confirm_inferred(review.ReviewIds(ids=[2]))
    assert conf == {"ok": True, "confirmed": 1}

    # Apply type suggestion for plugin 2
    applied_type = review.review_apply("type", review.ReviewIds(ids=[2]))
    assert applied_type == {"ok": True, "applied": 1}

    # Discard links suggestion for plugin 1 (plugin itself untouched)
    disc_links = review.review_discard("links", review.ReviewIds(ids=[1]))
    assert disc_links == {"ok": True, "discarded": 1}

    # Apply vendor suggestion for plugin 1 (also creates vendor reference)
    applied_vendor = review.review_apply("vendor", review.ReviewIds(ids=[1]))
    assert applied_vendor == {"ok": True, "applied": 1}

    # Picture apply with invalid choice skips; valid choice delegates to pictures.apply_suggestion
    bad_choice = review.review_apply("picture", review.ReviewIds(ids=[1], choices={1: 999}))
    assert bad_choice["applied"] == 0 and len(bad_choice["skipped"]) == 1

    monkeypatch.setattr(pictures, "apply_suggestion", Mock(side_effect=ValueError("already exists")))
    err_pic = review.review_apply("picture", review.ReviewIds(ids=[1]))
    assert err_pic["applied"] == 0 and "already exists" in err_pic["skipped"][0]["reason"]

    monkeypatch.setattr(pictures, "apply_suggestion", Mock())
    ok_pic = review.review_apply("picture", review.ReviewIds(ids=[1], choices={1: 10}))
    assert ok_pic == {"ok": True, "applied": 1, "skipped": []}

    # Discard picture suggestions
    disc_pic = review.review_discard("picture", review.ReviewIds(ids=[1]))
    assert disc_pic == {"ok": True, "discarded": 1}

    # Verify DB state after apply + discard
    with db.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        p1 = conn.execute("SELECT vendor FROM plugins WHERE id=1").fetchone()
        p2 = conn.execute("SELECT vendor_source, plugin_type FROM plugins WHERE id=2").fetchone()
        assert p1["vendor"] == "NewVendor"
        assert p2["vendor_source"] == "manual" and p2["plugin_type"] == "effect"
