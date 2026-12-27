"""Rank public practice results without exposing private account identifiers."""
from sqlite3 import Connection
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response

from . import difficulty, solved_ac, sso, user_rating
from .db import get_db
from .operator_badges import badge

router = APIRouter()
Order = Literal["overall", "solved", "solved_ac", "zoj", "schools"]


def _places(rows, key):
    places = {}
    for index, value in enumerate(sorted(map(key, rows), reverse=True), 1):
        places.setdefault(value, index)
    return places


def _tier(row):
    tier = row["solved_ac_tier"] or row["zoj_tier"]
    if tier == "마스터":
        return difficulty.MAX_LEVEL
    return difficulty.level_of(tier) or (0 if tier == "새싹" else -1)


def _profiles(owners):
    # Resolve current handles in batches. Renamed, suspended or deleted users
    # must never be matched to a different user via a historical handle.
    profiles = {}
    for start in range(0, len(owners), 100):
        profiles.update(sso.call("public-profiles", {"account_ids": owners[start:start+100]})["profiles"])
    return profiles


def _standings(db, order, school):
    scores = {owner: (count, score) for owner, count, score in user_rating.practice_scores(db)}
    linked = solved_ac.ranking_profiles()
    owners = list(linked if order in ("solved_ac", "schools") else scores)
    if not sso.enabled():
        profiles = {row[0]: {"handle": row[1]} for row in db.execute("""
            SELECT account_id,author_handle FROM submissions WHERE author_handle IS NOT NULL
            ORDER BY created_at,id""")}
    else:
        profiles = _profiles(owners)
    rows, schools = [], {}
    for owner in owners:
        handle = profiles.get(owner, {}).get("handle")
        if not handle:
            continue
        count, score = scores.get(owner, (0, 0))
        partner = linked.get(owner, {})
        names = partner.get("schools", {})
        for key, name in names.items():
            group = schools.setdefault(key, {"id": key, "name": name, "members": 0, "solved": 0})
            group["members"] += 1
            group["solved"] += count
        if order == "schools" or (school and school not in names):
            continue
        rows.append({"handle": handle, "solved": count, "zoj_tier": user_rating.standing(score)["tier"],
                     "zoj_score": score, "solved_ac_tier": partner.get("tier"), "solved_ac_score": partner.get("score"),
                     "schools": sorted(names.values()), **badge(owner, handle)})
    return rows, sorted(schools.values(), key=lambda group: group["name"])


@router.get("/rankings")
def rankings(db: Annotated[Connection, Depends(get_db)], response: Response,
             order: Order = "overall",
             school: Annotated[str, Query(pattern=r"^[0-9]{0,20}$")] = "",
             q: Annotated[str, Query(max_length=120)] = "",
             offset: Annotated[int, Query(ge=0, le=2**31-1)] = 0,
             limit: Annotated[int, Query(ge=1, le=100)] = 30):
    response.headers["Cache-Control"] = "private, no-store"
    rows, schools = _standings(db, order, school)
    name = "handle"
    if order == "overall":
        tiers = _places(rows, _tier)
        solves = _places(rows, lambda row: row["solved"])
        for row in rows:
            row["tier_rank"] = tiers[_tier(row)]
            row["solve_rank"] = solves[row["solved"]]
            row["rank_sum"] = row["tier_rank"] + row["solve_rank"]
        def score(row):
            return -row["rank_sum"]
    elif order in ("zoj", "solved_ac"):
        def score(row):
            tier = row[order + "_tier"]
            return (_tier(row) if order == "solved_ac" else difficulty.level_of(tier) or 0, row[order + "_score"])
    else:
        if order == "schools":
            rows, name = schools, "name"
        def score(row):
            return row["solved"]
    places = _places(rows, score)
    term = q.strip().casefold().lstrip("@")
    matches = [dict(row, rank=places[score(row)]) for row in rows if term in row[name].casefold()]
    matches.sort(key=lambda row: (row["rank"], row[name].casefold()))
    return {"items": matches[offset:offset+limit], "total": len(matches),
            "schools": [{"id": item["id"], "name": item["name"]} for item in schools] if order != "schools" else []}
