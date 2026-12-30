"""Forward trusted identity and a normalized content digest, never user text."""
from hashlib import sha256
from unicodedata import normalize

from fastapi import HTTPException

from . import sso


def check(request, account, action, text=""):
    if not sso.enabled():  # standalone development
        return
    token = request.headers.get("X-ZOJ-Verification")
    if token and len(token) > 2048:
        raise HTTPException(422, "올바른 인증 정보가 필요합니다.")
    body = " ".join(normalize("NFKC", text).casefold().split())
    data = sso.call("protection", {
        "action": action,
        "account_id": account.account_id,
        "address": request.client.host if request.client else "",
        "fingerprint": sha256(body.encode()).hexdigest() if body else "",
        "token": token,
    })
    if data.get("allowed") is not True:
        raise HTTPException(503, "자동화 방지 정책을 확인할 수 없습니다.")
