"""A bounded, deterministic YAML subset decoder.

It supports mappings, sequences, quoted/plain scalars, inline JSON containers and
multi-document separators. Anchors, tags, merge keys and block scalars are rejected
so source identity and value types never depend on a broad YAML runtime.

In addition to the plain :func:`loads` interface, :func:`loads_marked` returns a
source map for every leaf scalar. The schema-aware decoding stage uses those marks
to report the originating document, path and line when a value violates a schema.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any

from ..errors import DecodeError


_INT = re.compile(r"^-?(?:0|[1-9][0-9]*)$")
# The exponent-only form (for example ``1e3``) is accepted so plain YAML scalars
# resolve to the same float the JSON grammar would produce.
_FLOAT = re.compile(r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$")

QUOTED_STYLES = {"single-quoted", "double-quoted"}


@dataclass(frozen=True)
class ScalarMark:
    """Source location and lexical style of a leaf scalar."""

    line: int
    column: int
    style: str  # plain | single-quoted | double-quoted | inline-json | empty

    @property
    def quoted(self) -> bool:
        return self.style in QUOTED_STYLES

    def as_dict(self) -> dict[str, Any]:
        return {"line": self.line, "column": self.column, "style": self.style, "quoted": self.quoted}


def _strip_comment(text: str) -> str:
    single = double = False
    for index, char in enumerate(text):
        if char == "'" and not double:
            single = not single
        elif char == '"' and not single and (index == 0 or text[index - 1] != "\\"):
            double = not double
        elif char == "#" and not single and not double and (index == 0 or text[index - 1].isspace()):
            return text[:index].rstrip()
    return text.rstrip()


def parse_scalar(text: str) -> Any:
    value = text.strip()
    if value == "":
        return None
    if value.startswith(("&", "*", "!", "|", ">")) or "<<:" in value:
        raise DecodeError("yaml-feature-unsupported", "anchors, tags, merge keys and block scalars are not supported")
    if value.startswith(('"', "'")):
        if value[0] == '"':
            try:
                return json.loads(value)
            except json.JSONDecodeError as exc:
                raise DecodeError("yaml-string", "invalid quoted string", {"value": value}) from exc
        if not value.endswith("'"):
            raise DecodeError("yaml-string", "unterminated quoted string", {"value": value})
        return value[1:-1].replace("''", "'")
    if value.startswith(("[", "{")):
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise DecodeError("yaml-inline-json", "inline containers must use JSON syntax", {"value": value}) from exc
    lowered = value.lower()
    if lowered in {"null", "~"}:
        return None
    if lowered in {"true", "false"}:
        return lowered == "true"
    if _INT.match(value):
        return int(value)
    if _FLOAT.match(value):
        return float(value)
    # YAML 1.1's surprising booleans and octal numbers intentionally stay strings.
    return value


def parse_scalar_marked(text: str, *, line: int, column: int) -> tuple[Any, ScalarMark]:
    """Parse a scalar and pair it with its lexical source mark.

    Quoted text always keeps the string type; the mark lets a later schema stage
    distinguish an intentionally quoted string from a plain scalar that failed to
    match the field's declared type.
    """
    value = text.strip()
    if value == "":
        return None, ScalarMark(line, column, "empty")
    if value.startswith(('"', "'")):
        style = "double-quoted" if value[0] == '"' else "single-quoted"
        return parse_scalar(value), ScalarMark(line, column, style)
    if value.startswith(("[", "{")):
        return parse_scalar(value), ScalarMark(line, column, "inline-json")
    return parse_scalar(value), ScalarMark(line, column, "plain")


def split_documents(text: str) -> list[str]:
    documents: list[list[str]] = [[]]
    for raw in text.replace("\r\n", "\n").split("\n"):
        if raw.strip() == "---":
            if documents[-1]:
                documents.append([])
            continue
        if raw.strip() == "...":
            if documents[-1]:
                documents.append([])
            continue
        documents[-1].append(raw)
    return ["\n".join(lines) for lines in documents if any(line.strip() for line in lines)]


def _value_column(raw: str, indent: int, *, after_dash: bool) -> int:
    """Best-effort 1-based column of a scalar on its source line."""
    try:
        if after_dash:
            dash_at = raw.index("-", indent)
            cursor = dash_at + 1
            while cursor < len(raw) and raw[cursor] == " ":
                cursor += 1
            return cursor + 1
        colon_at = raw.index(":", indent)
        return colon_at + 2
    except ValueError:
        return indent + 1


def parse_document_marked(text: str) -> tuple[Any, dict[tuple[Any, ...], ScalarMark]]:
    tokens: list[tuple[int, str, int, str]] = []
    for number, raw in enumerate(text.splitlines(), 1):
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise DecodeError("yaml-tab-indent", "tabs cannot be used for indentation", {"line": number})
        stripped = _strip_comment(raw)
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        if indent % 2:
            raise DecodeError("yaml-indent", "indentation must use multiples of two spaces", {"line": number})
        tokens.append((indent, stripped.lstrip(), number, raw))
    source_map: dict[tuple[Any, ...], ScalarMark] = {}
    if not tokens:
        return None, source_map

    def mark_scalar(value_text: str, line: int, raw: str, indent: int, segments: list[Any], *, after_dash: bool = False) -> Any:
        column = _value_column(raw, indent, after_dash=after_dash)
        value, mark = parse_scalar_marked(value_text, line=line, column=column)
        source_map[tuple(segments)] = mark
        return value

    def parse_block(position: int, indent: int, segments: list[Any]) -> tuple[Any, int]:
        if position >= len(tokens) or tokens[position][0] != indent:
            line = tokens[position][2] if position < len(tokens) else -1
            raise DecodeError("yaml-indent", "unexpected indentation", {"line": line})
        is_list = tokens[position][1] == "-" or tokens[position][1].startswith("- ")
        container: Any = [] if is_list else {}
        while position < len(tokens):
            current_indent, content, line, raw = tokens[position]
            if current_indent < indent:
                break
            if current_indent > indent:
                raise DecodeError("yaml-indent", "unexpected child block", {"line": line})
            if is_list:
                if not (content == "-" or content.startswith("- ")):
                    raise DecodeError("yaml-container-mix", "mapping entry appears in a sequence", {"line": line})
                rest = content[1:].strip()
                position += 1
                item_segments = segments + [len(container)]
                if not rest:
                    if position >= len(tokens) or tokens[position][0] <= indent:
                        container.append(mark_scalar("", line, raw, indent, item_segments, after_dash=True))
                    else:
                        child, position = parse_block(position, tokens[position][0], item_segments)
                        container.append(child)
                elif ":" in rest and not rest.startswith(('"', "'", "[", "{")):
                    key, tail = rest.split(":", 1)
                    item: dict[str, Any] = {}
                    if tail.strip() == "" and position < len(tokens) and tokens[position][0] > indent:
                        child_indent = tokens[position][0]
                        child, position = parse_block(position, child_indent, item_segments + [key.strip()])
                        item[key.strip()] = child
                    else:
                        item[key.strip()] = mark_scalar(tail, line, raw, indent, item_segments + [key.strip()])
                    # Additional mapping fields at the sequence child's indentation.
                    while position < len(tokens) and tokens[position][0] > indent:
                        child_indent, child_content, child_line, child_raw = tokens[position]
                        if child_content.startswith("-"):
                            break
                        if ":" not in child_content:
                            raise DecodeError("yaml-mapping", "mapping entry requires ':'", {"line": child_line})
                        child_key, child_tail = child_content.split(":", 1)
                        position += 1
                        if child_tail.strip() == "" and position < len(tokens) and tokens[position][0] > child_indent:
                            child_value, position = parse_block(position, tokens[position][0], item_segments + [child_key.strip()])
                        else:
                            child_value = mark_scalar(child_tail, child_line, child_raw, child_indent, item_segments + [child_key.strip()])
                        item[child_key.strip()] = child_value
                    container.append(item)
                else:
                    container.append(mark_scalar(rest, line, raw, indent, item_segments, after_dash=True))
            else:
                if content.startswith("-"):
                    raise DecodeError("yaml-container-mix", "sequence entry appears in a mapping", {"line": line})
                if ":" not in content:
                    raise DecodeError("yaml-mapping", "mapping entry requires ':'", {"line": line})
                key, rest = content.split(":", 1)
                key = key.strip()
                if not key:
                    raise DecodeError("yaml-key", "mapping key is empty", {"line": line})
                position += 1
                if rest.strip() == "" and position < len(tokens) and tokens[position][0] > indent:
                    value, position = parse_block(position, tokens[position][0], segments + [key])
                else:
                    value = mark_scalar(rest, line, raw, indent, segments + [key])
                if key in container:
                    raise DecodeError("yaml-duplicate-key", "mapping key appears twice", {"line": line, "key": key})
                container[key] = value
        return container, position

    result, consumed = parse_block(0, tokens[0][0], [])
    if consumed != len(tokens):
        raise DecodeError("yaml-trailing", "unparsed YAML content remains", {"line": tokens[consumed][2]})
    return result, source_map


def parse_document(text: str) -> Any:
    value, _marks = parse_document_marked(text)
    return value


def loads_marked(text: str) -> list[tuple[Any, dict[tuple[Any, ...], ScalarMark]]]:
    return [parse_document_marked(document) for document in split_documents(text)]


def loads(text: str) -> list[Any]:
    return [value for value, _marks in loads_marked(text)]
