"""Source-level mutation engine for PITMuS.

Turns a PIT bytecode mutation (as reported in mutations.xml) back into the
equivalent edit on the original Java *source*: locate the mutated statement,
resolve which operator/operand instance PIT actually targeted, apply the edit.

This is the single implementation, shared by both front-ends:

    scripts/gen_dataset.py   PIT report -> dataset CSVs
    scripts/inject.py        PIT report -> mutant .java files

Front-end-specific concerns stay out of here: CSV writing in gen_dataset.py,
bytecode occurrence resolution and .java emission in inject.py.
"""

#dataset generation (end-to-end: extracts mutations from XML + bytecode and writes dataset CSVs)

import csv
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict

import javalang
from javalang.tokenizer import LexerError


MATH_OPCODES = {
    "addition":       {"iadd", "ladd", "fadd", "dadd"},
    "subtraction":    {"isub", "lsub", "fsub", "dsub"},
    "multiplication": {"imul", "lmul", "fmul", "dmul"},
    "division":       {"idiv", "ldiv", "fdiv", "ddiv"},
    "modulus":        {"irem", "lrem", "frem", "drem"},
}
COND_OPCODES = {
    "ifeq", "ifne", "iflt", "ifle", "ifgt", "ifge",
    "if_icmpeq", "if_icmpne", "if_icmplt", "if_icmple", "if_icmpgt", "if_icmpge",
    "if_acmpeq", "if_acmpne", "ifnull", "ifnonnull",
}
COND_BOUNDARY_OPCODES = {
    "iflt", "ifle", "ifgt", "ifge",
    "if_icmplt", "if_icmple", "if_icmpgt", "if_icmpge",
}
RETURN_OPCODES = {"ireturn", "lreturn", "freturn", "dreturn", "areturn"}
INVOKE_OPCODES = {"invokevirtual", "invokestatic", "invokeinterface", "invokespecial", "invokedynamic"}


def _line_for_offset(lnt_sorted, offset):
    result = None
    for off, ln in lnt_sorted:
        if off <= offset:
            result = ln
        else:
            break
    return result


# ---------------------------------------------------------------------------
# Faithful reconstruction of the EXPERIMENTAL_SWITCH mutator
# ("Changed switch default to be first case").
#
# PIT's SwitchMutator (verified against pitest 1.22.0) is NOT a pairwise
# default<->first-case swap. `swapLabels` does a wholesale redirection of the
# jump table:
#     newDefault = first case label (smallest key) whose target != default
#     switch default        -> newDefault           (old FIRST-CASE body)
#     every real case label -> old default target   (old DEFAULT body)
#     (a case that shared the default's target is repointed to newDefault too;
#      tableswitch "gap" keys behave like default and so also land on newDefault)
#
# Net observable effect at source level: every real case runs the OLD DEFAULT
# body, and `default:` (plus any default-sharing/gap keys) runs the OLD
# FIRST-CASE body. This is a whole-switch-block rewrite, not a one-line edit,
# and identifying the "first case" needs the bytecode jump-table keys (many
# bcel switches key on symbolic Const.* opcodes not resolvable from source).
#
# We therefore read the switch table straight from `javap -c -p -l` and rewrite
# the source block. Everything is hard-gated: if the block cannot be parsed
# cleanly (fall-through into the first case, nested switch, default body that
# maps outside the block, no source `default`, or the rewrite fails to re-parse)
# we return None and the caller falls back to the comment no-op (scored
# UNVERIFIABLE by the faithfulness oracle) rather than emit a wrong mutant.
# ---------------------------------------------------------------------------

_SWITCH_TERM_RE = re.compile(r'^\s*(break|return|throw|continue|yield)\b')
_SWITCH_LABEL_RE = re.compile(r'^\s*(case\b.+?|default)\s*:(.*)$')


def parse_switch_tables(text):
    """Parse `javap -c -p -l` output into per-Code-region records:
        [{"switches": [{offset, kind, default, cases:[(key,target)]}],
          "lnt": [(bytecode_offset, source_line), ...]}]
    Keyed on `Code:` markers so it works without `javap -v` (which the existing
    descriptor-based parser needs and which `-c -p -l` does not emit)."""
    regions = []
    lines = text.splitlines()
    cur = None
    i = 0
    while i < len(lines):
        line = lines[i]
        if re.match(r"\s+Code:\s*$", line):
            cur = {"switches": [], "lnt": []}
            regions.append(cur)
            i += 1
            continue
        if cur is None:
            i += 1
            continue
        m = re.match(r"\s+(\d+):\s+(tableswitch|lookupswitch)\s*\{", line)
        if m:
            off = int(m.group(1)); kind = m.group(2)
            cases = []; default = None
            j = i + 1
            while j < len(lines):
                s = lines[j].strip()
                if s == "}":
                    break
                dm = re.match(r"default:\s+(\d+)", s)
                km = re.match(r"(-?\d+):\s+(\d+)", s)
                if dm:
                    default = int(dm.group(1))
                elif km:
                    cases.append((int(km.group(1)), int(km.group(2))))
                j += 1
            cur["switches"].append({"offset": off, "kind": kind,
                                    "default": default, "cases": cases})
            i = j + 1
            continue
        lm = re.match(r"\s+line\s+(\d+):\s+(\d+)\s*$", line)
        if lm:
            cur["lnt"].append((int(lm.group(2)), int(lm.group(1))))
        i += 1
    return regions


def load_switch_tables(class_file):
    if not os.path.exists(class_file):
        return []
    try:
        out = subprocess.run(
            ["javap", "-c", "-p", "-l", class_file],
            capture_output=True, text=True, timeout=60,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return []
    return parse_switch_tables(out.stdout)


def _find_bytecode_switch(regions, pit_line):
    """Return (dist, header_src_line, switch_dict, sorted_lnt) for the switch
    whose header source line is nearest pit_line, or None."""
    best = None
    for cur in regions:
        lnt = sorted(cur["lnt"])
        for sw in cur["switches"]:
            swline = _line_for_offset(lnt, sw["offset"])
            if swline is None:
                continue
            d = abs(swline - pit_line)
            if best is None or d < best[0]:
                best = (d, swline, sw, lnt)
    return best


def _switch_scan_braces(lines, start):
    """String/char/comment-aware brace scan from line `start` (0-based). Return
    0-based line index of the matching close brace, or None."""
    depth = 0; started = False; in_block = False
    for j in range(start, len(lines)):
        line = lines[j]
        k = 0
        while k < len(line):
            c = line[k]; nxt = line[k + 1] if k + 1 < len(line) else ""
            if in_block:
                if c == '*' and nxt == '/':
                    in_block = False; k += 2; continue
                k += 1; continue
            if c == '/' and nxt == '/':
                break
            if c == '/' and nxt == '*':
                in_block = True; k += 2; continue
            if c == '"':
                k += 1
                while k < len(line):
                    if line[k] == '\\':
                        k += 2; continue
                    if line[k] == '"':
                        break
                    k += 1
                k += 1; continue
            if c == "'":
                k += 1
                while k < len(line):
                    if line[k] == '\\':
                        k += 2; continue
                    if line[k] == "'":
                        break
                    k += 1
                k += 1; continue
            if c == '{':
                depth += 1; started = True
            elif c == '}':
                depth -= 1
                if started and depth == 0:
                    return j
            k += 1
    return None


def _find_switch_block(lines, pit_line):
    sw = None
    for j in range(max(0, pit_line - 3), min(len(lines), pit_line + 2)):
        if re.search(r'\bswitch\s*\(', lines[j]):
            sw = j; break
    if sw is None:
        return None
    end = _switch_scan_braces(lines, sw)
    if end is None:
        return None
    return (sw, end)


def _parse_switch_segments(lines, s_idx, e_idx):
    """Split the switch body into ordered segments:
        {labels:[str], body:[str], is_default:bool, first_body_line:int|None}
    Inline `case X: stmt` is split. Returns (segments, reason).

    `first_label_line` is tracked alongside `first_body_line` because compilers
    disagree about which of the two a switch jump target maps to in the
    LineNumberTable -- see seg_containing() in reconstruct_switch_default()."""
    for k in range(s_idx + 1, e_idx):
        if re.search(r'\bswitch\s*\(', lines[k]):
            return None, "nested switch"
    segments = []
    cur = None
    k = s_idx + 1
    while k < e_idx:
        raw = lines[k]
        if not raw.strip():
            if cur is not None:
                cur["body"].append(raw)
            k += 1
            continue
        if cur is None and raw.strip() == "{":
            k += 1
            continue
        m = _SWITCH_LABEL_RE.match(raw)
        if m:
            is_def = m.group(1).strip() == "default"
            trailing = m.group(2).strip()
            if cur is None or cur["body_started"]:
                cur = {"labels": [], "body": [], "is_default": False,
                       "body_started": False, "first_body_line": None,
                       "first_label_line": None}
                segments.append(cur)
            indent = re.match(r'\s*', raw).group(0)
            cur["labels"].append(indent + m.group(1).strip() + ":")
            if cur["first_label_line"] is None:
                cur["first_label_line"] = k + 1
            if is_def:
                cur["is_default"] = True
            if trailing:
                cur["body"].append(indent + "    " + trailing)
                cur["body_started"] = True
                cur["first_body_line"] = k + 1
        else:
            if cur is None:
                return None, "stmt before label"
            cur["body"].append(raw)
            cur["body_started"] = True
            if cur["first_body_line"] is None:
                cur["first_body_line"] = k + 1
        k += 1
    return segments, "ok"


def _switch_body_terminated(body):
    """True if the body's last top-level statement is break/return/throw/
    continue/yield (no fall-through). Keys on the base (minimum) indent so
    multi-line statements are handled correctly."""
    code = [ln for ln in body if ln.strip()]
    if not code:
        return False
    base = min(len(ln) - len(ln.lstrip()) for ln in code)
    last_base = None
    for ln in code:
        if len(ln) - len(ln.lstrip()) == base:
            last_base = ln
    return bool(last_base and _SWITCH_TERM_RE.match(last_base))


def reconstruct_switch_default(lines, pit_line, regions):
    """Faithfully reconstruct the EXPERIMENTAL_SWITCH mutation on the switch at
    `pit_line`. Return (start_line, end_line, new_block_text) (1-based, inclusive)
    or None if the block cannot be reconstructed safely."""
    blk = _find_switch_block(lines, pit_line)
    if not blk:
        return None
    s_idx, e_idx = blk
    best = _find_bytecode_switch(regions, pit_line)
    if not best:
        return None
    d, swline, sw, lnt = best
    if d > 2:
        return None
    default_t = sw["default"]
    if default_t is None:
        return None
    newDefault = None
    for kk, tt in sorted(sw["cases"], key=lambda kt: kt[0]):
        if tt != default_t:
            newDefault = tt
            break
    if newDefault is None:
        return None
    default_body_line = _line_for_offset(lnt, default_t)
    firstcase_body_line = _line_for_offset(lnt, newDefault)
    if not default_body_line or not firstcase_body_line:
        return None

    segs, why = _parse_switch_segments(lines, s_idx, e_idx)
    if segs is None:
        return None
    defsegs = [g for g in segs if g["is_default"]]
    if len(defsegs) != 1:
        return None
    defseg = defsegs[0]
    caseg = [g for g in segs if not g["is_default"]]
    if not caseg:
        return None

    # A switch jump target may be attributed either to the `case`/`default` label
    # line or to the first line of the body, depending on which compiler produced
    # the LineNumberTable. Spanning each segment from its label makes both
    # attributions resolve to the same segment. Keying on the body line alone --
    # as this did originally -- silently degraded every switch-default row in a
    # project the moment it was rebuilt with a different JDK.
    def seg_start(g):
        if g["first_label_line"] is not None:
            return g["first_label_line"]
        return g["first_body_line"]

    def seg_containing(ln0):
        for gi, g in enumerate(segs):
            start = seg_start(g)
            if start is None:
                continue
            nxt = None
            for h in segs[gi + 1:]:
                if seg_start(h) is not None:
                    nxt = seg_start(h)
                    break
            end = (nxt - 1) if nxt else e_idx
            if start <= ln0 <= end:
                return g
        return None

    dseg = seg_containing(default_body_line)
    fseg = seg_containing(firstcase_body_line)
    if dseg is None or fseg is None:
        return None
    if dseg is not defseg or fseg["is_default"]:
        return None
    # first-case body must be terminator-ended, else its effective (fall-through)
    # body extends past the segment we captured -> unsafe.
    if not _switch_body_terminated(fseg["body"]):
        return None

    label_indent = re.match(r'\s*', caseg[0]["labels"][0]).group(0)
    body_indent = label_indent + "    "
    default_body = list(defseg["body"])
    if not _switch_body_terminated(default_body):
        # original default fell out of the switch; promoted before `default:` it
        # needs an explicit break to preserve that (and avoid fall-through).
        default_body = default_body + [body_indent + "break;"]

    brace_line = s_idx
    for j in range(s_idx, e_idx):
        if '{' in lines[j]:
            brace_line = j
            break
    out = list(lines[s_idx:brace_line + 1])
    for g in caseg:
        out.extend(g["labels"])
    out.extend(default_body)                 # every real case -> OLD DEFAULT body
    out.append(label_indent + "default:")
    out.extend(fseg["body"])                 # default -> OLD FIRST-CASE body
    out.append(lines[e_idx])
    text = "\n".join(out)

    # Validate: substitute the block back and re-parse the whole file.
    newfile = lines[:s_idx] + text.split("\n") + lines[e_idx + 1:]
    try:
        javalang.parse.parse("\n".join(newfile))
    except Exception:
        return None
    return (s_idx + 1, e_idx + 1, text)


def load_source(path, with_origin=False):
    """Read a Java file into (lines, tokens, spans).

    With ``with_origin=True`` a fourth element reports how the method spans were
    obtained -- see extract_method_spans(). ``"none"`` means the file could not be
    read structurally at all, which callers must not confuse with "has no methods".
    """
    if not os.path.exists(path):
        return ([], [], [], "none") if with_origin else ([], [], [])
    with open(path, encoding="utf-8", errors="replace") as f:
        source = f.read()
    lines = source.splitlines()
    # Neutralize LF/CR Unicode escapes so javalang's line numbering matches
    # splitlines() and PIT's lineNumber. Same length keeps char offsets aligned.
    safe = re.sub(r'\\u(?:000[AaDd])', r'\\u0020', source)
    try:
        tokens = list(javalang.tokenizer.tokenize(safe))
    except (LexerError, StopIteration, Exception):
        tokens = []
    spans, origin = extract_method_spans(safe, lines, with_origin=True)
    return (lines, tokens, spans, origin) if with_origin else (lines, tokens, spans)


def _find_method_end(lines, start_line):
    depth = 0
    started = False
    in_str = in_char = in_block = False
    i = start_line - 1
    while i < len(lines):
        line = lines[i]
        in_line = False
        j = 0
        while j < len(line):
            c = line[j]
            nxt = line[j + 1] if j + 1 < len(line) else ""
            if in_line:
                break
            if in_block:
                if c == "*" and nxt == "/":
                    in_block = False
                    j += 2
                    continue
                j += 1
                continue
            if in_str:
                if c == "\\":
                    j += 2
                    continue
                if c == '"':
                    in_str = False
                j += 1
                continue
            if in_char:
                if c == "\\":
                    j += 2
                    continue
                if c == "'":
                    in_char = False
                j += 1
                continue
            if c == "/" and nxt == "/":
                break
            if c == "/" and nxt == "*":
                in_block = True
                j += 2
                continue
            if c == '"':
                in_str = True
            elif c == "'":
                in_char = True
            elif c == "{":
                depth += 1
                started = True
            elif c == "}":
                depth -= 1
                if started and depth == 0:
                    return i + 1
            j += 1
        i += 1
    return None


def _find_brace_open_before(lines, body_start):
    depth = 0
    for i in range(body_start - 1, -1, -1):
        line = re.sub(r'//.*$', '', lines[i])
        for c in reversed(line):
            if c == '}':
                depth += 1
            elif c == '{':
                if depth == 0:
                    return i + 1
                depth -= 1
    return None


def _first_body_line(node):
    if not getattr(node, "body", None):
        return None
    for item in node.body:
        pos = getattr(item, "position", None)
        if pos:
            return pos.line
    return None


def _mask_literals_and_comments(lines):
    """Blank out comment bodies and string/char/text-block *contents*.

    Returns a parallel list of lines with delimiters kept but their contents
    replaced by spaces, so a scanner can look for declaration syntax without
    tripping over a brace or parenthesis that lives inside a literal or comment.
    """
    masked = []
    in_block = in_text_block = False
    for line in lines:
        out = []
        i, n = 0, len(line)
        in_str = in_char = False
        while i < n:
            c = line[i]
            nxt = line[i + 1] if i + 1 < n else ""
            nxt2 = line[i + 2] if i + 2 < n else ""
            if in_block:
                if c == "*" and nxt == "/":
                    out.append("  "); i += 2; in_block = False
                else:
                    out.append(" "); i += 1
            elif in_text_block:
                if c == '"' and nxt == '"' and nxt2 == '"':
                    out.append('"""'); i += 3; in_text_block = False
                else:
                    out.append(" "); i += 1
            elif in_str or in_char:
                closer = '"' if in_str else "'"
                if c == "\\":
                    out.append(" " if i + 1 >= n else "  "); i += 2
                elif c == closer:
                    out.append(c); i += 1; in_str = in_char = False
                else:
                    out.append(" "); i += 1
            elif c == "/" and nxt == "/":
                out.append(" " * (n - i)); i = n
            elif c == "/" and nxt == "*":
                out.append("  "); i += 2; in_block = True
            elif c == '"' and nxt == '"' and nxt2 == '"':
                out.append('"""'); i += 3; in_text_block = True
            elif c == '"':
                out.append(c); i += 1; in_str = True
            elif c == "'":
                out.append(c); i += 1; in_char = True
            else:
                out.append(c); i += 1
        masked.append("".join(out))
    return masked


# Keywords that can head a `<name>(...) {` block but are not declarations.
_NON_DECL_NAMES = frozenset({
    "if", "for", "while", "switch", "catch", "synchronized", "try", "do", "else",
    "return", "new", "assert", "case", "default", "finally", "yield", "record",
})
# Constructs that may *contain* a `(...) {` but are not a method declaration.
_NON_DECL_TOKENS = re.compile(r"\b(?:new|class|interface|enum|record)\b|->")


def _lexical_span_from_header(lines, parts):
    """Turn accumulated pre-`{` text into a (start, end, name) span, or None.

    `parts` is [(line_index, text)] covering everything since the last `;`, `{`
    or `}` -- i.e. exactly one declaration header, however many lines it spans.
    """
    text = re.sub(r"\s+", " ", " ".join(t for _i, t in parts)).strip()
    if not text or _NON_DECL_TOKENS.search(text):
        return None

    # A declaration header ends at the parameter list, optionally + `throws ...`.
    m = re.search(r"\)\s*(?:throws\s+[\w.$,\s]+)?$", text)
    if not m:
        return None
    core = text[:text.rindex(")", 0, m.end()) + 1]

    depth = 0
    open_i = -1
    for i in range(len(core) - 1, -1, -1):
        if core[i] == ")":
            depth += 1
        elif core[i] == "(":
            depth -= 1
            if depth == 0:
                open_i = i
                break
    if open_i < 0:
        return None

    name_m = re.search(r"([A-Za-z_$][\w$]*)\s*$", core[:open_i])
    if not name_m or name_m.group(1) in _NON_DECL_NAMES:
        return None
    if "=" in core[:name_m.start(1)]:
        return None  # a field initializer, not a declaration

    # Start at the declaration itself, not at a preceding annotation line, so the
    # span matches what the AST path would have produced.
    first_non_empty = decl_line = None
    for idx, t in parts:
        stripped = t.strip()
        if not stripped:
            continue
        if first_non_empty is None:
            first_non_empty = idx + 1
        if not stripped.startswith("@"):
            decl_line = idx + 1
            break
    start = decl_line or first_non_empty
    if start is None:
        return None
    end = _find_method_end(lines, start)
    return (start, end, name_m.group(1)) if end else None


def _lexical_method_spans(lines):
    """Recover method/constructor spans without an AST, by brace balancing.

    Used only when the parser cannot read the file at all (a newer Java level
    than javalang supports). Deliberately conservative: control structures,
    type declarations, initializers, lambdas and anonymous classes are all
    rejected, so a missing span is far more likely than a wrong one.
    """
    spans = []
    seen = set()
    parts = []
    for idx, mline in enumerate(_mask_literals_and_comments(lines)):
        pos = 0
        for col, ch in enumerate(mline):
            if ch not in ";{}":
                continue
            if ch == "{":
                parts.append((idx, mline[pos:col]))
                span = _lexical_span_from_header(lines, parts)
                if span and (span[0], span[1]) not in seen:
                    spans.append(span)
                    seen.add((span[0], span[1]))
            parts = []
            pos = col + 1
        parts.append((idx, mline[pos:]))
    return sorted(spans)


def extract_method_spans(source, lines, with_origin=False):
    """Method/constructor/anonymous-class spans as (start, end, name).

    With ``with_origin=True`` also returns how the spans were obtained:
    ``"ast"`` (parsed), ``"lexical"`` (parser failed, brace-balanced fallback) or
    ``"none"`` (parser failed and nothing was recoverable). Callers need that
    distinction: an empty span list means "this file has no methods" under
    ``"ast"``, but "we cannot see its methods" under ``"none"``.
    """
    try:
        tree = javalang.parse.parse(source)
    except Exception:
        fallback = _lexical_method_spans(lines)
        if not with_origin:
            return fallback
        return fallback, ("lexical" if fallback else "none")
    spans = []
    seen = set()
    for path, node in tree.filter(javalang.tree.MethodDeclaration):
        if node.position and node.body is not None:
            start = node.position.line
            end = _find_method_end(lines, start)
            if end and (start, end) not in seen:
                spans.append((start, end, node.name))
                seen.add((start, end))
    for path, node in tree.filter(javalang.tree.ConstructorDeclaration):
        if node.position and node.body is not None:
            start = node.position.line
            end = _find_method_end(lines, start)
            if end and (start, end) not in seen:
                spans.append((start, end, node.name))
                seen.add((start, end))
    for path, node in tree.filter(javalang.tree.ClassCreator):
        if node.body is None:
            continue
        body_line = _first_body_line(node)
        if body_line is None:
            continue
        anon_start = _find_brace_open_before(lines, body_line)
        if not anon_start:
            continue
        end = _find_method_end(lines, anon_start)
        if end and (anon_start, end) not in seen:
            spans.append((anon_start, end, "<anon>"))
            seen.add((anon_start, end))
    if hasattr(javalang.tree, "LambdaExpression"):
        for path, node in tree.filter(javalang.tree.LambdaExpression):
            body = getattr(node, "body", None)
            first_line = None
            if isinstance(body, list):
                for stmt in body:
                    p = getattr(stmt, "position", None)
                    if p:
                        first_line = p.line; break
            elif body is not None:
                p = getattr(body, "position", None)
                if p:
                    first_line = p.line
            if first_line is None:
                for ancestor in reversed(path):
                    p = getattr(ancestor, "position", None)
                    if p:
                        first_line = p.line; break
            if first_line is None:
                continue
            if isinstance(body, list):
                start = _find_brace_open_before(lines, first_line) or first_line
                end = _find_method_end(lines, start) or first_line
            else:
                start = first_line
                end = first_line
            if (start, end) not in seen:
                spans.append((start, end, "<lambda>"))
                seen.add((start, end))
    spans.sort()
    return (spans, "ast") if with_origin else spans


def find_span_for_line(spans, lineno):
    best = None
    for s, e, name in spans:
        if s <= lineno <= e:
            if best is None or (e - s) < (best[1] - best[0]):
                best = (s, e, name)
    return best


def extract_javadoc(lines, method_start):
    i = method_start - 2
    while i >= 0 and (lines[i].strip() == "" or lines[i].lstrip().startswith("@")):
        i -= 1
    if i < 0 or not lines[i].rstrip().endswith("*/"):
        return ""
    end = i
    while i >= 0 and "/**" not in lines[i]:
        i -= 1
    if i < 0:
        return ""
    return "\n".join(lines[i:end + 1])


def tokens_on_line(all_tokens, lineno):
    return [t for t in all_tokens if t.position and t.position[0] == lineno]


def replace_at(line, col0, old_len, replacement):
    return line[:col0] + replacement + line[col0 + old_len:]


def nth_token(toks, value, n):
    count = 0
    for t in toks:
        if t.value == value:
            if count == n:
                return t
            count += 1
    return None


def nth_gt_run(ltoks, count, occ):
    matches = 0
    i = 0
    while i + count <= len(ltoks):
        if all(ltoks[i + k].value == ">" for k in range(count)):
            cols = [ltoks[i + k].position[1] for k in range(count)]
            if all(cols[k] + 1 == cols[k + 1] for k in range(count - 1)):
                if matches == occ:
                    return ltoks[i]
                matches += 1
                i += count
                continue
        i += 1
    return None


def nth_token_in(toks, values, n):
    count = 0
    for t in toks:
        if t.value in values:
            if count == n:
                return t
            count += 1
    return None


def _generic_bracket_indices(ltoks):
    """Indices of `<` / `>` tokens that act as generic-type delimiters
    (`ArrayList<>`, `Map<String, ?>`, `List<List<T>>`) rather than relational
    operators. PIT counts conditional-boundary / relational mutants by their
    bytecode operator instances, and generic brackets have no bytecode presence
    -- so counting them as `<`/`>` operators shifts the occurrence index and
    picks the wrong token (e.g. mutating `ArrayList<>` into `ArrayList<=>`).

    A `<` opens a generic list only when it follows a type-name identifier and a
    balanced matching `>` is found containing only type-list tokens; otherwise a
    genuine comparison such as `a < b` is left untouched."""
    result = set()
    n = len(ltoks)
    _type_ok = {'.', ',', '?', 'extends', 'super', '[', ']', '<', '>', '>>', '>>>'}
    i = 0
    while i < n:
        if ltoks[i].value == '<' and i > 0:
            prev = ltoks[i - 1].value
            if prev.isidentifier() and prev[:1].isupper():
                depth = 0
                members = []
                ok = True
                j = i
                while j < n:
                    v = ltoks[j].value
                    if v == '<':
                        depth += 1
                        members.append(j)
                    elif v in ('>', '>>', '>>>'):
                        depth -= len(v)
                        members.append(j)
                        if depth <= 0:
                            break
                    elif v in _type_ok or (v.isidentifier() and v not in (
                            'return', 'new', 'instanceof', 'true', 'false', 'null')):
                        pass
                    else:
                        ok = False
                        break
                    j += 1
                if ok and depth <= 0:
                    result.update(members)
                    i = j + 1
                    continue
        i += 1
    return result


def _expr_end_col(ltoks, start_idx):
    depth = 0
    last_i = start_idx
    for i in range(start_idx, len(ltoks)):
        v = ltoks[i].value
        if v in ('(', '['):
            depth += 1
        elif v in (')', ']'):
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and v in ('||', '&&', ';', '{', ',', '?', ':'):
            break
        last_i = i
    t = ltoks[last_i]
    return t.position[1] - 1 + len(t.value)


def _expr_start_col(ltoks, end_idx):
    depth = 0
    first_i = end_idx
    for i in range(end_idx, -1, -1):
        v = ltoks[i].value
        if v in (')', ']'):
            depth += 1
        elif v in ('(', '['):
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and v in (
            '||', '&&', ';', '{', ',', '?', ':', 'return', 'throw',
            '=', '==', '!=',
            # compound-assignment operators are statement-level boundaries too:
            # without them `_expr_start_col` walks back past `len +=` and folds
            # the accumulator into the branch (`len += cond ? a : b` -> `cond`).
            '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '<<=', '>>=', '>>>=',
        ):
            break
        first_i = i
    t = ltoks[first_i]
    return t.position[1] - 1


def _cond_expr_start(ltoks, end_idx):
    """Like _expr_start_col but does NOT stop at `==`/`!=`, so it spans a full
    equality condition. Used only to compute a ternary's condition range for the
    dedup check: `msg != null ? a : b` has its `!=` already captured as a
    comparison candidate, and stopping at `!=` would make the ternary pass add a
    truncated phantom candidate covering just the right operand (`null`), which
    both mis-folds (`msg != false`) and shifts PIT's occurrence numbering."""
    depth = 0
    first_i = end_idx
    for i in range(end_idx, -1, -1):
        v = ltoks[i].value
        if v in (')', ']'):
            depth += 1
        elif v in ('(', '['):
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and v in (
            '||', '&&', ';', '{', ',', '?', ':', 'return', 'throw',
            '=', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=',
            '<<=', '>>=', '>>>=',
        ):
            break
        first_i = i
    t = ltoks[first_i]
    return t.position[1] - 1


def _type_end_col(ltoks, start_idx):
    """End column of a type reference beginning at start_idx (the token right
    after `instanceof`). Consumes a dotted qualified name, a balanced generic
    argument list `<...>` (wildcards `<?>`, `<? extends T>`, nested generics),
    and trailing array brackets `[]`.

    `_expr_end_col` treats `?` and `<`/`>` as expression boundaries, so on
    `x instanceof Comparable<?>` it stops at `<`, leaving a dangling `?>` after
    the false-substitution (`if (false?>)`, broke syntax). Walking the type
    grammar here captures the whole `Comparable<?>` so it is replaced cleanly."""
    n = len(ltoks)
    i = start_idx
    last_i = start_idx
    while i + 2 < n and ltoks[i + 1].value == '.':
        i += 2
        last_i = i
    if i + 1 < n and ltoks[i + 1].value == '<':
        depth = 0
        j = i + 1
        while j < n:
            v = ltoks[j].value
            if v == '<':
                depth += 1
            elif v in ('>', '>>', '>>>'):
                depth -= len(v)
                if depth <= 0:
                    last_i = j
                    i = j
                    break
            j += 1
    while i + 2 < n and ltoks[i + 1].value == '[' and ltoks[i + 2].value == ']':
        i += 2
        last_i = i
    t = ltoks[last_i]
    return t.position[1] - 1 + len(t.value)


def _find_instanceof_spans(ltoks):
    """Span of each `LHS instanceof RHS` boolean sub-expression, computed by
    balanced token walking (via _expr_start_col/_type_end_col) so a complex left
    operand -- casts, receiver chains, nested calls such as
    `((ArrayType) x).getElementType()` -- is captured in full, and a generic
    right operand `Comparable<?>` is captured through its type arguments.

    The previous regex `(\\w[\\w.]*(?:\\(\\))?)\\s+instanceof\\s+(\\w[\\w.]*)`
    only matched a bare-identifier LHS, so on anything else it grabbed the wrong
    start column and produced garbage like `arrayreffalse` (broke syntax)."""
    spans = []
    for i, tok in enumerate(ltoks):
        if tok.value != 'instanceof' or i == 0 or i + 1 >= len(ltoks):
            continue
        start_col = _expr_start_col(ltoks, i - 1)
        end_col = _type_end_col(ltoks, i + 1)
        if start_col < end_col:
            spans.append((start_col, end_col))
    return spans


def _find_eq_method_calls(ltoks):
    calls = []
    for i, tok in enumerate(ltoks):
        if tok.value in ('equals', 'equalsIgnoreCase') and i >= 2 and ltoks[i - 1].value == '.':
            obj_start = _expr_start_col(ltoks, i - 2)
            if i + 1 < len(ltoks) and ltoks[i + 1].value == '(':
                call_end = _expr_end_col(ltoks, i + 1)
                calls.append((obj_start, call_end))
    return calls


def _find_any_method_calls(ltoks):
    calls = []
    n = len(ltoks)
    for i, tok in enumerate(ltoks):
        if tok.value != '(' or i == 0:
            continue
        name = ltoks[i - 1].value
        if not (name.isidentifier() and not name[0].isupper() and name not in ('if', 'while', 'for', 'switch', 'return', 'new', 'throw', 'catch')):
            continue
        start_col = _expr_start_col(ltoks, i - 1)
        end_col = _expr_end_col(ltoks, i)
        if end_col > start_col:
            calls.append((start_col, end_col))
    return calls


def _branch_cond_span(ltoks):
    """For a leading `if (...)` / `while (...)` (incl. `else if (...)`), return the
    (start_col, end_col) of the text *inside* the matching parentheses, else None.

    A braceless single-statement branch spanning two lines
    (`if (cond)\n    body;`) is captured by find_statement_span as one joined
    statement. Backward expression scans (`_expr_start_col`) then run past the
    condition's closing `)` into the body because no `;`/`{` separates them,
    yielding a bogus fold span that swallows the whole statement (`false;`).
    Callers use this span to keep a "removed conditional" fold inside the branch
    predicate, preserving `if (`, `)`, and the trailing body statement."""
    for i, t in enumerate(ltoks):
        if t.value in ('if', 'while') and i + 1 < len(ltoks) and ltoks[i + 1].value == '(':
            op = ltoks[i + 1]
            depth = 0
            for j in range(i + 1, len(ltoks)):
                v = ltoks[j].value
                if v == '(':
                    depth += 1
                elif v == ')':
                    depth -= 1
                    if depth == 0:
                        return (op.position[1], ltoks[j].position[1] - 1)
            return None
    return None


def _for_cond_range(ltoks):
    """For a `for (init; cond; update)` header, return the (start_col, end_col)
    of the condition section (between the 1st and 2nd top-level ';'), else None.

    Only the condition of a for-loop holds a foldable branch; calls in the init
    (`for (Iterator it = values(); ...)`) or update section are not conditionals.
    The last-resort bare-call finder must therefore be restricted to this range,
    otherwise an init-RHS call is (wrongly) folded to true/false. Returns None
    for non-for lines and enhanced-for (`for (x : xs)`), leaving them unchanged."""
    fi = next((i for i, t in enumerate(ltoks) if t.value == 'for'), None)
    if fi is None or fi + 1 >= len(ltoks) or ltoks[fi + 1].value != '(':
        return None
    depth = 0
    semis = []
    for i in range(fi + 1, len(ltoks)):
        v = ltoks[i].value
        if v in ('(', '['):
            depth += 1
        elif v in (')', ']'):
            depth -= 1
            if depth == 0:
                break
        elif depth == 1 and v == ';':
            semis.append(i)
    if len(semis) < 2 or semis[0] + 1 > semis[1] - 1:
        return None
    a, b = semis[0] + 1, semis[1] - 1
    start_col = ltoks[a].position[1] - 1
    end_col = ltoks[b].position[1] - 1 + len(ltoks[b].value)
    return (start_col, end_col)


_RELOPS = ('==', '!=', '<', '>', '<=', '>=')
_OPERAND_STOP = ('||', '&&', ';', '{', '}', ',', '?', ':', 'return', 'throw', '=')


def _operand_left_start(ltoks, end_idx):
    """Index of the first token of the operand that ENDS at end_idx, walking back
    with bracket balancing and stopping at a boolean connective / statement
    boundary (but NOT at a relational operator, so the whole `a == b` operand is
    returned rather than just `b`)."""
    depth = 0
    first = end_idx
    for i in range(end_idx, -1, -1):
        v = ltoks[i].value
        if v in (')', ']'):
            depth += 1
        elif v in ('(', '['):
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and v in _OPERAND_STOP:
            break
        first = i
    return first


def _operand_right_end(ltoks, start_idx):
    """Index of the last token of the operand that STARTS at start_idx."""
    depth = 0
    last = start_idx
    for i in range(start_idx, len(ltoks)):
        v = ltoks[i].value
        if v in ('(', '['):
            depth += 1
        elif v in (')', ']'):
            if depth == 0:
                break
            depth -= 1
        elif depth == 0 and v in _OPERAND_STOP:
            break
        last = i
    return last


def _range_has_toplevel(ltoks, a, b, ops):
    depth = 0
    for i in range(a, b + 1):
        v = ltoks[i].value
        if v in ('(', '['):
            depth += 1
        elif v in (')', ']'):
            depth -= 1
        elif depth == 0 and v in ops:
            return True
    return False


def _is_leaf_bool(ltoks, a, b):
    """True if tokens [a..b] form a single boolean leaf: after stripping a
    balanced outer paren wrapper and any leading `!`, the region contains no
    top-level relational operator and no `&&`/`||`. A leaf compiles to one
    branch instruction (IFEQ/IFNE) that PIT's removed-conditional can flip; a
    region with a relop is a comparison already enumerated by the comp-op pass,
    and a region with `&&`/`||` is compound (its own operands are enumerated
    separately)."""
    # strip balanced outer parens
    while a < b and ltoks[a].value == '(':
        depth = 0
        match = -1
        for k in range(a, b + 1):
            if ltoks[k].value == '(':
                depth += 1
            elif ltoks[k].value == ')':
                depth -= 1
                if depth == 0:
                    match = k
                    break
        if match == b:
            a += 1
            b -= 1
        else:
            break
    while a <= b and ltoks[a].value == '!':
        a += 1
    if a > b:
        return False
    if _range_has_toplevel(ltoks, a, b, _RELOPS):
        return False
    if _range_has_toplevel(ltoks, a, b, ('&&', '||')):
        return False
    return True


def _find_compound_bool_subexprs(ltoks):
    """Leaf bare-boolean operands of `&&`/`||` (e.g. `!found`, `x.isValid()`).
    Relational operands (`a == b`) are skipped -- the comp-op pass already emits
    the full comparison span; emitting a partial operand here would corrupt the
    substitution (`a == false`) and shift PIT's occurrence numbering."""
    results = []
    n = len(ltoks)
    for i, tok in enumerate(ltoks):
        if tok.value not in ('&&', '||'):
            continue
        # right operand
        if i + 1 < n and ltoks[i + 1].value not in ('&&', '||', ';', '{', '}', ',', '?', ':', ')'):
            r_start = i + 1
            r_end = _operand_right_end(ltoks, r_start)
            if r_start <= r_end and _is_leaf_bool(ltoks, r_start, r_end):
                s = ltoks[r_start].position[1] - 1
                e = ltoks[r_end].position[1] - 1 + len(ltoks[r_end].value)
                if s < e:
                    results.append((s, e))
        # left operand
        if i > 0 and ltoks[i - 1].value not in ('&&', '||', '(', '{', ',', ';', '?', ':', '!'):
            l_end = i - 1
            l_start = _operand_left_start(ltoks, l_end)
            if l_start <= l_end and _is_leaf_bool(ltoks, l_start, l_end):
                s = ltoks[l_start].position[1] - 1
                e = ltoks[l_end].position[1] - 1 + len(ltoks[l_end].value)
                if s < e:
                    results.append((s, e))
    return results


def _find_bool_assignment_rhs(ltoks):
    results = []
    n = len(ltoks)
    for i, tok in enumerate(ltoks):
        if tok.value != '=':
            continue
        if i > 0 and ltoks[i - 1].value in ('=', '!', '<', '>', '+', '-', '*', '/', '%', '&', '|', '^'):
            continue
        if i + 1 >= n:
            continue
        rhs_end = _operand_right_end(ltoks, i + 1)
        # Only a boolean-valued RHS is a removable-conditional branch. A plain
        # numeric/reference init (`int i = 0`, `n = Const.T_BOOLEAN`) is not: its
        # RHS holds no branch, so replacing it with true/false both breaks
        # compilation and steals the occurrence index from the real comparison.
        toks_rhs = [t.value for t in ltoks[i + 1:rhs_end + 1]]
        # A bare method-call/constructor/parenthesized RHS is NOT reliably a
        # boolean branch: `InstructionHandle ih = il.getStart()`,
        # `StringTokenizer t = new StringTokenizer(...)`, and
        # `String s = "x" + (a ? b : c)` all contain '(' but yield references,
        # not a foldable IFEQ.  Requiring a top-level relational/logical/negation
        # operator (or a literal true/false) keeps only genuine boolean RHSs.
        # A truly bare boolean call (`boolean b = list.isEmpty()`) is still
        # recovered by the `_find_any_method_calls` last-resort below.
        is_bool = (
            _range_has_toplevel(ltoks, i + 1, rhs_end, _RELOPS)
            or _range_has_toplevel(ltoks, i + 1, rhs_end, ('&&', '||'))
            or 'instanceof' in toks_rhs
            or '!' in toks_rhs
            or (len(toks_rhs) == 1 and toks_rhs[0] in ('true', 'false'))
        )
        if not is_bool:
            continue
        start_col = ltoks[i + 1].position[1] - 1
        end_col = _expr_end_col(ltoks, i + 1)
        if start_col < end_col:
            results.append((start_col, end_col))
    return results


def _hoist_sideeffect_cond(line, val):
    """Reconstruct a removed-conditional mutant when the branch condition
    contains a top-level assignment side effect, e.g.

        if ((flags = readFlags()) != 0) { ...

    PIT keeps the assignment's store instruction and only forces the branch
    constant.  A naive `if (false)` reconstruction deletes the assignment and
    won't compile (the assigned variable is later "might not have been
    initialized").  We instead hoist the assignment out and constant-fold the
    branch, preserving the side effect:

        flags = readFlags();
        if (false) { ...

    Returns the reconstructed multi-line string, or None if the condition is
    not a single top-level parenthesized assignment comparison."""
    m = re.match(r'(\s*)if\s*\(', line)
    if not m:
        return None
    indent = m.group(1)
    cond_open = m.end() - 1  # index of the '(' opening the if-condition

    # Balanced scan to find the matching ')' of the if-condition.
    depth = 0
    cond_close = -1
    for j in range(cond_open, len(line)):
        c = line[j]
        if c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                cond_close = j
                break
    if cond_close < 0:
        return None

    cond = line[cond_open + 1:cond_close]
    tail = line[cond_close + 1:]  # `) { ...` remainder, keep verbatim

    # Reject compound conditions: only a single comparison can be folded here.
    if '&&' in cond or '||' in cond or '?' in cond:
        return None

    # The condition must open with a parenthesized assignment: `( VAR = ... )`.
    cm = re.match(r'\s*\(\s*([A-Za-z_$][\w$.\[\]]*)\s*=(?!=)', cond)
    if not cm:
        return None
    var = cm.group(1)

    # Extract the assignment's RHS by balanced-scanning to the assignment's
    # closing ')'.
    assign_open = cond.index('(')
    depth = 0
    assign_close = -1
    for j in range(assign_open, len(cond)):
        c = cond[j]
        if c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                assign_close = j
                break
    if assign_close < 0:
        return None
    eq = cond.index('=', assign_open)
    rhs = cond[eq + 1:assign_close].strip()
    if not rhs:
        return None

    return f'{indent}{var} = {rhs};\n{indent}if ({val}){tail}'


def _find_call_span(line, name):
    """Locate `name(...)` (with any leading dotted receiver chain) on `line`,
    matching parentheses so nested calls/expressions in the argument list are
    handled. Returns (start, end) covering `<receiver>.name(...)`, or None if the
    call is not on this line or its parentheses don't close on this line.

    The old `\\([^()]*\\)` regex could not match a call whose arguments contained
    their own parentheses (e.g. `foo(bar(x))`), which silently produced a
    comment-only, no-op mutant for the whole VoidMethodCall family."""
    spans = []
    for m in re.finditer(r'\b' + re.escape(name) + r'\s*\(', line):
        i = m.start()
        if i > 0 and (line[i - 1].isalnum() or line[i - 1] in "_$"):
            continue  # `name` is part of a longer identifier
        depth = 0
        j = m.end() - 1  # index of the opening '('
        in_str = in_chr = False
        closed = False
        while j < len(line):
            c = line[j]
            # Skip string/char literals so parentheses (and quotes) inside them
            # don't corrupt the balance, e.g. println(")</B>") or println("a;b").
            if in_str:
                if c == "\\":
                    j += 2
                    continue
                if c == '"':
                    in_str = False
            elif in_chr:
                if c == "\\":
                    j += 2
                    continue
                if c == "'":
                    in_chr = False
            elif c == '"':
                in_str = True
            elif c == "'":
                in_chr = True
            elif c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
                if depth == 0:
                    closed = True
                    break
            j += 1
        if not closed:
            continue  # parentheses don't close on this line (multi-line call)
        end = j + 1
        rec = re.search(r'(?:[\w$]+\s*\.\s*)+$', line[:i])
        start = rec.start() if rec else i
        spans.append((start, end))
    if not spans:
        return None
    # A braceless branch (`else if (tq.matches(...))\n body(...)`) joins the
    # header and body into one text. A same-named call in the *condition*
    # (`tq.matches`) precedes the real removed body call; folding it empties the
    # predicate (`else if ()`). Prefer a call outside the leading branch
    # condition's parentheses when one exists.
    cond = _leading_cond_paren_span(line)
    if cond is not None:
        outside = [sp for sp in spans if not (cond[0] <= sp[0] < cond[1])]
        if outside:
            return outside[0]
    return spans[0]


def _leading_cond_paren_span(line):
    """(start, end) of the parentheses of a leading `if (...)` / `while (...)`
    (incl. `} else if (...)`) at the head of `line`, string-literal aware; else
    None. Used to keep a removed-call fold off the branch predicate."""
    m = re.match(r'\s*(\}\s*)?(else\s+)?(if|while)\s*\(', line)
    if not m:
        return None
    j = m.end() - 1  # index of the opening '('
    depth = 0
    in_str = in_chr = False
    while j < len(line):
        c = line[j]
        if in_str:
            if c == "\\":
                j += 2
                continue
            if c == '"':
                in_str = False
        elif in_chr:
            if c == "\\":
                j += 2
                continue
            if c == "'":
                in_chr = False
        elif c == '"':
            in_str = True
        elif c == "'":
            in_chr = True
        elif c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                return (m.end() - 1, j + 1)
        j += 1
    return None


def _toplevel_semicolon(line, start):
    """Index of the first ';' at bracket-depth 0 and outside any string/char
    literal, scanning from `start`; or -1 if none on this line. Used to find the
    real end of a statement so a ';' inside a literal (e.g. `">;"`) or nested
    parentheses doesn't truncate it."""
    depth = 0
    in_str = in_chr = False
    k = start
    while k < len(line):
        c = line[k]
        if in_str:
            if c == "\\":
                k += 2
                continue
            if c == '"':
                in_str = False
        elif in_chr:
            if c == "\\":
                k += 2
                continue
            if c == "'":
                in_chr = False
        elif c == '"':
            in_str = True
        elif c == "'":
            in_chr = True
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            if depth:
                depth -= 1
        elif c == ';' and depth == 0:
            return k
        k += 1
    return -1


def _is_concat_plus(ltoks, idx):
    """True if the `+`/`+=` at `ltoks[idx]` is String concatenation rather than
    numeric addition. PIT's math mutator only touches bytecode IADD, so
    concatenation `+` must be excluded from occurrence numbering -- otherwise
    `"L" + s.substring(consumed_chars+1)` folds the string `+` and steals the
    index from the real integer `+`.

    A `+`/`-` additive chain is String concatenation iff any operand in the
    chain (at the same paren depth) is a String literal. `*`, `/`, relational
    and boundary tokens end the chain; `.`/identifiers/numbers are operand
    atoms. Nested-paren operands (e.g. method-call arguments) are a separate
    depth and are not inspected."""
    _STOP = ('+', '-')  # tokens that continue an additive chain
    _BOUND = (',', ';', '?', ':', '=', '==', '!=', '<', '>', '<=', '>=',
              '&&', '||', '*', '/', '%', '&', '|', '^', '<<', '>>', '>>>',
              '+=', '-=', '*=', '/=', '%=', 'return', 'throw',
              'instanceof', '{')

    def _is_str(v):
        return len(v) >= 2 and v[0] == '"'

    # scan left
    depth = 0
    j = idx - 1
    while j >= 0:
        v = ltoks[j].value
        if v in (')', ']'):
            depth += 1
        elif v in ('(', '['):
            if depth == 0:
                break
            depth -= 1
        elif depth == 0:
            if _is_str(v):
                return True
            if v in _STOP:
                pass
            elif v in _BOUND:
                break
        j -= 1
    # scan right
    depth = 0
    j = idx + 1
    n = len(ltoks)
    while j < n:
        v = ltoks[j].value
        if v in ('(', '['):
            depth += 1
        elif v in (')', ']'):
            if depth == 0:
                break
            depth -= 1
        elif depth == 0:
            if _is_str(v):
                return True
            if v in _STOP:
                pass
            elif v in _BOUND:
                break
        j += 1
    return False


_DECL_STOP = frozenset((
    'final', 'static', 'public', 'private', 'protected', 'return', 'new',
    'true', 'false', 'null', 'this', 'super', 'class', 'instanceof',
    # primitive type names: hitting one means we have walked out of the current
    # declarator list into a NEW declaration (`int a, int b` / `int a, long b`).
    'int', 'long', 'short', 'byte', 'char', 'float', 'double', 'boolean', 'void',
))


def int_locals_in_span(lines, span):
    """Names declared as a plain `int` LOCAL (or `int` parameter) inside `span`,
    a (start, end, ...) 1-based inclusive line range.

    Used to keep `++`/`--` on an int local out of the additive candidate list.
    javac compiles `i++` on a plain `int` local to `iinc`, which PIT's math
    mutator never visits; every other increment form compiles to a real add:

        int i (local)          i++  ->  iinc          NOT a math target
        field++ / this.f++          ->  iadd          IS  a math target
        arr[k]++                    ->  iadd          IS  a math target
        short/byte/char local  s++  ->  iadd          IS  a math target
        long/double local      l++  ->  ladd/dadd     IS  a math target

    Only the enclosing method span is scanned, so a local correctly shadows a
    same-named field, and fields (which ARE math targets) are never collected.
    `int[]` / `int a[]` are skipped: those are array types whose element writes
    compile to `iadd`.
    """
    if not span:
        return frozenset()
    s, e = span[0], span[1]
    if not (0 < s <= e <= len(lines)):
        return frozenset()
    try:
        toks = [t.value for t in javalang.tokenizer.tokenize("\n".join(lines[s - 1:e]))]
    except Exception:
        return frozenset()
    names = set()
    n = len(toks)
    i = 0
    while i < n:
        if toks[i] != 'int' or (i and toks[i - 1] == '.'):
            i += 1
            continue
        if i + 1 < n and toks[i + 1] == '[':      # int[] xs  -> array type
            i += 1
            continue
        j = i + 1
        while j < n:
            nm = toks[j]
            if not nm.isidentifier() or nm in _DECL_STOP:
                break
            nxt = toks[j + 1] if j + 1 < n else ''
            if nxt == '[':          # `int xs[]` -> C-style array declarator
                break
            if nxt.isidentifier():  # `Type name` -> a new declaration, not a
                break               # continuation of this declarator list
            names.add(nm)
            # skip this declarator's initializer to the next ',' / ';' / ')'
            k, depth = j + 1, 0
            while k < n:
                v = toks[k]
                if v in ('(', '[', '{'):
                    depth += 1
                elif v in (')', ']', '}'):
                    if depth == 0:
                        break
                    depth -= 1
                elif depth == 0 and v in (',', ';'):
                    break
                k += 1
            if k < n and toks[k] == ',':
                j = k + 1
                continue
            break
        # Resume AT j, not past it: j may itself be the `int` of the next
        # declaration (`int a, int b`), which still needs collecting.
        i = max(j, i + 1)
    return frozenset(names)


def _is_iinc_target(ltoks, idx, int_locals):
    """True if the `++`/`--` at ltoks[idx] compiles to `iinc` (a plain `int`
    local) rather than to an arithmetic add -- see int_locals_in_span."""
    if not int_locals:
        return False
    # postfix `x++` -> operand is the previous token; prefix `++x` -> the next
    for oi in (idx - 1, idx + 1):
        if not (0 <= oi < len(ltoks)) or ltoks[oi].value not in int_locals:
            continue
        if oi and ltoks[oi - 1].value == '.':          # this.n++ / obj.n++
            continue
        if oi + 1 < len(ltoks) and ltoks[oi + 1].value in ('.', '['):
            continue                                    # n.x++ / n[k]++
        return True
    return False


def apply_mutation(line, ltoks, desc, occ=0, int_locals=frozenset()):
    d = desc.strip()

    m = re.match(r"Replaced (?:integer|long|float|double) (\w+) with (\w+)", d)
    if m:
        ops = {
            "addition": "+", "subtraction": "-", "multiplication": "*",
            "division": "/", "modulus": "%",
        }
        old, new = ops.get(m.group(1)), ops.get(m.group(2))
        if old and new:
            variants = [old, old + "="]
            if {old, new} == {"+", "-"}:
                variants.append(old + old)
            matches = [
                t for i, t in enumerate(ltoks)
                if t.value in variants
                # Exclude String-concatenation `+`/`+=`: PIT never mutates it.
                and not (old == "+" and t.value in ("+", "+=")
                         and _is_concat_plus(ltoks, i))
                # Exclude `++`/`--` on a plain `int` local: javac compiles those
                # to `iinc`, which PIT's math mutator never visits, so counting
                # them shifts `occ` onto the wrong operator (mutating `i++`
                # instead of the real `sum + x`).
                and not (t.value == old + old
                         and _is_iinc_target(ltoks, i, int_locals))
            ]
            if occ < len(matches):
                t = matches[occ]
                if t.value == old:
                    return replace_at(line, t.position[1] - 1, len(old), new)
                if t.value == old + "=":
                    return replace_at(line, t.position[1] - 1, len(old) + 1, new + "=")
                if t.value == old + old:
                    return replace_at(line, t.position[1] - 1, 2, new + new)

    shift_map = {
        "Replaced Shift Left with Shift Right": ("<<", ">>"),
        "Replaced Shift Right with Shift Left": (">>", "<<"),
        "Replaced Unsigned Shift Right with Shift Left": (">>>", "<<"),
        "Replaced XOR with AND": ("^", "&"),
        "Replaced bitwise AND with OR": ("&", "|"),
        "Replaced bitwise OR with AND": ("|", "&"),
    }
    if d in shift_map:
        old, new = shift_map[d]
        if old in (">>", ">>>"):
            t = nth_gt_run(ltoks, len(old), occ)
        else:
            t = nth_token(ltoks, old, occ)
        if t:
            return replace_at(line, t.position[1] - 1, len(old), new)
        old_c, new_c = old + "=", new + "="
        t = nth_token(ltoks, old_c, occ)
        if t:
            return replace_at(line, t.position[1] - 1, len(old_c), new_c)
        if d == "Replaced XOR with AND":
            t = nth_token(ltoks, "~", occ)
            if t:
                return replace_at(line, t.position[1] - 1, 1, "")

    if d == "changed conditional boundary":
        bmap = {">=": ">", "<=": "<", ">": ">=", "<": "<="}
        generic = _generic_bracket_indices(ltoks)
        count = 0
        t = None
        for i_tok, tok in enumerate(ltoks):
            if tok.value in bmap and i_tok not in generic:
                if count == occ:
                    t = tok
                    break
                count += 1
        if t:
            return replace_at(line, t.position[1] - 1, len(t.value), bmap[t.value])

    if d == "negated conditional":
        nmap = {"==": "!=", "!=": "==", ">=": "<", "<=": ">", ">": "<=", "<": ">="}
        t = nth_token_in(ltoks, nmap.keys(), occ)
        if t:
            return replace_at(line, t.position[1] - 1, len(t.value), nmap[t.value])

    if d.startswith("removed conditional"):
        val = "true" if "with true" in d else "false"
        is_equality = "equality" in d
        comp_ops = {"==", "!="} if is_equality else {">", "<", ">=", "<="}

        # A branch condition with a top-level assignment side effect
        # (`if ((v = expr) OP operand)`) cannot be folded in place: dropping
        # the whole condition drops the assignment and leaves `v` possibly
        # uninitialized.  Hoist the assignment and constant-fold the branch.
        if occ == 0:
            hoisted = _hoist_sideeffect_cond(line, val)
            if hoisted is not None:
                return hoisted

        candidates = []

        generic = _generic_bracket_indices(ltoks) if not is_equality else set()
        for i_tok, tok in enumerate(ltoks):
            if tok.value in comp_ops and 0 < i_tok < len(ltoks) - 1 \
                    and i_tok not in generic:
                candidates.append((
                    _expr_start_col(ltoks, i_tok - 1),
                    _expr_end_col(ltoks, i_tok + 1),
                ))

        if is_equality:
            for s, e in _find_eq_method_calls(ltoks):
                candidates.append((s, e))

            for s, e in _find_instanceof_spans(ltoks):
                candidates.append((s, e))

            def _overlaps(s, e):
                return any(not (e <= cs or ce <= s) for cs, ce in candidates)

            for s, e in _find_compound_bool_subexprs(ltoks):
                if not _overlaps(s, e):
                    candidates.append((s, e))
            for s, e in _find_bool_assignment_rhs(ltoks):
                if not _overlaps(s, e):
                    candidates.append((s, e))

        for i_tok, tok in enumerate(ltoks):
            if tok.value == '?' and i_tok > 0:
                prev = ltoks[i_tok - 1]
                nxt = ltoks[i_tok + 1] if i_tok + 1 < len(ltoks) else None
                # A `?` inside a generic type argument is a wildcard
                # (`Class<?>`, `Map<K, ?>`, `<? extends T>`, `<? super T>`),
                # not a ternary conditional. Folding it (`false?>`) corrupts
                # the line and steals PIT's occurrence index from the real
                # comparison. A genuine ternary `?` never follows `<`/`,` nor
                # precedes `>`/`extends`/`super`.
                if prev.value in ('<', ',') or (
                        nxt is not None and nxt.value in ('>', 'extends', 'super')):
                    continue
                end_col = prev.position[1] - 1 + len(prev.value)
                start_col = _expr_start_col(ltoks, i_tok - 1)
                # Dedup against a comparison that already spans the whole
                # condition: `msg != null ?` has `!=` captured above, so the
                # ternary must not re-add a truncated `null` phantom. The
                # containment check uses a start that spans through `==`/`!=`.
                cond_start = _cond_expr_start(ltoks, i_tok - 1)
                if not any(cond_start <= s and e <= end_col for s, e in candidates):
                    candidates.append((start_col, end_col))

        # Last resort only: a bare boolean-returning call used as the sole
        # condition (`if (x.isValid())`). Running this when real candidates
        # already exist would add non-boolean calls (method arguments) and
        # corrupt PIT's occurrence numbering.
        if is_equality and not candidates:
            fcr = _for_cond_range(ltoks)
            for s, e in _find_any_method_calls(ltoks):
                # In a for-header, only calls in the condition section are
                # conditionals; init/update calls (`for (it = values(); ...)`)
                # must not be folded.
                if fcr is not None and not (fcr[0] <= s and e <= fcr[1]):
                    continue
                candidates.append((s, e))

        # Multi-line braceless branch (`if (cond)\n body;`): a backward expression
        # scan from a body call crosses the condition's closing `)` (no `;`/`{`
        # separates header and body), producing a span that straddles the
        # boundary and swallows the whole statement -> `false;`/`true;`, which is
        # not a valid statement. Drop any candidate that crosses the condition
        # close; keep folds fully inside the condition or fully in the body. If
        # none remain, the fallback below folds the whole condition, preserving
        # `if (`, `)`, and the body.
        if "\n" in line:
            cspan = _branch_cond_span(ltoks)
            if cspan is not None:
                _, cend = cspan
                candidates = [(s, e) for (s, e) in candidates if e <= cend or s >= cend]

        candidates.sort(key=lambda x: x[0])
        if occ < len(candidates):
            s, e = candidates[occ]
            return line[:s] + val + line[e:]

        cspan = _branch_cond_span(ltoks)
        if cspan is not None:
            cstart, cend = cspan
            return line[:cstart] + val + line[cend:]
        m2 = re.search(r'(?:if|while)\s*\(([\s\S]+)\)', line)
        if m2:
            return line[:m2.start(1)] + val + line[m2.end(1):]
        m2 = re.search(r'\breturn\s+([\s\S]+);', line)
        if m2:
            return line[:m2.start(1)] + val + line[m2.end(1):]
        m2 = re.search(r'(\S+\([^)]*\))\s*\?', line)
        if m2:
            return line[:m2.start(1)] + val + line[m2.end(1):]

    if d == "removed negation":
        t = nth_token(ltoks, "-", occ)
        if t:
            return replace_at(line, t.position[1] - 1, 1, "")

    m = re.match(r"Changed increment from (-?\d+) to (-?\d+)", d)
    if m:
        old_v, new_v = int(m.group(1)), int(m.group(2))
        if old_v == 1 and new_v == -1:
            t = nth_token(ltoks, "++", occ)
            if t:
                return replace_at(line, t.position[1] - 1, 2, "--")
            t = nth_token(ltoks, "+=", occ)
            if t:
                return replace_at(line, t.position[1] - 1, 2, "-=")
        elif old_v == -1 and new_v == 1:
            t = nth_token(ltoks, "--", occ)
            if t:
                return replace_at(line, t.position[1] - 1, 2, "++")
            t = nth_token(ltoks, "-=", occ)
            if t:
                return replace_at(line, t.position[1] - 1, 2, "+=")
        if old_v + new_v == 0 and old_v != 0:
            if old_v < 0 < new_v:
                t = nth_token(ltoks, "-=", occ)
                if t:
                    return replace_at(line, t.position[1] - 1, 2, "+=")
            elif new_v < 0 < old_v:
                t = nth_token(ltoks, "+=", occ)
                if t:
                    return replace_at(line, t.position[1] - 1, 2, "-=")
        else:
            abs_old = str(abs(old_v))
            for i, t in enumerate(ltoks):
                if t.value == abs_old:
                    col = t.position[1] - 1
                    prev_val = ltoks[i - 1].value if i > 0 else ""
                    if old_v < 0 and prev_val == "-=":
                        return replace_at(line, ltoks[i - 1].position[1] - 1, 2, "+=")
                    elif old_v > 0 and prev_val == "+=":
                        return replace_at(line, ltoks[i - 1].position[1] - 1, 2, "-=")
                    elif old_v < 0 and prev_val == "-":
                        start = ltoks[i - 1].position[1] - 1
                    else:
                        start = col
                    end = col + len(abs_old)
                    return line[:start] + str(new_v) + line[end:]

    m = re.match(r"removed call to .+::(\w+)", d)
    if m:
        name = m.group(1)
        indent = line[: len(line) - len(line.lstrip())]
        span = _find_call_span(line, name)
        if span:
            start, end = span
            # Expression-lambda body is the removed void call
            # (`e -> handler(e)`): deleting the call leaves `e -> )` which
            # won't parse. Replace the body with an empty block `e -> {}`
            # (a valid do-nothing statement lambda) instead.
            if line[:start].rstrip().endswith('->'):
                return (line[:start] + "{}" + line[end:]
                        + "  // removed call to " + name + "()")
            # Full-statement void call: the call (plus an optional ';') is the
            # whole statement -> the mutant removes the entire statement.
            # Strip a trailing line comment first so `foo(); // note` still
            # counts as a full statement (not an embedded call).
            tail = re.sub(r'//.*$', '', line[end:]).strip()
            if tail in ("", ";"):
                # If the void call is the body of one or more switch-case /
                # default labels (a multi-line statement PITMuS captured with
                # its leading labels), collapsing the whole thing to a comment
                # deletes the labels and the switch no longer parses. Keep the
                # labels and neutralize just the call with an empty statement.
                prefix = line[:start]
                prefix_stripped = prefix.rstrip()
                is_switch_label = (prefix_stripped.endswith(':')
                                   and re.search(r'\bcase\b|\bdefault\b', prefix))
                if is_switch_label:
                    return prefix + ";  // removed call to " + name + "()"
                # Braceless single-statement branch body captured together with
                # its header (`if (c)\n call();`, `} else\n call();`,
                # `else if (c)\n <cast>.call();`): the removed call is the sole
                # body. Commenting the whole statement out deletes the header and
                # leaves a dangling branch (or drops a closing `}`). Keep the
                # header and neutralize the body with an empty statement. Detect
                # from the head of the joined statement so a dotted/cast receiver
                # chain in the prefix does not hide the branch.
                head = line.lstrip()
                starts_branch = re.match(
                    r'(\}\s*)?(else\b|(else\s+)?(if|while|for)\s*\()', head)
                if "\n" in prefix and starts_branch and "{" not in prefix:
                    nl = prefix.rindex("\n")
                    body_indent = re.match(r'\s*', line[nl + 1:]).group()
                    return (line[:nl + 1] + body_indent
                            + ";  // removed call to " + name + "()")
                return indent + "// removed call to " + name + "()"
            # Call embedded in a larger expression -> drop just this call.
            new_line = line[:start] + line[end:]
            if new_line.strip():
                return new_line.rstrip() + "  // removed call to " + name + "()"
            return indent + "// removed call to " + name + "()"
        # Call not locatable on this line (e.g. it spans multiple lines): defer
        # to the multiline/neighbour-line fallback instead of emitting a
        # comment-only no-op mutant.
        return line + " // MUTATED: " + d

    m = re.match(r"replaced (?:\w+ )?return value with (.+)", d) or \
        re.match(r"replaced (?:boolean|Boolean) return with (.+)", d) or \
        re.match(r"replaced (?:int|long|short|byte|char|float|double|Integer|Long|Short|Double|Float|Character|Boolean) return.*with (\S+)", d)
    if m:
        val = re.sub(r'\s+for\s+\S+::\S+$', '', m.group(1)).strip()
        if val == "&quot;&quot;" or val == '""':
            val = '""'
        elif val == "True":
            val = "Boolean.TRUE"
        elif val == "False":
            val = "Boolean.FALSE"
        elif (not val.endswith(")") and not val.endswith(";")
              and re.match(r'[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+$', val)):
            # A dotted *name* (e.g. Collections.emptyList) needs invoking; but a
            # numeric literal such as 0.0d / 0.0f also contains '.' and must not
            # get "()" appended.
            val += "()"
            # PIT names java.util helpers unqualified (`Collections.emptyList`),
            # but the source file may not import them -> use the fully-qualified
            # name so the spliced return compiles regardless of imports.
            if val.startswith("Collections."):
                val = "java.util." + val
        # Replace the whole `return <expr>;` statement. Find the statement's real
        # terminating ';' (ignoring ';' inside string literals or nested parens)
        # instead of a non-greedy regex that stops at the first ';', which could
        # be inside a string like `endsWith(">;")`.
        rm = re.search(r'\breturn\b', line)
        if rm:
            semi = _toplevel_semicolon(line, rm.end())
            if semi != -1:
                return line[:rm.start()] + 'return ' + val + ';' + line[semi + 1:]
        for i, t in enumerate(ltoks):
            if t.value == '->' and i + 1 < len(ltoks) and ltoks[i + 1].value != '{':
                start_col = ltoks[i + 1].position[1] - 1
                end_col = _expr_end_col(ltoks, i + 1)
                return line[:start_col] + val + line[end_col:]
        stripped = line.strip()
        if stripped == 'return' or stripped.startswith('return ') or stripped.startswith('return\t'):
            indent = line[: len(line) - len(line.lstrip())]
            return indent + 'return ' + val + ';'
        if re.match(r'\s*(?:public|private|protected|static|final|\w[\w<>,\[\]\s]*\s+\w+\s*\()', line):
            return line + " // return value replaced with " + val

    if "Changed switch default" in d:
        return line + " // switch default changed to first case"

    return line + " // MUTATED: " + d


def _leaves_block_comment_open(lines, start, end):
    """True when the text of lines[start..end] (1-based, inclusive) ends inside `/*`."""
    in_str = in_char = in_block = False
    for idx in range(start - 1, min(end, len(lines))):
        line = lines[idx]
        j, L = 0, len(line)
        while j < L:
            c = line[j]
            nxt = line[j + 1] if j + 1 < L else ''
            if in_block:
                if c == '*' and nxt == '/':
                    in_block = False
                    j += 2
                    continue
                j += 1
            elif in_str:
                if c == '\\':
                    j += 2
                    continue
                if c == '"':
                    in_str = False
                j += 1
            elif in_char:
                if c == '\\':
                    j += 2
                    continue
                if c == "'":
                    in_char = False
                j += 1
            elif c == '/' and nxt == '/':
                break
            elif c == '/' and nxt == '*':
                in_block = True
                j += 2
            elif c == '"':
                in_str = True
                j += 1
            elif c == "'":
                in_char = True
                j += 1
            else:
                j += 1
    return in_block


def _close_open_comment(lines, start, end):
    """Extend `end` until the span no longer ends inside an unterminated `/*`.

    A statement can be followed on its own line by a block comment that continues
    below it:

        int target = bi.getPosition() + bi.getIndex(); /*
                                     * Byte code position: relative -> absolute.
                                     */

    The statement really does end at the `;`, but cutting the span there emits Java
    that opens a comment and never closes it -- so the row does not compile. Pull the
    remaining comment lines in.
    """
    n = len(lines)
    while end < n and _leaves_block_comment_open(lines, start, end):
        end += 1
    return end


def find_statement_span(lines, target):
    """1-based inclusive [start, end] line range of the smallest Java statement
    containing line `target`. For single-line statements returns (target, target)."""
    n = len(lines)
    if not (0 < target <= n):
        return target, target
    s = target
    # When the mutated line is itself a continuation of a multi-line condition
    # (`&& property.equals(...)` under a wrapped `if (...)`), a full-line comment
    # between continuation lines must not stop the backward walk -- otherwise the
    # statement start (the `if (`) is never reached and the span runs to the end
    # of the method, corrupting the file ("class, interface, or enum expected").
    _cont_starts = ('&&', '||', '?', ':', '.', ')', ',')
    _target_is_continuation = lines[target - 1].lstrip().startswith(_cont_starts)
    while s > 1:
        raw = lines[s - 2]
        prev = re.sub(r'//[^\n]*$', '', raw).rstrip()
        if not prev:
            # A comment-only line (blank after stripping `//`, but non-blank in
            # the source) inside a multi-line condition is not a boundary.
            if _target_is_continuation and raw.strip():
                s -= 1
                continue
            break
        # A *trailing inline* block comment is not a boundary: `..., null /* note */`
        # is an ordinary continuation line of an argument list. Only a comment that
        # owns its line (Javadoc, or the tail of a multi-line block) separates a
        # declaration from what precedes it. Strip trailing inline comments and judge
        # the code underneath; keep looping for `f(/*a*/ x) /*b*/`.
        while prev.endswith('*/'):
            open_i = prev.rfind('/*')
            if open_i < 0:
                break            # comment opened on an earlier line -> real boundary
            before = prev[:open_i].rstrip()
            if not before:
                break            # the line is only a comment -> real boundary
            prev = before
        if prev[-1] in (';', '{', '}'):
            break
        # Do not walk across a Javadoc/block comment or an annotation into a
        # preceding declaration (e.g. a single-line method under @Override + Javadoc).
        if prev.endswith('*/'):
            break
        stripped = prev.lstrip()
        if stripped.startswith(('@', '*', '/*')):
            break
        s -= 1
    paren = brack = brace = 0
    # A `return`/`throw` statement is an *expression* statement: any `{` in it
    # opens an anonymous class or array initializer that is part of the
    # statement (e.g. `return new ClassFile() { ... };`), so it must not
    # terminate the span -- only the trailing `;` does. Track brace depth and
    # descend through such braces instead of stopping at the first `{`.
    expr_stmt = bool(re.match(r'\s*(return|throw)\b', lines[s - 1]))
    in_str = in_char = in_block = False
    for i in range(s - 1, n):
        line = lines[i]
        j = 0
        L = len(line)
        while j < L:
            c = line[j]
            nxt = line[j + 1] if j + 1 < L else ''
            if in_block:
                if c == '*' and nxt == '/':
                    in_block = False
                    j += 2
                    continue
                j += 1
                continue
            if in_str:
                if c == '\\':
                    j += 2
                    continue
                if c == '"':
                    in_str = False
                j += 1
                continue
            if in_char:
                if c == '\\':
                    j += 2
                    continue
                if c == "'":
                    in_char = False
                j += 1
                continue
            if c == '/' and nxt == '/':
                break
            if c == '/' and nxt == '*':
                in_block = True
                j += 2
                continue
            if c == '"':
                in_str = True
                j += 1
                continue
            if c == "'":
                in_char = True
                j += 1
                continue
            if c == '(':
                paren += 1
            elif c == ')':
                paren -= 1
            elif c == '[':
                brack += 1
            elif c == ']':
                brack -= 1
            elif c == ';' and paren == 0 and brack == 0 and brace == 0:
                return s, _close_open_comment(lines, s, i + 1)
            elif c == '{' and paren == 0 and brack == 0:
                if expr_stmt:
                    brace += 1
                else:
                    return s, _close_open_comment(lines, s, i + 1)
            elif c == '}' and paren == 0 and brack == 0 and brace > 0:
                brace -= 1
            j += 1
    return s, n


class _AdjTok:
    __slots__ = ('value', 'position')

    def __init__(self, value, position):
        self.value = value
        self.position = position


def apply_mutation_multiline(lines, stmt_tokens, desc, occ, stmt_start, stmt_end,
                             mut_line=None, int_locals=frozenset()):
    """Apply `desc` to the multi-line statement on lines [stmt_start..stmt_end] by
    feeding `apply_mutation` the joined statement text with token positions adjusted
    to index into that joined string. Returns (stmt_start, stmt_end, new_text) or None.
    `new_text` may itself contain newlines and replaces the content of those lines."""
    line_starts = []
    offset = 0
    for i in range(stmt_start - 1, stmt_end):
        line_starts.append(offset)
        offset += len(lines[i]) + 1
    joined = "\n".join(lines[stmt_start - 1:stmt_end])

    adjusted = []
    for t in stmt_tokens:
        if not t.position:
            continue
        row, col = t.position
        rel = row - stmt_start
        if 0 <= rel < len(line_starts):
            adjusted.append(_AdjTok(t.value, (1, line_starts[rel] + col)))

    fallback_marker = "// MUTATED: " + desc.strip()

    # PIT's occurrence index is per source LINE, but the joined statement may
    # span several lines each carrying their own conditionals (a wrapped
    # `if (a && b && c.equals(...))`). Selecting the occ-th candidate across the
    # whole statement would fold the wrong sub-expression (line 96's `a` instead
    # of line 98's `c.equals`). Translate the per-line occ into the global occ by
    # walking global candidates and keeping only those whose fold lands on the
    # mutation line's slice of the joined string.
    if mut_line is not None and stmt_start <= mut_line <= stmt_end and stmt_end > stmt_start:
        rel = mut_line - stmt_start
        win_lo = line_starts[rel]
        win_hi = line_starts[rel + 1] if rel + 1 < len(line_starts) else len(joined) + 1
        seen = 0
        for g in range(len(adjusted) + 4):
            out = apply_mutation(joined, adjusted, desc, g, int_locals)
            if out is None or out.endswith(fallback_marker) or out.strip() == joined.strip():
                break
            cs = next((k for k in range(min(len(joined), len(out))) if joined[k] != out[k]),
                      min(len(joined), len(out)))
            if win_lo <= cs < win_hi:
                if seen == occ:
                    return (stmt_start, stmt_end, out)
                seen += 1

    result = apply_mutation(joined, adjusted, desc, occ, int_locals)

    if result.endswith(fallback_marker):
        return None
    if result.strip() == joined.strip():
        return None
    return (stmt_start, stmt_end, result)


def apply_mutation_with_fallback(lines, all_tokens, lineno, desc, occ=0, spans=None):
    """Returns (start_line, end_line, mutated_text). For single-line mutations
    start == end and mutated_text is one line. For multi-line, mutated_text replaces
    the content of lines [start..end] and may itself contain newlines.

    `spans` is the method-span list from load_source(); pass it so additive
    mutators can tell an `int`-local `i++` (compiled to `iinc`, never a math
    target) from a field/array/wide increment (compiled to a real add). Omitting
    it only costs that precision -- see int_locals_in_span."""
    if not (0 < lineno <= len(lines)):
        return lineno, lineno, ""
    fallback_marker = "// MUTATED: " + desc.strip()
    int_locals = (int_locals_in_span(lines, find_span_for_line(spans, lineno))
                  if spans else frozenset())

    s, e = find_statement_span(lines, lineno)
    if e > s:
        stmt_tokens = [t for t in all_tokens
                       if t.position and s <= t.position[0] <= e]
        ml = apply_mutation_multiline(lines, stmt_tokens, desc, occ, s, e,
                                      mut_line=lineno, int_locals=int_locals)
        if ml is not None:
            return ml

    line = lines[lineno - 1]
    ltoks = tokens_on_line(all_tokens, lineno)
    result = apply_mutation(line, ltoks, desc, occ, int_locals)
    if not result.endswith(fallback_marker) and result.strip() != line.strip():
        return lineno, lineno, result

    for offset in (1, 2, -1, 3, -2, 4, 5):
        target = lineno + offset
        if not (0 < target <= len(lines)):
            continue
        tline = lines[target - 1]
        ttoks = tokens_on_line(all_tokens, target)
        tresult = apply_mutation(tline, ttoks, desc, 0, int_locals)
        if tresult.endswith(fallback_marker):
            continue
        if tresult.strip() == tline.strip():
            continue
        return target, target, tresult
    return lineno, lineno, result


# A (possibly package-qualified) JVM binary class name: Java identifiers joined
# by '.', with '$' allowed for nested classes. Used to reject display-name text
# that appears outside the structured [class:...] field.
_JAVA_FQN_RE = re.compile(r'[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*\Z')

# Any "[segment:...]" field marks the entry as a JUnit Platform unique ID.
_PLATFORM_SEGMENT_RE = re.compile(r'\[[a-z][a-z-]*:')


def _test_class_to_java_file(fqcn):
    """Map a fully-qualified test class to its source-file name, or ``None``.

    ``org.example.FooTest``         -> ``FooTest.java``
    ``org.example.Foo$InnerTest``   -> ``Foo.java``   (nested class lives in the
                                       top-level class's source file)
    Returns ``None`` when ``fqcn`` is not a well-formed class name, so callers can
    treat it as explicitly unresolved rather than emit a bogus path.
    """
    fqcn = (fqcn or "").strip()
    if not _JAVA_FQN_RE.match(fqcn):
        return None
    simple = fqcn.rsplit(".", 1)[-1]      # drop package
    top_level = simple.split("$", 1)[0]   # nested class -> enclosing source file
    if not top_level:
        return None
    return top_level + ".java"


# PIT writes test provenance in one of two XML dialects, selected by the
# fullMutationMatrix option -- a report uses one or the other, never both:
#
#   fullMutationMatrix=true : <killingTests>/<coveringTests>, '|'-separated lists
#   default (PIT 1.22)      : <killingTest>/<coveringTest>,  one test per element
#
# Reading only the plural form silently drops all provenance from a default report.
_TEST_ELEMENT_NAMES = {
    "killing": ("killingTests", "killingTest"),
    "covering": ("coveringTests", "coveringTest"),
}


def collect_test_ids(mut, kind):
    """Gather ``kind`` ("killing"/"covering") test identifiers from a <mutation>.

    Uses ``findall`` rather than ``findtext`` because the element may repeat.
    The plural elements already hold a ``|``-separated list, so identifiers are
    de-duplicated individually -- not per element -- with first-seen order kept.
    """
    seen = []
    for name in _TEST_ELEMENT_NAMES[kind]:
        for element in mut.findall(name):
            for value in (element.text or "").split("|"):
                value = value.strip()
                if value and value not in seen:
                    seen.append(value)
    return "|".join(seen)


_TEST_ELEMENT_RE = re.compile(r"<(?:killing|covering|succeeding)Test(s?)[ >]")


def detect_test_dialect(xml_path):
    """Report which test-provenance dialect a mutations.xml uses.

    ``"matrix"`` (plural), ``"single"`` (singular), ``"mixed"``, or ``"none"`` when
    the report carries no test elements at all -- which lets callers tell "PIT
    recorded no tests" apart from "we failed to read the ones it recorded".
    """
    found = set()
    try:
        with open(xml_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                for m in _TEST_ELEMENT_RE.finditer(line):
                    found.add("matrix" if m.group(1) else "single")
                if len(found) == 2:
                    return "mixed"
    except OSError:
        return "none"
    return found.pop() if found else "none"


def extract_test_files(test_str):
    """Resolve PIT killing/covering test identifiers to test source-file names.

    Handles both identifier encodings PIT emits:

    * **JUnit Platform** unique IDs (PIT 1.22 + JUnit 5), e.g.
      ``[engine:junit-jupiter]/[class:org.example.FooTest]/[method:bar()]``. The
      class is read from the structured ``[class:...]`` segment, so parameterized
      display names never leak in.
    * **Legacy** ``testMethod(org.example.FooTest)`` form.
    * **Plain** fully-qualified class names, e.g. ``org.example.FooTest``, which
      PIT emits at class-level granularity. Checked last, so the two structured
      encodings are never misread as one of these.

    Returns a ``|``-separated, sorted list of ``<TopLevelClass>.java`` names, or
    ``""`` when nothing resolves. Malformed class segments are dropped (not turned
    into an incorrect path), so an empty result means "no resolvable test class".
    """
    if not test_str:
        return ""
    files = set()
    for entry in test_str.split("|"):
        m = re.search(r'\[class:([^\]]+)\]', entry)
        if not m:
            if _PLATFORM_SEGMENT_RE.search(entry):
                # A JUnit Platform identifier with no [class:...] is explicitly
                # unresolved. Do NOT fall back to the legacy "(...)" parser here:
                # on a Platform id the parentheses hold the method's *parameter
                # types*, so it would record production classes (for example
                # Document$OutputSettings) as though they were test files.
                continue
            m = re.search(r'\(([^)]+)\)', entry)
        if m:
            candidate = m.group(1)
        else:
            # Plain fully-qualified class name (class-level granularity), e.g.
            # "com.example.FooTest" -- no [class:...] segment and no "(...)".
            # Checked last so the two structured encodings still win.
            candidate = entry.strip()
            # A bare word like "testFoo" has no package, so it is not a
            # resolvable class name; guessing would fabricate a file path.
            if "." not in candidate:
                continue
            # The source file is named after the TOP-LEVEL class, so take the
            # first capitalised segment and ignore everything after it: by Java
            # convention package segments are lowercase and class names are not.
            # Whatever follows the first capitalised segment is a nested class
            # or a method, and neither has a file of its own --
            #   com.example.FooTest.testBar    -> FooTest.java  (not testBar)
            #   com.example.OuterTest.InnerTest -> OuterTest.java
            # Taking the last segment instead would name a file that does not
            # exist, which is worse than recording nothing. An all-lowercase
            # name has no capitalised segment and is left alone.
            segments = candidate.split(".")
            for i, segment in enumerate(segments):
                if segment[:1].isupper():
                    candidate = ".".join(segments[:i + 1])
                    break
        java_file = _test_class_to_java_file(candidate)
        if java_file:
            files.add(java_file)
    return "|".join(sorted(files))


def _mutation_sort_key(m):
    blocks_vals = [int(b.text) for b in m.findall("blocks/block") if (b.text or "").lstrip("-").isdigit()]
    idx_vals = [int(x.text) for x in m.findall("indexes/index") if (x.text or "").lstrip("-").isdigit()]
    first_block = blocks_vals[0] if blocks_vals else 0
    first_idx = idx_vals[0] if idx_vals else 0
    return (
        m.findtext("mutatedClass", ""),
        m.findtext("mutatedMethod", ""),
        m.findtext("methodDescription", ""),
        int(m.findtext("lineNumber", "0") or 0),
        first_block,
        first_idx,
    )


# Re-export everything, including the _private helpers the front-ends call.
__all__ = [
    "COND_BOUNDARY_OPCODES",
    "COND_OPCODES",
    "INVOKE_OPCODES",
    "MATH_OPCODES",
    "RETURN_OPCODES",
    "_AdjTok",
    "_OPERAND_STOP",
    "_RELOPS",
    "_SWITCH_LABEL_RE",
    "_SWITCH_TERM_RE",
    "_branch_cond_span",
    "_cond_expr_start",
    "_expr_end_col",
    "_expr_start_col",
    "_find_any_method_calls",
    "_find_bool_assignment_rhs",
    "_find_brace_open_before",
    "_find_bytecode_switch",
    "_find_call_span",
    "_find_compound_bool_subexprs",
    "_find_eq_method_calls",
    "_find_instanceof_spans",
    "_find_method_end",
    "_find_switch_block",
    "_first_body_line",
    "_for_cond_range",
    "_generic_bracket_indices",
    "_hoist_sideeffect_cond",
    "_is_concat_plus",
    "_is_leaf_bool",
    "_leading_cond_paren_span",
    "_line_for_offset",
    "_mutation_sort_key",
    "_operand_left_start",
    "_operand_right_end",
    "_parse_switch_segments",
    "_range_has_toplevel",
    "_switch_body_terminated",
    "_switch_scan_braces",
    "_toplevel_semicolon",
    "_type_end_col",
    "apply_mutation",
    "apply_mutation_multiline",
    "apply_mutation_with_fallback",
    "extract_javadoc",
    "int_locals_in_span",
    "extract_method_spans",
    "collect_test_ids",
    "detect_test_dialect",
    "extract_test_files",
    "find_span_for_line",
    "find_statement_span",
    "load_source",
    "load_switch_tables",
    "nth_gt_run",
    "nth_token",
    "nth_token_in",
    "parse_switch_tables",
    "reconstruct_switch_default",
    "replace_at",
    "tokens_on_line",
]
