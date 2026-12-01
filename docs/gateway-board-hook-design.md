# Gateway board hook

Option 1 is the route, and it is what the gateway does.

Every sheet row that lands through `gas-bus/Code.js` `doPost` -> `handleAppend_`
is checked by the referee in shadow mode, the same check `scripts/append.py`
runs. Senders that never run `scripts/append.py` are covered. The check stays
off the script lock. It does not change the row or the response.

## Where an append lands

Every client of the board gateway posts `action: append` to the Apps Script
web app. The manifest runs that web app as `USER_DEPLOYING`. This repo has no
Cloud Run service that accepts board appends. `src/bus_server.py` is a
migration target, not that gateway.

## The route

Option 1. `ScriptApp.getOAuthToken()` calls IAM Credentials `generateIdToken`
for the same caller service account `scripts/append.py` uses. The audience is
the referee URL and `includeEmail` is true. `projects/-` in that method is
the API's project wildcard.

Script Properties hold the configuration, under the names `append.py` already
uses:

- `GOV_REFEREE_URL` — the referee. A trailing slash is stripped.
- `GOV_CALLER_SA` — the caller service account.
- `GOV_HOOK` — `0`, `off`, `false`, or `no` turns the check off. Unset, or
  any other value, leaves it on.
- `GOV_INSTANCE_TAG` — optional. When it is set, the request context includes
  `sender_tag_matches_instance`, same as `append.py`.

The check stays silent unless both the referee URL and the caller account are
set. A URL whose scheme is not https is logged as `skipped` and makes no
call. No project id, account, referee URL, or token is written into the
source.

The ID token is stored in `CacheService.getScriptCache()` for 50 minutes. A
later append reuses it and does not call IAM again.

The shift is `POST {referee}/v1/shift`. The body matches `scripts/append.py`:

- `request.agent` is `board-append`. The gateway does not read
  `GOV_CALLER_AGENT`. The referee maps this token to that caller and refuses
  a different agent.
- `request.action` is `append_board_row`.
- `request.target` is the row id, column A.
- `request.payload_sha256` is the sha256 of the payload, column F.
- `request.context.actor` is the row's Source_Tag, column C. A blank tag, or
  one longer than 128 characters, omits `actor`.
- `room` is `fleet` and `epoch` is `0`.

`UrlFetchApp` is called with `muteHttpExceptions` and no redirect following.
The mint and the shift share a 2 second wall-clock cap. A cache hit gives
that cap to the shift. A miss gives the mint 1 second and the shift 1 second,
and skips the shift when the mint has already used the cap. A timeout, a
non-2xx, or a mint failure is logged as `shadow-check verdict=unavailable`
and does not block, change, or delay the append beyond the cap. Error bodies
are not read.

The verdict is logged. It is not written into the row and it does not change
the response.

## Why not option 2

`ScriptApp.getIdentityToken()` takes no audience. The token it returns is for
the script project's OAuth client, and the referee rejects any audience other
than its own URL. That route is not used. The manifest does not gain an
`openid` scope.

`gas-bus/appsscript.json` already lists `cloud-platform` (the scope IAM
Credentials needs) and `script.external_request` (the scope `UrlFetchApp`
needs). This change adds no scope.

This change adds no deploy and no data change.
