"""Exercise the Lambda handler against an in-memory stand-in for DynamoDB."""
import json, os, sys
from unittest import mock

os.environ.update(
    TABLE_NAME="t", ADMIN_PASSWORD="hunter2", SESSION_SECRET="testsecret"
)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "api"))


class FakeTable:
    def __init__(self):
        self.items = {}

    def put_item(self, Item):
        self.items[(Item["pk"], Item["sk"])] = dict(Item)

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": item} if item else {}

    def delete_item(self, Key):
        self.items.pop((Key["pk"], Key["sk"]), None)

    def query(self, KeyConditionExpression, ScanIndexForward=True, Limit=None,
              Select=None, ConsistentRead=False):
        pk = KeyConditionExpression.get_expression()["values"][1]
        rows = sorted(
            (v for (p, _), v in self.items.items() if p == pk),
            key=lambda i: i["sk"],
            reverse=not ScanIndexForward,
        )
        if Limit:
            rows = rows[:Limit]
        if Select == "COUNT":
            return {"Count": len(rows)}
        return {"Items": rows, "Count": len(rows)}


fake = FakeTable()
with mock.patch("boto3.resource") as res:
    res.return_value.Table.return_value = fake
    import lambda_function as app

failures = []


def call(method, path, body=None, cookies=None):
    if method == "POST" and body is None:
        body = {}
    event = {
        "requestContext": {"http": {"method": method}},
        "rawPath": "/api" + path,
        "body": json.dumps(body) if body is not None else "",
        "cookies": cookies or [],
    }
    r = app.lambda_handler(event, None)
    return r["statusCode"], json.loads(r["body"]), r.get("cookies", [])


def get_list(*refs):
    """Participant view. Any refs are (listId, entryId, token) triples that
    this imaginary browser has in localStorage."""
    mine = {}
    for list_id, entry_id, token in refs:
        mine.setdefault(list_id, []).append({"entryId": entry_id, "token": token})
    return call("POST", "/list", {"mine": mine})


def check(label, actual, expected):
    ok = actual == expected
    print(f"{'  ok' if ok else 'FAIL'}  {label}" + ("" if ok else f"  ({actual!r} != {expected!r})"))
    if not ok:
        failures.append(label)


# --- unauthenticated surface ------------------------------------------------
s, b, _ = get_list()
check("empty state returns no list", (s, b), (200, {"list": None}))

s, b, _ = call("GET", "/admin/lists")
check("admin list rejects anonymous", (s, b["error"]), (401, "Not signed in"))

s, b, _ = call("POST", "/admin/lists", {"title": "Sneaky"})
check("create rejects anonymous", s, 401)

s, b, _ = call("POST", "/admin/login", {"password": "wrong"})
check("wrong password rejected", (s, b["error"]), (401, "Wrong password"))

# --- login ------------------------------------------------------------------
s, b, cookies = call("POST", "/admin/login", {"password": "hunter2"})
check("correct password accepted", s, 200)
cookie = cookies[0].split(";")[0]
check("cookie is HttpOnly", "HttpOnly" in cookies[0], True)
check("cookie is Secure", "Secure" in cookies[0], True)

s, b, _ = call("GET", "/admin/session", cookies=[cookie])
check("session recognised", b, {"authed": True})

s, b, _ = call("GET", "/admin/session", cookies=["cr_admin=9999999999.deadbeef"])
check("forged cookie rejected", b, {"authed": False})

# --- create a list ----------------------------------------------------------
s, b, _ = call("POST", "/admin/lists", {"title": "  Saturday   Training 09/AUG "},
               cookies=[cookie])
check("list created", s, 200)
check("title whitespace collapsed", b["list"]["title"], "Saturday Training 09/AUG")
list1 = b["list"]["listId"]

s, b, _ = get_list()
check("participants see the list", b["list"]["title"], "Saturday Training 09/AUG")
check("list starts empty", b["list"]["count"], 0)
check("no entries of your own yet", b["list"]["yours"], [])

# --- participants add names -------------------------------------------------
s, b, _ = call("POST", "/entries/add", {"listId": list1, "name": "Brendan"})
check("name added", s, 200)
brendan, brendan_token = b["entryId"], b["token"]

s, b, _ = call("POST", "/entries/add", {"listId": list1, "name": "Jack Smith"})
jack, jack_token = b["entryId"], b["token"]
call("POST", "/entries/add", {"listId": list1, "name": "Michael and Joel"})

# --- participants must not see who else is coming ---------------------------
s, b, _ = get_list()
check("headcount visible", b["list"]["count"], 3)
check("roster never sent to participants", "entries" in b["list"], False)
check("a stranger sees nobody's name", b["list"]["yours"], [])

s, b, _ = get_list((list1, brendan, brendan_token))
check("you see your own name", [e["name"] for e in b["list"]["yours"]], ["Brendan"])
check("and only your own", len(b["list"]["yours"]), 1)
check("your own token isn't echoed back",
      any("token" in e for e in b["list"]["yours"]), False)

s, b, _ = get_list((list1, brendan, brendan_token), (list1, jack, jack_token))
check("two of your own, in sign-up order",
      [e["name"] for e in b["list"]["yours"]], ["Brendan", "Jack Smith"])

s, b, _ = get_list((list1, brendan, "wrong-token"))
check("a guessed entry ID reveals nothing", b["list"]["yours"], [])

s, b, _ = get_list((list1, "made-up-id", brendan_token))
check("a made-up entry ID reveals nothing", b["list"]["yours"], [])

s, b, _ = call("POST", "/entries/add", {"listId": list1, "name": "   "})
check("blank name rejected", (s, b["error"]), (400, "Name can't be empty"))

s, b, _ = call("POST", "/entries/add", {"listId": list1, "name": "x" * 61})
check("overlong name rejected", s, 400)

# --- self-removal -----------------------------------------------------------
s, b, _ = call("POST", "/entries/remove", {"listId": list1, "entryId": brendan})
check("removal without a token rejected", s, 400)

s, b, _ = call("POST", "/entries/remove",
               {"listId": list1, "entryId": brendan, "token": "guessed"})
check("removing someone else's name rejected", (s, b["error"]),
      (403, "You can only remove your own name"))
s, b, _ = get_list()
check("that entry survived", b["list"]["count"], 3)

s, b, _ = call("POST", "/entries/remove",
               {"listId": list1, "entryId": brendan, "token": brendan_token})
check("entry removed with correct token", s, 200)
s, b, _ = get_list()
check("two entries left", b["list"]["count"], 2)

s, b, _ = call("POST", "/entries/remove",
               {"listId": list1, "entryId": brendan, "token": brendan_token})
check("removing twice is not an error", s, 200)

# --- coaches can remove anyone ----------------------------------------------
s, b, _ = call("POST", "/entries/add", {"listId": list1, "name": "Wrong Entry"})
oops = b["entryId"]

s, b, _ = call("POST", "/admin/entries/remove", {"listId": list1, "entryId": oops})
check("coach removal rejects anonymous", (s, b["error"]), (401, "Not signed in"))
s, b, _ = get_list()
check("that entry survived the anonymous attempt", b["list"]["count"], 3)

s, b, _ = call("POST", "/admin/entries/remove", {"listId": list1, "entryId": oops},
               cookies=[cookie])
check("coach removes without a token", s, 200)
s, b, _ = get_list()
check("headcount reflects the coach removal", b["list"]["count"], 2)

s, b, _ = call("POST", "/admin/entries/remove", {"listId": list1},
               cookies=[cookie])
check("coach removal needs an entryId", (s, b["error"]), (400, "entryId is required"))

# --- title update -----------------------------------------------------------
s, b, _ = call("POST", "/admin/title", {"listId": list1, "title": "Sat Training 09/AUG"},
               cookies=[cookie])
check("title updated", s, 200)
s, b, _ = get_list()
check("new title visible", b["list"]["title"], "Sat Training 09/AUG")
check("entries survived title update", b["list"]["count"], 2)

# --- new list closes the old one -------------------------------------------
s, b, _ = call("POST", "/admin/lists", {"title": "Sat Training 16/AUG"}, cookies=[cookie])
list2 = b["list"]["listId"]
check("second list is distinct", list2 != list1, True)

s, b, _ = get_list()
check("participants now see the new list", b["list"]["listId"], list2)
check("new list is empty", b["list"]["count"], 0)

s, b, _ = get_list((list1, jack, jack_token))
check("old tokens show nothing on the new list", b["list"]["yours"], [])

s, b, _ = call("POST", "/entries/add", {"listId": list1, "name": "Too Late"})
check("old list rejects new names", (s, b["error"]),
      (409, "This list is closed — refresh for the current one"))

s, b, _ = call("POST", "/entries/remove",
               {"listId": list1, "entryId": "whatever", "token": "x"})
check("old list rejects removals", s, 409)

s, b, _ = call("POST", "/admin/title", {"listId": list1, "title": "Rewriting history"},
               cookies=[cookie])
check("old list title is immutable", s, 409)

s, b, _ = call("POST", "/admin/entries/remove", {"listId": list1, "entryId": jack},
               cookies=[cookie])
check("coaches can't edit a closed list either", s, 409)

# --- archive access ---------------------------------------------------------
s, b, _ = call("GET", "/admin/lists", cookies=[cookie])
check("both lists listed", len(b["lists"]), 2)
check("newest first", b["lists"][0]["listId"], list2)
check("latest flagged", [l["isLatest"] for l in b["lists"]], [True, False])

s, b, _ = call("GET", f"/admin/lists/{list1}", cookies=[cookie])
check("archive readable", s, 200)
check("archive retains its entries", len(b["list"]["entries"]), 2)
check("archive marked not-latest", b["list"]["isLatest"], False)

s, b, _ = call("GET", f"/admin/lists/{list1}")
check("archive needs auth", s, 401)

s, b, _ = call("GET", "/admin/lists/nope", cookies=[cookie])
check("missing list 404s", s, 404)

# --- misc -------------------------------------------------------------------
s, b, _ = call("GET", "/nonsense")
check("unknown route 404s", s, 404)

print()
if failures:
    print(f"{len(failures)} FAILED: {failures}")
    sys.exit(1)
print("all checks passed")
