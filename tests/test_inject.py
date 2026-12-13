"""Unit tests for the inject.py CLI.

inject.py is the second front-end over `shared/mutate.py`. It adds two things the
dataset front-end does not have, and those are what is tested here:

  * CLI target selection (`matches`, `parse_line_target`, `file_target_to_rel`)
  * .java emission (`inject_at`, `write_mutant`, `main`)

Occurrence resolution is NOT one of them: inject.py uses the same positional
counter as gen_dataset.py, and `test_occurrence_resolution.py` pins the two
front-ends to the same answer.
"""

import sys

import pytest

from conftest import SIMPLE_JAVA, TOOL_DIR, simple_mutations

sys.path.insert(0, str(TOOL_DIR))

import inject  # noqa: E402


# -------------------------------------------------------------------- inject_at

def test_inject_at_preserves_the_original_indentation():
    lines = ["class A {", "        return a + b;", "}"]
    out = inject.inject_at(lines, 2, 2, "return a - b;")
    assert out == "class A {\n        return a - b;\n}\n"


def test_inject_at_collapses_a_multi_line_statement():
    lines = ["class A {", "    return a", "        + b;", "}"]
    out = inject.inject_at(lines, 2, 3, "return a - b;")
    assert out == "class A {\n    return a - b;\n}\n"


def test_inject_at_keeps_later_lines_of_a_multi_line_replacement():
    lines = ["class A {", "    int x = 1;", "}"]
    out = inject.inject_at(lines, 2, 2, "int x = 1;\n    int y = 2;")
    assert out.splitlines() == ["class A {", "    int x = 1;", "    int y = 2;", "}"]


@pytest.mark.parametrize("start, end", [(0, 1), (1, 99), (99, 99), (3, 2)])
def test_inject_at_returns_source_unchanged_for_out_of_range_spans(start, end):
    lines = ["a", "b"]
    assert inject.inject_at(lines, start, end, "zzz") == "a\nb\n"


# ---------------------------------------------------------------- validate_syntax

def test_validate_syntax_accepts_real_java():
    assert inject.validate_syntax(SIMPLE_JAVA)


def test_validate_syntax_rejects_an_unterminated_literal():
    assert not inject.validate_syntax('class A { String s = "unterminated; }')


# ----------------------------------------------------------------- CLI targeting

def test_parse_line_target_splits_class_method_and_line():
    assert inject.parse_line_target("org.joda.time.DateTime.plus:614") == (
        "org.joda.time.DateTime", "plus", 614,
    )


@pytest.mark.parametrize("bad", ["no_colon", "NoDots:12"])
def test_parse_line_target_rejects_malformed_targets(bad):
    with pytest.raises(ValueError):
        inject.parse_line_target(bad)


def test_file_target_to_rel_accepts_both_fqn_and_filename():
    assert inject.file_target_to_rel("com.example.Foo") == "com/example/Foo.java"
    assert inject.file_target_to_rel("Foo.java") == "Foo.java"


INFO = {
    "index_no": 7,
    "mutated_class": "com.example.Foo",
    "mutated_method": "add",
    "line_number": 6,
    "source_file": "com/example/Foo.java",
}


def test_matches_without_a_mode_accepts_everything():
    assert inject.matches(INFO, None, None)


@pytest.mark.parametrize(
    "mode, target, expected",
    [
        ("id", "7", True),
        ("id", "8", False),
        ("line", "com.example.Foo.add:6", True),
        ("line", "com.example.Foo.add:9", False),
        ("line", "com.example.Bar.add:6", False),
        ("file", "com.example.Foo", True),
        ("file", "Foo.java", True),
        ("file", "com.example.Other", False),
    ],
)
def test_matches_selects_by_mode(mode, target, expected):
    assert inject.matches(INFO, mode, target) is expected


def test_matches_rejects_an_unknown_mode():
    with pytest.raises(ValueError):
        inject.matches(INFO, "bogus", "x")


# ------------------------------------------------------------------ write_mutant

def test_write_mutant_names_the_file_by_index_and_line(tmp_path):
    info = dict(
        INFO,
        source_lines=SIMPLE_JAVA.split("\n"),
        stmt_start=6,
        stmt_end=6,
        raw_mutated_line="return a - b;",
    )
    assert inject.write_mutant(str(tmp_path), info) is True

    out = tmp_path / "Foo_id7_line6.java"
    assert out.exists(), [p.name for p in tmp_path.iterdir()]
    assert "return a - b;" in out.read_text(encoding="utf-8")


def test_write_mutant_reports_a_mutant_that_will_not_tokenize(tmp_path):
    info = dict(
        INFO,
        source_lines=SIMPLE_JAVA.split("\n"),
        stmt_start=6,
        stmt_end=6,
        raw_mutated_line='return "unterminated;',
    )
    assert inject.write_mutant(str(tmp_path), info) is False


# ------------------------------------------------------------------------- main

def run_main(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["inject.py"] + argv)
    with pytest.raises(SystemExit) as exc:
        inject.main()
    return exc.value.code


def test_main_writes_one_file_per_mutation(fake_project, monkeypatch, capsys):
    proj = fake_project(SIMPLE_JAVA, simple_mutations())
    monkeypatch.setattr(sys, "argv", ["inject.py", str(proj)])
    inject.main()

    written = sorted(p.name for p in (proj / "injected_mutants").iterdir())
    assert len(written) == 2, written
    assert all(n.endswith(".java") for n in written)
    assert "Wrote 2 mutants" in capsys.readouterr().out


def test_main_id_mode_writes_exactly_one_mutant(fake_project, monkeypatch):
    proj = fake_project(SIMPLE_JAVA, simple_mutations())
    monkeypatch.setattr(sys, "argv", ["inject.py", str(proj), "id", "1"])
    inject.main()
    assert len(list((proj / "injected_mutants").iterdir())) == 1


def test_main_file_mode_selects_by_source_file(fake_project, monkeypatch):
    proj = fake_project(SIMPLE_JAVA, simple_mutations())
    monkeypatch.setattr(sys, "argv", ["inject.py", str(proj), "file", "com.example.Foo"])
    inject.main()
    assert len(list((proj / "injected_mutants").iterdir())) == 2


def test_main_skips_mutations_it_cannot_reconstruct(fake_project, monkeypatch, capsys):
    """Unreconstructible mutations must be dropped, never written out with the
    ' // MUTATED: ' fallback marker still in the emitted .java file."""
    muts = simple_mutations()
    muts[0]["lineNumber"] = 9999                                    # out of range
    muts[1]["description"] = "Replaced integer addition with subtraction"  # no '+' on line
    proj = fake_project(SIMPLE_JAVA, muts)
    assert run_main(monkeypatch, [str(proj)]) == 1
    assert "No mutations matched" in capsys.readouterr().out


def test_main_finds_sources_under_generated_sources(fake_project, monkeypatch):
    import shutil

    proj = fake_project(SIMPLE_JAVA, simple_mutations())
    src = proj / "src" / "main" / "java" / "com" / "example" / "Foo.java"
    generated = proj / "target" / "generated-sources" / "jjtree" / "com" / "example"
    generated.mkdir(parents=True)
    shutil.move(str(src), str(generated / "Foo.java"))

    monkeypatch.setattr(sys, "argv", ["inject.py", str(proj)])
    inject.main()
    assert len(list((proj / "injected_mutants").iterdir())) == 2


def test_main_exits_when_nothing_matches(fake_project, monkeypatch, capsys):
    proj = fake_project(SIMPLE_JAVA, simple_mutations())
    assert run_main(monkeypatch, [str(proj), "id", "999"]) == 1
    assert "No mutations matched" in capsys.readouterr().out


def test_main_exits_on_a_malformed_line_target(fake_project, monkeypatch, capsys):
    proj = fake_project(SIMPLE_JAVA, simple_mutations())
    assert run_main(monkeypatch, [str(proj), "line", "garbage"]) == 1
    assert "Error" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv_tail, expected_output",
    [
        ([], "Usage"),
        (["/definitely/not/a/dir"], "is not a directory"),
    ],
)
def test_main_rejects_bad_invocations(monkeypatch, capsys, argv_tail, expected_output):
    assert run_main(monkeypatch, argv_tail) == 1
    assert expected_output in capsys.readouterr().out


def test_main_rejects_an_unknown_mode(fake_project, monkeypatch, capsys):
    proj = fake_project(SIMPLE_JAVA, simple_mutations())
    assert run_main(monkeypatch, [str(proj), "bogus", "x"]) == 1
    assert "unknown mode" in capsys.readouterr().out


def test_main_requires_a_target_for_every_mode(fake_project, monkeypatch, capsys):
    proj = fake_project(SIMPLE_JAVA, simple_mutations())
    assert run_main(monkeypatch, [str(proj), "id"]) == 1
    assert "requires a target" in capsys.readouterr().out


def test_main_reports_a_missing_pit_report(tmp_path, monkeypatch, capsys):
    assert run_main(monkeypatch, [str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "mutations.xml" in out and "not found" in out
