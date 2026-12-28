"""Rank public practice results without exposing private account identifiers."""
from datetime import datetime, timedelta, timezone
from sqlite3 import Connection
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from . import solved_ac, sso, user_rating
from .db import get_db
from .operator_badges import badge
from .profile_stats import KST

router = APIRouter()
Order = Literal["overall", "solved", "monthly", "solved_ac", "zoj", "schools"]


def _places(rows, key):
    places = {}
    for index, value in enumerate(sorted(map(key, rows), reverse=True), 1):
        places.setdefault(value, index)
    return places


def _month_window(month, current):
    if month > current:
        raise HTTPException(422, "미래의 월은 조회할 수 없습니다.")
    start = datetime.strptime(month, "%Y-%m").replace(tzinfo=KST)
    end = (start + timedelta(days=31)).replace(day=1)
    return start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()


def _profiles(owners):
    # Resolve current handles in batches. Renamed, suspended or deleted users
    # must never be matched to a different user via a historical handle.
    profiles = {}
    for start in range(0, len(owners), 100):
        profiles.update(sso.call("public-profiles", {"account_ids": owners[start:start+100]})["profiles"])
    return profiles


def _standings(db, order, school, period):
    scores = dict(user_rating.practice_scores(db, period=period))
    linked = solved_ac.ranking_profiles()
    # A school drill-down includes linked members with zero solves as well.
    members = order in ("solved_ac", "schools") or (order == "solved" and bool(school))
    owners = list(linked if members else scores)
    if not sso.enabled():
        profiles = {row[0]: {"handle": row[1]} for row in db.execute("""
            SELECT account_id,author_handle FROM submissions WHERE author_handle IS NOT NULL
            ORDER BY created_at,id""")}
    else:
        profiles = _profiles(owners)
    rows, schools = [], {}
    has_previous = False
    for owner in owners:
        handle = profiles.get(owner, {}).get("handle")
        if not handle:
            continue
        score = scores.get(owner, user_rating.PracticeScore(0, 0))
        has_previous |= score.solved_before_month
        partner = linked.get(owner, {})
        names = partner.get("schools", {})
        for key, name in names.items():
            group = schools.setdefault(key, {"id": key, "name": name, "members": 0, "solved": 0})
            group["members"] += 1
            group["solved"] += score.solved
        if order == "schools" or (school and school not in names):
            continue
        if order == "monthly" and not score.monthly_solved:
            continue
        rows.append({"handle": handle, "solved": score.solved, "zoj_tier": user_rating.standing(score.rating)["tier"],
                     **({"monthly_solved": score.monthly_solved} if period else {}),
                     "zoj_score": score.rating, "solved_ac_tier": partner.get("tier"), "solved_ac_score": partner.get("score"),
                     "schools": sorted(names.values()), **badge(owner, handle)})
    return rows, sorted(schools.values(), key=lambda group: group["name"]), has_previous


@router.get("/rankings")
def rankings(db: Annotated[Connection, Depends(get_db)], response: Response,
             order: Order = "overall",
             month: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{3}-(0[1-9]|1[0-2])$")] = None,
             school: Annotated[str, Query(pattern=r"^[0-9]{0,20}$")] = "",
             q: Annotated[str, Query(max_length=120)] = "",
             offset: Annotated[int, Query(ge=0, le=2**31-1)] = 0,
             limit: Annotated[int, Query(ge=1, le=100)] = 30):
    response.headers["Cache-Control"] = "private, no-store"
    period = None
    metadata = {}
    if order == "monthly":
        current = datetime.now(KST).strftime("%Y-%m")
        month = month or current
        period = _month_window(month, current)
        metadata = {"month": month, "current_month": current}
    rows, schools, has_previous = _standings(db, order, school, period)
    if period:
        metadata["has_previous_month"] = has_previous
    name = "handle"
    if order in ("overall", "zoj"):  # Maintain older links to the ZOJ tier tab.
        def score(row):
            return row["zoj_score"], row["solved"]
    elif order == "solved_ac":
        def score(row):
            return row["solved_ac_score"]
    else:
        if order == "schools":
            rows, name = schools, "name"
        metric = "monthly_solved" if order == "monthly" else "solved"

        def score(row):
            return row[metric]
    places = _places(rows, score)
    term = q.strip().casefold().lstrip("@")
    matches = [dict(row, rank=places[score(row)]) for row in rows if term in row[name].casefold()]
    matches.sort(key=lambda row: (row["rank"], row[name].casefold()))
    return {**metadata, "items": matches[offset:offset+limit], "total": len(matches),
            "schools": [{"id": item["id"], "name": item["name"]} for item in schools] if order != "schools" else []}
