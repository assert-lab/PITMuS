"""The 16 PIT mutators outside the STRONGER group, which PITMuS does not support.

Each case is the example from https://pitest.org/quickstart/mutators/ (or a minimal
one where the page gives none), with the description string PIT writes for it,
copied verbatim from the PIT source (tag pitest-parent-1.6.8; several of these
mutators are no longer bundled with PIT 1.22.0).

The cases are expected failures (strict xfail): they record the source-level mutant
PITMuS *should* produce. When one is implemented its test XPASSes and fails the run,
which is the signal to drop the xfail mark and move the case to test_13_mutators.py.

AOR is the exception: it reuses Math's description strings, so the Math handler
already reconstructs it, and its cases are ordinary passing tests.

Run as tests:   python -m pytest tests/test_unsupported_mutators.py -v
Print a table:  python tests/test_unsupported_mutators.py
"""

import pytest

from conftest import is_fallback, mutate_line

# (PIT mutator, PIT description, original line, expected mutated line, example source)
UNSUPPORTED = [
    ("RETURN_VALS",
     "mutated return of Object value for com/x/Foo::foo to "
     "( if (x != null) null else throw new RuntimeException )",
     "return new Object();", "new Object(); return null;", "website"),
    ("INLINE_CONSTS", "Substituted 42 with 43",
     "int i = 42;", "int i = 43;", "website"),
    ("CONSTRUCTOR_CALLS", "removed call to java/lang/Object::<init>",
     "Object o = new Object();", "Object o = null;", "website"),
    ("NON_VOID_METHOD_CALLS", "removed call to com/x/Foo::someNonVoidMethod",
     "int i = someNonVoidMethod();", "int i = 0;", "website"),
    ("REMOVE_INCREMENTS", "Removed increment 1",
     "i++;", ";", "minimal"),
    ("EXPERIMENTAL_ARGUMENT_PROPAGATION", "replaced call to com/x/Foo::bar with argument",
     "int x = bar(y);", "int x = y;", "minimal"),
    ("EXPERIMENTAL_BIG_INTEGER", "Replaced BigInteger#add with BigInteger#subtract.",
     "BigInteger c = a.add(b);", "BigInteger c = a.subtract(b);", "minimal"),
    ("EXPERIMENTAL_MEMBER_VARIABLE", "Removed assignment to member variable x",
     "private final int x = 5;", "private final int x = 0;", "website"),
    ("EXPERIMENTAL_NAKED_RECEIVER", "replaced call to java/lang/String::trim with receiver",
     "String t = s.trim();", "String t = s;", "minimal"),
    ("ABS", "Negated float local variable number 1",
     "return i;", "return -i;", "website"),
    ("AOD", "Replaced integer operation with first member",
     "int a = b + c;", "int a = b;", "website"),
    ("CRCR", "Substituted 5 with 1",
     "int a = 5;", "int a = 1;", "website table"),
    ("OBBN", "Replaced integer and with or",
     "int x = a & b;", "int x = a | b;", "website"),
    ("ROR", "Less than to less or equal",
     "if (a < b) {", "if (a <= b) {", "website table"),
    ("UOI", "Incremented (a++) integer local variable number 1",
     "return a;", "return a++;", "website table"),
]

# AOR_1..AOR_4 for `+`, per the table on the website.
AOR = [
    ("AOR_1", "Replaced integer addition with subtraction", "int c = a + b;", "int c = a - b;"),
    ("AOR_2", "Replaced integer addition with multiplication", "int c = a + b;", "int c = a * b;"),
    ("AOR_3", "Replaced integer addition with division", "int c = a + b;", "int c = a / b;"),
    ("AOR_4", "Replaced integer addition with modulus", "int c = a + b;", "int c = a % b;"),
]


@pytest.mark.xfail(strict=True, reason="mutator not supported by PITMuS")
@pytest.mark.parametrize("name,desc,line,expected,_src", UNSUPPORTED,
                         ids=[c[0] for c in UNSUPPORTED])
def test_unsupported_mutator(name, desc, line, expected, _src):
    out = mutate_line(line, desc)
    assert not is_fallback(out, desc)
    assert out.strip() == expected


@pytest.mark.parametrize("name,desc,line,expected", AOR, ids=[c[0] for c in AOR])
def test_aor_is_handled_by_math(name, desc, line, expected):
    out = mutate_line(line, desc)
    assert not is_fallback(out, desc)
    assert out.strip() == expected


if __name__ == "__main__":
    rows = [(n, line, exp, mutate_line(line, d).strip()) for n, d, line, exp, _ in UNSUPPORTED]
    rows += [(n, line, exp, mutate_line(line, d).strip()) for n, d, line, exp in AOR]
    w = max(len(r[0]) for r in rows) + 2
    o = max(len(r[1]) for r in rows) + 2
    e = max(len(r[2]) for r in rows) + 2
    print(f"    {'PIT mutator':<{w}}{'original':<{o}}{'expected (PIT)':<{e}}PITMuS output")
    for i, (name, orig, exp, got) in enumerate(rows, 1):
        mark = "OK  " if got == exp else "MISS"
        print(f"{i:>2}. {name:<{w}}{orig:<{o}}{exp:<{e}}{mark} {got}")
