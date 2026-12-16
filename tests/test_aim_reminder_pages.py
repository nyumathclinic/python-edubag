"""Exam Dates and Overview pages, and the one-login snapshot (synthetic fixtures)."""

import datetime as dt
from pathlib import Path

from typer.testing import CliRunner

from edubag.aim import app, portal
from edubag.aim.client import AimClient

FIXTURES = Path(__file__).parent / "fixtures" / "aim"


def test_parse_exam_dates():
    rows = portal.parse_exam_dates((FIXTURES / "dates.html").read_text())
    assert len(rows) == 6
    first = rows[0]
    assert (first.crn, first.course, first.section, first.type) == ("20001", "122", "001", "Exam")
    assert first.exam_date == dt.date(2027, 2, 24)
    assert (first.length, first.scheduled) == ("75", 3)
    assert {r.type for r in rows} == {"Exam", "Quiz", "Pop Quiz", "Final", "Midterm"}
    assert rows[0].to_json()["exam_date"] == "2027-02-24"
    assert portal.parse_record_count((FIXTURES / "dates.html").read_text()) == 6


def test_parse_accommodations():
    rows = portal.parse_accommodations((FIXTURES / "overview.html").read_text())
    assert len(rows) == 7
    a = rows[0]
    assert (a.crn, a.course, a.section, a.netid, a.status) == ("20001", "122", "001", "aa1001", "Emailed")
    assert a.alternative_testing and a.active
    assert not rows[2].active  # Cancelled
    assert not rows[3].alternative_testing
    assert rows[0].to_json()["netid"] == "aa1001"


def test_snapshot_one_read_only_session(monkeypatch):
    client = AimClient(auth_state_path=Path("/nonexistent"))
    pages = {
        "overview": (FIXTURES / "overview.html").read_text(),
        "exams": (FIXTURES / "upcoming.html").read_text(),
    }
    calls = []

    def session(work, headless, username, password, term, open_page=None, read_only=False):
        calls.append((open_page.__name__, read_only))
        return work(object(), (FIXTURES / "dates.html").read_text())

    monkeypatch.setattr(client, "_session", session)
    monkeypatch.setattr(client, "_open_overview", lambda page: pages["overview"])
    monkeypatch.setattr(client, "_open_exams", lambda page: pages["exams"])
    snap = client.snapshot()
    assert calls == [("_open_dates", True)]
    assert (len(snap.exam_dates), len(snap.accommodations), len(snap.upcoming)) == (6, 7, 9)


def test_list_accommodations_cli_prints_counts_not_names(monkeypatch):
    rows = portal.parse_accommodations((FIXTURES / "overview.html").read_text())
    monkeypatch.setattr(AimClient, "list_accommodations", lambda self, **kw: rows)
    result = CliRunner().invoke(app, ["client", "list-accommodations"])
    assert result.exit_code == 0
    assert "Cancelled" in result.output
    assert not any(r.name in result.output for r in rows)
