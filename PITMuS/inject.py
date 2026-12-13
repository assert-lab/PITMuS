#!/usr/bin/env python3
"""CLI: PIT report -> mutant .java files.

Thin front-end. All reconstruction logic lives in the `shared` package,
shared with gen_dataset.py; this file adds CLI target selection and .java
emission. Occurrence resolution is the same positional counter gen_dataset.py
uses, so both front-ends reconstruct a given mutation identically.
"""

# Run from a bare clone without installing: put this folder on sys.path so
# `import shared` resolves (the package lives in the sibling `shared/` dir).
# Harmless when the package is pip-installed.
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent))

import os
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict

import javalang
from javalang.tokenizer import LexerError

from shared import *
from shared import dataset_dirname


USAGE = """\
Usage:
  python inject.py <system_path>                              # whole system
  python inject.py <system_path> line  <class.method:line>    # one line in one method
  python inject.py <system_path> id    <index_no>             # one mutation by id
  python inject.py <system_path> file  <class_fqn|file.java>  # all mutations in one file

Examples:
  python inject.py test-projects/joda-time
  python inject.py test-projects/joda-time line org.joda.time.DateTime.plus:614
  python inject.py test-projects/joda-time id 614
  python inject.py test-projects/joda-time file org.joda.time.DateTime
"""


def iter_mutations(system_path):
    """Yield (index_no, info) for each valid mutation. Same order/filters as gen_dataset.py."""
    xml_path = os.path.join(system_path, "target", "pit-reports", "mutations.xml")
    src_root = os.path.join(system_path, "src", "main", "java")
    extra_src_roots = [
        os.path.join(system_path, "target", "generated-sources", "java"),
        os.path.join(system_path, "target", "generated-sources", "jjtree"),
        os.path.join(system_path, "target", "generated-sources", "annotations"),
    ]

    tree = ET.parse(xml_path)
    root = tree.getroot()

    by_file = defaultdict(list)
    for mut in root.findall("mutation"):
        by_file[mut.findtext("sourceFile", "")].append(mut)

    source_cache = {}
    index_no = 0

    for src_file, mutations in by_file.items():
        mutations.sort(key=_mutation_sort_key)
        occ_counter = defaultdict(int)

        for mut in mutations:
            cls = mut.findtext("mutatedClass", "")
            method = mut.findtext("mutatedMethod", "")
            method_desc = mut.findtext("methodDescription", "")
            lineno = int(mut.findtext("lineNumber", "0"))
            desc = mut.findtext("description", "")

            pkg = cls.rsplit(".", 1)[0] if "." in cls else ""
            rel_src = os.path.join(pkg.replace(".", "/"), src_file)
            abs_path = os.path.join(src_root, pkg.replace(".", os.sep), src_file)
            if not os.path.isfile(abs_path):
                for alt_root in extra_src_roots:
                    candidate = os.path.join(alt_root, pkg.replace(".", os.sep), src_file)
                    if os.path.isfile(candidate):
                        abs_path = candidate
                        break

            if abs_path not in source_cache:
                source_cache[abs_path] = load_source(abs_path)
            lines, tokens, spans = source_cache[abs_path]

            # Occurrence rank = positional count of same-family mutations in the
            # order PIT emits them, which follows PIT's ASM instruction ordinal
            # (== source order for straight-line multi-condition expressions).
            # Identical to gen_dataset.py, deliberately: the two front-ends must
            # reconstruct the same mutation the same way.
            # NOTE: do NOT resolve occurrence via javap byte offsets. PIT's
            # <index> is an ASM instruction-list ordinal (it counts labels and
            # line-number markers, which javap never prints), not a byte offset.
            # Comparing the two number spaces silently resolves the WRONG
            # occurrence on coincidental numeric collisions -- on
            # `(a + 1) * (b + a)` PIT index 5 is the first `+`, but 5 is also the
            # byte offset of the second `iadd`. An earlier javap-based resolver
            # lived here; it never actually ran (it parsed `descriptor:` lines
            # that only `javap -v` emits), which is the only reason it never
            # corrupted a dataset. See git history before removing this note.
            key = (src_file, method, method_desc, lineno, desc)
            occ = occ_counter[key]
            occ_counter[key] += 1

            if not (0 < lineno <= len(lines)):
                continue
            stmt_start, stmt_end, raw_mutated_text = apply_mutation_with_fallback(
                lines, tokens, lineno, desc, occ, spans,
            )
            if not (0 < stmt_start <= len(lines)) or not (0 < stmt_end <= len(lines)):
                continue
            orig = "\n".join(lines[stmt_start - 1:stmt_end]).strip()
            mutated = raw_mutated_text.strip()
            if mutated.endswith("// MUTATED: " + desc):
                continue
            if orig == mutated:
                continue

            span = find_span_for_line(spans, stmt_start) if spans else None
            if not span:
                continue
            s, e, _name = span
            body_lines = lines[s - 1:e]
            mutated_body = list(body_lines)
            mutated_body[stmt_start - s:stmt_end - s + 1] = raw_mutated_text.split("\n")
            if "\n".join(body_lines).strip() == "" or body_lines == mutated_body:
                continue

            index_no += 1
            yield {
                "index_no": index_no,
                "mutated_class": cls,
                "mutated_method": method,
                "line_number": stmt_start,
                "stmt_start": stmt_start,
                "stmt_end": stmt_end,
                "raw_mutated_line": raw_mutated_text,
                "source_file": rel_src,
                "source_lines": lines,
                "description": desc,
            }


def inject_at(source_lines, stmt_start, stmt_end, mutated_text):
    """Replace lines [stmt_start..stmt_end] (1-based, inclusive) with `mutated_text`.
    Preserves the indentation of the first line; `mutated_text` may contain newlines."""
    result = [ln + "\n" for ln in source_lines]
    if not (1 <= stmt_start <= len(result)) or not (stmt_start <= stmt_end <= len(result)):
        return "".join(result)
    first_line = result[stmt_start - 1]
    indent = " " * (len(first_line) - len(first_line.lstrip()))
    new_lines = mutated_text.split("\n")
    new_lines[0] = indent + new_lines[0].lstrip()
    new_chunk = "\n".join(new_lines) + "\n"
    result[stmt_start - 1:stmt_end] = [new_chunk]
    return "".join(result)


def validate_syntax(source_text):
    try:
        list(javalang.tokenizer.tokenize(source_text))
        return True
    except (LexerError, StopIteration, Exception):
        return False


def parse_line_target(target):
    if ":" not in target:
        raise ValueError(f"line target must be <class.method:line>, got {target!r}")
    head, line_s = target.rsplit(":", 1)
    if "." not in head:
        raise ValueError(f"line target must be <class.method:line>, got {target!r}")
    cls, method = head.rsplit(".", 1)
    return cls, method, int(line_s)


def file_target_to_rel(target):
    if target.endswith(".java"):
        return target
    return target.replace(".", "/") + ".java"


def matches(info, mode, target):
    if mode is None:
        return True
    if mode == "id":
        return info["index_no"] == int(target)
    if mode == "line":
        cls, method, line = parse_line_target(target)
        return (
            info["mutated_class"] == cls
            and info["mutated_method"] == method
            and info["line_number"] == line
        )
    if mode == "file":
        rel = file_target_to_rel(target)
        return (
            info["source_file"] == rel
            or info["source_file"].endswith("/" + rel)
            or info["source_file"] == os.path.basename(rel)
        )
    raise ValueError(f"unknown mode: {mode}")


def write_mutant(out_dir, info):
    mutant_text = inject_at(info["source_lines"], info["stmt_start"], info["stmt_end"], info["raw_mutated_line"])
    base = os.path.splitext(os.path.basename(info["source_file"]))[0]
    out_name = f"{base}_id{info['index_no']}_line{info['line_number']}.java"
    out_path = os.path.join(out_dir, out_name)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(mutant_text)
    valid = validate_syntax(mutant_text)
    return valid


def main():
    if len(sys.argv) < 2:
        print(USAGE)
        sys.exit(1)

    system_path = os.path.abspath(sys.argv[1].rstrip("/"))
    if not os.path.isdir(system_path):
        print(f"Error: {system_path} is not a directory")
        sys.exit(1)

    mode = None
    target = None
    if len(sys.argv) >= 3:
        mode = sys.argv[2].strip().lower()
        if mode not in ("line", "id", "file"):
            print(f"Error: unknown mode {mode!r}. Use 'line', 'id', or 'file'.")
            print(USAGE)
            sys.exit(1)
        if len(sys.argv) < 4:
            print(f"Error: mode '{mode}' requires a target argument")
            print(USAGE)
            sys.exit(1)
        target = sys.argv[3]

    xml_path = os.path.join(system_path, "target", "pit-reports", "mutations.xml")
    if not os.path.isfile(xml_path):
        print(f"Error: {xml_path} not found")
        sys.exit(1)

    out_dir = os.path.join(system_path, "injected_mutants")
    os.makedirs(out_dir, exist_ok=True)

    total = 0
    invalid = 0
    for info in iter_mutations(system_path):
        try:
            keep = matches(info, mode, target)
        except ValueError as exc:
            print(f"Error: {exc}")
            sys.exit(1)
        if not keep:
            continue
        total += 1
        if not write_mutant(out_dir, info):
            invalid += 1
        if mode == "id":
            break

    if total == 0:
        print("No mutations matched the given filter")
        sys.exit(1)

    print(f"\nWrote {total} mutants to {out_dir}")
    if invalid:
        print(f"  {invalid} failed tokenization")


if __name__ == "__main__":
    main()