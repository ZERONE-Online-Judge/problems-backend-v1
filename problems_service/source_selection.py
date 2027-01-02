"""Source selection for new publications and audited operator corrections."""
import json
from typing import Annotated

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from . import source_catalog, source_registry

Name = Annotated[str, Field(max_length=120)]


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    season: Name = ""
    stage: Name = ""
    division: Name = ""
    division_id: Name = ""
    event_type: Name = ""
    reference_url: str = Field(default="", max_length=1000)
    code: str = Field(default="", max_length=32)

    @field_validator("*")
    @classmethod
    def clean(cls, value):
        if not value.isprintable():
            raise ValueError("Invalid source section")
        return value.strip()

    @model_validator(mode="after")
    def check_section(self):
        if self.division_id and not self.division:
            raise ValueError("Missing division")
        if not any((self.season, self.stage, self.division, self.event_type, self.code, self.reference_url)):
            raise ValueError("Empty source section")
        return self


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    year: int | None = Field(default=None, ge=1900, le=2099)
    entries: list[Section] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def unique(self):
        keys = {(s.season, s.stage, s.division, s.event_type, s.code, s.reference_url) for s in self.entries}
        if len(keys) != len(self.entries):
            raise ValueError("Duplicate source section")
        return self


def parse(value):
    try:
        return Selection.model_validate_json(value) if isinstance(value, str) else Selection.model_validate(value)
    except ValidationError:
        raise HTTPException(422, "개최 연도와 부문별 문제 번호를 확인하고 중복된 출처를 지워 주세요.") from None


def search(db, query, *, external_only):
    # Pending submissions and private contest names never appear in suggestions.
    terms = query.split()
    if not terms:
        return {"sources": []}
    rows = db.execute("""
        SELECT DISTINCT source_id AS id,source_title AS title,source_url AS url,series,year,end_year,
                        contest_id IS NOT NULL AS hosted
        FROM problem_source_catalog
        WHERE source_id IS NOT NULL AND (? = 0 OR contest_id IS NULL)
          AND series_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM json_each(?) AS word
            WHERE instr(lower(series || ' ' || source_title || ' ' || coalesce(year,'')), lower(word.value)) = 0
          )
        ORDER BY year DESC, title, id LIMIT 20
    """, (int(external_only), json.dumps(terms)))
    return {"sources": [dict(row, hosted=bool(row["hosted"])) for row in rows]}


def resolve(db, selection, *, title=None, url=None, contest_id=None, operator=False):
    """Only the signed Editor bridge can supply a new hosted contest identity."""
    if selection.source_id:
        if title or url or contest_id:
            raise HTTPException(422, "기존 출처와 새 대회를 동시에 선택할 수 없습니다.")
        row = db.execute("""SELECT source_id,contest_id,year FROM problem_source_catalog
                            WHERE source_id=? LIMIT 1""", (selection.source_id,)).fetchone()
        if not row or (row["contest_id"] and not operator):
            raise HTTPException(422, "공개된 출처를 다시 선택해 주세요.")
        if selection.year and selection.year != row["year"]:
            raise HTTPException(422, "선택한 출처의 연도를 확인해 주세요.")
        return selection.source_id

    if not title:
        raise HTTPException(422, "대회 출처를 선택해 주세요.")
    year = selection.year
    inferred = source_catalog.edition(title)[1]
    if year and inferred and year != inferred:
        raise HTTPException(422, "대회명과 개최 연도가 다릅니다.")
    if year and not inferred and not contest_id:
        title = f"{title.strip()} {year}"
        if source_catalog.edition(title)[1] != year:
            raise HTTPException(422, "대회명에서 중복된 연도를 지워 주세요.")
    ref = source_registry.register(db, title, contest_id=contest_id, url=url)
    if year:
        actual = db.execute("SELECT year FROM source_editions WHERE source_id=?", (ref,)).fetchone()[0]
        if actual is None and contest_id:
            # Only assign a missing year before the first problem uses this contest.
            if db.execute("SELECT 1 FROM problem_attributions WHERE source_id=?", (ref,)).fetchone():
                raise HTTPException(409, "이미 등록된 대회의 개최 연도를 확인해 주세요.")
            db.execute("UPDATE source_editions SET year=? WHERE source_id=?", (year, ref))
        elif actual != year:
            raise HTTPException(409, "이미 등록된 대회의 개최 연도를 확인해 주세요.")
    return ref


def attach(db, problem_id, ref, selection):
    for section in selection.entries:
        source_catalog.add_entry(db, problem_id, ref, **section.model_dump())


def current(db, problem_id, ref):
    if not ref:
        return None
    row = db.execute("""SELECT s.name AS series,e.year,e.end_year FROM source_editions e
                        JOIN source_series s ON s.id=e.series_id WHERE e.source_id=?""", (ref["id"],)).fetchone()
    sections = db.execute("""SELECT season,stage,division,division_id,event_type,reference_url,problem_code AS code
                             FROM source_entries x JOIN source_sections t ON t.id=x.section_id
                             WHERE problem_id=? AND source_id=? ORDER BY section_id,problem_code""",
                          (problem_id, ref["id"]))
    return {"source": {"id": ref["id"], "title": ref["title"], "url": ref["url"],
                       "hosted": bool(ref["contest_id"]), **(dict(row) if row else {})},
            "entries": [dict(section) for section in sections]}


def replace(db, problem_id, ref, change):
    before = current(db, problem_id, ref)
    new_id = None
    if change is not None:
        if not isinstance(change, dict):
            raise HTTPException(422, "출처 형식을 확인해 주세요.")
        payload = dict(change)
        title, url = payload.pop("title", None), payload.pop("url", None)
        if any(v is not None and not isinstance(v, str) for v in (title, url)):
            raise HTTPException(422, "대회명과 원문 주소를 확인해 주세요.")
        selection = parse(payload)
        new_id = resolve(db, selection, title=title, url=url, operator=True)
        prior = before["entries"] if before and ref["id"] == new_id else []
        for part in selection.entries:
            for key in ("division_id", "reference_url"):
                if getattr(part, key) and not any(s[key] == getattr(part, key) for s in prior):
                    raise HTTPException(422, "기존 부문 식별자와 원문 주소만 유지할 수 있습니다.")
    db.execute("DELETE FROM source_entries WHERE problem_id=?", (problem_id,))
    after = None
    if new_id:
        attach(db, problem_id, new_id, selection)
        linked = db.execute("SELECT * FROM problem_sources WHERE id=?", (new_id,)).fetchone()
        after = current(db, problem_id, linked)
    return new_id, ({"before": before, "after": after} if before != after else None)
