"""Public, current-edition projection shared by the directory, cards and search."""
import json
import re
from typing import Annotated

from fastapi import Query


# Whitelist public fields. The catalog also has internal identifiers and evidence links.
_COLUMNS = """SELECT problem_id, series_id, series, source_title, contest_id IS NOT NULL AS hosted,
                     year, end_year, season, stage, division, event_type, problem_code
              FROM problem_source_catalog WHERE series_id IS NOT NULL"""
_SECTION = ("season", "stage", "division", "event_type")
_ALIASES = {"KOI": "한국정보올림피아드", "CCC": "Canadian Computing Competition",
            "HEPC": "Hanyang ERICA Programming Contest"}
_Name = Annotated[str, Query(max_length=200)]


def filters(series: Annotated[int | None, Query(ge=1, le=2**63-1)] = None,
            year: Annotated[int | None, Query(ge=1900, le=2099)] = None,
            season: _Name = "", stage: _Name = "", division: _Name = "", event_type: _Name = ""):
    values = dict(series_id=series, year=year, season=season, stage=stage,
                  division=division, event_type=event_type)
    return {key: value for key, value in values.items() if value}


def section(row):
    return {key: row[key] for key in _SECTION if row[key]}


def overview(db, solved):
    series = {}
    problems = set()
    for row in db.execute(_COLUMNS + " ORDER BY series, year DESC, season, stage, division, event_type"):
        sid = row["series_id"]
        if sid not in series:
            series[sid] = dict(id=sid, name=row["series"], alias=_ALIASES.get(row["series"]),
                               hosted=False, ids=set(), editions={})
        item = series[sid]
        item["hosted"] |= bool(row["hosted"])
        item["ids"].add(row["problem_id"])
        problems.add(row["problem_id"])
        edition = item["editions"].setdefault(row["source_title"], dict(
            title=row["source_title"], year=row["year"], end_year=row["end_year"], sections=[]))
        part = section(row)
        if part and part not in edition["sections"]:
            edition["sections"].append(part)
    for item in series.values():
        ids = item.pop("ids")
        item["count"] = len(ids)
        item["solved"] = len(ids & solved) if solved is not None else None
        item["editions"] = list(item["editions"].values())
    return {"total": len(problems), "items": list(series.values())}


def attach_paths(db, items):
    by_id = {int(item["id"]): item for item in items if item.get("source_label")}
    if not by_id:
        return
    sql = _COLUMNS + " AND problem_id IN (SELECT value FROM json_each(?)) ORDER BY season, stage, division, problem_code"
    for row in db.execute(sql, (json.dumps(list(by_id)),)):
        item = by_id[row["problem_id"]]
        # Respect explicit card text instead of rewriting it to the series name.
        if item["source_label"] != row["source_title"]:
            continue
        path = item.setdefault("source_path", dict(series_id=row["series_id"], name=row["series"],
                                                   year=row["year"], end_year=row["end_year"], sections=[]))
        part = section(row)
        if row["problem_code"]:
            part["code"] = row["problem_code"]
        if part and part not in path["sections"]:
            path["sections"].append(part)


def omit_repeated_edition(db, detail):
    """Hide exact edition aliases in archive citations only, leaving editable credits intact."""
    path = detail.get("source_path")
    if not path or not path["year"]:
        return
    names = None
    for version in [detail, *detail["statement_translations"].values()]:
        text = version.get("source", "")
        if "\n" in text or "\r" in text:
            continue
        title, *fields = text.split(" · ")
        if (len(fields) < 2 or not re.fullmatch(r"\[.+\]\(https?://\S+\)", title)
                or not re.fullmatch(r"\[(?:CC-[\w.-]+|Apache-2\.0|Public-Domain-Mark-1\.0|UCPC 이용 조건)\]\(https?://\S+\)", fields[-1])):
            continue
        if names is None:
            names = {row["title"] for row in db.execute("""
                SELECT s.title FROM source_editions e JOIN problem_sources s ON s.id=e.source_id
                WHERE e.series_id=? AND e.year=? AND e.end_year IS ? AND s.contest_id IS NULL
            """, (path["series_id"], path["year"], path["end_year"]))}
        version["source"] = " · ".join([title, *(field for field in fields[:-1] if field not in names), fields[-1]])


def predicate(db, query, selected):
    """Filter one section at a time so a division cannot match a different round."""
    term = query.strip()
    # Bare numbers retain their existing ID/title semantics, including padded IDs.
    words = term.casefold().split() if not term.isdecimal() else []
    matches, scoped = set(), set()
    if selected or words:
        sql = _COLUMNS
        args = []
        for field in ("series_id", "year", *_SECTION):
            if selected and field in selected:
                sql += f" AND {field}=?"
                args.append(selected[field])
        for row in db.execute(sql, args):
            pid = row["problem_id"]
            if selected:
                scoped.add(pid)
            if words:
                name = row["series"]
                text = " ".join(str(x) for x in (
                    name, _ALIASES.get(name), row["source_title"], row["year"], row["end_year"],
                    row["season"], row["stage"], row["division"], row["event_type"], row["problem_code"]
                ) if x).casefold()
                if all(word in text.split() if len(word) == 1 and word.isascii() and len(words) > 1
                       else word in text for word in words):
                    matches.add(pid)
    where, params = "", ()
    membership = "p.id IN (SELECT value FROM json_each(?))"
    if selected:
        where += " AND " + membership
        params += (json.dumps(sorted(scoped)),)
    if term:
        pattern = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where += " AND (p.title LIKE ? ESCAPE '\\' OR CAST(p.id AS TEXT)=?"
        params += (pattern, term)
        if matches:
            where += " OR " + membership
            params += (json.dumps(sorted(matches)),)
        where += ")"
    return where, params
