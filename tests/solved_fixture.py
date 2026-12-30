"""In-process partner contract fixture. Never contacts solved.ac."""
import httpx


ZOJ_PROBLEM_OFFSET = 320_000


class FakePartner:
    def __init__(self):
        self.keys, self.catalogs, self.batches, self.calls = set(), [], [], []
        self.problems, self.records, self.votes = {}, {}, []
        self.remote_id, self.handle = 52, "linked_user"
        self.profile_stats = {}
        self.activity_days = []
        self.activity_queries = []
        self.scope = "profile judge.link"
        self.fail = False
        self.conflict = None
        self.refuse = {}
        self.feed = []
        self.names = []
        self.writes = []

    def respond(self, method, url, **kwargs):
        assert url.startswith("https://solved.ac/api/v4/")
        assert not kwargs["follow_redirects"] and not kwargs["trust_env"]
        assert kwargs["headers"]["x-client-secret"] == "test-secret"
        path = url.removeprefix("https://solved.ac/api/v4/")
        self.calls.append((path, kwargs["data"]))
        status = 200
        if path == "oauth/token":
            assert method == "POST" and kwargs["data"]["grant_type"] == "authorization_code"
            data = {"access_token": "test-access", "scope": self.scope, "token_type": "Bearer"}
        elif path == "me":
            assert kwargs["headers"]["Authorization"] == "Bearer test-access"
            data = {"id": 52, "handle": self.handle}
        elif path == "oauth/revoke":
            assert kwargs["data"] == {"token": "test-access"}
            data = {}
        elif path.startswith("users/by-judge/zoj/"):
            if path.split("/")[-1] not in self.keys:
                status = 404
            data = {"handle": self.handle}
        elif path == "users/" + self.handle:
            data = {"handle": self.handle, "id": self.remote_id, "tier": 13, "rating": 1145, **self.profile_stats}
        elif path == f"users/{self.handle}/activity/days":
            assert method == "GET" and "Authorization" not in kwargs["headers"]
            self.activity_queries.append(kwargs["params"])
            data = {**kwargs["params"], "days": self.activity_days}
        else:
            assert path.startswith("judges/zoj/")
            resource = path.removeprefix("judges/zoj/")
            body = kwargs["json"]
            if resource.endswith("/link"):
                key = resource.split("/")[1]
                if method == "POST":
                    assert kwargs["headers"]["Authorization"] == "Bearer test-access"
                    if self.conflict:
                        status, data = 409, {"error": {"code": self.conflict}}
                    else:
                        self.keys.add(key)
                        data = {"accountId": key, "status": "linked", "linkedUser": {"handle": self.handle}}
                else:
                    assert method == "DELETE" and "Authorization" not in kwargs["headers"]
                    if self.fail:
                        raise httpx.TimeoutException("unavailable")
                    self.keys.discard(key)
                    data = {"accountId": key, "status": "unlinked"}
            elif method == "GET":
                if resource == "changes":
                    after = kwargs["params"]["after"]
                    data = {"changes": self.feed[after:], "cursor": len(self.feed), "hasMore": False}
                elif resource == "problems":
                    data = {"problems": list(self.problems.values()), "next": None}
                else:
                    assert resource.endswith("/standings")
                    data = {"standings": list(self.records.get(resource.split("/")[1], {}).values()), "next": None}
            elif resource == "accounts":
                self.names.extend(body["accounts"])
                data = {"results": [{"accountId": p["accountId"], "status": "updated"} for p in body["accounts"]]}
            elif resource == "problems":
                self.catalogs.append((body["problems"], []))
                data = {"results": []}
                for p in body["problems"]:
                    k = p["problemId"]
                    self.problems[k] = p
                    data["results"].append({"problemId": k, "status": "created",
                        "solvedacProblems": [{"problemId": ZOJ_PROBLEM_OFFSET + int(k), "subId": ""}]})
            elif resource == "problems/remove":
                self.catalogs.append(([], body["problemIds"]))
                for k in body["problemIds"]:
                    self.problems.pop(k, None)
                data = {"results": [{"problemId": k, "status": "updated"} for k in body["problemIds"]]}
            elif resource == "standings":
                items = body["standings"]
                self.writes.append(items)
                if self.fail:
                    raise httpx.TimeoutException("unavailable")
                self.batches.append([(int(p["problemId"]), p["score"]) for p in items])
                data = {"results": []}
                for p in items:
                    k, n = p["accountId"], p["problemId"]
                    assert k in self.keys and n in self.problems
                    row = {"accountId": k, "problemId": n}
                    if n in self.refuse:
                        row.update(status="refused", error={"code": self.refuse[n]})
                    else:
                        row.update(status="accepted", eventId=1)
                        if p["score"] is None:
                            self.records.setdefault(k, {}).pop(n, None)
                        else:
                            self.records.setdefault(k, {})[n] = p
                    data["results"].append(row)
            else:
                assert resource == "contributions"
                self.votes.extend(body[resource])
                data = {"results": [{"contributionId": v["contributionId"], "status": "created"} for v in body[resource]]}
        return httpx.Response(status, request=httpx.Request(method, url), json=data)
