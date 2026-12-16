"""Structural summaries of large changed JSON files for a review prompt (#393).

Checking invariants across a dashboard-style JSON of a few thousand lines took a reviewer
several grep passes, and Copilot's ranged reads come back without line numbers (about 20 KB a
call).  A shell with only jq isn't one (Copilot's read-only auto-approvals come with it, and jq
reads the turn's environment), so agent-bus summarizes such files itself, at prompt time, from
the head's copy (settled with codex in t-e0a251, P3):

- the files: changed ``.json`` files the copy holds as regular files, over DATA_LINES lines or
  DATA_BYTES bytes (worker's thresholds), read whole at the head, at most READ_MAX bytes each and
  PROMPT_READ_MAX for a prompt, at most MAX_FILES of them;
- per file, at most FILE_CHARS characters, its header line included, in this order: repeated
  identifiers (ID_KEYS, among the object elements of one array, strings or integers, types
  kept apart), each with the line its element starts at; the diff's added-line ranges (up to
  MAX_RANGES), each with the innermost array element, at most two arrays deep, that holds it and
  that element's lines; and the shape, key paths with types and array lengths through depth two;
- only strict JSON: a file that doesn't parse (comments and trailing commas included), has a
  duplicate object member or a non-finite number, isn't UTF-8 or is over a limit gets one line
  saying why, and no structural claim.

The line numbers come from the stdlib's pure-Python scanner with ``parse_array`` wrapped to record
each element's offsets; if that fails (a file nested too deep for it), the summary is made from a
plain parse and leaves the line numbers out.  Everything is in document order, so the same file
and diff give the same text.  Python stdlib only.
"""

from __future__ import annotations

import bisect
import json
import json.decoder
import json.scanner
import os
import re
import stat
from dataclasses import dataclass, field

ID_KEYS = ("id", "uid", "refId")
READ_MAX = 1 << 20
PROMPT_READ_MAX = 4 << 20
MAX_FILES = 4
FILE_CHARS = 1024
BLOCK_CHARS = 4096
MAX_RANGES = 3
MAX_AT = 4  # elements named on one repeat row
ARRAY_LEVELS = 2  # how many arrays deep an element can be to locate a changed range
VALUE_CHARS = 60
LINE_CHARS = 300


class Skip(Exception):
    """Why a file gets no summary: a short reason of agent-bus's own (no file text but its
    parser's message)."""


class _Arr(list):
    """A parsed JSON array, with each element's (start, end) offsets when the scanner gave them."""
    spans: list[tuple[int, int]] | None = None


def _decoder(offsets: bool) -> json.JSONDecoder:
    """A strict decoder: a duplicate object member or NaN/Infinity is refused (Skip).
    ``offsets``: arrays come back as _Arr with their elements' offsets (pure-Python scanner)."""
    def pairs(items: list) -> dict:
        out: dict = {}
        for k, v in items:
            if k in out:
                raise Skip(f"a duplicate object member {_q(k)}")
            out[k] = v
        return out

    def constant(name: str):
        raise Skip(f"a non-finite number ({name})")

    dec = json.JSONDecoder(object_pairs_hook=pairs, parse_constant=constant)
    if offsets:
        def parse_array(s_and_end, scan_once):
            spans: list[tuple[int, int]] = []

            def rec(s, i):
                value, end = scan_once(s, i)
                spans.append((i, end))
                return value, end
            values, end = json.decoder.JSONArray(s_and_end, rec)
            arr = _Arr(values)
            arr.spans = spans
            return arr, end
        dec.parse_array = parse_array
        dec.scan_once = json.scanner.py_make_scanner(dec)
    return dec


def parse(text: str) -> tuple[object, bool]:
    """``text`` parsed as strict JSON: (the value, whether its arrays carry offsets).  Skip
    when it isn't strict JSON."""
    try:
        try:
            return _decoder(True).decode(text), True
        except (Skip, json.JSONDecodeError):
            raise
        except Exception:  # noqa: BLE001 (RecursionError or the like: no offsets, still a summary)
            pass
        return _decoder(False).decode(text), False
    except json.JSONDecodeError as e:
        raise Skip(f"not strict JSON ({e.msg} at line {e.lineno} column {e.colno})") from None
    except RecursionError:
        raise Skip("nested too deep to parse") from None


def _q(s: object) -> str:
    """A key or value as JSON text, cut to VALUE_CHARS: escaped, so it is one line."""
    out = json.dumps(s, ensure_ascii=False)
    return out if len(out) <= VALUE_CHARS else out[:VALUE_CHARS] + "..."


def _ptr(parent: str, key: object) -> str:
    """A JSON Pointer (RFC 6901) one step below ``parent``."""
    return parent + "/" + str(key).replace("~", "~0").replace("/", "~1")


def _shown(ptr: str) -> str:
    """A pointer as shown: the root's empty one by name, any other escaped to one line."""
    return "(root)" if ptr == "" else json.dumps(ptr, ensure_ascii=False)[1:-1]


def _type(v: object) -> str:
    if isinstance(v, dict):
        return "object"
    if isinstance(v, list):
        return "array"
    if isinstance(v, str):
        return "string"
    if isinstance(v, bool):
        return "boolean"
    if v is None:
        return "null"
    return "number"


def _span(lengths: list[int]) -> str:
    lo, hi = min(lengths), max(lengths)
    return f"{lo}" if lo == hi else f"{lo}-{hi}"


def _kinds(values: list) -> str:
    """The types of ``values`` (one path's instances), arrays with their lengths."""
    out: list[str] = []
    for v in values:
        t = _type(v)
        if t not in out:
            out.append(t)
    return "|".join(f"array({_span([len(v) for v in values if isinstance(v, list)])})" if t == "array" else t
                    for t in out)


def _members(nodes: list) -> list[tuple[str, list]]:
    """The members of the objects among ``nodes``, first-seen order, each with its values."""
    out: dict[str, list] = {}
    for n in nodes:
        if isinstance(n, dict):
            for k, v in n.items():
                out.setdefault(k, []).append(v)
    return list(out.items())


def _describe(ptr: str, nodes: list) -> tuple[str, list[tuple[str, list]]]:
    """One shape line for ``nodes`` (every instance at ``ptr``) and the containers below it:
    an array's elements under "<ptr>/*", an object's members by key."""
    head = f"{_shown(ptr)}: {_kinds(nodes)}"
    elements = [e for n in nodes if isinstance(n, list) for e in n]
    objects = [n for n in nodes if isinstance(n, dict)]
    below: list[tuple[str, list]] = []
    if elements:
        head += f" of {_kinds(elements)}"
        objects = [e for e in elements if isinstance(e, dict)]
        if any(isinstance(e, list) for e in elements):
            below.append((ptr + "/*", [e for e in elements if isinstance(e, list)]))
        ptr += "/*"
    if objects:
        members = _members(objects)
        head += "; members: " + ", ".join(
            f"{_q(k)}{'' if len(vs) == len(objects) else '?'} {_kinds(vs)}" for k, vs in members)
        below += [(_ptr(ptr, k), [v for v in vs if isinstance(v, (dict, list))]) for k, vs in members]
    below = [(p, vs) for p, vs in below if vs]
    if len(head) > LINE_CHARS:
        head = head[:LINE_CHARS] + " [...]"
    return head, below


def shape(doc: object) -> list[str]:
    """The key paths through depth two: a line for the root, and one for each container a level
    below it (its members are depth two)."""
    line, below = _describe("", [doc])
    out = [line]
    for p, nodes in below:
        if any(nodes):  # an empty container's line would only repeat the line above
            out.append(_describe(p, nodes)[0])
    return out


@dataclass
class _Found:
    repeats: list[tuple[str, str, list[tuple[str, int | None]]]] = field(default_factory=list)
    elements: list[tuple[int, int, int, str, str]] = field(default_factory=list)  # lines, level, ptr, id


def _walk(doc: object, line_of) -> _Found:
    """The repeated identifiers among each array's object elements, and the array elements at
    most ARRAY_LEVELS arrays deep with their lines (when the parse kept offsets)."""
    found = _Found()
    stack: list[tuple[object, str, int]] = [(doc, "", 0)]
    order: list[tuple[str, object, int]] = []  # depth-first, document order
    while stack:
        node, ptr, level = stack.pop()
        order.append((ptr, node, level))
        if isinstance(node, dict):
            stack.extend((v, _ptr(ptr, k), level) for k, v in reversed(list(node.items())))
        elif isinstance(node, list):
            stack.extend((v, _ptr(ptr, i), level + 1) for i, v in reversed(list(enumerate(node))))
    for ptr, node, level in order:
        if not isinstance(node, list):
            continue
        spans = node.spans if isinstance(node, _Arr) else None
        at = (lambda i: line_of(spans[i][0])) if spans and line_of else (lambda i: None)  # noqa: E731
        if spans and line_of and level < ARRAY_LEVELS:
            for i, e in enumerate(node):
                ident = next((f"{k} {_q(e[k])}" for k in ID_KEYS if isinstance(e, dict) and _ident(e.get(k))), "")
                found.elements.append((line_of(spans[i][0]), line_of(spans[i][1] - 1), level + 1,
                                       _ptr(ptr, i), ident))
        for key in ID_KEYS:
            groups: dict[tuple[str, object], list[int]] = {}
            for i, e in enumerate(node):
                if isinstance(e, dict) and _ident(e.get(key)):
                    groups.setdefault((_type(e[key]), e[key]), []).append(i)
            for (_, value), idx in groups.items():
                if len(idx) > 1:
                    found.repeats.append((ptr, f"{_q(key)} {_q(value)}", [(_ptr(ptr, i), at(i)) for i in idx]))
    return found


def _ident(v: object) -> bool:
    return (isinstance(v, str) and v != "") or (isinstance(v, int) and not isinstance(v, bool))


def changed_ranges(lines: list[int]) -> list[tuple[int, int]]:
    """The added lines' numbers at the head as ranges of consecutive lines, in diff order."""
    out: list[tuple[int, int]] = []
    for n in lines:
        if out and n == out[-1][1] + 1:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return out


def summarize(text: str, added: list[int]) -> list[str]:
    """The summary lines of a JSON file's ``text`` (at the head), with the diff's ``added``
    head line numbers; Skip when it gets none."""
    doc, offsets = parse(text)
    line_of = None
    if offsets:
        breaks = [m.start() for m in re.finditer("\n", text)]
        line_of = lambda off: bisect.bisect_left(breaks, off) + 1  # noqa: E731
    found = _walk(doc, line_of)
    out: list[str] = []
    for ptr, what, at in found.repeats:
        where = ", ".join(_shown(p) + (f" (line {n})" if n else "") for p, n in at[:MAX_AT])
        more = f", and {len(at) - MAX_AT} more" if len(at) > MAX_AT else ""
        out.append(f"repeated in {_shown(ptr)}: {what} at {where}{more}")
    ranges = changed_ranges(added)
    for a, b in ranges[:MAX_RANGES]:
        lines = f"line {a}" if a == b else f"lines {a}-{b}"
        held = [e for e in found.elements if e[0] <= a and e[1] >= b]
        if held:
            s, e, _, ptr, ident = max(held, key=lambda x: (x[2], -(x[1] - x[0])))
            out.append(f"changed {lines}: in {_shown(ptr)} (lines {s}-{e}{', ' + ident if ident else ''})")
        else:
            out.append(f"changed {lines}")
    if len(ranges) > MAX_RANGES:
        out.append(f"[{len(ranges) - MAX_RANGES} more changed ranges: see the diff]")
    out += ["shape " + s for s in shape(doc)]
    return out


def _cap(lines: list[str], limit: int) -> list[str]:
    """``lines`` cut to whole lines within ``limit`` characters (newlines counted), the count
    of the rest included."""
    if sum(len(line) + 1 for line in lines) <= limit:
        return lines
    kept = list(lines)
    while kept:
        kept.pop()
        rest = len(lines) - len(kept)
        note = f"[... {rest} more line{'s' if rest != 1 else ''} of this summary not shown]"
        if sum(len(line) + 1 for line in kept) + len(note) + 1 <= limit:
            return kept + [note]
    return []


def candidates(copy: str, files: list[str], small_lines: int, small_bytes: int) -> list[str]:
    """Of the changed ``files`` (paths in the copy at ``copy``), the large ``.json`` ones the
    copy holds as regular files: over ``small_lines`` lines or ``small_bytes`` bytes."""
    out = []
    for path in files:
        if not path.lower().endswith(".json"):
            continue
        full = os.path.join(copy, path)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > small_bytes:
            out.append(path)
            continue
        try:
            with open(full, "rb") as f:
                if f.read(small_bytes + 1).count(b"\n") > small_lines:
                    out.append(path)
        except OSError:
            continue
    return out


def block(copy: str, files: list[tuple[str, list[int]]]) -> str:
    """The summaries of ``files`` ((path in the copy, the diff's added head lines), large JSON
    files from ``candidates``, in diff order), each under a header line; "" for none."""
    parts: list[str] = []
    read = 0
    size = 0
    for n, (path, added) in enumerate(files):
        if n == MAX_FILES:
            rest = len(files) - n
            parts.append(f"[{rest} more large JSON file{'s' if rest != 1 else ''} not summarized: "
                         f"at most {MAX_FILES} a prompt]")
            break
        name = _q(path)[1:-1]
        full = os.path.join(copy, path)
        try:
            st = os.stat(full)
            if st.st_size > READ_MAX:
                raise Skip(f"over {READ_MAX >> 20} MiB ({st.st_size:,} bytes)")
            if read + st.st_size > PROMPT_READ_MAX:
                raise Skip(f"over this prompt's {PROMPT_READ_MAX >> 20} MiB read limit")
            with open(full, "rb") as f:
                data = f.read(READ_MAX + 1)
            read += len(data)
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                raise Skip("not UTF-8") from None
            lines = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
            header = f"{name} ({lines:,} lines, {len(data):,} bytes):"
            part = [header] + _cap(["  " + line for line in summarize(text, added)], FILE_CHARS - len(header) - 1)
        except Skip as e:
            part = [f"{name}: not summarized: {e}"]
        except OSError:
            part = [f"{name}: not summarized: it could not be read"]
        text = "\n".join(part)
        if size + len(text) + 1 > BLOCK_CHARS:
            rest = len(files) - n
            parts.append(f"[{rest} more large JSON file{'s' if rest != 1 else ''} not summarized: "
                         f"this block's {BLOCK_CHARS:,} characters are used]")
            break
        parts.append(text)
        size += len(text) + 1
    return "\n".join(parts)
