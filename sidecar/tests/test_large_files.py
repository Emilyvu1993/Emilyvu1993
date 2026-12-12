"""Big-document support: progress reporting, bounded live preview, fast failure on scanned documents."""
import json
import os
import tempfile

import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from pdf2md import engine, errors, pdfio, rpc
from pdf2md.errors import ConvertError


def convert(pdf, extraction, progress=None, tpl="{{ markdown }}\n"):
    cfg = {"extraction": extraction, "fields": [], "template": {"record": tpl}, "output": {"mode": "single_file"}}
    return engine.convert(pdf, cfg, os.path.join(tempfile.mkdtemp(), "o.md"), progress=progress)


def check_events(ev, expect_total=None):
    assert ev, "no progress reported"
    dones = [d for d, _ in ev]
    assert dones == sorted(dones) and dones[-1] == ev[-1][1]            # monotonic and finishes at total
    assert len({t for _, t in ev}) == 1                                 # total never changes
    if expect_total:
        assert ev[-1][1] == expect_total


def test_progress_sections_blocks_table_and_block(fx):
    ev = []
    convert(fx["text_report"], {"type": "sections"}, lambda d, t: ev.append((d, t)))
    check_events(ev, expect_total=3)                                    # 3 pages loaded (header reference pages are the same pages)
    ev = []
    convert(fx["text_report"], {"type": "sections", "keep_blocks": True}, lambda d, t: ev.append((d, t)))
    check_events(ev, expect_total=6)                                    # + one step per page for tables / code detection
    ev = []
    convert(fx["table_multi"], {"type": "table"}, lambda d, t: ev.append((d, t)), "{{ Date }}")
    check_events(ev, expect_total=2)
    ev = []
    convert(fx["blocks"], {"type": "block", "start_pattern": r"^Invoice No: (?P<i>INV-\d+)"}, lambda d, t: ev.append((d, t)), "{{ i }}")
    check_events(ev, expect_total=2)
    ev = []
    convert(fx["table_multi"], {"type": "table", "record_mode": "table", "table_strategy": "lines"}, lambda d, t: ev.append((d, t)), "{{ markdown }}")
    check_events(ev, expect_total=2)


def test_progress_is_optional(fx):
    assert convert(fx["text_report"], {"type": "sections"})["record_count"] == 6


# ---------- protocol ----------
def run_rpc(fx_pdf, method="convert", cfg=None, clock=None, monkeypatch=None):
    out = os.path.join(tempfile.mkdtemp(), "o.md")
    cfg = cfg or {"extraction": {"type": "sections"}, "fields": [], "template": {"record": "{{ markdown }}"}}
    emitted = []
    req = {"id": 7, "method": method, "params": {"pdf_path": fx_pdf, "config": cfg, "out_tmp_path": out}}
    return rpc.handle(json.dumps(req), emitted.append), emitted


def test_rpc_streams_progress_before_the_final_response(fx):
    resp, emitted = run_rpc(fx["text_report"])
    assert resp["id"] == 7 and resp["result"]["record_count"] == 6                 # the final answer is returned, not emitted
    assert emitted and all(m.get("id") == 7 and set(m) == {"id", "progress"} for m in emitted)
    assert emitted[-1]["progress"] == {"done": 3, "total": 3}                       # last event always sent


def test_rpc_progress_is_throttled_but_complete(fx, monkeypatch):
    t = [0.0]
    monkeypatch.setattr(rpc.time, "monotonic", lambda: t[0])                        # frozen clock: only first and last get through
    resp, emitted = run_rpc(fx["text_report"], cfg={"extraction": {"type": "sections", "keep_blocks": True}, "fields": [],
                                                      "template": {"record": "{{ markdown }}"}})
    assert resp["result"]["record_count"] == 6
    assert [m["progress"]["done"] for m in emitted] == [1, 6]
    t[0] = 10.0                                                                      # time moves: every step is reported again
    monkeypatch.setattr(rpc, "PROGRESS_INTERVAL", 0.0)
    _, emitted = run_rpc(fx["text_report"])
    assert [m["progress"]["done"] for m in emitted] == [1, 2, 3]


def test_other_methods_and_errors_emit_no_progress(fx):
    for method in ("ping", "inspect"):
        out = []
        r = rpc.handle(json.dumps({"id": 1, "method": method, "params": {"pdf_path": fx["text_report"]}}), out.append)
        assert "result" in r and out == []
    out = []
    r = rpc.handle(json.dumps({"id": 2, "method": "convert", "params": {"pdf_path": fx["scanned"], "config": {
        "extraction": {"type": "sections"}, "fields": [], "template": {"record": "x"}}, "out_tmp_path": "/tmp/x"}}), out.append)
    assert r["error"]["code"] == "NO_TEXT_LAYER" and out == []                       # failed before any page was processed


# ---------- bounded live preview ----------
def test_outline_scans_only_the_first_pages(fx):
    full = engine.outline(fx["text_report"], {"heading_mode": "font"})
    assert (full["pages_scanned"], full["page_count"], full["total"]) == (3, 3, 6)
    part = engine.outline(fx["text_report"], {"heading_mode": "font"}, max_pages=1)
    assert (part["pages_scanned"], part["page_count"]) == (1, 3)
    assert {h["page"] for h in part["headings"]} == {1} and part["total"] == 3
    r = rpc.handle(json.dumps({"id": 1, "method": "outline", "params": {"pdf_path": fx["text_report"], "rule": {}, "max_pages": 2}}))
    assert r["result"]["pages_scanned"] == 2


# ---------- scanned documents fail fast ----------
def _pdf(path, n_blank, text_page=None):
    c = canvas.Canvas(str(path), pagesize=A4)
    for i in range(n_blank + 1):
        if text_page is not None and i == text_page:
            c.drawString(50, 780, "Heading text on this page")
        else:
            c.rect(50, 50, 100, 100, fill=1)                 # an "image" only: no text layer
        c.showPage()
    c.save()
    return str(path)


def test_scan_cap_fails_fast_on_a_big_scanned_document(tmp_path):
    pdf = _pdf(tmp_path / "scan.pdf", pdfio.SCAN_PAGES + 5, text_page=pdfio.SCAN_PAGES + 3)   # text only after the scan window
    with pytest.raises(ConvertError) as ei:
        engine.outline(pdf, {})
    assert ei.value.code == errors.NO_TEXT_LAYER
    assert ei.value.detail["pages_checked"] == list(range(1, pdfio.SCAN_PAGES + 1))           # it looked at 30 pages, not at all of them


def test_text_inside_the_scan_window_is_accepted(tmp_path):
    pdf = _pdf(tmp_path / "ok.pdf", pdfio.SCAN_PAGES - 1, text_page=pdfio.SCAN_PAGES - 1)
    with __import__("pdf2md.pdfio", fromlist=["open_pdf"]).open_pdf(pdf) as d:
        pdfio.ensure_text_layer(d, list(range(len(d.pages))))                                 # must not raise


def test_progress_helper():
    ev = []
    p = pdfio.Progress(lambda d, t: ev.append((d, t)), 3)
    p.step(); p.step(2); p.step()                                                            # never beyond total
    assert ev == [(1, 3), (3, 3), (3, 3)]
    pdfio.Progress(None, 0).step()                                                           # no callback, total clamped: no error
