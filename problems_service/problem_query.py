"""Bounded search expressions for the public problem catalog.

OR has lower precedence than implicit/explicit AND. A minus negates one
term or group. Only fixed expressions enter SQL, all search values are bound.
"""
import json
import re
from dataclasses import dataclass

from fastapi import HTTPException

from . import catalog_algorithms, difficulty, publications

TOKEN = re.compile(r'(?:(?:title|intitle|text|intext|tag|tier|id):)?"(?:[^"\\]|\\.)*"|[()|]|-|[^\s()"|]+', re.I)
OPERATORS = {"AND", "OR", "|", "(", ")", "-"}
MAX_TERMS = 24
MAX_DEPTH = 6


def invalid(code="syntax"):
    raise HTTPException(422, {"code": "query_" + code})


def tokens(source):
    pos = 0
    while pos < len(source):
        if source[pos].isspace():
            pos += 1
            continue
        match = TOKEN.match(source, pos)
        if not match:
            invalid()
        yield match[0]
        pos = match.end()


def bounds(value, tier):
    maximum = difficulty.MAX_LEVEL if tier else 2**63 - 1
    if re.fullmatch(r"[0-9]{1,19}", value) and 1 <= int(value) <= maximum:
        return int(value), int(value)
    if tier:
        grade = difficulty.level_of(value)
        if grade:
            return grade, grade
        name = difficulty.ALIASES.get(value.lower(), value)
        if name in difficulty.TIERS:
            first = difficulty.TIERS.index(name) * 5 + 1
            return first, first + 4
    invalid("range")


def interval(value, tier):
    match = re.fullmatch(r"(>=|<=|<|>)(.+)", value)
    maximum = difficulty.MAX_LEVEL if tier else 2**63 - 1
    if match:
        lo, hi = bounds(match[2], tier)
        start, end = {">=": (lo, maximum), ">": (hi + 1, maximum),
                      "<=": (1, hi), "<": (1, lo - 1)}[match[1]]
    elif ".." in value:
        left, _, right = value.partition("..")
        if not left and not right:
            invalid("range")
        start = bounds(left, tier)[0] if left else 1
        end = bounds(right, tier)[1] if right else maximum
    else:
        return bounds(value, tier)
    if start > end:
        invalid("range")
    return start, end


@dataclass(frozen=True)
class Tag:
    key: str


class Expression:
    def __init__(self, db, source, join, level):
        self.db, self.join, self.level = db, join, level
        self.stream = iter(tokens(source))
        self.token = next(self.stream, None)
        self.params = []
        self.terms = 0

    def take(self):
        value = self.token
        self.token = next(self.stream, None)
        return value

    def expression(self, depth):
        if depth > MAX_DEPTH:
            invalid("complexity")
        choices = [self.conjunction(depth)]
        while self.token in ("OR", "|"):
            self.take()
            choices.append(self.conjunction(depth))
        return "(" + " OR ".join(choices) + ")"

    def conjunction(self, depth):
        terms = []
        while True:
            if terms and self.token == "AND":
                self.take()
            negative = self.token == "-"
            if negative:
                self.take()
            if self.token == "(":
                self.take()
                sql = self.expression(depth + 1)
                if self.take() != ")":
                    invalid()
            elif self.token is None or self.token in OPERATORS:
                invalid()
            else:
                self.terms += 1
                if self.terms > MAX_TERMS:
                    invalid("complexity")
                sql = self.term(self.take())
            terms.append(f"NOT ({sql})" if negative else sql)
            if self.token in (None, ")", "OR", "|"):
                return " AND ".join(terms)

    def term(self, raw):
        field, sep, value = raw.partition(":")
        if not sep or raw.startswith('"'):
            field, value = "", raw
        field = field.lower()
        quoted = value.startswith('"')
        if quoted:
            value = re.sub(r'\\(.)', r'\1', value[1:-1])
        if not value.strip():
            invalid()
        if field == "tag":
            key = catalog_algorithms.LOOKUP.get(catalog_algorithms.normalize(value))
            if not key:
                invalid("tag")
            self.params.append(Tag(key))
            return "p.id IN (SELECT value FROM json_each(?))"
        if field in ("id", "tier"):
            tier = field == "tier"
            if tier and not self.level:
                self.join, self.level, _ = difficulty.catalog_tiers(self.db)
            if tier and value.lower() in ("unrated", "미정"):
                return f"{self.level} IS NULL"
            self.params.extend(interval(value, tier))
            column = self.level if tier else "p.id"
            return f"COALESCE({column} BETWEEN ? AND ?, 0)"
        if field in ("text", "intext"):
            self.params.append(value)
            return "instr(lower(public_body(json_extract(p.document, '$.statement'))), lower(?)) > 0"
        if field not in ("", "title", "intitle"):
            invalid()
        self.params.append(value)
        sql = "instr(lower(p.title), lower(?)) > 0"
        if not field and not quoted and re.fullmatch(r"[0-9]{1,19}", value) and int(value) <= 2**63 - 1:
            self.params.append(int(value))
            return f"({sql} OR p.id=?)"
        return sql

    def compile(self):
        sql = self.expression(0)
        if self.token is not None:
            invalid()
        # Resolve all tag terms together against both editor and partner tags.
        tags = {p.key: [] for p in self.params if isinstance(p, Tag)}
        if tags:
            for pid, keys in catalog_algorithms.approved_tags(self.db):
                for key in keys:
                    if key in tags:
                        tags[key].append(pid)
        if "public_body(" in sql:
            self.db.create_function("public_body", 1, public_body, deterministic=True)
        params = tuple(json.dumps(tags[p.key]) if isinstance(p, Tag) else p for p in self.params)
        return " AND " + sql, params, self.join, self.level


def public_body(statement):
    # The leading metadata comment is not part of the public statement.
    return publications.META.sub("", statement, count=1) if isinstance(statement, str) else ""
