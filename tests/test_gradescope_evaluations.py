from __future__ import annotations

import zipfile

import pandas as pd
import pytest

from edubag.gradescope.evaluations import (
    question_number,
    read_evaluations_csv,
    read_evaluations_export,
)

# Synthetic, in Gradescope's layout: the footer rows are right-aligned with the rubric items,
# and the Point Values cell before them is the question's maximum.
CSV = "\n".join(
    [
        "Assignment Submission ID,Question Submission ID,First Name,Last Name,SID,Email,Sections,Score,"
        'Submission Time,Correct,"Setup: One error, e.g. a sign",No work,Adjustment,Comments,Grader,Tags',
        '1001,5001,Ann,Aa,N1,a@x.edu,016,4.0,2026-11-01 10:00:00 -0500,true,false,false,,,Grader One,',
        "1002,5002,Bo,Bb,N2,b@x.edu,016,2.5,2026-11-01 10:00:00 -0500,"
        'false,true,false,-0.5,"see p. 2, line 3",Grader Two,',
        "1003,5003,Cy,Cc,N3,c@x.edu,,0.0,2026-11-01 10:00:00 -0500,false,false,false,,,,",
        "",
        "Point Values,,,,,4.0,4.0,3.0,0.0",
        "Rubric Numbers,,,,,,2.1,2.2,2.3",
        "Scoring Method,positive",
    ]
)


def test_question_number():
    assert question_number("4.1_a_.csv") == "4.1"
    assert question_number("folder/1_Question_16.csv") == "1"
    with pytest.raises(ValueError):
        question_number("Question.csv")


def test_read_evaluations_csv():
    ev = read_evaluations_csv(CSV, "900", "2")
    e = ev.evaluations.set_index("question_submission_id")
    assert list(e.index) == ["5001", "5002", "5003"]
    assert e.loc["5001", ["graded", "grader", "score", "max_points", "items_applied"]].tolist() == [
        True, "Grader One", 4.0, 4.0, 1,
    ]  # fmt: skip
    assert e.loc["5002", "adjustment"] == -0.5
    assert e.loc["5002", "has_comment"] and e.loc["5002", "comment_length"] == len("see p. 2, line 3")
    assert not e.loc["5003", "graded"] and pd.isna(e.loc["5003", "grader"])

    # No student identifiers or comment text survive parsing.
    flat = ev.evaluations.astype(str).to_csv()
    for leaked in ("Ann", "a@x.edu", "N1", "016", "see p. 2"):
        assert leaked not in flat

    r = ev.rubric
    assert r["rubric_number"].tolist() == ["2.1", "2.2", "2.3"]
    assert r["points"].tolist() == [4.0, 3.0, 0.0]
    assert r["description"].tolist() == ["Correct", "Setup: One error, e.g. a sign", "No work"]
    assert set(r["scoring"]) == {"positive"}
    assert ev.applied[["question_submission_id", "rubric_number"]].values.tolist() == [
        ["5001", "2.1"],
        ["5002", "2.2"],
    ]


def test_read_evaluations_csv_rejects_other_layouts():
    with pytest.raises(ValueError):
        read_evaluations_csv("Name,Score\nA,1\n", "900", "1")


def test_read_evaluations_export_zip(tmp_path):
    path = tmp_path / "900_evaluations.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Exam_Version_A/", "")
        zf.writestr("Exam_Version_A/2_Question_2.csv", CSV)
        zf.writestr("Exam_Version_A/1.1_a_.csv", CSV)
    ev = read_evaluations_export(path, "900")
    assert sorted(ev.evaluations["number"].unique()) == ["1.1", "2"]
    assert len(ev.rubric) == 6
    assert set(ev.evaluations["assignment_id"]) == {"900"}
