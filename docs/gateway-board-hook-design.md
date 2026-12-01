# Gateway board hook

Design question. The shadow check is not built.

## Where an append lands

Every client of the board gateway posts `action: append` to the Apps Script
web app in `gas-bus/Code.js`. `doPost` calls `handleAppend_`. That includes
senders that never run `scripts/append.py`. The manifest runs the web app as
`USER_DEPLOYING`. This repo has no Cloud Run service that accepts board
appends. `src/bus_server.py` is a migration target, not that gateway.

`scripts/append.py` asks the referee in shadow mode before the write. It
mints an ID token for one caller service account, with the audience set to
the referee URL, and posts that token to `{referee}/v1/shift`. `request.agent`
is `board-append`, the caller the referee maps from the token. The referee
refuses a request whose agent is anyone else. `context.actor` is the row's
sender tag (sheet column C, `Source_Tag`). The check is on by default, turns
off when `GOV_HOOK` is `0`, `off`, `false`, or `no`, fails open, and gives
the call 2 seconds. The verdict is logged. It does not change the append.

## What the deployed script can mint

`ScriptApp.getIdentityToken()` takes no audience argument. It returns an
OpenID Connect token for the effective user, and only after the manifest
lists the `openid` scope. `gas-bus/appsscript.json` does not list `openid`.
The token's audience is the script project's OAuth client ID. The receiving
service has to be taught to accept that client ID. That is a different
principal and a different audience from the token `scripts/append.py` sends,
and this script cannot aim `getIdentityToken()` at the referee URL.

`ScriptApp.getOAuthToken()` is an access token for the deploying user. The
manifest already lists `cloud-platform`, and the script already sends that
access token to the Cloud Run jobs API. An access token is not an ID token
for the referee. Producing the token the referee accepts means calling IAM
Credentials `generateIdToken` for the caller service account, with the
audience set to the referee URL. That call succeeds only when the deploying
user has been granted token creation on that account. The deployed script
has no such grant.

`UrlFetchApp.fetch` accepts `timeoutSeconds` (an integer; the documented
default is 360), so a 2 second cap on one fetch is available. The missing
piece is the token, not the clock.

## The question

The deployed script cannot mint an ID token the referee will accept. Which
identity should the gateway shadow check use?

1. A service-account route. The script calls IAM Credentials
   `generateIdToken` as the deploying user, for the same caller service
   account `scripts/append.py` uses, audience equal to the referee URL,
   `includeEmail` true. This needs a token-creator grant on that account.
   The deployed script does not have that grant.
2. Teach the referee to accept `ScriptApp.getIdentityToken()`. Add the
   `openid` scope, send the script's OAuth client ID as the audience, and
   map the deploying user to caller agent `board-append`. The referee would
   accept an audience other than its own URL. This script cannot set that
   audience itself.

Until one of those is ruled, a server-side check would send a token the
referee rejects, or it would depend on an IAM grant this change cannot make.
The append has to stay fail-open, so the check would log an unavailable
verdict on every row and change nothing else.

## Shape, once a route is ruled

Not implemented.

- Shadow only. One caller identity, `board-append`. `context.actor` is the
  row's sender tag, column C. A blank tag, or one longer than 128 characters,
  omits `actor`.
- On by default when the ruled route has a referee URL and a caller it can
  mint for. Off when script property `GOV_HOOK` is `0`, `off`, `false`, or
  `no`.
- Fail-open. A mint error, a referee URL that is not https, a timeout, a
  non-200, or an unusable verdict is logged and leaves the append as it was.
  The fetch stays off the script lock. The wall clock is capped at 2 seconds.
- The verdict is logged. It is not written into the row and it does not
  change the response.

This proposal adds no deploy and no data change.
