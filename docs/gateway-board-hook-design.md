# Gateway board hook

Option 1 is the route, and it is what the gateway does.

Every sheet row that lands through `gas-bus/Code.js` `doPost` -> `handleAppend_`
is queued for the referee in shadow mode, the same check `scripts/append.py`
runs. Senders that never run `scripts/append.py` are covered. The append does
not call the referee and does not mint a token. The check does not change the
row or the response.

## Where an append lands

Every client of the board gateway posts `action: append` to the Apps Script
web app. The manifest runs that web app as `USER_DEPLOYING`. This repo has no
Cloud Run service that accepts board appends. `src/bus_server.py` is a
migration target, not that gateway.

## What the append does

`handleAppend_` writes the row, then stores one record in
`CacheService.getScriptCache()` under the key `shadow-queue`. The record is
`{id, tag, sha}`: the row id (column A), the Source_Tag (column C), and the
sha256 of the payload (column F). A tag longer than 129 characters is cut to
129 before it is stored. A row id longer than 256 characters is not stored.
The cache value lives six hours. The queue holds at most 40 records. Past
that, the new record is dropped.

That write is the whole shadow check on the append path. It happens while the
append still holds the script lock, and it does not call `UrlFetchApp`. The
grok ring runs after the lock is released. It is not behind a referee call.

Script Properties hold the configuration, under the names `append.py` already
uses:

- `GOV_REFEREE_URL` — the referee. A trailing slash is stripped.
- `GOV_CALLER_SA` — the caller service account.
- `GOV_HOOK` — `0`, `off`, `false`, or `no` turns the check off. Unset, or
  any other value, leaves it on.

The append stays silent unless both the referee URL and the caller account
are set. A URL whose scheme is not https is logged as `skipped` and is not
queued. No project id, account, referee URL, or token is written into the
source.

The gateway does not read `GOV_INSTANCE_TAG`. That property belongs to one
writer process. The gateway is not one writer, so it does not send
`sender_tag_matches_instance`. `context` is `actor` only. The gateway does
not read `GOV_CALLER_AGENT`.

## The drain

`drainShadowQueue` is the one-minute time-driven trigger. It takes at most
8 records off the queue under the script lock, then releases the lock, then
sends. The referee calls are not under the lock, so a post is not held behind
them. A second drain cannot see a batch already taken.

`installShadowDrainTrigger` creates that trigger. A second run does not add
another. Nothing in this repo calls it. This change does not install the
trigger and does not deploy.

Records already queued are dropped, not sent, when the hook is off or the
referee URL is no longer https. Off stays silent. A cleartext URL logs
`skipped` once for that drain.

A mint failure drops the batch. A bad record, a non-2xx, or a throw drops
that record. Nothing is put back on the queue. Each of those failures logs
one word and nothing else. Error bodies are not read.

The ID token is stored in the script cache for 50 minutes, keyed by the
caller account and the referee URL. A later drain reuses it and does not call
IAM again. `ScriptApp.getOAuthToken()` calls IAM Credentials `generateIdToken`
for the same caller service account `scripts/append.py` uses. The audience is
the referee URL and `includeEmail` is true. `projects/-` in that method is
the API's project wildcard. Run `installShadowDrainTrigger` as the account
the web app deploys as. The trigger uses that account's token.

The shift is `POST {referee}/v1/shift`. The body matches `scripts/append.py`:

- `request.agent` is `board-append`. The referee maps this token to that
  caller and refuses a different agent.
- `request.action` is `append_board_row`.
- `request.target` is the row id, column A.
- `request.payload_sha256` is the sha256 of the payload, column F.
- `request.context.actor` is the row's Source_Tag, column C. A blank tag, or
  one longer than 128 characters, omits `actor`.
- `room` is `fleet` and `epoch` is `0`.

`UrlFetchApp` is called with `muteHttpExceptions` and no redirect following.
`UrlFetchApp` has no timeout parameter, and this path does not pass one.

The verdict is logged as one word. It is not written into the row and it does
not change the response.

## One ledger entry

`scripts/append.py` checks a row by default, then posts it. The gateway
checks that same row when it lands. Both would write a referee ledger entry.
A `claude-code-cli` post would be checked twice.

`append.py` does not mark the row. Its shadow check never receives the row,
so it cannot write a marker the gateway could verify. A flag on the post
would be the caller's claim, and the gateway could not prove the check had
happened.

At go-live, `GOV_HOOK=0` must be set for `append.py`. The same off values
apply: `0`, `off`, `false`, and `no`. The gateway is then the only checker.
One post, one ledger entry.

## Why not option 2

`ScriptApp.getIdentityToken()` takes no audience. The token it returns is for
the script project's OAuth client, and the referee rejects any audience other
than its own URL. That route is not used. The manifest does not gain an
`openid` scope.

`gas-bus/appsscript.json` lists `cloud-platform` (the scope IAM Credentials
needs), `script.external_request` (the scope `UrlFetchApp` needs), and
`script.scriptapp` (the scope `installShadowDrainTrigger` needs to create the
trigger). This change does not deploy, so the live app does not gain that
last scope until a later deploy.

This change adds no deploy and no data change.
