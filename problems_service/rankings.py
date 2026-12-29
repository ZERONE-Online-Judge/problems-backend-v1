"""Rank public practice results without exposing private account identifiers."""
from datetime import datetime, timedelta, timezone
from sqlite3 import Connection
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from . import solved_ac, user_rating
from .auth import ProblemsUser, optional_problems_user
from .standings import overall, public_profiles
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


def _standings(db, order, school, period):
    scores = dict(user_rating.practice_scores(db, period=period))
    linked = solved_ac.ranking_profiles()
    # An affiliation drill-down includes linked members with zero solves as well.
    members = order in ("solved_ac", "schools") or bool(school)
    profiles = public_profiles(db, list(linked) if members else None)
    rows, schools = [], {}
    has_previous = False
    for owner in (linked if members else profiles):
        profile = profiles.get(owner, {})
        handle = profile.get("handle")
        if not handle:
            continue
        score = scores.get(owner, user_rating.PracticeScore(0, 0))
        has_previous |= score.solved_before_period
        partner = linked.get(owner, {})
        affiliations = partner.get("affiliations", [])
        for item in affiliations:
            group = schools.setdefault(item["id"], {**item, "members": 0, "solved": 0})
            group["members"] += 1
            group["solved"] += score.solved
        if order == "schools" or (school and not any(item["id"] == school for item in affiliations)):
            continue
        rows.append({"handle": handle, "solved": score.solved, "zoj_tier": user_rating.standing(score.rating)["tier"],
                     "avatar_url": profile.get("avatar_url"), "avatar_emoji": profile.get("avatar_emoji"),
                     **({"status_message": profile["status_message"]} if profile.get("status_message") else {}),
                     **({f"{order}_solved": score.period_solved} if period else {}),
                     "zoj_score": score.rating, "solved_ac_tier": partner.get("tier"), "solved_ac_score": partner.get("score"),
                     "schools": [a["name"] for a in affiliations], "affiliations": affiliations, **badge(owner, handle)})
    return rows, sorted(schools.values(), key=lambda group: group["name"]), has_previous


@router.get("/rankings")
def rankings(db: Annotated[Connection, Depends(get_db)], response: Response,
             viewer: Annotated[ProblemsUser | None, Depends(optional_problems_user)],
             order: Order = "overall",
             day: DateParam = None,
             week: DateParam = None,
             month: Annotated[str | None, Query(pattern=r"^[1-9][0-9]{3}-(0[1-9]|1[0-2])$")] = None,
             school: Annotated[str, Query(pattern=r"^[0-9]{0,20}$")] = "",
             q: Annotated[str, Query(max_length=120)] = "",
             exact: bool = False,
             offset: Annotated[int, Query(ge=0, le=2**31-1)] = 0,
             limit: Annotated[int, Query(ge=1, le=100)] = 50):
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
            return overall(row["zoj_score"], row["solved"])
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
    if viewer and viewer.handle and order != "schools":
        mine = next((row for row in rows if row["handle"] == viewer.handle), None)
        if mine:
            metadata["mine"] = dict(mine, rank=places[score(mine)])
    term = q.strip().casefold().lstrip("@")
    # Filter only after assigning places across the selected leaderboard.
    matches = []
    for row in rows:
        label = row[name].casefold()
        if (label == term if exact else term in label):
            matches.append(dict(row, rank=places[score(row)]))
    matches.sort(key=lambda row: (row["rank"], row[name].casefold()))
    return {**metadata, "items": matches[offset:offset+limit], "total": len(matches), "ranked_count": len(rows),
            "schools": [{k: item[k] for k in ("id", "name", "kind")} for item in schools] if order != "schools" else []}
