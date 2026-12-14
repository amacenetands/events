"""Golden over every harvested time-field phrase: any change in parse output must be reviewed.
Regenerate (after reviewing the diff): see the snippet in the docstring of _regen()."""
import json
from pathlib import Path

import pytest

from src.normalize import all_times, parse_time_text

D = Path(__file__).parent / "fixtures" / "date_phrases"
GOLDEN = json.loads((D / "times_golden.json").read_text())


def _regen():  # pragma: no cover
    rows = [json.loads(line) for line in (D / "corpus.jsonl").open()]
    g = {r["phrase"]: [parse_time_text(r["phrase"], field=True), all_times(r["phrase"], field=True)]
         for r in rows if r["field"] == "time"}
    (D / "times_golden.json").write_text(json.dumps(dict(sorted(g.items())), ensure_ascii=False, indent=0))


def test_golden_covers_corpus():
    phrases = {json.loads(line)["phrase"] for line in (D / "corpus.jsonl").open() if '"field": "time"' in line}
    assert phrases == set(GOLDEN)


@pytest.mark.parametrize("phrase", sorted(GOLDEN))
def test_time_golden(phrase):
    assert [parse_time_text(phrase, field=True), all_times(phrase, field=True)] == GOLDEN[phrase]


def test_unparsed_budget():
    assert sum(v[0] is None for v in GOLDEN.values()) <= 19


@pytest.mark.parametrize("text,want", [
    ("18.30 - 19.15", ["18:30", "19:15"]), ("18.00 — 22.00 GMT", ["18:00", "22:00"]),
    ("23.00 — 05.00", ["23:00", "05:00"]), ("с 14.00 до 17.00", ["14:00", "17:00"]),
    ("с 16 до 18 часов", ["16:00", "18:00"]), ("в 19.00", ["19:00"]), ("начало в 20.00", ["20:00"]),
    ("с 13.00 до полуночи", ["13:00", "00:00"]), ("until 21.00", ["21:00"]), ("1530-1600", ["15:30", "16:00"]),
    ("10.00, 10.30 and 11.00", ["10:00", "10:30", "11:00"]), ("19:30pm", ["19:30"]), ("12 00", ["12:00"]),
    ("4.30 - 8.30pm", ["16:30", "20:30"]),            # shared meridiem still goes through the scanner
])
def test_field_grammar(text, want):
    assert all_times(text, field=True) == want


@pytest.mark.parametrize("text", ["2026", "1999", "12.50.2026", "£12.50", "18.12.2026", "Times vary", "11:0", "All Day"])
def test_field_grammar_rejects(text):
    assert all_times(text, field=True) == []


@pytest.mark.parametrize("text", ["18.30 - 19.15", "1830", "в 19.00", "с 14.00 до 17.00", "Price 12.50 2026"])
def test_non_field_mode_unchanged(text):
    assert parse_time_text(text) is None
