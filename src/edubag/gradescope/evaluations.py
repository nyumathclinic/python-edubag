"""Per-question rubric evaluations from Gradescope's "Export Evaluations".

``/courses/<course>/assignments/<id>/export_evaluations`` (the "Export Evaluations" link on
Review Grades) returns a zip of one folder holding one CSV per question, named by outline
number (``1_Question_16.csv``, ``4.1_a_.csv``). Each CSV has one row per submission::

    Assignment Submission ID, Question Submission ID, First Name, Last Name, SID, Email,
    Sections, Score, Submission Time, <one true/false column per rubric item>, Adjustment,
    Comments, Grader, Tags

followed by a blank row and footer rows ``Point Values``, ``Rubric Numbers`` (e.g. ``1.2``) and
``Scoring Method`` (``positive``/``negative``). The footer rows are not aligned with the header:
their *last* cells line up with the rubric items, and the ``Point Values`` cell just before the
items is the question's maximum.

Parsing keeps only what grading review needs: the student columns (names, SID, email,
sections, submission time) and the text of comments are dropped as the file is read, so
nothing downstream holds them. A comment is reduced to whether there is one and its length.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

EVALUATION_COLUMNS = [
    "assignment_id",
    "number",
    "submission_id",
    "question_submission_id",
    "graded",
    "grader",
    "score",
    "max_points",
    "adjustment",
    "has_comment",
    "comment_length",
    "items_applied",
]
RUBRIC_COLUMNS = ["assignment_id", "number", "rubric_number", "description", "points", "position", "scoring"]
APPLIED_COLUMNS = ["assignment_id", "number", "question_submission_id", "rubric_number"]

_FIXED_BEFORE = (
    "Assignment Submission ID",
    "Question Submission ID",
    "First Name",
    "Last Name",
    "SID",
    "Email",
    "Sections",
    "Score",
    "Submission Time",
)
_FIXED_AFTER = ("Adjustment", "Comments", "Grader", "Tags")
_FOOTERS = ("Point Values", "Rubric Numbers", "Scoring Method")
_NUMBER = re.compile(r"^(\d+(?:\.\d+)*)_")


@dataclass
class Evaluations:
    """Evaluations of one or more questions.

    ``evaluations``: one row per submission per question (``EVALUATION_COLUMNS``); ``graded`` is
    whether a grader has evaluated it. ``rubric``: one row per rubric item. ``applied``: one row
    per rubric item applied to a submission.
    """

    evaluations: pd.DataFrame
    rubric: pd.DataFrame
    applied: pd.DataFrame

    @classmethod
    def concat(cls, items: list[Evaluations]) -> Evaluations:
        def cat(frames: list[pd.DataFrame], columns: list[str]) -> pd.DataFrame:
            frames = [f for f in frames if not f.empty]
            return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=columns)

        return cls(
            cat([e.evaluations for e in items], EVALUATION_COLUMNS),
            cat([e.rubric for e in items], RUBRIC_COLUMNS),
            cat([e.applied for e in items], APPLIED_COLUMNS),
        )


def question_number(filename: str) -> str:
    """Outline number of a question from its CSV's name ("4.1_a_.csv" -> "4.1").

    Raises:
        ValueError: If the name does not start with an outline number.
    """
    match = _NUMBER.match(Path(filename).name)
    if not match:
        raise ValueError(f"Not a question evaluations file name: {filename}")
    return match.group(1)


def _number(value: str) -> float | None:
    try:
        return float(value) if value.strip() != "" else None
    except ValueError:
        return None


def read_evaluations_csv(text: str, assignment_id: str, number: str) -> Evaluations:
    """Parse one question's evaluations CSV.

    Raises:
        ValueError: If the header does not have the expected layout.
    """
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    if not rows:
        raise ValueError(f"Empty evaluations CSV for question {number}")
    header = rows[0]
    missing = [c for c in (*_FIXED_BEFORE[:2], "Score", *_FIXED_AFTER[:3]) if c not in header]
    if missing:
        raise ValueError(f"Evaluations CSV for question {number} lacks columns {missing}: {header[:12]}")
    first_item = max(header.index(c) for c in _FIXED_BEFORE if c in header) + 1
    last_item = header.index("Adjustment")
    item_cols = list(range(first_item, last_item))
    col = {name: header.index(name) for name in header if name in _FIXED_BEFORE + _FIXED_AFTER}

    footers = {r[0]: r for r in rows[1:] if r and r[0] in _FOOTERS}
    n = len(item_cols)
    points_row = footers.get("Point Values", [])
    numbers_row = footers.get("Rubric Numbers", [])
    points = [_number(v) for v in points_row[-n:]] if n and len(points_row) > n else [None] * n
    rubric_numbers = numbers_row[-n:] if n and len(numbers_row) > n else [f"{number}.{i + 1}" for i in range(n)]
    max_points = _number(points_row[-n - 1]) if len(points_row) > n + 1 else None
    scoring_row = footers.get("Scoring Method", [])
    scoring = scoring_row[1] if len(scoring_row) > 1 else None

    aid = str(assignment_id)
    rubric = pd.DataFrame(
        [
            {
                "assignment_id": aid,
                "number": number,
                "rubric_number": rubric_numbers[i],
                "description": header[c],
                "points": points[i],
                "position": i + 1,
                "scoring": scoring,
            }
            for i, c in enumerate(item_cols)
        ],
        columns=RUBRIC_COLUMNS,
    )

    evaluations, applied = [], []
    for row in rows[1:]:
        if not row or not row[0].strip().isdigit():
            continue  # blank separator and footer rows
        cells = {name: row[i].strip() if i < len(row) else "" for name, i in col.items()}
        qsid = cells["Question Submission ID"]
        grader = cells["Grader"]
        items = [
            rubric_numbers[i] for i, c in enumerate(item_cols) if c < len(row) and row[c].strip().lower() == "true"
        ]
        comment = cells["Comments"]
        evaluations.append(
            {
                "assignment_id": aid,
                "number": number,
                "submission_id": cells.get("Assignment Submission ID", ""),
                "question_submission_id": qsid,
                "graded": bool(grader),
                "grader": grader or None,
                "score": _number(cells.get("Score", "")),
                "max_points": max_points,
                "adjustment": _number(cells.get("Adjustment", "")),
                "has_comment": bool(comment),
                "comment_length": len(comment),
                "items_applied": len(items),
            }
        )
        applied += [
            {"assignment_id": aid, "number": number, "question_submission_id": qsid, "rubric_number": r} for r in items
        ]
    return Evaluations(
        pd.DataFrame(evaluations, columns=EVALUATION_COLUMNS),
        rubric,
        pd.DataFrame(applied, columns=APPLIED_COLUMNS),
    )


def read_evaluations_export(path: Path, assignment_id: str) -> Evaluations:
    """Parse an "Export Evaluations" zip (or a folder it was extracted to) of one assignment."""
    path = Path(path)
    if path.is_dir():
        files = [(p.name, p.read_text(encoding="utf-8-sig")) for p in sorted(path.rglob("*.csv"))]
    else:
        with zipfile.ZipFile(path) as zf:
            files = [
                (Path(name).name, zf.read(name).decode("utf-8-sig"))
                for name in sorted(zf.namelist())
                if name.lower().endswith(".csv")
            ]
    return Evaluations.concat(
        [read_evaluations_csv(text, assignment_id, question_number(name)) for name, text in files]
    )
