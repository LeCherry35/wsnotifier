"""Offline tests for the chapter store's pure half.

`parse` needs no database. `replace` does, and is exercised by the database
tests alongside the other store modules. `watch_url` moved to render.py, which
is where the chapter line is built.
"""

from __future__ import annotations

import pytest

from wsnotifier import timecodes


def _segment(offset, label="Women's Surf Final", kind="round", **extra):
    return {"offset_seconds": offset, "label": label, "kind": kind, **extra}


def test_segments_come_back_sorted():
    """The skill is asked for ascending order and not trusted to have obeyed."""
    found = timecodes.parse([_segment(14_340), _segment(11_208)])

    assert [segment.offset_seconds for segment in found] == [11_208, 14_340]


def test_a_repeated_offset_is_dropped_rather_than_written():
    """The unique index would reject it mid-write; this is the earlier answer."""
    found = timecodes.parse([_segment(11_208, "First"), _segment(11_208, "Second")])

    assert [segment.label for segment in found] == ["First"]


@pytest.mark.parametrize(
    "entry",
    [
        "not an object",
        {"label": "no offset", "kind": "round"},
        {"offset_seconds": "half past", "label": "x", "kind": "round"},
        _segment(-1),
        _segment(10, label="   "),
        _segment(10, kind="interlude"),
        _segment(10, kind=""),
    ],
)
def test_an_entry_the_table_would_refuse_never_reaches_it(entry):
    assert timecodes.parse([entry]) == []


def test_a_rider_is_kept_and_a_blank_one_is_not():
    kept, blank = timecodes.parse(
        [_segment(10, rider="Abiko Rena"), _segment(20, rider="  ")]
    )

    assert kept.rider == "Abiko Rena"
    assert blank.rider is None


def test_no_segments_at_all_is_a_valid_answer():
    """A transcript with no discernible structure. A good run, not a failure."""
    assert timecodes.parse([]) == []


class _Row:
    """A stored chapter, as far as `for_comment` is concerned."""

    def __init__(self, kind, label):
        self.kind = kind
        self.label = label


def test_the_channel_gets_the_categories_and_not_the_riders():
    """The whole of the filter: a hundred runs are detail, not a chapter list."""
    kept = timecodes.for_comment(
        [
            _Row("division", "Open Man"),
            _Row("round", "Kurylko Arsenii"),
            _Row("other", "Break"),
            _Row("ceremony", "Awards"),
        ]
    )

    assert [row.label for row in kept] == ["Open Man", "Break", "Awards"]


def test_a_broadcast_of_nothing_but_runs_has_nothing_to_comment():
    assert timecodes.for_comment([_Row("round", "one run")]) == []
