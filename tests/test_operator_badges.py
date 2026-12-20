from fastapi import HTTPException

from problems_service import operator_badges as marks


def test_operator_snapshot_matches_handle_and_account_then_expires(monkeypatch):
    calls = []
    clock = [1]
    monkeypatch.setattr(marks, "_snapshot", (0, {}))
    monkeypatch.setattr(marks, "monotonic", lambda: clock[0])
    monkeypatch.setattr(marks.sso, "enabled", lambda: True)

    def lookup(action, body):
        assert action == "operator-badges" and body == {}
        calls.append(action)
        if len(calls) == 2:
            raise HTTPException(503)
        return {"badges": {"private": "operator"} if len(calls) == 1 else {}}

    monkeypatch.setattr(marks.sso, "call", lookup)
    row = {"account_id": "private", "handle": "operator", "score": 10}
    assert marks.marked_row(row) == {"handle": "operator", "score": 10, "service_admin": True}
    assert marks.badge("another", "operator") == {}
    assert marks.badge("private", "previous") == {}
    assert marks.badge(None, "operator") == {}
    assert len(calls) == 1
    clock[0] += 31
    assert marks.marked_row(row) == {"handle": "operator", "score": 10}
    assert marks.badge("private", "operator") == {}
    assert len(calls) == 2
    clock[0] += 6
    assert marks.badge("private", "operator") == {}
    assert len(calls) == 3
