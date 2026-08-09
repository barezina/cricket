# Cricket training list

A phone-first sign-up sheet for training sessions.

- **`/`** — participants see the session title and how many are coming, add a
  name, and see or remove only the names they added themselves.
- **`/admin.html`** — coaches see the full roster, rename the session, start a
  new one, read past ones.

The roster is only ever visible to coaches. Participants can't see who else is
attending.

Live at **https://cricket.freewifi.click**

## How it's put together

```
  cricket.freewifi.click
           │
      CloudFront ──── /*      → S3          (static HTML/CSS/JS, no build step)
           │
           └───────── /api/*  → Lambda      (Python, one file)
                                  │
                               DynamoDB     (on-demand)
```

Everything is one origin, so the browser makes same-origin requests and there
is no CORS anywhere.

### Storage

A single DynamoDB table with two kinds of partition:

| pk | sk | attributes |
| --- | --- | --- |
| `LISTS` | `<list_id>` | `title`, `createdAt` |
| `LIST#<list_id>` | `ENTRY#<entry_id>` | `name`, `token`, `createdAt` |

IDs are a nanosecond timestamp plus random suffix, so string order is
chronological order. That makes "the latest list" a descending query with
`Limit=1` and "entries in sign-up order" the natural query order — no pointer
item to keep in sync, and no secondary index.

### Who can do what

- **Participants** aren't authenticated. Adding a name returns a secret
  `token` that the browser keeps in `localStorage`. That token is the only
  thing that will show the name back to you or remove it, and the participants'
  endpoint never returns anybody's name without one — so you see and control
  exactly the entries you created, and nothing else. Presenting a guessed or
  stale token returns nothing rather than an error, so it can't be used to
  probe for which entries exist.
- **The headcount is public** to participants ("12 people coming"). It reveals
  no names; drop `count` from `handle_get_list` if even that is too much.
- **Coaches** share one password, exchanged for an HMAC-signed, `HttpOnly`
  session cookie that lasts 30 days. They can remove anyone from the current
  list without a removal token — being signed in is the authority — behind a
  two-tap confirmation that names the person.
- **Past lists are immutable.** The API refuses any write whose list isn't the
  current one, so a stale tab left open on a phone can't edit last week.
- **Australia only.** CloudFront geo-restriction (`whitelist: [AU]`) rejects
  every other country with a 403 before the request reaches S3 or Lambda. It
  covers the whole distribution — static pages and API alike. It's IP
  geolocation, so anyone overseas or on a VPN that exits outside Australia is
  locked out too. Widen it by adding country codes to `GeoRestriction` in
  `infra/main.yaml` (e.g. `[AU, NZ]`).

### Why not SQLite

Lambda's disk is ephemeral and AWS runs many instances concurrently, so a
SQLite file gets a different copy per container and concurrent sign-ups are
lost. The fixes (EFS, or download-modify-upload from S3) cost more and add a
VPC or a lost-write race. DynamoDB on-demand avoids both.

## Deploying

```sh
ADMIN_PASSWORD='choose-something' ./deploy.sh   # first time
./deploy.sh                                     # after that
```

The script deploys the ACM certificate stack to us-east-1 (CloudFront only
reads certs from there), packages the Lambda, deploys the main stack to
ap-southeast-2, uploads `web/`, and invalidates the CDN cache. It's idempotent.

Later runs reuse the stored password. To change it:

```sh
ADMIN_PASSWORD='new-one' ./deploy.sh
```

Useful overrides: `DOMAIN`, `HOSTED_ZONE_ID`, `REGION`, `STACK`.

## Tests

Neither suite needs an AWS account or a network.

```sh
python3 -m venv .venv && .venv/bin/pip install boto3
.venv/bin/python tests/test_api.py    # API against an in-memory DynamoDB
node tests/test_frontend.mjs          # app.js under real WebCrypto
```

The API suite covers the privacy boundary explicitly: a stranger sees no
names, a guessed entry ID reveals nothing, and tokens from a closed list
reveal nothing.

## Two things that will bite you

**CloudFront OAC needs two Lambda permissions, not one.** Granting only
`lambda:InvokeFunctionUrl` passes every configuration check — the OAC is
attached, the auth type is `AWS_IAM`, the resource policy looks right — and
Lambda still returns `403 AccessDeniedException` without ever invoking the
function. You also need `lambda:InvokeFunction`. See `ApiInvokePermission` in
`infra/main.yaml`.

**Lambda rejects unsigned payloads.** CloudFront signs the request but not the
body, so the browser must send `x-amz-content-sha256` with the SHA-256 of the
body on every POST. That's what the hashing in `web/app.js` is for; without
it, POSTs fail with `InvalidSignatureException`.

## Layout

```
infra/cert.yaml       ACM certificate (us-east-1)
infra/main.yaml       DynamoDB, Lambda, S3, CloudFront, Route53
api/lambda_function.py   the whole API
web/                  index.html, admin.html, app.js, style.css
tests/test_api.py     API tests, no AWS required
deploy.sh             one-shot deploy
```

## Cost

Effectively nothing. CloudFront's perpetual free tier covers 1 TB and 10M
requests a month, Lambda's covers 1M invocations, S3 holds a few hundred KB,
and DynamoDB on-demand at this volume is cents. The domain and hosted zone
were already paid for.

## Teardown

```sh
aws cloudformation delete-stack --stack-name cricket --region ap-southeast-2
aws cloudformation delete-stack --stack-name cricket-cert --region us-east-1
```

The DynamoDB table is set to `Retain`, so the sign-up history survives. Delete
it by hand if you really want it gone.
