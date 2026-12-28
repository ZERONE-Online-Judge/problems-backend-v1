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
Order = Literal["overall", "solved", "daily", "weekly", "monthly", "solved_ac", "zoj", "schools"]
DateParam = Annotated[str | None, Query(pattern=r"^[1-9][0-9]{3}-[0-9]{2}-[0-9]{2}$")]
PERIOD_UNITS = {"daily": "day", "weekly": "week", "monthly": "month"}


def _places(rows, key):
    places = {}
    for index, value in enumerate(sorted(map(key, rows), reverse=True), 1):
        places.setdefault(value, index)
    return places


def _period_window(unit, value):
    """Return a half-open UTC interval and its calendar labels in Korea."""
    fmt = "%Y-%m" if unit == "month" else "%Y-%m-%d"
    current = datetime.now(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    if unit == "month":
        current = current.replace(day=1)
    elif unit == "week":
        current -= timedelta(days=current.weekday())
    try:
        start = datetime.strptime(value, fmt).replace(tzinfo=KST) if value else current
    except ValueError:
        raise HTTPException(422, "올바른 날짜를 입력해 주세요.") from None
    if unit == "week":
        start -= timedelta(days=start.weekday())
    if start > current:
        raise HTTPException(422, "미래의 기간은 조회할 수 없습니다.")
    if unit == "month":
        end = (start + timedelta(days=31)).replace(day=1)
    else:
        end = start + timedelta(days=7 if unit == "week" else 1)
    bounds = start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()
    return bounds, {unit: start.strftime(fmt), f"current_{unit}": current.strftime(fmt)}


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
        has_previous |= score.solved_before_period
        partner = linked.get(owner, {})
        names = partner.get("schools", {})
        for key, name in names.items():
            group = schools.setdefault(key, {"id": key, "name": name, "members": 0, "solved": 0})
            group["members"] += 1
            group["solved"] += score.solved
        if order == "schools" or (school and school not in names):
            continue
        if period and not score.period_solved:
            continue
        rows.append({"handle": handle, "solved": score.solved, "zoj_tier": user_rating.standing(score.rating)["tier"],
                     **({f"{order}_solved": score.period_solved} if period else {}),
                     "zoj_score": score.rating, "solved_ac_tier": partner.get("tier"), "solved_ac_score": partner.get("score"),
                     "schools": sorted(names.values()), **badge(owner, handle)})
    return rows, sorted(schools.values(), key=lambda group: group["name"]), has_previous


@router.get("/rankings")
def rankings(db: Annotated[Connection, Depends(get_db)], response: Response,
             order: Order = "overall",
             day: DateParam = None,
             week: DateParam = None,
             month: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{3}-(0[1-9]|1[0-2])$")] = None,
             school: Annotated[str, Query(pattern=r"^[0-9]{0,20}$")] = "",
             q: Annotated[str, Query(max_length=120)] = "",
             offset: Annotated[int, Query(ge=0, le=2**31-1)] = 0,
             limit: Annotated[int, Query(ge=1, le=100)] = 30):
    response.headers["Cache-Control"] = "private, no-store"
    period = None
    metadata = {}
    unit = PERIOD_UNITS.get(order)
    if unit:
        period, metadata = _period_window(unit, {"day": day, "week": week, "month": month}[unit])
    rows, schools, has_previous = _standings(db, order, school, period)
    if unit:
        metadata[f"has_previous_{unit}"] = has_previous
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
        metric = f"{order}_solved" if period else "solved"

        def score(row):
            return row[metric]
    places = _places(rows, score)
    term = q.strip().casefold().lstrip("@")
    matches = [dict(row, rank=places[score(row)]) for row in rows if term in row[name].casefold()]
    matches.sort(key=lambda row: (row["rank"], row[name].casefold()))
    return {**metadata, "items": matches[offset:offset+limit], "total": len(matches),
            "schools": [{"id": item["id"], "name": item["name"]} for item in schools] if order != "schools" else []}
