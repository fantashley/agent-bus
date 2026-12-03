#!/usr/bin/env python3
"""Stand-in for `gh api` (#151): answers the calls `agent-bus pr` makes from a JSON state file
($FAKE_GH_STATE), records every call there, and never talks to a network.

The state holds the pull request (`pr`, as GraphQL returns it), the posting account (`me`), the
merge base GitHub reports (`merge_base`, `base_sha`), and what has been "posted": `reviews`,
`comments` (inline comments and replies) and `threads` (resolved or not).  `fail_review` makes the
next review POST fail: "422" as GitHub refusing it, "lost" as a dropped connection after it landed.
`deleted` lists comment ids deleted on GitHub (a reply to one, or reading it, is a 404), and
`fail_reply` maps a comment id to the error every reply POST to it gets, and `hidden` lists comment
ids that answer 404 when read alone but are still listed (#216).
"""
import json
import os
import sys

path = os.environ["FAKE_GH_STATE"]
st = json.load(open(path))
argv = sys.argv[1:]
assert argv[0] == "api", argv
args = argv[1:]
host, method, fields, endpoint, paginate = None, "GET", {}, None, False
i = 0
while i < len(args):
    a = args[i]
    if a == "--hostname":
        host, i = args[i + 1], i + 2
    elif a == "--method":
        method, i = args[i + 1], i + 2
    elif a in ("-f", "-F"):
        k, _, v = args[i + 1].partition("=")
        fields[k], i = v, i + 2
    elif a == "--input":
        i += 2
    elif a in ("--paginate", "--slurp"):
        paginate, i = True, i + 1
    else:
        endpoint, i = a, i + 1
body = json.loads(sys.stdin.read() or "null") if "--input" in args else None
st.setdefault("calls", []).append({"host": host, "method": method, "endpoint": endpoint,
                                   "query": (fields.get("query") or "")[:40], "body": body})
repo = st["repo"]
pr = st["pr"]
base = f"repos/{repo}/pulls/{pr['number']}"


def save():
    json.dump(st, open(path, "w"), indent=1)


def out(value):
    save()
    print(json.dumps([value] if paginate else value))
    sys.exit(0)


def fail(msg):
    save()
    print(msg, file=sys.stderr)
    sys.exit(1)


if host != st.get("host", "github.com"):
    fail(f"wrong host {host}")
if endpoint == "user":
    out({"login": st["me"]})
if endpoint == "graphql":
    q = fields["query"]
    if "resolveReviewThread" in q or "unresolveReviewThread" in q:
        if st.get("fail_threads"):
            fail("HTTP 403: Resource not accessible")
        for t in st.setdefault("threads", []):
            if t["id"] == fields["id"]:
                t["isResolved"] = q.lstrip().startswith("mutation") and "unresolve" not in q
        out({"data": {}})
    if "reviewThreads" in q:
        nodes = [{"id": t["id"], "isResolved": t["isResolved"], "comments": {"nodes": [{"id": t["first"]}]}}
                 for t in st.get("threads", [])]
        out({"data": {"repository": {"pullRequest": {"reviewThreads": {
            "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}}})
    if "closingIssuesReferences" in q:
        out({"data": {"repository": {"pullRequest": pr}}})
    fail(f"unknown query {q[:60]}")
if endpoint == base and method == "GET":
    out({"head": {"sha": pr["headRefOid"]}, "base": {"ref": pr["baseRefName"], "sha": st["base_sha"]}})
if endpoint.startswith(f"repos/{repo}/compare/"):
    out({"merge_base_commit": {"sha": st["merge_base"]}})
if endpoint == f"{base}/reviews" and method == "GET":
    out(st.setdefault("reviews", []))
if endpoint == f"{base}/reviews" and method == "POST":
    if st.get("fail_review") == "422":
        st["fail_review"] = None
        fail("gh: Unprocessable Entity (HTTP 422)")
    rid = 100 + len(st.setdefault("reviews", []))
    st["reviews"].append({"id": rid, "body": body["body"], "user": {"login": st["me"]}, "state": "COMMENTED",
                          "commit_id": body["commit_id"], "event": body["event"]})
    for c in body["comments"]:
        cid = 1000 + len(st.setdefault("comments", []))
        st["comments"].append({"id": cid, "node_id": f"N{cid}", "body": c["body"], "path": c["path"],
                               "line": c["line"], "user": {"login": st["me"]}, "review": rid})
        st.setdefault("threads", []).append({"id": f"T{cid}", "isResolved": False, "first": f"N{cid}"})
    if st.get("fail_review") == "lost":
        st["fail_review"] = None
        fail("gh: connection reset")
    out({"id": rid})
if endpoint.startswith(f"{base}/reviews/") and endpoint.endswith("/comments"):
    rid = int(endpoint.split("/")[-2])
    out([c for c in st.get("comments", []) if c.get("review") == rid])
if endpoint == f"{base}/comments" and method == "GET":
    out([c for c in st.get("comments", []) if c["id"] not in st.get("deleted", [])])
if endpoint.startswith(f"repos/{repo}/pulls/comments/") and method == "GET":
    cid = int(endpoint.split("/")[-1])
    if cid in st.get("deleted", []) + st.get("hidden", []) or not any(c["id"] == cid for c in st.get("comments", [])):
        fail("gh: Not Found (HTTP 404)")
    out(next(c for c in st["comments"] if c["id"] == cid))
if endpoint.startswith(f"{base}/comments/") and endpoint.endswith("/replies") and method == "POST":
    parent = endpoint.split("/")[-2]
    if parent in st.get("fail_reply", {}):
        fail(st["fail_reply"][parent])
    if int(parent) in st.get("deleted", []):
        fail("gh: Not Found (HTTP 404)")
    cid = 1000 + len(st.setdefault("comments", []))
    st["comments"].append({"id": cid, "node_id": f"N{cid}", "body": body["body"], "user": {"login": st["me"]},
                           "in_reply_to_id": int(endpoint.split("/")[-2])})
    out({"id": cid})
fail(f"unexpected call {method} {endpoint}")
