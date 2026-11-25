"""A bounded, deterministic YAML subset decoder.

It supports mappings, sequences, quoted/plain scalars, inline JSON containers and
multi-document separators. Anchors, tags, merge keys and block scalars are rejected
so source identity and value types never depend on a broad YAML runtime.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..errors import DecodeError


_INT = re.compile(r"^-?(?:0|[1-9][0-9]*)$")
_FLOAT = re.compile(r"^-?(?:0|[1-9][0-9]*)\.[0-9]+(?:[eE][+-]?[0-9]+)?$")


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


def parse_document(text: str) -> Any:
    tokens: list[tuple[int, str, int]] = []
    for number, raw in enumerate(text.splitlines(), 1):
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise DecodeError("yaml-tab-indent", "tabs cannot be used for indentation", {"line": number})
        stripped = _strip_comment(raw)
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        if indent % 2:
            raise DecodeError("yaml-indent", "indentation must use multiples of two spaces", {"line": number})
        tokens.append((indent, stripped.lstrip(), number))
    if not tokens:
        return None

    def parse_block(position: int, indent: int) -> tuple[Any, int]:
        if position >= len(tokens) or tokens[position][0] != indent:
            line = tokens[position][2] if position < len(tokens) else -1
            raise DecodeError("yaml-indent", "unexpected indentation", {"line": line})
        is_list = tokens[position][1] == "-" or tokens[position][1].startswith("- ")
        container: Any = [] if is_list else {}
        while position < len(tokens):
            current_indent, content, line = tokens[position]
            if current_indent < indent:
                break
            if current_indent > indent:
                raise DecodeError("yaml-indent", "unexpected child block", {"line": line})
            if is_list:
                if not (content == "-" or content.startswith("- ")):
                    raise DecodeError("yaml-container-mix", "mapping entry appears in a sequence", {"line": line})
                rest = content[1:].strip()
                position += 1
                if not rest:
                    if position >= len(tokens) or tokens[position][0] <= indent:
                        container.append(None)
                    else:
                        child, position = parse_block(position, tokens[position][0])
                        container.append(child)
                elif ":" in rest and not rest.startswith(('"', "'", "[", "{")):
                    key, tail = rest.split(":", 1)
                    item: dict[str, Any] = {key.strip(): parse_scalar(tail)}
                    if tail.strip() == "" and position < len(tokens) and tokens[position][0] > indent:
                        child_indent = tokens[position][0]
                        child, position = parse_block(position, child_indent)
                        item[key.strip()] = child
                    # Additional mapping fields at the sequence child's indentation.
                    while position < len(tokens) and tokens[position][0] > indent:
                        child_indent, child_content, child_line = tokens[position]
                        if child_content.startswith("-"):
                            break
                        if ":" not in child_content:
                            raise DecodeError("yaml-mapping", "mapping entry requires ':'", {"line": child_line})
                        child_key, child_tail = child_content.split(":", 1)
                        position += 1
                        if child_tail.strip() == "" and position < len(tokens) and tokens[position][0] > child_indent:
                            child_value, position = parse_block(position, tokens[position][0])
                        else:
                            child_value = parse_scalar(child_tail)
                        item[child_key.strip()] = child_value
                    container.append(item)
                else:
                    container.append(parse_scalar(rest))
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
                    value, position = parse_block(position, tokens[position][0])
                else:
                    value = parse_scalar(rest)
                if key in container:
                    raise DecodeError("yaml-duplicate-key", "mapping key appears twice", {"line": line, "key": key})
                container[key] = value
        return container, position

    result, consumed = parse_block(0, tokens[0][0])
    if consumed != len(tokens):
        raise DecodeError("yaml-trailing", "unparsed YAML content remains", {"line": tokens[consumed][2]})
    return result


def loads(text: str) -> list[Any]:
    return [parse_document(document) for document in split_documents(text)]

