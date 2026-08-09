"""Cricket training list API.

One Lambda behind a CloudFront /api/* behaviour. Two audiences:

  * participants  - see the session title and headcount, add a name, and see
                    and remove only the names they added themselves
  * coaches       - see the full roster, manage titles, start a new list,
                    read past lists

Only the coaches' screen ever exposes who is coming.

Storage is a single DynamoDB table with two kinds of partition:

    pk="LISTS"          sk=<list_id>          -> {title, createdAt}
    pk="LIST#<list_id>" sk="ENTRY#<entry_id>" -> {name, token, createdAt}

IDs are zero-padded nanosecond timestamps plus a random suffix, so they sort
chronologically as strings. That means "the latest list" is just a descending
query with Limit=1 and there is no pointer item to keep in sync.

Reads are strongly consistent throughout. At this scale the extra cost is
immaterial, and it avoids a participant removing their name only for the
page to reload and show it still there.
"""

import hashlib
import hmac
import json
import os
import time
import uuid

import boto3
from boto3.dynamodb.conditions import Key

TABLE_NAME = os.environ["TABLE_NAME"]
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
SESSION_SECRET = os.environ["SESSION_SECRET"]

table = boto3.resource("dynamodb").Table(TABLE_NAME)

SESSION_TTL = 60 * 60 * 24 * 30  # 30 days; coaches shouldn't re-login weekly
COOKIE_NAME = "cr_admin"
MAX_NAME_LEN = 60
MAX_TITLE_LEN = 100
MAX_ENTRIES = 300


class HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# --------------------------------------------------------------- helpers ----


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def time_ordered_id():
    """A zero-padded nanosecond timestamp plus randomness.

    Lexicographic order equals chronological order, so DynamoDB's own sort key
    ordering gives us "newest list first" and "entries in sign-up order" for
    free — no sorting, no secondary index. Nanoseconds rather than milliseconds
    so that two writes in the same instant (a double-tapped "new list", two
    players signing up together) still get a deterministic order.
    """
    return f"{time.time_ns():019d}{uuid.uuid4().hex[:8]}"


def respond(status, body, cookies=None):
    out = {
        "statusCode": status,
        "headers": {
            "content-type": "application/json",
            "cache-control": "no-store",
        },
        "body": json.dumps(body, default=str),
    }
    if cookies:
        out["cookies"] = cookies
    return out


def clean_text(raw, field, max_len):
    if not isinstance(raw, str):
        raise HttpError(400, f"{field} must be text")
    # Collapse whitespace so " Jack  Smith " and "Jack Smith" are the same.
    value = " ".join(raw.split())
    if not value:
        raise HttpError(400, f"{field} can't be empty")
    if len(value) > max_len:
        raise HttpError(400, f"{field} must be {max_len} characters or fewer")
    return value


# ------------------------------------------------------------------ auth ----


def make_session():
    expires = int(time.time()) + SESSION_TTL
    signature = hmac.new(
        SESSION_SECRET.encode(), str(expires).encode(), hashlib.sha256
    ).hexdigest()
    return f"{expires}.{signature}"


def session_is_valid(token):
    if not token or "." not in token:
        return False
    expires, _, signature = token.partition(".")
    if not expires.isdigit():
        return False
    expected = hmac.new(
        SESSION_SECRET.encode(), expires.encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return False
    return int(expires) > time.time()


def is_admin(event):
    for raw in event.get("cookies") or []:
        name, _, value = raw.partition("=")
        if name.strip() == COOKIE_NAME and session_is_valid(value):
            return True
    return False


def require_admin(event):
    if not is_admin(event):
        raise HttpError(401, "Not signed in")


# ------------------------------------------------------------------ data ----


def list_metas():
    """All lists, newest first."""
    result = table.query(
        KeyConditionExpression=Key("pk").eq("LISTS"),
        ScanIndexForward=False,
        ConsistentRead=True,
    )
    return [
        {"listId": i["sk"], "title": i.get("title", ""), "createdAt": i.get("createdAt")}
        for i in result.get("Items", [])
    ]


def latest_meta():
    result = table.query(
        KeyConditionExpression=Key("pk").eq("LISTS"),
        ScanIndexForward=False,
        Limit=1,
        ConsistentRead=True,
    )
    items = result.get("Items", [])
    if not items:
        return None
    item = items[0]
    return {
        "listId": item["sk"],
        "title": item.get("title", ""),
        "createdAt": item.get("createdAt"),
    }


def get_meta(list_id):
    item = table.get_item(
        Key={"pk": "LISTS", "sk": list_id}, ConsistentRead=True
    ).get("Item")
    if not item:
        raise HttpError(404, "That list doesn't exist")
    return {
        "listId": item["sk"],
        "title": item.get("title", ""),
        "createdAt": item.get("createdAt"),
    }


def get_entries(list_id):
    # Entry IDs are time-ordered, so ascending sort-key order is sign-up order.
    # Note the removal token is deliberately not included: it is returned once,
    # to whoever added the name, and never published to the whole list.
    result = table.query(
        KeyConditionExpression=Key("pk").eq(f"LIST#{list_id}"), ConsistentRead=True
    )
    return [
        {
            "entryId": i["sk"].split("#", 1)[1],
            "name": i.get("name", ""),
            "createdAt": i.get("createdAt"),
        }
        for i in result.get("Items", [])
    ]


def create_list(title):
    list_id = time_ordered_id()
    table.put_item(
        Item={"pk": "LISTS", "sk": list_id, "title": title, "createdAt": now_iso()}
    )
    return {"listId": list_id, "title": title}


def require_latest(list_id):
    """Older lists are immutable. Enforced here so a stale phone tab can't write."""
    latest = latest_meta()
    if latest is None:
        raise HttpError(404, "No training list has been created yet")
    if latest["listId"] != list_id:
        raise HttpError(409, "This list is closed — refresh for the current one")
    return latest


# --------------------------------------------------------------- handlers ---


def own_entries(list_id, refs):
    """Resolve the caller's own entries from the (entryId, token) pairs their
    browser kept.

    This is the only way a participant sees any name at all: they present the
    tokens they were given when they signed up, and get back just those. Refs
    that don't match — stale, tampered with, or from a closed list — are
    dropped silently rather than reported, so this can't be used to probe for
    which entry IDs exist.
    """
    if not isinstance(refs, list):
        return []

    found = []
    for ref in refs[:20]:  # bound the work; nobody signs up 20 times
        if not isinstance(ref, dict):
            continue
        entry_id, token = ref.get("entryId"), ref.get("token")
        if not isinstance(entry_id, str) or not isinstance(token, str):
            continue
        item = table.get_item(
            Key={"pk": f"LIST#{list_id}", "sk": f"ENTRY#{entry_id}"},
            ConsistentRead=True,
        ).get("Item")
        if item and hmac.compare_digest(str(item.get("token", "")), token):
            found.append(
                {
                    "entryId": entry_id,
                    "name": item.get("name", ""),
                    "createdAt": item.get("createdAt"),
                }
            )
    found.sort(key=lambda e: e["entryId"])  # time-ordered IDs == sign-up order
    return found


def handle_get_list(event, body):
    """The participants' view: title, how many are coming, and your own names.

    Deliberately never returns the roster — that lives on the coaches' screen.
    It's a POST because the caller's removal tokens travel in the body, where
    they stay out of URLs and access logs.
    """
    latest = latest_meta()
    if latest is None:
        return respond(200, {"list": None})

    list_id = latest["listId"]
    count = table.query(
        KeyConditionExpression=Key("pk").eq(f"LIST#{list_id}"),
        Select="COUNT",
        ConsistentRead=True,
    )["Count"]
    refs = (body.get("mine") or {}).get(list_id)
    return respond(
        200, {"list": {**latest, "count": count, "yours": own_entries(list_id, refs)}}
    )


def handle_add_entry(event, body):
    list_id = body.get("listId")
    latest = require_latest(list_id)
    name = clean_text(body.get("name"), "Name", MAX_NAME_LEN)

    count = table.query(
        KeyConditionExpression=Key("pk").eq(f"LIST#{list_id}"),
        Select="COUNT",
        ConsistentRead=True,
    )["Count"]
    if count >= MAX_ENTRIES:
        raise HttpError(409, "This list is full")

    entry_id = time_ordered_id()
    # Holding this token is what proves the entry is yours. It goes back to the
    # browser once and lives in localStorage; it is never shown to anyone else.
    token = uuid.uuid4().hex
    table.put_item(
        Item={
            "pk": f"LIST#{list_id}",
            "sk": f"ENTRY#{entry_id}",
            "name": name,
            "token": token,
            "createdAt": now_iso(),
        }
    )
    return respond(
        200,
        {"entryId": entry_id, "token": token, "name": name, "listId": latest["listId"]},
    )


def handle_remove_entry(event, body):
    list_id = body.get("listId")
    require_latest(list_id)
    entry_id = body.get("entryId")
    token = body.get("token")
    if not isinstance(entry_id, str) or not entry_id:
        raise HttpError(400, "entryId is required")
    if not isinstance(token, str) or not token:
        raise HttpError(400, "token is required")

    item = table.get_item(
        Key={"pk": f"LIST#{list_id}", "sk": f"ENTRY#{entry_id}"}, ConsistentRead=True
    ).get("Item")
    # Already gone: treat as success so a double-tap isn't an error.
    if item is None:
        return respond(200, {"ok": True})
    if not hmac.compare_digest(str(item.get("token", "")), token):
        raise HttpError(403, "You can only remove your own name")

    table.delete_item(Key={"pk": f"LIST#{list_id}", "sk": f"ENTRY#{entry_id}"})
    return respond(200, {"ok": True})


def handle_login(event, body):
    supplied = body.get("password")
    if not isinstance(supplied, str) or not hmac.compare_digest(
        supplied, ADMIN_PASSWORD
    ):
        raise HttpError(401, "Wrong password")
    cookie = (
        f"{COOKIE_NAME}={make_session()}; Path=/; Max-Age={SESSION_TTL}; "
        "HttpOnly; Secure; SameSite=Strict"
    )
    return respond(200, {"ok": True}, cookies=[cookie])


def handle_logout(event, body):
    cookie = f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict"
    return respond(200, {"ok": True}, cookies=[cookie])


def handle_session(event, body):
    return respond(200, {"authed": is_admin(event)})


def handle_admin_lists(event, body):
    require_admin(event)
    metas = list_metas()
    latest_id = metas[0]["listId"] if metas else None
    for meta in metas:
        meta["isLatest"] = meta["listId"] == latest_id
    return respond(200, {"lists": metas})


def handle_admin_get_list(event, body, list_id):
    require_admin(event)
    meta = get_meta(list_id)
    latest = latest_meta()
    return respond(
        200,
        {
            "list": {
                **meta,
                "isLatest": bool(latest and latest["listId"] == list_id),
                "entries": get_entries(list_id),
            }
        },
    )


def handle_admin_remove_entry(event, body):
    """Coaches can take anyone off the current list.

    No removal token needed — being signed in is the authority. Still limited
    to the current list, so history stays immutable for coaches too.
    """
    require_admin(event)
    list_id = body.get("listId")
    require_latest(list_id)
    entry_id = body.get("entryId")
    if not isinstance(entry_id, str) or not entry_id:
        raise HttpError(400, "entryId is required")
    table.delete_item(Key={"pk": f"LIST#{list_id}", "sk": f"ENTRY#{entry_id}"})
    return respond(200, {"ok": True})


def handle_admin_create_list(event, body):
    require_admin(event)
    title = clean_text(body.get("title"), "Title", MAX_TITLE_LEN)
    return respond(200, {"list": create_list(title)})


def handle_admin_set_title(event, body):
    require_admin(event)
    list_id = body.get("listId")
    require_latest(list_id)
    title = clean_text(body.get("title"), "Title", MAX_TITLE_LEN)
    table.put_item(
        Item={
            "pk": "LISTS",
            "sk": list_id,
            "title": title,
            "createdAt": get_meta(list_id)["createdAt"],
        }
    )
    return respond(200, {"ok": True, "title": title})


ROUTES = {
    ("POST", "/list"): handle_get_list,
    ("POST", "/entries/add"): handle_add_entry,
    ("POST", "/entries/remove"): handle_remove_entry,
    ("POST", "/admin/login"): handle_login,
    ("POST", "/admin/logout"): handle_logout,
    ("GET", "/admin/session"): handle_session,
    ("GET", "/admin/lists"): handle_admin_lists,
    ("POST", "/admin/lists"): handle_admin_create_list,
    ("POST", "/admin/entries/remove"): handle_admin_remove_entry,
    ("POST", "/admin/title"): handle_admin_set_title,
}


def lambda_handler(event, context):
    method = event["requestContext"]["http"]["method"]
    path = event.get("rawPath", "")
    if path.startswith("/api"):
        path = path[4:]
    path = "/" + path.strip("/")

    try:
        raw_body = event.get("body") or ""
        if event.get("isBase64Encoded"):
            import base64

            raw_body = base64.b64decode(raw_body).decode("utf-8")
        body = json.loads(raw_body) if raw_body.strip() else {}
        if not isinstance(body, dict):
            raise HttpError(400, "Body must be a JSON object")

        handler = ROUTES.get((method, path))
        if handler:
            return handler(event, body)

        # /admin/lists/<id> is the only path with a variable segment.
        if method == "GET" and path.startswith("/admin/lists/"):
            return handle_admin_get_list(event, body, path.rsplit("/", 1)[1])

        raise HttpError(404, "Unknown endpoint")

    except HttpError as err:
        return respond(err.status, {"error": err.message})
    except json.JSONDecodeError:
        return respond(400, {"error": "Body must be valid JSON"})
    except Exception:  # noqa: BLE001 - never leak internals to the browser
        import traceback

        traceback.print_exc()
        return respond(500, {"error": "Something went wrong"})
