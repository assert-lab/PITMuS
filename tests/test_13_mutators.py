"""One case per PIT STRONGER mutator (all 13): the engine must rewrite each one.

Descriptions are verbatim PIT 1.x descriptions and the source lines come from the
committed datasets (test-projects/*/PITMuS_dataset/meta-*.csv), lightly shortened.
The switch case needs bytecode, so it reuses the recorded javap output from
test_switch.py.

Run as tests:   python -m pytest tests/test_13_mutators.py -v
Print a table:  python tests/test_13_mutators.py
"""

import pytest

from conftest import is_fallback, mutate_line
from shared import parse_switch_tables, reconstruct_switch_default
from test_switch import SPLIT_LABEL_SRC, _javap_split_label

# (PIT mutator, PIT description, original line, expected mutated line)
LINE_CASES = [
    ("ConditionalsBoundary", "changed conditional boundary",
     "if (consume > slots) {", "if (consume >= slots) {"),
    ("NegateConditionals", "negated conditional",
     "if (a == b) {", "if (a != b) {"),
    ("RemoveConditionals", "removed conditional - replaced comparison check with true",
     "if (consume > slots) {", "if (true) {"),
    ("Math", "Replaced integer modulus with multiplication",
     "final int r = idx % 4;", "final int r = idx * 4;"),
    ("Increments", "Changed increment from 7 to -7",
     "daysToAdd += 7;", "daysToAdd -= 7;"),
    ("InvertNegs", "removed negation",
     "return -x;", "return x;"),
    ("VoidMethodCall", "removed call to com/x/Foo::bar",
     "bar();", "// removed call to bar()"),
    ("EmptyReturns", 'replaced return value with "" for com/x/Foo::name',
     "return accessToString(flags);", 'return "";'),
    ("FalseReturns", "replaced boolean return with false for com/x/Foo::is",
     "return x instanceof ArrayType;", "return false;"),
    ("TrueReturns", "replaced boolean return with true for com/x/Foo::is",
     "return x instanceof ArrayType;", "return true;"),
    ("NullReturns", "replaced return value with null for com/x/Foo::get",
     "return (ObjectType) rt;", "return null;"),
    ("PrimitiveReturns", "replaced long return with 0 for com/x/Foo::size",
     "return entry.getSize();", "return 0;"),
]

# 13th mutator: EXPERIMENTAL_SWITCH. The default body (return 0) moves onto every
# real case, and the old first-case body (return 10) becomes the new default.
SWITCH_EXPECTED = [
    "switch (k) {", "case 1:", "case 2:", "return 0;", "default:", "return 10;", "}",
]


def _switch_mutant():
    regions = parse_switch_tables(_javap_split_label(7, 9, 11))
    result = reconstruct_switch_default(SPLIT_LABEL_SRC, 5, regions)
    assert result is not None
    return [ln.strip() for ln in result[2].split("\n") if ln.strip()]


@pytest.mark.parametrize("name,desc,line,expected", LINE_CASES,
                         ids=[c[0] for c in LINE_CASES])
def test_mutator(name, desc, line, expected):
    out = mutate_line(line, desc)
    assert not is_fallback(out, desc)
    assert out.strip() == expected


def test_mutator_ExperimentalSwitch():
    assert _switch_mutant() == SWITCH_EXPECTED


if __name__ == "__main__":
    rows = [(n, line, mutate_line(line, d).strip()) for n, d, line, _ in LINE_CASES]
    w = max(len(r[0]) for r in rows) + 2
    o = max(len(r[1]) for r in rows) + 2
    for i, (name, orig, mut) in enumerate(rows, 1):
        print(f"{i:>2}. {name:<{w}}{orig:<{o}}->  {mut}")
    orig_sw = [ln.strip() for ln in SPLIT_LABEL_SRC[4:12] if ln.strip()]
    print(f"13. {'ExperimentalSwitch':<{w}}{' '.join(orig_sw):<{o}}")
    print(f"    {'':<{w}}{'':<{o}}->  {' '.join(_switch_mutant())}")
