"""A minimal TOML reader for Python 3.10 (no tomllib): the flat config.toml and deny.toml this agent uses.

Top-level ``key = value`` only, where value is a basic or literal string, true/false, an integer or an
array of strings (it may span lines). Comments with ``#``. Anything else raises TOMLDecodeError, so a file
this reader cannot understand is refused rather than half read.
"""
from __future__ import annotations

import json
import re


class TOMLDecodeError(ValueError):
    pass


_KEY = re.compile(r"^([A-Za-z0-9_-]+)\s*=\s*(.*)$", re.S)
_STR = r'"(?:[^"\\]|\\.)*"|\'[^\']*\''


def _scalar(text: str, where: int):
    text = text.strip()
    if text in ("true", "false"):
        return text == "true"
    if re.fullmatch(r"[+-]?\d+", text):
        return int(text)
    if text.startswith("'") and text.endswith("'") and len(text) >= 2 and "'" not in text[1:-1]:
        return text[1:-1]
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        try:
            return json.loads(text)
        except ValueError as exc:
            raise TOMLDecodeError(f"line {where}: bad string") from exc
    raise TOMLDecodeError(f"line {where}: unsupported value {text[:40]!r}")


def _strip_comment(line: str) -> str:
    out, quote, i = [], None, 0
    while i < len(line):
        ch = line[i]
        if quote:
            out.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(line):
                out.append(line[i + 1])
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
        i += 1
    return "".join(out).strip()


def loads(text: str) -> dict:
    data: dict = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        number = i + 1
        line = _strip_comment(lines[i])
        i += 1
        if not line:
            continue
        match = _KEY.match(line)
        if not match:
            raise TOMLDecodeError(f"line {number}: expected key = value")
        key, value = match.group(1), match.group(2).strip()
        if key in data:
            raise TOMLDecodeError(f"line {number}: {key} given twice")
        if value.startswith("["):
            while not value.rstrip().endswith("]"):
                if i >= len(lines):
                    raise TOMLDecodeError(f"line {number}: unterminated array")
                value += " " + _strip_comment(lines[i])
                i += 1
            inner = value.strip()[1:-1]
            items = [m.group(0) for m in re.finditer(_STR, inner)]
            rest = re.sub(_STR, "", inner)
            if rest.replace(",", "").strip():
                raise TOMLDecodeError(f"line {number}: only arrays of strings are supported")
            data[key] = [_scalar(item, number) for item in items]
        else:
            data[key] = _scalar(value, number)
    return data


def load(handle) -> dict:
    raw = handle.read()
    try:
        return loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except UnicodeDecodeError as exc:
        raise TOMLDecodeError("not UTF-8") from exc
