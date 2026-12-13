"""Which occurrence on a line did PIT mutate?

A reported line can hold several expressions matching the same mutation
description -- `(a + 1) * (b + a)` has two additions. PIT's `<index>` is what
distinguishes them, and these tests pin down how PITMuS reads it.

`<index>` is an ASM instruction-list ordinal. That list contains bookkeeping
nodes (labels, line-number markers) that `javap` never prints, so the index is
NOT the byte offset `javap` shows, and the two must never be compared. The
numbers below are what PIT 1.22 actually emits for the source in CALC_JAVA:

    source      (a + 1) * (b + a)
    javap       iadd@2      iadd@5        <- byte offsets
    PIT index   5           8             <- ASM ordinals

Comparing those number spaces resolves index 5 to the *second* `+`, which is
wrong. Ranking PIT's own indexes resolves it to the first, which is right.
Both front-ends must agree on that answer.
"""

import sys

import pytest

from conftest import TOOL_DIR

sys.path.insert(0, str(TOOL_DIR))

import gen_dataset  # noqa: E402
import inject  # noqa: E402


CALC_JAVA = """package com.example;

public class Calc {
    public int sum(int a, int b) {
        int r = (a + 1) * (b + a);
        return r;
    }
}
"""

ADD = "Replaced integer addition with subtraction"

# Deliberately listed highest-index-first: both front-ends must sort by index
# before counting, so a report that lists mutations out of order still
# resolves each one to the right occurrence.
CALC_MUTATIONS = [
    {
        "sourceFile": "Calc.java", "mutatedClass": "com.example.Calc",
        "mutatedMethod": "sum", "methodDescription": "(II)I", "lineNumber": 5,
        "mutator": "org.pitest.mutationtest.engine.gregor.mutators.MathMutator",
        "description": ADD, "indexes": [8], "blocks": [0],
    },
    {
        "sourceFile": "Calc.java", "mutatedClass": "com.example.Calc",
        "mutatedMethod": "sum", "methodDescription": "(II)I", "lineNumber": 5,
        "mutator": "org.pitest.mutationtest.engine.gregor.mutators.MathMutator",
        "description": ADD, "indexes": [5], "blocks": [0],
    },
]


@pytest.fixture
def calc_project(fake_project):
    return fake_project(CALC_JAVA, CALC_MUTATIONS, class_name="Calc")


def test_lower_pit_index_resolves_to_the_earlier_source_occurrence(calc_project):
    """PIT index 5 is the first `+`; 8 is the second. 5 is also javap's offset
    for the second `+`, so reading it as an offset would swap these two."""
    rows = list(gen_dataset.iter_mutations(str(calc_project)))
    assert len(rows) == 2
    assert rows[0]["mutated_line"] == "int r = (a - 1) * (b + a);"
    assert rows[1]["mutated_line"] == "int r = (a + 1) * (b - a);"


def test_both_front_ends_resolve_the_same_occurrence(calc_project):
    """Figure 2's "shared occurrence resolution" has to hold in the code too."""
    meta = list(gen_dataset.iter_mutations(str(calc_project)))
    mutants = list(inject.iter_mutations(str(calc_project)))
    assert len(meta) == len(mutants) == 2
    for row, mutant in zip(meta, mutants):
        assert mutant["raw_mutated_line"].strip() == row["mutated_line"]
        assert mutant["stmt_start"] == row["stmt_start_line"]
        assert mutant["description"] == row["description"]


@pytest.mark.parametrize(
    "name", ["_parse_javap", "load_class_bytecode", "resolve_occ_from_bytecode"]
)
def test_inject_has_no_javap_byte_offset_resolver(name):
    """These were removed on purpose.

    The resolver compared PIT's `<index>` against javap's byte offsets. It never
    ran as shipped -- it parsed `descriptor:` lines that only `javap -v` emits --
    so it never corrupted a dataset, but anyone "fixing" the missing flag would
    have turned a dead branch into a silently wrong one. Occurrence resolution
    now goes through the positional counter in both front-ends.
    """
    assert not hasattr(inject, name)
