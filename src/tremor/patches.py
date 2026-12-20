"""Unified diffs for remediation proposals: make them, check them, apply them exactly.

The applier is deliberately strict. A hunk must match its context exactly, with no
fuzz and no offset search, so a patch applies to the bytes the approver saw or not
at all. Only text changes to existing files and new files are supported. Deletes,
renames, mode changes and binary patches are refused, and so is any path that could
leave the repository or touch its Git or GitHub configuration.
"""

from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

DEV_NULL = "/dev/null"
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_NO_NEWLINE = "\\ No newline at end of file"
#: Top-level directories a remediation may never write to.
_FORBIDDEN_ROOTS = {".git", ".github"}


class PatchError(ValueError):
    """A patch is malformed, unsafe, unsupported or does not apply."""


@dataclass
class Hunk:
    old_start: int
    old_len: int
    new_start: int
    new_len: int
    lines: list[str] = field(default_factory=list)


@dataclass
class FilePatch:
    path: str
    is_new: bool
    hunks: list[Hunk] = field(default_factory=list)


def check_path(path: str) -> str:
    """Return the path if it is a safe, relative path inside a repository."""
    if not path or "\\" in path or "\x00" in path or path.startswith("/"):
        raise PatchError(f"unsafe path {path!r}")
    parts = PurePosixPath(path).parts
    if any(p in ("..", ".") for p in parts) or not parts:
        raise PatchError(f"unsafe path {path!r}")
    if parts[0] in _FORBIDDEN_ROOTS:
        raise PatchError(f"path {path!r} is under {parts[0]}/, which remediation may not change")
    return path


def git_blob_sha(text: str) -> str:
    """The Git object id of a blob with this content, as GitHub reports it."""
    data = text.encode("utf-8")
    return hashlib.sha1(b"blob %d\x00" % len(data) + data, usedforsecurity=False).hexdigest()


def _strip_prefix(name: str, prefix: str) -> str:
    name = name.split("\t", 1)[0]
    if name == DEV_NULL:
        return name
    if not name.startswith(prefix):
        raise PatchError(f"expected {prefix!r} prefix on {name!r}")
    return name[len(prefix) :]


def parse_patch(text: str) -> list[FilePatch]:
    """Parse a unified diff. Raises :class:`PatchError` on anything unsupported."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    files: list[FilePatch] = []
    seen: set[str] = set()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("Binary files") or line.startswith("GIT binary patch"):
            raise PatchError("binary patches are not supported")
        if line.startswith(("rename ", "deleted file", "old mode", "new mode", "similarity")):
            raise PatchError("renames, deletes and mode changes are not supported")
        if not line.startswith("--- "):
            if line.startswith(("diff ", "index ", "new file mode")):
                i += 1
                continue
            raise PatchError(f"unexpected line {i + 1} in patch")
        if i + 1 >= len(lines) or not lines[i + 1].startswith("+++ "):
            raise PatchError(f"line {i + 1}: '---' without '+++'")
        old = _strip_prefix(line[4:], "a/")
        new = _strip_prefix(lines[i + 1][4:], "b/")
        if new == DEV_NULL:
            raise PatchError("deleting files is not supported")
        if old not in (DEV_NULL, new):
            raise PatchError("renames are not supported")
        path = check_path(new)
        if path in seen:
            raise PatchError(f"{path} appears more than once in the patch")
        seen.add(path)
        fp = FilePatch(path=path, is_new=old == DEV_NULL)
        i += 2
        while i < len(lines) and lines[i].startswith("@@"):
            m = _HUNK.match(lines[i])
            if m is None:
                raise PatchError(f"line {i + 1}: malformed hunk header")
            hunk = Hunk(
                int(m.group(1)),
                int(m.group(2) if m.group(2) is not None else 1),
                int(m.group(3)),
                int(m.group(4) if m.group(4) is not None else 1),
            )
            i += 1
            old_seen = new_seen = 0
            while i < len(lines) and (old_seen < hunk.old_len or new_seen < hunk.new_len):
                body = lines[i] or " "  # some tools strip the space of a blank context line
                tag = body[:1]
                if tag == " ":
                    old_seen += 1
                    new_seen += 1
                elif tag == "-":
                    old_seen += 1
                elif tag == "+":
                    new_seen += 1
                elif body != _NO_NEWLINE:
                    raise PatchError(f"line {i + 1}: unexpected hunk line")
                hunk.lines.append(body)
                i += 1
            if old_seen != hunk.old_len or new_seen != hunk.new_len:
                raise PatchError(f"{path}: hunk is shorter than its header says")
            while i < len(lines) and lines[i] == _NO_NEWLINE:
                hunk.lines.append(lines[i])
                i += 1
            fp.hunks.append(hunk)
        if not fp.hunks:
            raise PatchError(f"{path}: no hunks")
        files.append(fp)
    if not files:
        raise PatchError("patch is empty")
    return files


def _split(text: str) -> tuple[list[str], bool]:
    """Lines without terminators, and whether the text ends with a newline."""
    if text == "":
        return [], True
    return text.split("\n")[:-1] if text.endswith("\n") else text.split("\n"), text.endswith("\n")


def _apply_file(fp: FilePatch, original: str | None) -> str:
    if fp.is_new and original is not None:
        raise PatchError(f"{fp.path} already exists")
    if not fp.is_new and original is None:
        raise PatchError(f"{fp.path} not found")
    src, src_nl = _split(original or "")
    out: list[str] = []
    out_nl = src_nl
    pos = 0
    for hunk in fp.hunks:
        start = hunk.old_start - 1 if hunk.old_len else hunk.old_start
        if start < pos:
            raise PatchError(f"{fp.path}: hunks overlap or are out of order")
        out.extend(src[pos:start])
        pos = start
        last_tag = ""
        for body in hunk.lines:
            if body == _NO_NEWLINE:
                if last_tag in (" ", "+"):
                    out_nl = False
                continue
            tag, content = body[:1], body[1:]
            last_tag = tag
            if tag in (" ", "-"):
                if pos >= len(src) or src[pos] != content:
                    raise PatchError(f"{fp.path}: patch does not apply at line {pos + 1}")
                pos += 1
            if tag in (" ", "+"):
                out.append(content)
                if pos >= len(src):
                    out_nl = True
    out.extend(src[pos:])
    if pos < len(src):
        out_nl = src_nl
    text = "\n".join(out)
    return text + "\n" if out and out_nl else text


def apply_patch(patch: str, files: dict[str, str]) -> dict[str, str]:
    """Apply a patch to ``files`` (path to content) and return the changed files only."""
    result: dict[str, str] = {}
    for fp in parse_patch(patch):
        result[fp.path] = _apply_file(fp, files.get(fp.path))
    return result


def make_patch(changes: dict[str, tuple[str | None, str]]) -> str:
    """Write a unified diff for ``{path: (before or None for a new file, after)}``."""
    out: list[str] = []
    for path in sorted(changes):
        check_path(path)
        before, after = changes[path]
        a_lines = (before or "").splitlines(keepends=True)
        b_lines = after.splitlines(keepends=True)
        diff = list(
            difflib.unified_diff(
                a_lines,
                b_lines,
                fromfile=DEV_NULL if before is None else f"a/{path}",
                tofile=f"b/{path}",
                n=3,
            )
        )
        for line in diff:
            if line.endswith("\n"):
                out.append(line)
            else:
                out.append(line + "\n")
                out.append(_NO_NEWLINE + "\n")
    if not out:
        raise PatchError("no changes")
    return "".join(out)
