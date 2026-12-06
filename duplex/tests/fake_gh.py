#!/usr/bin/env python3
"""Stand-in for `gh` in tests (DUPLEX_GH points here). Answers the read-only calls github.py makes with fixed data.
FAKE_GH_MODE: ok (default) | fail (every call exits 1) | slow (every call sleeps FAKE_GH_SLEEP s) |
partial (`issue list` and `search issues` fail, the rest answer). Every call's argv is appended to FAKE_GH_LOG.
"""
import json
import os
import sys
import time

MODE = os.environ.get("FAKE_GH_MODE", "ok")
NOW = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7200))  # two hours ago
LONG = "修正字幕 App 在 遠端機 上斷線後不會自己重連的問題，順便整理設定檔與 README 的錯字，還有很多很多字很多很多字，再多一些字讓它超過六十個字"


def out(obj) -> int:
    print(json.dumps(obj, ensure_ascii=False))
    return 0


def main() -> int:
    a = sys.argv[1:]
    if os.environ.get("FAKE_GH_LOG"):
        with open(os.environ["FAKE_GH_LOG"], "a") as f:
            f.write(json.dumps(a, ensure_ascii=False) + "\n")
    if MODE == "fail":
        print("HTTP 401: Bad credentials (https://api.github.com/graphql)", file=sys.stderr)
        return 1
    if MODE == "slow":
        time.sleep(float(os.environ.get("FAKE_GH_SLEEP", "5")))
    if MODE == "partial" and (a[:2] == ["issue", "list"] or a[:2] == ["search", "issues"]):
        print("GraphQL: something went wrong", file=sys.stderr)
        return 1
    if a[:4] == ["api", "-X", "GET", "user"]:
        return out({"login": "fake-user", "id": 1})
    if a[:2] == ["search", "prs"]:
        return out([{"repository": {"nameWithOwner": "fake-user/caption-app"}, "number": 12, "title": LONG,
                     "updatedAt": NOW, "isDraft": False, "author": {"login": "fake-user"}}])
    if a[:2] == ["search", "issues"]:
        return out([{"repository": {"nameWithOwner": "fake-user/voice"}, "number": 7, "title": "熱鍵沒有載入",
                     "updatedAt": NOW},
                    {"repository": {"nameWithOwner": "fake-user/voice"}, "number": 8,
                     "title": "[health] ⌘E 的熱鍵 agent 沒有載入", "updatedAt": NOW}])
    if a[:2] == ["repo", "list"]:
        return out([{"nameWithOwner": f"fake-user/repo{i}", "pushedAt": NOW} for i in range(20)])
    if any("fake-user/missing" in x for x in a):
        print("GraphQL: Could not resolve to a Repository with the name 'fake-user/missing'.", file=sys.stderr)
        return 1
    if a[:2] == ["repo", "view"]:
        return out({"nameWithOwner": a[2], "defaultBranchRef": {"name": "main"}, "pushedAt": NOW})
    if a[:2] == ["pr", "list"] and a[-1] == "number,statusCheckRollup":  # GET /work: checks for the searched PRs
        return out([{"number": 12, "statusCheckRollup": [
            {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "FAILURE"}]}])
    if a[:2] == ["pr", "list"]:
        return out([{"number": 3, "title": "加上 GitHub 查詢", "isDraft": False, "author": {"login": "fake-user"},
                     "updatedAt": NOW, "statusCheckRollup": [
                         {"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "FAILURE"},
                         {"__typename": "CheckRun", "name": "lint", "status": "IN_PROGRESS", "conclusion": ""},
                         {"__typename": "StatusContext", "context": "ci", "state": "SUCCESS"}]},
                    {"number": 4, "title": "文件", "isDraft": True, "author": {"login": "bot"}, "updatedAt": NOW,
                     "statusCheckRollup": []}])
    if a[:2] == ["issue", "list"]:
        return out([{"number": 9, "title": "麥克風雜音", "updatedAt": NOW}])
    if a[:3] == ["api", "-X", "GET"] and a[3].startswith("repos/fake-user/voice/issues/7"):
        if a[3].endswith("/comments?per_page=100"):
            return out([{"user": {"login": f"u{i}"}, "created_at": NOW, "body": f"留言 {i}"} for i in range(5)])
        return out({"number": 7, "title": "熱鍵沒有載入", "state": "open", "user": {"login": "fake-user"},
                    "created_at": NOW, "updated_at": NOW, "body": "按 F5 沒反應。" + LONG * 40})
    if a[:3] == ["api", "-X", "GET"] and "/issues/" in a[3]:
        print("gh: Not Found (HTTP 404)", file=sys.stderr)
        return 1
    if a[:3] == ["api", "-X", "GET"] and "/commits" in a[3]:
        return out([{"sha": f"{i:07d}abcdef", "commit": {"message": f"commit {i}\n\nbody",
                     "author": {"name": "Fake", "date": NOW}}} for i in range(5)])
    if a[:2] == ["run", "list"]:
        return out([{"workflowName": "validate", "status": "completed", "conclusion": "success", "headBranch": "main",
                     "createdAt": NOW, "displayTitle": "run tests"}])
    print(f"fake gh: unsupported {a}", file=sys.stderr)
    return 2


sys.exit(main())
