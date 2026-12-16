"""Structural summaries of large changed JSON files for a review prompt (#393).

Checking invariants across a dashboard-style JSON of a few thousand lines took a reviewer
several grep passes, and Copilot's ranged reads come back without line numbers (about 20 KB a
call).  A shell with only jq isn't one (Copilot's read-only auto-approvals come with it, and jq
reads the turn's environment), so agent-bus summarizes such files itself, at prompt time, from
the head's copy (settled with codex in t-e0a251, P3):

- the files: changed ``.json`` files the copy holds as regular files, over DATA_LINES lines or
  DATA_BYTES bytes (worker's thresholds), read whole at the head, at most READ_MAX bytes each and
  PROMPT_READ_MAX for a prompt (the reads that find which files are large included), at most
  MAX_FILES of them;
- per file, at most FILE_BYTES bytes of UTF-8, its header line included, in this order: repeated
  identifiers (ID_KEYS, among the object elements of one array, strings or integers, types
  kept apart), each with the line its element starts at; the diff's added-line ranges (up to
  MAX_RANGES), each with the innermost array element, at most two arrays deep, that holds it and
  no sibling shares a line of, and that element's lines; and the shape, key paths with types and
  array lengths through depth two; the whole block at most BLOCK_BYTES;
- only strict JSON: a file that doesn't parse (comments and trailing commas included), has a
  duplicate object member, a non-finite number or a number Python won't convert, isn't UTF-8 or
  is over a limit gets one line saying why, and no structural claim.

The line numbers come from the stdlib's pure-Python scanner with ``parse_array`` wrapped to record
each element's offsets; if that fails (a file nested too deep for it), the summary is made from a
plain parse and leaves the line numbers out.  The walk keeps each node's path as a link to its
parent's (codex-1 of t-8c97d8: whole pointers for every node of a file with a long key took
gigabytes), and spells out a pointer, cut short, only for a row it shows.  Everything is in
document order, so the same file and diff give the same text.  Python stdlib only.
"""

from __future__ import annotations

import bisect
import json
import json.decoder
import json.scanner
import os
import re
import stat

ID_KEYS = ("id", "uid", "refId")
READ_MAX = 1 << 20
PROMPT_READ_MAX = 4 << 20
MAX_FILES = 4
FILE_BYTES = 1024
BLOCK_BYTES = 4096
NOTICE_ROOM = 160  # kept free in the block for its closing notice
MIN_PART = 160  # a file's summary is left out, with a notice, rather than cut below this
MAX_RANGES = 3
MAX_AT = 4  # elements named on one repeat row
MAX_ROWS = 64  # repeat rows kept (more are counted)
ARRAY_LEVELS = 2  # how many arrays deep an element can be to locate a changed range
VALUE_CHARS = 60
STEP_CHARS = 40  # one pointer step as shown
POINTER_CHARS = 160
LINE_CHARS = 300


class Skip(Exception):
    """Why a file gets no summary: a short reason of agent-bus's own (no file text but its
    parser's message)."""


class _Arr(list):
    """A parsed JSON array, with each element's (start, end) offsets when the scanner gave them."""
    spans: list[tuple[int, int]] | None = None


def _safe(text: str) -> str:
    """``text`` with any lone surrogate (from a JSON escape such as \\ud800) escaped, so it encodes
    as UTF-8 (codex-4 of t-8c97d8)."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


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


def _strict(text: str, offsets: bool):
    """``text`` parsed by _decoder(``offsets``); Skip for anything but strict JSON Python can
    hold.  A RecursionError is left to the caller."""
    try:
        return _decoder(offsets).decode(text)
    except json.JSONDecodeError as e:
        raise Skip(f"not strict JSON ({e.msg} at line {e.lineno} column {e.colno})") from None
    except ValueError:  # an integer past Python's digit limit (codex-3 of t-8c97d8)
        raise Skip("a number too long to convert") from None


def parse(text: str) -> tuple[object, bool]:
    """``text`` parsed as strict JSON: (the value, whether its arrays carry offsets).  Skip
    when it isn't strict JSON, or can't be parsed at all."""
    try:
        return _strict(text, True), True
    except Skip:
        raise
    except Exception:  # noqa: BLE001 (RecursionError or the like: no offsets, still a summary)
        pass
    try:
        return _strict(text, False), False
    except Skip:
        raise
    except RecursionError:
        raise Skip("nested too deep to parse") from None
    except Exception as e:  # noqa: BLE001
        raise Skip(f"it could not be parsed ({type(e).__name__})") from None


def _q(s: object) -> str:
    """A key or value as JSON text, cut to VALUE_CHARS: escaped, so it is one line."""
    if isinstance(s, str) and len(s) > VALUE_CHARS:
        return _safe(json.dumps(s[:VALUE_CHARS], ensure_ascii=False)[:-1]) + '..."'
    out = _safe(json.dumps(s, ensure_ascii=False))
    return out if len(out) <= VALUE_CHARS else out[:VALUE_CHARS] + "..."


def _step(key: object) -> str:
    """One JSON Pointer (RFC 6901) step, cut to STEP_CHARS for showing."""
    k = str(key) if not isinstance(key, str) or len(key) <= STEP_CHARS else key[:STEP_CHARS] + "..."
    return "/" + k.replace("~", "~0").replace("/", "~1")


def _pointer(path) -> str:
    """The pointer of a ``path`` link ((parent link, key), or None for the root), as shown: the
    root's empty one by name, any other escaped to one line and cut to POINTER_CHARS."""
    steps: list[str] = []
    while path is not None:
        path, key = path
        steps.append(_step(key))
    if not steps:
        return "(root)"
    out = _safe(json.dumps("".join(reversed(steps)), ensure_ascii=False)[1:-1])
    return out if len(out) <= POINTER_CHARS else out[:POINTER_CHARS] + "..."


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


def _describe(path, nodes: list) -> tuple[str, list[tuple[object, list]]]:
    """One shape line for ``nodes`` (every instance at ``path``, a link with "*" for any
    element) and the containers below it: an array's elements under "*", an object's members."""
    head = f"{_pointer(path)}: {_kinds(nodes)}"
    elements = [e for n in nodes if isinstance(n, list) for e in n]
    objects = [n for n in nodes if isinstance(n, dict)]
    below: list[tuple[object, list]] = []
    if elements:
        head += f" of {_kinds(elements)}"
        objects = [e for e in elements if isinstance(e, dict)]
        if any(isinstance(e, list) for e in elements):
            below.append(((path, "*"), [e for e in elements if isinstance(e, list)]))
        path = (path, "*")
    if objects:
        members = _members(objects)
        shown = []
        size = len(head)
        for k, vs in members:
            item = f"{_q(k)}{'' if len(vs) == len(objects) else '?'} {_kinds(vs)}"
            shown.append(item)
            size += len(item) + 2
            if size > LINE_CHARS:
                break
        head += "; members: " + ", ".join(shown)
        below += [((path, k), [v for v in vs if isinstance(v, (dict, list))]) for k, vs in members]
    below = [(p, vs) for p, vs in below if vs]
    if len(head) > LINE_CHARS:
        head = head[:LINE_CHARS] + " [...]"
    return head, below


def shape(doc: object) -> list[str]:
    """The key paths through depth two: a line for the root, and one for each container a level
    below it (its members are depth two)."""
    line, below = _describe(None, [doc])
    out = [line]
    for p, nodes in below:
        if any(nodes):  # an empty container's line would only repeat the line above
            out.append(_describe(p, nodes)[0])
    return out


def _ident(v: object) -> bool:
    return (isinstance(v, str) and v != "") or (isinstance(v, int) and not isinstance(v, bool))


def _walk(doc: object, line_of):
    """(repeats, more, elements): the first MAX_ROWS repeated identifiers among each array's
    object elements, as (array path, key, value, the indices that share it), and how many more
    there are; and the array elements at most ARRAY_LEVELS arrays deep, as (first line, last
    line, arrays deep, array path, index, element), when the parse kept offsets.  Paths are
    links, spelled out only for what is shown."""
    repeats: list[tuple[object, str, object, list[int]]] = []
    more = 0
    elements: list[tuple[int, int, int, object, int, object]] = []
    stack: list[tuple[object, object, int]] = [(doc, None, 0)]
    while stack:
        node, path, level = stack.pop()
        if isinstance(node, dict):
            stack.extend((v, (path, k), level) for k, v in reversed(node.items()) if isinstance(v, (dict, list)))
            continue
        stack.extend((v, (path, i), level + 1) for i, v in reversed(list(enumerate(node)))
                     if isinstance(v, (dict, list)))
        spans = node.spans if isinstance(node, _Arr) else None
        if spans and line_of and level < ARRAY_LEVELS:
            for i, e in enumerate(node):
                elements.append((line_of(spans[i][0]), line_of(spans[i][1] - 1), level + 1, path, i, e))
        for key in ID_KEYS:
            groups: dict[tuple[str, object], list[int]] = {}
            for i, e in enumerate(node):
                if isinstance(e, dict) and _ident(e.get(key)):
                    groups.setdefault((_type(e[key]), e[key]), []).append(i)
            for (_, value), idx in groups.items():
                if len(idx) > 1:
                    if len(repeats) < MAX_ROWS:
                        repeats.append((path, key, value, idx))
                    else:
                        more += 1
    return repeats, more, elements


def changed_ranges(lines: list[int]) -> list[tuple[int, int]]:
    """The added lines' numbers at the head as ranges of consecutive lines, in diff order."""
    out: list[tuple[int, int]] = []
    for n in lines:
        if out and n == out[-1][1] + 1:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return out


def _holder(elements: list, a: int, b: int):
    """The innermost element that holds lines ``a``-``b``, at each depth from the outermost the
    only one with a line in that range (codex-5 of t-8c97d8: on a minified line, siblings share
    it, and so may a sibling of an ancestor); None when even the outermost is ambiguous."""
    held = None
    for level in range(1, ARRAY_LEVELS + 1):
        near = [e for e in elements if e[2] == level and e[0] <= b and e[1] >= a]
        if len(near) != 1 or not (near[0][0] <= a and near[0][1] >= b):
            break
        held = near[0]
    return held


def summarize(text: str, added: list[int]) -> list[str]:
    """The summary lines of a JSON file's ``text`` (at the head), with the diff's ``added``
    head line numbers; Skip when it gets none."""
    doc, offsets = parse(text)
    line_of = None
    if offsets:
        breaks = [m.start() for m in re.finditer("\n", text)]
        line_of = lambda off: bisect.bisect_left(breaks, off) + 1  # noqa: E731
    repeats, more, elements = _walk(doc, line_of)
    out: list[str] = []
    for path, key, value, idx in repeats:
        node = _node(doc, path)
        spans = node.spans if isinstance(node, _Arr) and line_of else None
        where = ", ".join(_pointer((path, i)) + (f" (line {line_of(spans[i][0])})" if spans else "")
                          for i in idx[:MAX_AT])
        rest = f", and {len(idx) - MAX_AT} more" if len(idx) > MAX_AT else ""
        out.append(f"repeated in {_pointer(path)}: {_q(key)} {_q(value)} at {where}{rest}")
    if more:
        out.append(f"[{more} more repeated values not listed]")
    ranges = changed_ranges(added)
    for a, b in ranges[:MAX_RANGES]:
        lines = f"line {a}" if a == b else f"lines {a}-{b}"
        held = _holder(elements, a, b)
        if held:
            s, e, _, path, i, node = held
            ident = next((f", {k} {_q(node[k])}" for k in ID_KEYS if isinstance(node, dict) and _ident(node.get(k))),
                         "")
            out.append(f"changed {lines}: in {_pointer((path, i))} (lines {s}-{e}{ident})")
        else:
            out.append(f"changed {lines}")
    if len(ranges) > MAX_RANGES:
        out.append(f"[{len(ranges) - MAX_RANGES} more changed ranges: see the diff]")
    out += ["shape " + s for s in shape(doc)]
    return [_safe(line) for line in out]


def _node(doc: object, path):
    """The node at a ``path`` link."""
    keys = []
    while path is not None:
        path, key = path
        keys.append(key)
    for k in reversed(keys):
        doc = doc[k]
    return doc


def _size(line: str) -> int:
    return len(line.encode("utf-8")) + 1  # with its newline


def _cap(lines: list[str], limit: int) -> list[str]:
    """``lines`` cut to whole lines within ``limit`` bytes of UTF-8 (newlines counted), the count
    of the rest included (codex-2 and codex-7 of t-8c97d8: in one pass, by bytes)."""
    sizes = [_size(line) for line in lines]
    if sum(sizes) <= limit:
        return lines
    used = 0
    n = 0
    note_max = _size(f"[... {len(lines)} more lines of this summary not shown]")
    while n < len(lines) and used + sizes[n] + note_max <= limit:
        used += sizes[n]
        n += 1
    rest = len(lines) - n
    return lines[:n] + [f"[... {rest} more line{'s' if rest != 1 else ''} of this summary not shown]"]


def block(copy: str, files: list[tuple[str, list[int]]], small_lines: int, small_bytes: int) -> str:
    """The summaries of the large ones among ``files`` ((path in the copy at ``copy``, the diff's
    added head lines), the changed ``.json`` files, in diff order), each under a header line;
    "" for none.  A file is large when it is over ``small_lines`` lines or ``small_bytes`` bytes;
    finding that out reads it, and counts against PROMPT_READ_MAX (codex-6 of t-8c97d8)."""
    parts: list[str] = []
    used = 0  # bytes of the block
    read = 0  # bytes read
    shown = 0
    notice = ""
    files = [(p, a) for p, a in files if p.lower().endswith(".json")]
    for n, (path, added) in enumerate(files):
        rest = len(files) - n  # this one and those after it (codex-8 of t-8c97d8: no rescan)
        full = os.path.join(copy, path)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if shown == MAX_FILES:
            notice = (f"[{rest} more changed JSON file{'s' if rest != 1 else ''} not checked: at most "
                      f"{MAX_FILES} summarized a prompt]")
            break
        name = _q(path)[1:-1]
        if st.st_size > READ_MAX:
            part = [f"{name}: not summarized: over {READ_MAX >> 20} MiB ({st.st_size:,} bytes)"]
        elif read + st.st_size > PROMPT_READ_MAX:
            notice = (f"[{rest} more changed JSON file{'s' if rest != 1 else ''} not checked: this prompt's "
                      f"{PROMPT_READ_MAX >> 20} MiB read limit is used]")
            break
        else:
            try:
                with open(full, "rb") as f:
                    data = f.read(READ_MAX + 1)
            except OSError:
                continue
            read += len(data)
            lines = data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1)
            if lines <= small_lines and len(data) <= small_bytes:
                continue
            header = f"{name} ({lines:,} lines, {len(data):,} bytes):"
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                part = [f"{name}: not summarized: not UTF-8"]
            else:
                try:
                    part = [header] + ["  " + line for line in summarize(text, added)]
                except Skip as e:
                    part = [f"{name}: not summarized: {_safe(str(e))}"]
        room = min(FILE_BYTES, BLOCK_BYTES - NOTICE_ROOM - used)
        if room < MIN_PART:
            notice = (f"[{rest} more changed JSON file{'s' if rest != 1 else ''} not checked: this block's "
                      f"{BLOCK_BYTES:,} bytes are used]")
            break
        part = part[:1] + _cap(part[1:], room - _size(part[0])) if len(part) > 1 else part
        text = "\n".join(part)
        parts.append(text)
        used += _size(text)
        shown += 1
    if notice and parts:
        parts.append(notice)
    return "\n".join(parts)
