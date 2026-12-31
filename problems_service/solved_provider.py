"""Server-only solved.ac API v4. Do not log payloads, user tokens or secrets."""
import base64
from contextlib import contextmanager
import hashlib
import logging
from urllib.parse import quote, urlencode

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator

from .config import settings
from .difficulty import grade


class Unavailable(Exception):
    def __init__(self, retry_after=30, *, rate_limited=False, code="UNAVAILABLE"):
        self.retry_after = retry_after
        self.rate_limited = rate_limited
        self.code = code


def enabled():
    return bool(settings.solved_enabled and settings.solved_judge_id == "zoj"
                and settings.solved_client_id and settings.solved_client_secret
                and settings.site_origin.startswith("https://"))


def callback():
    return "https://sso.zoj.kr/account/solved-ac"


def authorize(state, verifier, *, scope="judge.link"):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return "https://solved.ac/oauth/authorize?" + urlencode({
        "response_type": "code", "client_id": settings.solved_client_id,
        "scope": scope, "redirect_uri": callback(), "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256",
    })


class User(BaseModel, strict=True):
    id: int = Field(gt=0)
    handle: str = Field(min_length=1, max_length=64)


class Profile(User):
    rating: int = Field(ge=0)
    tier: int | None = Field(ge=0, le=31)
    affiliations: list | None = None
    profile_image_url: str | None = Field(None, alias="profileImageUrl", max_length=2048)
    background: dict | None = None
    class_level: int | None = Field(None, alias="class", ge=0)
    class_plus: bool | None = Field(None, alias="classPlus")
    class_star: bool | None = Field(None, alias="classStar")
    class_stars: bool | None = Field(None, alias="classStars")
    solved_count: int | None = Field(None, alias="solvedCount", ge=0)
    current_streak: int | None = Field(None, alias="currentStreak", ge=0)
    max_streak: int | None = Field(None, alias="maxStreak", ge=0)

    @field_validator("class_level", "class_plus", "class_star", "class_stars", "solved_count",
                     "current_streak", "max_streak", "profile_image_url", "background", mode="wrap")
    @classmethod
    def optional_field(cls, value, validate):
        # A bad optional field must not break identity checks or judge sync.
        try:
            return validate(value)
        except ValidationError:
            return None

    def public_stats(self):
        streak = None
        if self.current_streak is not None and self.max_streak is not None:
            streak = {"current": self.current_streak, "longest": self.max_streak}
        return {"class_level": self.class_level, "class_plus": self.class_plus,
                "class_star": self.class_star, "class_stars": self.class_stars,
                "solved_count": self.solved_count, "streak": streak}

    def public_affiliations(self):
        names, kinds = {}, {}
        for item in self.affiliations or []:
            if not isinstance(item, dict):
                continue
            key, name = item.get("affiliationId"), item.get("name")
            if type(key) is not int or key <= 0 or not isinstance(name, str) or not 0 < len(name.strip()) <= 200:
                continue
            category = str(item.get("type")).lower()
            if category in ("university", "school", "college") or category.endswith("_school"):
                kind = "school"
            elif category in ("company", "corporation", "business"):
                kind = "company"
            else:
                kind = "organization"
            names[str(key)] = name.strip()
            kinds[str(key)] = kind
        return names, kinds

    def label(self):
        if self.tier == 31:
            return "마스터"
        return grade(self.tier) if self.tier else "미배정"


def request(path, *, method="GET", form=None, body=None, token=None, missing=False, params=None):
    if not enabled():
        raise Unavailable()
    headers = {"x-client-id": settings.solved_client_id,
               "x-client-secret": settings.solved_client_secret.get_secret_value()}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        response = httpx.request("POST" if form or body else method, "https://solved.ac/api/v4/" + path,
                                 data=form, json=body, params=params, headers=headers, timeout=6,
                                 trust_env=False, follow_redirects=False)
        if response.status_code == 404 and missing:
            return None
        if response.status_code == 429:
            delay = response.headers.get("retry-after", "")
            raise Unavailable(max(1, int(delay)) if delay.isdigit() else 60, rate_limited=True)
        if response.status_code == 204:
            return {}
        value = response.json()
        if not isinstance(value, dict):
            raise Unavailable()
        if not response.is_success:
            error = value.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            raise Unavailable(code=code if isinstance(code, str) else "UNAVAILABLE")
        return value
    except (ValueError, httpx.HTTPError):
        raise Unavailable() from None


@contextmanager
def exchange(code, verifier, *, scope="judge.link"):
    data = request("oauth/token", form={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": callback(), "code_verifier": verifier,
    })
    token, granted = data.get("access_token"), data.get("scope")
    if not isinstance(token, str) or not token:
        raise Unavailable()
    try:
        if (not isinstance(granted, str) or scope not in granted.split()
                or str(data.get("token_type")).lower() != "bearer"):
            raise Unavailable()
        try:
            user = User.model_validate(request("me", token=token))
        except ValidationError:
            raise Unavailable() from None
        yield user, token
    finally:
        try:
            request("oauth/revoke", form={"token": token})
        except Unavailable:
            logging.getLogger(__name__).warning("solved.ac token revocation unavailable")


def segment(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 64 or value in (".", ".."):
        raise Unavailable()
    return quote(value, safe="")


def linked_user(key):
    return request(f"users/by-judge/{segment(settings.solved_judge_id)}/{segment(key)}", missing=True)


def verified(key, expected_id):
    result = linked_user(key)
    if result is None:
        return None
    try:
        profile = Profile.model_validate(request("users/" + segment(result.get("handle"))))
    except ValidationError:
        raise Unavailable() from None
    if profile.id != expected_id:
        return None
    return profile


def judge(path, **kwargs):
    return request("judges/" + segment(settings.solved_judge_id) + "/" + path, **kwargs)


def set_display_name(key, name):
    results = judge("accounts", body={"accounts": [{"accountId": key, "displayName": name}]}).get("results")
    if (not isinstance(results, list) or len(results) != 1 or not isinstance(results[0], dict)
            or results[0].get("accountId") != key
            or results[0].get("status") not in ("updated", "unchanged", "created")):
        raise Unavailable()


def attach(key, token):
    result = judge(f"accounts/{segment(key)}/link", method="POST", token=token)
    if (result.get("accountId") != key or result.get("status") not in ("linked", "unchanged")
            or not isinstance(result.get("linkedUser"), dict) or not result["linkedUser"].get("handle")):
        raise Unavailable()


def detach(key):
    judge(f"accounts/{segment(key)}/link", method="DELETE", missing=True)


def write(resource, items):
    """Validate the entire response before allowing any local acknowledgement."""
    if not items:
        return []
    if len(items) > 100:
        raise ValueError("Partner batch exceeds 100 items")
    ids = {"problems": ("problemId",), "problems/remove": ("problemId",),
           "standings": ("problemId", "accountId")}
    # Check the complete batch at the network boundary, including retries and removals.
    if resource not in ids or any(not isinstance(p.get("problemId"), str)
                                  or not settings.allows_solved_problem(p["problemId"]) for p in items):
        raise Unavailable(code="PROBLEM_OUT_OF_SCOPE")
    body = ({"problemIds": [p["problemId"] for p in items]} if resource == "problems/remove"
            else {resource: items})
    results = judge(resource, body=body).get("results")
    if not isinstance(results, list) or len(results) != len(items):
        raise Unavailable()
    valid = ({"accepted", "unchanged", "refused"} if resource == "standings"
             else {"created", "updated", "unchanged", "refused", "removed"})
    for item, result in zip(items, results):
        if (not isinstance(result, dict) or result.get("status") not in valid
                or any(result.get(k) != item[k] for k in ids[resource])):
            raise Unavailable()
    return results


def pages(resource, field):
    after, seen = None, set()
    while True:
        params = {"limit": 100}
        if after is not None:
            params["after"] = after
        result = judge(resource, params=params)
        rows = result.get(field)
        if not isinstance(rows, list) or "next" not in result or any(not isinstance(r, dict) for r in rows):
            raise Unavailable()
        yield from rows
        after = result["next"]
        if after is None:
            return
        if not isinstance(after, (str, int)) or after in seen:
            raise Unavailable()
        seen.add(after)
