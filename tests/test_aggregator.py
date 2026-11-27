"""Tests for EngagementAggregator.compute_columns."""

import pandas as pd
import pytest

from edubag.aggregator import EngagementAggregator


class _Source:
    def __init__(self, data: pd.DataFrame):
        self.data = data


def _aggregator(config):
    # The gradebook export carries last upload's value of each output column.
    gradebook = pd.DataFrame(
        {
            "Username": ["a", "b"],
            "Visits": [3.0, 5.0],
            "Raw Score Points Grade <Numeric MaxPoints:100>": [10.0, 50.0],
        }
    )
    agg = EngagementAggregator(config=config)
    agg.add_source("gradebook", _Source(gradebook))
    return agg


def test_formula_uses_freshly_computed_column_over_source_column():
    config = {
        "Raw Score Points Grade": {"formula": "`Visits` * 10"},
        "Adjusted Score": {"formula": "`Raw Score Points Grade` + 1"},
    }
    df = _aggregator(config).compute_columns()
    assert df["Raw Score Points Grade"].tolist() == [30.0, 50.0]
    assert df["Adjusted Score"].tolist() == [31.0, 51.0]


def test_source_column_still_used_when_not_computed():
    config = {"Copy": {"formula": "`Raw Score Points Grade` * 1"}}
    df = _aggregator(config).compute_columns()
    assert df["Copy"].tolist() == [10.0, 50.0]


def test_column_computed_later_does_not_shadow_earlier_reference():
    config = {
        "Copy": {"formula": "`Raw Score Points Grade` * 1"},
        "Raw Score Points Grade": {"formula": "`Visits` * 10"},
    }
    df = _aggregator(config).compute_columns()
    assert df["Copy"].tolist() == [10.0, 50.0]
