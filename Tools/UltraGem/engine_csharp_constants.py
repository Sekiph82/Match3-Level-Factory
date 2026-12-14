"""Strict, fail-closed extractor for a few constant shapes in pinned Engine C# source (LFX-M14-012).

This is NOT a C# parser. It lexes a source file into tokens (comments removed, string and char
literals kept as single tokens) and then recognises exactly these shapes:

* ``enum_members(tokens, name)``: one ``enum <name> { A, B = 2, ... }`` declaration whose members
  are plain identifiers with optional *decimal integer* values.
* ``string_array(tokens, field)``: one ``<field> = [Wrapper.Call(] new[] { "a", "b" } [)] ;``
  initializer whose items are plain string literals.
* ``method_parameters(tokens, method)``: one declaration ``<type> <method>( <type> <name>, ... )``
  without default values or attributes.
* ``count_sequence(tokens, text)``: how often an exact token sequence occurs.
* ``method_body(tokens, method)``: the tokens between the braces of that one declaration.

Anything outside these shapes raises CSharpExtractionError (stable ``code``); nothing is guessed.
Rejected by design: preprocessor directives (``#if`` ...), verbatim/interpolated/raw strings,
attributes on or inside a recognised enum, expression values, non-decimal values, duplicate
declarations, duplicate members/values/items, nested braces inside an enum or array initializer,
unterminated comments/strings and any character the lexer does not know.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUMBER = re.compile(r"[0-9][A-Za-z0-9_.]*")
_DECIMAL = re.compile(r"(0|[1-9][0-9]*)\Z")
_TWO_CHAR_OPS = ("=>", "==", "!=", "<=", ">=", "&&", "||", "++", "--", "+=", "-=", "*=", "/=",
                 "%=", "&=", "|=", "^=", "??", "?.", "<<", ">>")
_ONE_CHAR_OPS = set("{}()[];,.:?=<>!+-*/%&|^~")
_SIMPLE_ESCAPES = {"\"": "\"", "\\": "\\", "'": "'", "0": "\0", "a": "\a", "b": "\b",
                   "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v"}
_INT32_MAX = 2**31 - 1


class CSharpExtractionError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _fail(code: str, detail: str = "") -> None:
    raise CSharpExtractionError(code, detail)


@dataclass(frozen=True)
class Token:
    kind: str   # IDENT, NUMBER, STRING, CHAR, OP
    text: str   # identifier/number/operator text; decoded value for STRING/CHAR
    line: int


def _decode_escapes(raw: str, line: int) -> str:
    out = []
    i = 0
    while i < len(raw):
        c = raw[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        if i + 1 >= len(raw):
            _fail("BAD_ESCAPE", f"line {line}")
        e = raw[i + 1]
        if e in _SIMPLE_ESCAPES:
            out.append(_SIMPLE_ESCAPES[e])
            i += 2
        elif e == "u" and re.fullmatch(r"[0-9A-Fa-f]{4}", raw[i + 2:i + 6] or ""):
            out.append(chr(int(raw[i + 2:i + 6], 16)))
            i += 6
        else:
            _fail("UNSUPPORTED_ESCAPE", f"line {line}")
    return "".join(out)


def tokenize(source: str) -> list[Token]:
    """Lex C# source. Comments are dropped; any unknown construct fails closed."""
    if not isinstance(source, str):
        _fail("SOURCE_NOT_TEXT")
    if source.startswith("\ufeff"):
        source = source[1:]
    tokens: list[Token] = []
    i, line, n = 0, 1, len(source)
    while i < n:
        c = source[i]
        if c == "\n":
            line += 1
            i += 1
        elif c in " \t\r\f\v":
            i += 1
        elif source.startswith("//", i):
            end = source.find("\n", i)
            i = n if end < 0 else end
        elif source.startswith("/*", i):
            end = source.find("*/", i + 2)
            if end < 0:
                _fail("UNTERMINATED_COMMENT", f"line {line}")
            line += source.count("\n", i, end)
            i = end + 2
        elif c == "#":
            _fail("PREPROCESSOR_DIRECTIVE", f"line {line}")
        elif c in "@$":
            _fail("UNSUPPORTED_LEXEME", f"{c!r} at line {line}")
        elif c == '"':
            if source.startswith('"""', i):
                _fail("UNSUPPORTED_LEXEME", f"raw string at line {line}")
            j = i + 1
            while j < n and source[j] != '"':
                if source[j] == "\n":
                    _fail("UNTERMINATED_STRING", f"line {line}")
                j += 2 if source[j] == "\\" else 1
            if j >= n:
                _fail("UNTERMINATED_STRING", f"line {line}")
            tokens.append(Token("STRING", _decode_escapes(source[i + 1:j], line), line))
            i = j + 1
        elif c == "'":
            m = re.match(r"'(\\u[0-9A-Fa-f]{4}|\\.|[^'\\\n])'", source[i:])
            if not m:
                _fail("BAD_CHAR_LITERAL", f"line {line}")
            tokens.append(Token("CHAR", _decode_escapes(m.group(1), line), line))
            i += m.end()
        elif _IDENT.match(c):
            m = _IDENT.match(source, i)
            tokens.append(Token("IDENT", m.group(0), line))
            i = m.end()
        elif c.isdigit() and c.isascii():
            m = _NUMBER.match(source, i)
            tokens.append(Token("NUMBER", m.group(0), line))
            i = m.end()
        elif source[i:i + 2] in _TWO_CHAR_OPS:
            tokens.append(Token("OP", source[i:i + 2], line))
            i += 2
        elif c in _ONE_CHAR_OPS:
            tokens.append(Token("OP", c, line))
            i += 1
        else:
            _fail("UNKNOWN_CHARACTER", f"{c!r} at line {line}")
    return tokens


def _is(tok: Token, kind: str, text: str | None = None) -> bool:
    return tok.kind == kind and (text is None or tok.text == text)


def _single(indexes: list[int], code: str, what: str) -> int:
    if not indexes:
        _fail(code + "_NOT_FOUND", what)
    if len(indexes) > 1:
        _fail(code + "_DUPLICATE", what)
    return indexes[0]


def enum_members(tokens: list[Token], name: str) -> list[tuple[str, int]]:
    """Members of exactly one ``enum <name> { ... }`` with C# implicit value numbering."""
    hits = [i for i in range(len(tokens) - 1)
            if _is(tokens[i], "IDENT", "enum") and _is(tokens[i + 1], "IDENT", name)]
    start = _single(hits, "ENUM", name)
    j = start - 1  # attributes before the declaration (through modifiers) are refused
    while j >= 0 and tokens[j].kind == "IDENT":
        j -= 1
    if j >= 0 and _is(tokens[j], "OP", "]"):
        _fail("ENUM_ATTRIBUTE", name)
    i = start + 2
    if i >= len(tokens) or not _is(tokens[i], "OP", "{"):
        _fail("ENUM_SHAPE", f"{name}: expected '{{' (base types are not supported)")
    i += 1
    members: list[tuple[str, int]] = []
    next_value = 0
    while True:
        if i >= len(tokens):
            _fail("ENUM_UNTERMINATED", name)
        tok = tokens[i]
        if _is(tok, "OP", "}"):
            break
        if not _is(tok, "IDENT"):
            _fail("ENUM_MEMBER_SHAPE", f"{name}: unexpected {tok.text!r} at line {tok.line}")
        member = tok.text
        i += 1
        value = next_value
        if i < len(tokens) and _is(tokens[i], "OP", "="):
            if (i + 1 >= len(tokens) or not _is(tokens[i + 1], "NUMBER")
                    or not _DECIMAL.match(tokens[i + 1].text)
                    or int(tokens[i + 1].text) > _INT32_MAX):
                _fail("ENUM_VALUE_NOT_DECIMAL_LITERAL", f"{name}.{member}")
            value = int(tokens[i + 1].text)
            i += 2
        members.append((member, value))
        next_value = value + 1
        if i >= len(tokens):
            _fail("ENUM_UNTERMINATED", name)
        if _is(tokens[i], "OP", ","):
            i += 1
        elif not _is(tokens[i], "OP", "}"):
            _fail("ENUM_VALUE_NOT_DECIMAL_LITERAL", f"{name}.{member}: {tokens[i].text!r}")
    if not members:
        _fail("ENUM_EMPTY", name)
    if len({m for m, _ in members}) != len(members):
        _fail("ENUM_DUPLICATE_MEMBER", name)
    if len({v for _, v in members}) != len(members):
        _fail("ENUM_DUPLICATE_VALUE", name)
    return members


def string_array(tokens: list[Token], field: str) -> list[str]:
    """Items of exactly one ``<field> = [Wrapper.Call(] new[] { "a", ... } [)] ;`` initializer."""
    hits = [i for i in range(len(tokens) - 1)
            if _is(tokens[i], "IDENT", field) and _is(tokens[i + 1], "OP", "=")]
    i = _single(hits, "ARRAY_FIELD", field) + 2
    open_parens = 0
    while i < len(tokens) and not _is(tokens[i], "IDENT", "new"):
        tok = tokens[i]
        if _is(tok, "OP", "("):
            open_parens += 1
        elif not (_is(tok, "IDENT") or _is(tok, "OP", ".")):
            _fail("ARRAY_SHAPE", f"{field}: unexpected {tok.text!r} at line {tok.line}")
        i += 1
    if not (i + 3 < len(tokens) and _is(tokens[i + 1], "OP", "[") and _is(tokens[i + 2], "OP", "]")
            and _is(tokens[i + 3], "OP", "{")):
        _fail("ARRAY_SHAPE", f"{field}: expected new[] {{")
    i += 4
    items: list[str] = []
    while True:
        if i >= len(tokens):
            _fail("ARRAY_UNTERMINATED", field)
        tok = tokens[i]
        if _is(tok, "OP", "}") and not items:
            _fail("ARRAY_EMPTY", field)
        if not _is(tok, "STRING"):
            _fail("ARRAY_ITEM_NOT_STRING_LITERAL", f"{field}: {tok.text!r} at line {tok.line}")
        items.append(tok.text)
        i += 1
        if i < len(tokens) and _is(tokens[i], "OP", ","):
            i += 1
            if i < len(tokens) and _is(tokens[i], "OP", "}"):
                break
        elif i < len(tokens) and _is(tokens[i], "OP", "}"):
            break
        else:
            _fail("ARRAY_ITEM_NOT_STRING_LITERAL", f"{field}: expression after {items[-1]!r}")
    i += 1
    for _ in range(open_parens):
        if i >= len(tokens) or not _is(tokens[i], "OP", ")"):
            _fail("ARRAY_SHAPE", f"{field}: unbalanced wrapper call")
        i += 1
    if i >= len(tokens) or not _is(tokens[i], "OP", ";"):
        _fail("ARRAY_SHAPE", f"{field}: expected ';'")
    if len(set(items)) != len(items):
        _fail("ARRAY_DUPLICATE_ITEM", field)
    return items


def method_parameters(tokens: list[Token], method: str) -> list[tuple[str, str]]:
    """(type, name) parameters of exactly one declaration ``<type> <method>(...)``."""
    i = _method_declaration(tokens, method) + 2
    params: list[list[Token]] = [[]]
    depth_angle = 0
    while True:
        if i >= len(tokens):
            _fail("METHOD_UNTERMINATED", method)
        tok = tokens[i]
        if _is(tok, "OP", ")") and depth_angle == 0:
            break
        if _is(tok, "OP", "<"):
            depth_angle += 1
        elif _is(tok, "OP", ">"):
            depth_angle -= 1
        elif _is(tok, "OP", ">>"):
            depth_angle -= 2
        elif _is(tok, "OP", ",") and depth_angle == 0:
            params.append([])
            i += 1
            continue
        elif _is(tok, "OP", "=") or _is(tok, "OP", "[") or _is(tok, "OP", "("):
            _fail("METHOD_PARAMETER_SHAPE", f"{method}: default value or attribute")
        elif not (_is(tok, "IDENT") or _is(tok, "OP", ".") or _is(tok, "OP", ",")
                  or _is(tok, "OP", "?")):
            _fail("METHOD_PARAMETER_SHAPE", f"{method}: unexpected {tok.text!r}")
        if depth_angle < 0:
            _fail("METHOD_PARAMETER_SHAPE", f"{method}: unbalanced generic")
        params[-1].append(tok)
        i += 1
    result = []
    for p in params:
        if len(p) < 2 or not _is(p[-1], "IDENT"):
            _fail("METHOD_PARAMETER_SHAPE", f"{method}: empty or unnamed parameter")
        type_text = "".join(t.text if t.text not in ("out", "ref", "in", "params") else t.text + " "
                            for t in p[:-1])
        result.append((type_text, p[-1].text))
    if len({name for _, name in result}) != len(result):
        _fail("METHOD_DUPLICATE_PARAMETER", method)
    return result


def _method_declaration(tokens: list[Token], method: str) -> int:
    hits = [i for i in range(1, len(tokens) - 1)
            if _is(tokens[i], "IDENT", method) and _is(tokens[i + 1], "OP", "(")
            and (_is(tokens[i - 1], "IDENT") or _is(tokens[i - 1], "OP", ">")
                 or _is(tokens[i - 1], "OP", "]"))]
    return _single(hits, "METHOD", method)


def method_body(tokens: list[Token], method: str) -> list[Token]:
    """Tokens strictly inside the ``{ ... }`` body of exactly one declaration of ``method``."""
    i = _method_declaration(tokens, method) + 2
    depth = 1
    while i < len(tokens) and depth:
        if _is(tokens[i], "OP", "("):
            depth += 1
        elif _is(tokens[i], "OP", ")"):
            depth -= 1
        i += 1
    if depth or i >= len(tokens) or not _is(tokens[i], "OP", "{"):
        _fail("METHOD_BODY_SHAPE", f"{method}: expected a block body")
    start = i + 1
    depth = 1
    i = start
    while i < len(tokens):
        if _is(tokens[i], "OP", "{"):
            depth += 1
        elif _is(tokens[i], "OP", "}"):
            depth -= 1
            if depth == 0:
                return tokens[start:i]
        i += 1
    _fail("METHOD_BODY_UNTERMINATED", method)


def sequence_tokens(text: str) -> list[tuple[str, str]]:
    """Tokenise a C# fragment into (kind, text) pairs for count_sequence."""
    return [(t.kind, t.text) for t in tokenize(text)]


def count_sequence(tokens: list[Token], fragment: str) -> int:
    """Number of exact, token-for-token occurrences of a C# fragment."""
    seq = sequence_tokens(fragment)
    if not seq:
        _fail("EMPTY_SEQUENCE")
    flat = [(t.kind, t.text) for t in tokens]
    k = len(seq)
    return sum(1 for i in range(len(flat) - k + 1) if flat[i:i + k] == seq)
