"""Browse approved problems by source without copying publications or their credits."""
import re

SCHEMA = """
CREATE TABLE IF NOT EXISTS source_series (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE CHECK (length(trim(name)) > 0)
);
CREATE TABLE IF NOT EXISTS source_editions (
    source_id INTEGER PRIMARY KEY REFERENCES problem_sources(id),
    series_id INTEGER NOT NULL REFERENCES source_series(id),
    year INTEGER CHECK (year BETWEEN 1900 AND 2099),
    end_year INTEGER CHECK (year IS NOT NULL AND end_year = year + 1 OR end_year IS NULL)
);
CREATE INDEX IF NOT EXISTS editions_by_series ON source_editions(series_id, year, source_id);
CREATE TABLE IF NOT EXISTS source_sections (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES source_editions(source_id),
    season TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    division TEXT NOT NULL DEFAULT '',
    division_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL DEFAULT '',
    reference_url TEXT NOT NULL DEFAULT '',
    UNIQUE (source_id, season, stage, division, division_id, event_type, reference_url)
);
CREATE TABLE IF NOT EXISTS source_entries (
    problem_id INTEGER NOT NULL REFERENCES publications(id) ON DELETE CASCADE,
    section_id INTEGER NOT NULL REFERENCES source_sections(id),
    problem_code TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (problem_id, section_id, problem_code)
);
CREATE INDEX IF NOT EXISTS entries_by_section ON source_entries(section_id, problem_id);
CREATE TABLE IF NOT EXISTS source_ratings (
    problem_id INTEGER PRIMARY KEY REFERENCES publications(id) ON DELETE CASCADE,
    source_id INTEGER REFERENCES problem_sources(id),
    provider TEXT NOT NULL,
    low REAL NOT NULL CHECK(low >= 0),
    high REAL NOT NULL CHECK(high >= low)
);
CREATE INDEX IF NOT EXISTS ratings_by_provider ON source_ratings(provider, low, high);
CREATE TABLE IF NOT EXISTS source_evidence (
    problem_id INTEGER NOT NULL REFERENCES publications(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('archive','reuse','candidate')),
    provider TEXT NOT NULL,
    external_id TEXT NOT NULL,
    evidence_url TEXT NOT NULL CHECK(evidence_url LIKE 'https://%'),
    PRIMARY KEY(problem_id, evidence_url)
);
CREATE VIEW IF NOT EXISTS problem_source_catalog AS
SELECT p.id AS problem_id, p.title AS problem_title, s.id AS source_id,
       s.contest_id, s.title AS source_title, s.url AS source_url,
       f.id AS series_id, f.name AS series, e.year, e.end_year,
       t.season, t.stage, t.division, t.division_id, t.event_type, t.reference_url, x.problem_code,
       r.provider AS difficulty_provider, r.low AS difficulty_min, r.high AS difficulty_max
FROM publications p
LEFT JOIN problem_attributions a ON a.id=json_extract(p.document,'$.attribution_id')
LEFT JOIN problem_sources s ON s.id=a.source_id
LEFT JOIN source_editions e ON e.source_id=s.id
LEFT JOIN source_series f ON f.id=e.series_id
LEFT JOIN source_entries x ON x.problem_id=p.id AND s.id=(
    SELECT source_id FROM source_sections WHERE id=x.section_id)
LEFT JOIN source_sections t ON t.id=x.section_id
LEFT JOIN source_ratings r ON r.problem_id=p.id AND r.source_id IS a.source_id
WHERE p.status='approved';
"""

YEAR = re.compile(r"(?<![0-9A-Za-z])((?:19|20)\d{2})(?:[-/–]((?:19|20)\d{2}))?(?![0-9A-Za-z])")


def edition(title):
    """Prefer an explicit edition over a later date in parentheses. Do not guess a year."""
    text = re.sub(r"\s+\([^()]*\b(?:19|20)\d\d\)\s*$", "", title)
    if not YEAR.search(text):
        text = title
    matches = list(YEAR.finditer(text))
    if len(matches) != 1:
        return title, None, None
    match = matches[0]
    year = int(match[1])
    end = int(match[2]) if match[2] else None
    if end and end != year + 1:
        return title, None, None
    suffix = re.sub(r"^년(?:도)?\s*|^-\d\d-\d\d\b", "", text[match.end():])
    name = " ".join((text[:match.start()] + " " + suffix).split()).strip(" -–·,")
    name = re.sub(r"\(\s*\)", "", name).strip()
    return name or title, year, end


def ensure_edition(db, source_id, title):
    if db.execute("SELECT 1 FROM source_editions WHERE source_id=?", (source_id,)).fetchone():
        return
    name, year, end = edition(title)
    db.execute("INSERT INTO source_series(name) VALUES(?) ON CONFLICT(name) DO NOTHING", (name,))
    db.execute("""INSERT INTO source_editions(source_id,series_id,year,end_year)
                  SELECT ?,id,?,? FROM source_series WHERE name=?
                  ON CONFLICT(source_id) DO NOTHING""", (source_id, year, end, name))


def add_entry(db, problem_id, source_id, *, season="", stage="", division="", division_id="",
              event_type="", reference_url="", code=""):
    fields = (source_id, season, stage, division, division_id, event_type, reference_url)
    db.execute("""INSERT INTO source_sections(source_id,season,stage,division,division_id,event_type,reference_url)
                  VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""", fields)
    db.execute("""INSERT INTO source_entries(problem_id,section_id,problem_code)
                  SELECT ?,id,? FROM source_sections WHERE source_id=? AND season=? AND stage=? AND division=?
                  AND division_id=? AND event_type=? AND reference_url=? ON CONFLICT DO NOTHING""",
               (problem_id, code, *fields))


def add_contest(db, problem_id, document):
    contest = document.get("contest_import") or {}
    row = db.execute("""SELECT s.id FROM problem_attributions a JOIN problem_sources s ON s.id=a.source_id
                        WHERE a.id=? AND s.contest_id=?""",
                     (document.get("attribution_id"), contest.get("contest_id"))).fetchone()
    if row:
        for item in contest.get("sources", []):
            add_entry(db, problem_id, row[0], division=item.get("division_name") or "",
                      division_id=item.get("division_id") or "", code=item.get("code") or "")


def details(db, problem_id):
    return {
        "entries": [dict(row) for row in db.execute(
            """SELECT * FROM problem_source_catalog WHERE problem_id=?
               ORDER BY season,stage,division,problem_code""", (problem_id,))],
        "evidence": [dict(row) for row in db.execute(
            """SELECT kind,provider,external_id,evidence_url FROM source_evidence
               WHERE problem_id=? ORDER BY kind,provider,external_id""", (problem_id,))],
    }
