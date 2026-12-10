#!/usr/bin/env python3
"""Append one board row from a JSON file, then read it back.

Usage: python append.py rowfile.json
The JSON file is an object with keys: row_id, source_tag, target_surface,
action_type, payload, category, project_tag, gist, subgist.
Timestamp is stamped here in UTC.
"""
import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import board_row
import signature
from ask_phases import default_category
from bus import fetch, load_env, read_rows, with_sender_token

TITLE = "Blackboard - Alpha DB"

# The keys that carry authority. Kept in step with the same list in
# scripts/open_for_me.py: a key the reader will refuse to act on ambiguously is
# a key the writer must refuse to publish ambiguously.
AUTHORITY_KEYS = ("v", "id", "from", "to", "pr", "verdict", "hold",
                  "clears", "supersedes",
                  "exact_head", "reviewed_head", "head", "merged_head", "new_head")

# Shadow governance check. It runs after a row is valid and before the write.
# The HTTP call has this long to finish. The identity token is not on that
# clock: it is minted once per process and kept in memory until five minutes
# before it expires (about an hour). A mint that does not finish inside the
# same bound is abandoned. Either way, nothing here can hold the append.
_SHADOW_TIMEOUT_S = 2.0
_SHADOW_BODY_MAX = 16384
_ID_TOKEN_LIFETIME_S = 3600.0
_ID_TOKEN_REFRESH_EARLY_S = 300.0
_VERDICT_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
# A referee word that means the check would not allow the post. The post is
# still appended. The caller's line says refused.
_REFUSAL_WORDS = frozenset({
    "deny", "denied", "refuse", "refused", "reject", "rejected",
})
# One durable file per checked row, outside the repo, named after the row. A
# later read of the posted row returns its line. The line names the row and
# the verdict only. Why a file each and not one log: see _store_verdict.
_SHADOW_VERDICT_DIR = os.path.join(tempfile.gettempdir(), "blackboard-shadow-verdicts")
# The word a check writes before it asks, so an older line for the same row
# cannot read as this post's verdict. It is written only here, never copied
# from a referee answer: _verdict_for_caller refuses it as an answer.
_VERDICT_PENDING = "pending"
# The word for a post that NO check was made on, because the box names no
# referee or no caller account. It is written by _shadow_check, never copied
# from a referee answer: _verdict_for_caller refuses it as an answer. This
# exists so a misconfigured box is LOUD. Before it, that path returned with
# no line and no record, and an unchecked post was indistinguishable from a
# checked one. GOV_HOOK=0 is a different thing and stays silent: that is the
# owner's off switch, and acceptance case A5 pins its silence.
_VERDICT_UNCHECKED = "unchecked"
# A reader with the file open makes Windows refuse the swap. Try again briefly.
_VERDICT_REPLACE_TRIES = 5
_VERDICT_REPLACE_WAIT_S = 0.01
# Words this file owns. A referee that answers one of these is unreachable,
# because the stored line would otherwise be ambiguous about who wrote it.
_VERDICT_RESERVED = frozenset({"unavailable", _VERDICT_PENDING, _VERDICT_UNCHECKED})
# A row id in the board's own shape, which is what may be written to the
# durable log as it stands. The id comes from the caller, and this log
# outlives the process, so anything else is stored as a digest instead.
# No dot: a dot is what carries a credential's three parts, an address and a
# host name, and no board id this fleet posts has ever needed one.
_ROW_ID_SAFE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}\Z")
# The referee accepts a payload hash only in this shape. Anything else is refused
# before a mint and before a post.
_PAYLOAD_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
# Client.shift defaults. request.agent is the caller the referee maps this
# token to, not the row's source_tag. A blank GOV_CALLER_AGENT keeps the default.
_DEFAULT_CALLER_AGENT = "board-append"
_SHADOW_ROOM = "fleet"
_SHADOW_EPOCH = "0"
# Access token of the runtime identity, then an ID token for GOV_CALLER_SA.
# Tests retarget these two strings at a local stub. Nothing else may.
_METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/"
    "service-accounts/default/token"
)
_IAM_ID_TOKEN_PREFIX = (
    "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
)
# (account, audience) -> (token, monotonic expiry). Memory only. Never logged,
# never written to disk. A stale entry is dropped on read.
_id_token_cache = {}
_id_token_lock = threading.Lock()

# Default on. The hook reads its settings from the process environment first
# and then from one local file, so every append on a machine that has the file
# is checked without anyone exporting variables. The file lives beside the
# referee's other local config (~/.clutch), never in this repo, and names no
# secret: a referee URL, a caller service account, and two switches. Keys:
#   referee_url    same as GOV_REFEREE_URL
#   caller_sa      same as GOV_CALLER_SA
#   caller_gcloud  true is GOV_CALLER_GCLOUD=1
#   instance_tag   same as GOV_INSTANCE_TAG
#   caller_agent   same as GOV_CALLER_AGENT
# GOV_HOOK_CONFIG names another file. GOV_HOOK=0 (or off, false, no) turns the
# check off whatever else is set. A referee URL found only by discovery (this
# file, or CLUTCH_REFEREE_URL, which the release tool's launcher sets) is used
# only when a caller account is also known, so a half-configured machine stays
# silent instead of logging verdict=unavailable on every row. The file's
# contents are never printed.
_HOOK_CONFIG_DEFAULT = os.path.join("~", ".clutch", "board-hook.json")
_HOOK_CONFIG_MAX = 4096
_HOOK_CONFIG_KEYS = {
    "GOV_REFEREE_URL": "referee_url",
    "GOV_CALLER_SA": "caller_sa",
    "GOV_CALLER_GCLOUD": "caller_gcloud",
    "GOV_INSTANCE_TAG": "instance_tag",
    "GOV_CALLER_AGENT": "caller_agent",
}
_HOOK_OFF_VALUES = frozenset({"0", "off", "false", "no"})
# The row's own sender rides in context.actor, so a decision names the agent
# that wrote the row. request.agent stays the caller the referee mapped from
# the token: the referee refuses a request whose agent is anyone else.
_ACTOR_MAX = 128


def _hook_off():
    """True when GOV_HOOK is 0, off, false, or no. Anything else leaves it on."""
    return os.environ.get("GOV_HOOK", "").strip().lower() in _HOOK_OFF_VALUES


def _hook_config():
    """The local hook config as a dict. Missing, unreadable, too big, or not a
    JSON object is an empty dict. Never raises and never prints."""
    try:
        path = os.environ.get("GOV_HOOK_CONFIG", "").strip() or _HOOK_CONFIG_DEFAULT
        with open(os.path.expanduser(path), "rb") as fh:
            raw = fh.read(_HOOK_CONFIG_MAX + 1)
        if len(raw) > _HOOK_CONFIG_MAX:
            return {}
        cfg = json.loads(raw.decode("utf-8"))
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _gov(name):
    """A GOV_* setting: a non-blank environment value, else the config file's.

    caller_gcloud true in the file reads as "1". A file value of the wrong type
    is unset. GOV_REFEREE_URL is not read here; _gov_referee() owns it.
    """
    value = os.environ.get(name)
    if value is not None and value.strip():
        return value
    key = _HOOK_CONFIG_KEYS.get(name)
    if key is None:
        return value
    cfg = _hook_config().get(key)
    if name == "GOV_CALLER_GCLOUD":
        return "1" if cfg is True else value
    return cfg if isinstance(cfg, str) and cfg.strip() else value


def _gov_referee():
    """The referee URL for this append, or "" when the check is off.

    GOV_HOOK=0 is off. An explicit GOV_REFEREE_URL is used as given. Otherwise
    the config file's referee_url, then CLUTCH_REFEREE_URL, and either only
    when a caller account is known too.
    """
    if _hook_off():
        return ""
    explicit = os.environ.get("GOV_REFEREE_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    found = _hook_config().get("referee_url")
    if not isinstance(found, str) or not found.strip():
        found = os.environ.get("CLUTCH_REFEREE_URL", "")
    found = found.strip().rstrip("/")
    if not found or not (_gov("GOV_CALLER_SA") or "").strip():
        return ""
    return found


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so a bearer token is never forwarded to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _shadow_opener():
    # Direct connection only. A proxy would see the bearer token.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _budget(deadline):
    remaining = deadline - time.monotonic()
    # A zero or negative timeout is documented to mean "block forever".
    if remaining <= 0.05:
        raise TimeoutError("shadow check timed out")
    return remaining


def _open(req, timeout):
    """Return (status, body). Never raises HTTPError. Does not follow redirects.

    Error bodies are discarded unread: a referee can echo the bearer token.
    HTTPError is itself the response, and that response is a temporary file.
    Close the wrapper on the success path, the HTTP-error path, and any
    exception in between. Closing only its fp leaves the wrapper unclosed:
    on Windows the handle leaks, and the ResourceWarning is printed to stderr.
    """
    opener = _shadow_opener()
    try:
        resp = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        # Entered only when open() itself failed with an HTTP status. The
        # wrapper was never placed in a with-block above, so close it here
        # without reading the body. A URLError or a timeout has no response;
        # urllib already closed the socket it opened.
        with exc:
            return exc.code, b""
    try:
        with resp:
            raw = resp.read(_SHADOW_BODY_MAX + 1)
            if len(raw) > _SHADOW_BODY_MAX:
                raise ValueError("shadow response too large")
            return resp.getcode(), raw
    except Exception:
        # `with` closes on the way out. A second close is a no-op and covers
        # an __enter__ that failed before __exit__ could run.
        resp.close()
        raise


def _mint_id_token(audience, deadline):
    """ID token for GOV_CALLER_SA, audience = the referee URL. Raises on failure.

    Failure text is fixed and carries neither token. Callers log a verdict only.
    """
    account = (_gov("GOV_CALLER_SA") or "").strip()
    if not account:
        raise RuntimeError("caller identity unavailable")
    status, raw = _open(
        urllib.request.Request(
            _METADATA_TOKEN_URL,
            headers={"Metadata-Flavor": "Google"},
        ),
        _budget(deadline),
    )
    if status != 200:
        raise RuntimeError("metadata token unavailable")
    access = json.loads(raw.decode("utf-8")).get("access_token")
    if not isinstance(access, str) or not access.strip() or len(access) > _SHADOW_BODY_MAX:
        raise RuntimeError("metadata token unavailable")
    if any(ch.isspace() for ch in access):
        raise RuntimeError("metadata token unavailable")
    status, raw = _open(
        urllib.request.Request(
            _IAM_ID_TOKEN_PREFIX + urllib.parse.quote(account, safe="") + ":generateIdToken",
            data=json.dumps({"audience": audience, "includeEmail": True}).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + access,
            },
        ),
        _budget(deadline),
    )
    if status != 200:
        raise RuntimeError("id token unavailable")
    token = json.loads(raw.decode("utf-8")).get("token")
    if (not isinstance(token, str) or token.count(".") != 2 or not token.strip()
            or len(token) > _SHADOW_BODY_MAX or any(ch.isspace() for ch in token)):
        raise RuntimeError("id token unavailable")
    return token


def _id_token_lifetime(token, now):
    """Seconds the token may be cached. About an hour, sooner when exp says so.

    exp is read only to bound the cache. It is not a check that the token is
    genuine. An unreadable exp caches for one hour, and nothing is cached
    longer than that. The token itself is never logged.
    """
    try:
        part = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        exp = payload.get("exp") if isinstance(payload, dict) else None
        if isinstance(exp, (int, float)) and not isinstance(exp, bool):
            span = float(exp) - float(now)
            if span > _ID_TOKEN_LIFETIME_S:
                return _ID_TOKEN_LIFETIME_S
            if span > 0:
                return span
    except Exception:
        pass
    return _ID_TOKEN_LIFETIME_S


def _cached_id_token(account, audience):
    """The cached token, or None when it is missing or inside the refresh window."""
    now = time.monotonic()
    with _id_token_lock:
        hit = _id_token_cache.get((account, audience))
        if not hit:
            return None
        token, expires = hit
        if now >= expires - _ID_TOKEN_REFRESH_EARLY_S:
            _id_token_cache.pop((account, audience), None)
            return None
        return token


def _cache_id_token(account, audience, token):
    """Remember one token until five minutes before it expires. Memory only."""
    lifetime = _id_token_lifetime(token, time.time())
    # Inside the refresh window already: the next append must mint again.
    if lifetime <= _ID_TOKEN_REFRESH_EARLY_S:
        return
    expires = time.monotonic() + lifetime
    with _id_token_lock:
        _id_token_cache[(account, audience)] = (token, expires)


def _clear_id_token_cache():
    with _id_token_lock:
        _id_token_cache.clear()


def _id_token_for_shadow(audience):
    """Cached ID token for this referee, minting once on a miss.

    A hit does not touch the network. A miss waits at most the shadow bound,
    on its own clock, and stores the token only when that mint finishes.
    None when there is nothing usable. The token is never printed.
    """
    try:
        if not _referee_is_https(audience):
            return None
        account = (_gov("GOV_CALLER_SA") or "").strip()
        if not account:
            return None
        cached = _cached_id_token(account, audience)
        if cached:
            return cached
        deadline = time.monotonic() + _SHADOW_TIMEOUT_S
        holder = []

        def run():
            try:
                holder.append(_mint_id_token(audience, deadline))
            except Exception:
                holder.append(None)

        worker = threading.Thread(target=run, name="shadow-mint", daemon=True)
        worker.start()
        remaining = deadline - time.monotonic()
        if remaining > 0:
            worker.join(remaining)
        # Still running means the mint blew the bound. Do not keep the result
        # if it arrives later, and do not make the append wait for it.
        if worker.is_alive() or not holder or not holder[0]:
            return None
        _cache_id_token(account, audience, holder[0])
        return holder[0]
    except Exception:
        return None


def _referee_is_https(referee):
    """True only for an https URL with a host.

    Checked before a token is minted and before any network call. A cleartext
    scheme must never get past this.
    """
    parsed = urllib.parse.urlparse(referee)
    return parsed.scheme.lower() == "https" and bool(parsed.netloc)


def _shadow_caller_agent():
    """The agent name Client.shift puts on the request.

    The referee accepts a proposal only when this matches the caller it mapped
    from the token. GOV_CALLER_AGENT overrides it; unset or blank stays the default.
    """
    agent = (_gov("GOV_CALLER_AGENT") or "").strip()
    return agent or _DEFAULT_CALLER_AGENT


def _row_payload_sha256(payload):
    """64 lowercase hex sha256 of the row payload encoded as UTF-8."""
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _payload_sha256_accepted(value):
    """True only for exactly 64 lowercase hex characters."""
    return isinstance(value, str) and _PAYLOAD_SHA256_RE.fullmatch(value) is not None


def _shadow_context(source_tag):
    """The request context.

    sender_tag_matches_instance is present only when GOV_INSTANCE_TAG is set
    and not blank. It is true only when that value equals the row's source_tag
    exactly. Unset or blank leaves the key out.

    actor is the row's source_tag, the agent that wrote the row, so each
    decision can be told apart by sender. It is a listed referee slot that no
    rule reads on its own. A blank or overlong tag leaves it out.
    """
    context = {}
    if (isinstance(source_tag, str) and source_tag.strip()
            and len(source_tag) <= _ACTOR_MAX):
        context["actor"] = source_tag
    tag = _gov("GOV_INSTANCE_TAG")
    if tag is None or tag.strip() == "":
        return context
    context["sender_tag_matches_instance"] = tag == source_tag
    return context


def _shadow_request(source_tag, row_id, payload_sha256):
    """The referee request. Exactly these five keys, and no others."""
    return {
        "agent": _shadow_caller_agent(),
        "action": "append_board_row",
        "target": str(row_id),
        "payload_sha256": payload_sha256,
        "context": _shadow_context(source_tag),
    }


def _shadow_post(referee, source_tag, row_id, deadline, token, payload_sha256):
    """POST the shadow check. The deadline covers this call and nothing else.

    Client.shift posts {"request", "room", "epoch"}. The request object is
    exactly agent, action, target, payload_sha256, and context. action is
    append_board_row and target is the row id. payload_sha256 is the hash the
    parent computed. Both the in-process check and the gcloud child call this,
    so both send the same body.
    """
    if not _referee_is_https(referee):
        raise RuntimeError("referee url refused")
    body = json.dumps({
        "request": _shadow_request(source_tag, row_id, payload_sha256),
        "room": _SHADOW_ROOM,
        "epoch": _SHADOW_EPOCH,
    }).encode("utf-8")
    status, raw = _open(
        urllib.request.Request(
            referee + "/v1/shift",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token,
            },
        ),
        _budget(deadline),
    )
    if status in (400, 403):
        return "refused"
    if status != 200:
        return "unreachable"
    parsed = json.loads(raw.decode("utf-8"))
    verdict = parsed.get("verdict") if isinstance(parsed, dict) else None
    if isinstance(verdict, str):
        verdict = verdict.strip().lower()
    if isinstance(verdict, str) and _VERDICT_RE.fullmatch(verdict):
        return verdict
    return "unreachable"


def _shadow_ask(referee, source_tag, row_id, payload_sha256):
    """One verdict string. The HTTP call returns within the timeout.

    The token is resolved first, on its own clock, so a mint does not shrink
    the HTTP budget. A slow mint is abandoned at that same bound and the
    verdict is unavailable; the append is not held past it.
    """
    if not _referee_is_https(referee):
        raise RuntimeError("referee url refused")
    token = _id_token_for_shadow(referee)
    if not token:
        return "unavailable"
    deadline = time.monotonic() + _SHADOW_TIMEOUT_S
    holder = []

    def run():
        try:
            holder.append(_shadow_post(
                referee, source_tag, row_id, deadline, token, payload_sha256))
        except Exception:
            holder.append("unavailable")

    worker = threading.Thread(target=run, name="shadow-check", daemon=True)
    worker.start()
    remaining = deadline - time.monotonic()
    if remaining > 0:
        worker.join(remaining)
    verdict = holder[0] if holder else "unavailable"
    if not _VERDICT_RE.fullmatch(verdict):
        return "unavailable"
    return verdict


def _verdict_key(row_id):
    """What names this row in the durable log.

    The row id is the caller's text and this file stays on disk after the
    process exits, so an id carrying an address, a host or a credential
    would be left there. An id in the board's own shape is written as it
    stands, because a reader has to recognise it. Anything else is written
    as a digest of itself: a later read of the same row computes the same
    digest and finds the line, and none of the text is stored.
    """
    if not isinstance(row_id, str) or not row_id:
        return None
    if _ROW_ID_SAFE_RE.fullmatch(row_id):
        return row_id
    return "sha256-" + hashlib.sha256(row_id.encode("utf-8")).hexdigest()


def _verdict_path(row_id):
    """The file this row's verdict lives in, or None when there is no row."""
    key = _verdict_key(row_id)
    if not key:
        return None
    return os.path.join(_SHADOW_VERDICT_DIR, key + ".verdict")


def _store_verdict(row_id, verdict):
    """Write this row's verdict as its own file. Nothing else is written.

    ONE FILE PER ROW, AND THE WRITE IS A REPLACE. Not a design preference:
    three shapes were tried and the first two lost records, measured on this
    laptop rather than reasoned about.

      - Reading one shared log, dropping this row's old lines and writing
        the rest back lost the line a concurrent check had just written.
      - Appending to one shared log lost 16 of 40 concurrent records.
        O_APPEND on Windows seeks to the end before the write and does not
        hold that position against another handle, so two writes land on
        the same offset.
      - A lock file around that append still lost 2 of 40: a writer that
        keeps losing the race runs out of its bound and writes anyway, and
        a bound that never gives up would hold the caller instead.

    Rows do not share a file here, so there is no offset to race for and no
    lock to starve on. A row's own two writes, pending and then the verdict,
    come from one process in order, and the second replaces the first.
    os.replace is atomic on both platforms: a reader sees one line or the
    other, never half of one.
    """
    path = _verdict_path(row_id)
    if not path:
        return
    line = "row_id=%s verdict=%s\n" % (_verdict_key(row_id), verdict)
    tmp = None
    try:
        os.makedirs(_SHADOW_VERDICT_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=_SHADOW_VERDICT_DIR, prefix=".writing-")
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
        for attempt in range(_VERDICT_REPLACE_TRIES):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                # A reader has the file open. Windows refuses the swap while
                # it does. The row is already posted; this wait is nobody's.
                if attempt + 1 == _VERDICT_REPLACE_TRIES:
                    break
                time.sleep(_VERDICT_REPLACE_WAIT_S)
    except OSError:
        pass
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass

# THE FLEET'S COPY of a verdict (Blackboard 520, finding 2). The file above is
# on this machine only: every agent here runs as the same user and can read it,
# but an agent on another machine cannot. Where a store is named, the FINAL
# verdict is written there as well, by the same name rule as the file, so any
# agent with read access to that store can fetch it. "pending" is never sent:
# one write per post, after the post.
#
# BOARD_VERDICT_URI wins, then the spill store's own settings, so a verdict
# lands wherever a long post's spill lands. Nothing named: no fleet copy, and
# scripts/post_verdict.py says so rather than implying one exists.
_FLEET_VERDICT_ENVS = ("BOARD_VERDICT_URI", "BOARD_SPILL_URI", "BLACKBOARD_STATE_URI")
_FLEET_VERDICT_TRIES = 2


def _fleet_verdict_uri():
    """The named store for verdicts, or "" when this box names none."""
    for name in _FLEET_VERDICT_ENVS:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def _fleet_verdict_name(row_id):
    """The object name for this row's verdict: the same key as the local file."""
    key = _verdict_key(row_id)
    return ("verdict-" + key) if key else None


def _store_verdict_fleet(row_id, verdict):
    """Write this row's final verdict to the named store. Never raises.

    The store is compare-and-swap, so a re-check of the same row reads the
    current generation and writes against it; a lost race is tried once more.
    """
    try:
        uri = _fleet_verdict_uri()
        name = _fleet_verdict_name(row_id)
        if not uri or not name:
            return
        import state_store
        store = state_store.open_store(uri)
        record = {"row_id": _verdict_key(row_id), "verdict": verdict}
        for _ in range(_FLEET_VERDICT_TRIES):
            _, token = store.load(name)
            try:
                store.save(name, record, token)
                return
            except state_store.Conflict:
                continue
    except Exception:
        return


def _fleet_record(row_id):
    """The fleet copy's line for this row, or None. Same shape as the file's."""
    try:
        uri = _fleet_verdict_uri()
        name = _fleet_verdict_name(row_id)
        if not uri or not name:
            return None
        import state_store
        found, _ = state_store.open_store(uri).load(name)
        if not isinstance(found, dict) or found.get("row_id") != _verdict_key(row_id):
            return None
        verdict = found.get("verdict")
        if not isinstance(verdict, str) or not verdict or verdict == _VERDICT_PENDING:
            return None
        return "row_id=%s verdict=%s" % (_verdict_key(row_id), verdict)
    except Exception:
        return None


def _begin_verdict(row_id):
    """Mark this row as being checked, before the referee is asked.

    This line is what an unfinished check leaves behind: a check that dies,
    or never answers, reads as no verdict rather than as an older line for
    the same id. It replaces deleting those lines, which is what lost a
    concurrent record.
    """
    _store_verdict(row_id, _VERDICT_PENDING)


def _posted_row_id(row):
    """Row id of a posted sheet row, given as a list or as its JSON text."""
    if isinstance(row, bytes):
        row = row.decode("utf-8")
    if isinstance(row, str):
        row = json.loads(row)
    if isinstance(row, (list, tuple)) and row and isinstance(row[0], str) and row[0]:
        return row[0]
    return None


def _shadow_record(row):
    """The durable verdict line for this posted row, or None.

    The line is written when the check finishes and stays on disk after this
    process exits. It names the row id and the verdict.

    The row's own file holds one line, and that line is its answer. A line of
    "pending" means a check started and did not finish, so this returns None:
    an unfinished check must not read as a verdict, and an older line for the
    same id must not read as this one. A file whose line does not name this
    row is not this row's record either.
    """
    try:
        row_id = _posted_row_id(row)
        word = _recorded_word(row_id)
        if not word or word == _VERDICT_PENDING:
            return None
        return "row_id=%s verdict=%s" % (_verdict_key(row_id), word)
    except Exception:
        return None


def _recorded_word(row_id):
    """The word this row's file holds now: "" for no file, None for no answer.

    None covers a file that cannot be read and one that is not exactly one
    line naming this row. Either way it is not a record this code can stand
    behind, and a caller deciding whether to write over it must not.
    """
    path = _verdict_path(row_id)
    if not path:
        return None
    found = None
    for attempt in range(_VERDICT_REPLACE_TRIES):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                found = fh.read().strip()
            break
        except FileNotFoundError:
            return ""
        except PermissionError:
            # Windows refuses the open while a writer swaps the file in.
            if attempt + 1 == _VERDICT_REPLACE_TRIES:
                return None
            time.sleep(_VERDICT_REPLACE_WAIT_S)
        except Exception:
            return None
    if found is None:
        return None
    # EXACTLY ONE LINE, because each write replaces the file rather than
    # adding to it. Two lines would mean something appended here, and an
    # appended record is one that can be half-written or interleaved. A
    # reader that quietly took the first or last line of such a file
    # would hide that, so this refuses it instead.
    if len(found.splitlines()) != 1:
        return None
    prefix = "row_id=%s verdict=" % _verdict_key(row_id)
    if not found.startswith(prefix):
        return None
    return found[len(prefix):]


def _settle_verdict(row_id, verdict):
    """Store a check's final word, only over this check's own "pending".

    For an answer that arrives after the post has returned: the gcloud
    child's, which can land tens of seconds later. The row's file is written
    only while it reads "pending" or does not exist. Any other word there was
    written after this check began, by a later post of the same row id, and
    an older check must not replace it. Returns True when the word was
    stored; the caller then writes the fleet copy, so the two stay in step.

    The read and the replace are two steps. The only other writer this can
    meet is a later post of the same id in the gap between them, and the
    single-flight lock keeps a second child from being alive at all while
    this one is, so that later post is one the lock skipped.
    """
    current = _recorded_word(row_id)
    if current is None or (current and current != _VERDICT_PENDING):
        return False
    _store_verdict(row_id, verdict)
    return True


def _verdict_for_caller(verdict):
    """The word the caller may see.

    A refusal is refused. Anything that is not a usable verdict word, including
    a missing checker, is unreachable. The raw value is not returned, so a
    token cannot be printed. This word does not refuse, delay, queue, or
    retry the append.

    A word this file owns is not accepted from a referee: an answer of
    "pending" would otherwise be indistinguishable from the line a check
    writes before it asks.
    """
    if isinstance(verdict, str) and verdict in _REFUSAL_WORDS:
        return "refused"
    if (isinstance(verdict, str) and _VERDICT_RE.fullmatch(verdict)
            and verdict not in _VERDICT_RESERVED):
        return verdict
    return "unreachable"


def _report_verdict(row_id, verdict):
    """Print one verdict line and store it for a later read of this row.

    The append has its own path. This line does not hold it, skip it, queue
    it, or send it again.
    """
    verdict = _verdict_for_caller(verdict)
    print("shadow-check verdict=%s" % verdict, file=sys.stderr)
    _store_verdict(row_id, verdict)
    _store_verdict_fleet(row_id, verdict)


def _report_unchecked(row_id):
    """Say, and record, that NO check was made on this post.

    For a box that names no referee or no caller account. The post is already
    on the board; this changes nothing about it. It exists because the same
    path used to return with no line and no record, so an unchecked post could
    not be told from a checked one by any reader.

    The word is this file's own, so it goes straight to the line and the
    record. _report_verdict would pass it through _verdict_for_caller, which
    refuses every reserved word as a referee answer and would turn this one
    into "unreachable": a different and false claim.
    """
    print("shadow-check verdict=%s" % _VERDICT_UNCHECKED, file=sys.stderr)
    _store_verdict(row_id, _VERDICT_UNCHECKED)
    _store_verdict_fleet(row_id, _VERDICT_UNCHECKED)


def _shadow_check(source_tag, row_id, payload):
    """Ask the referee in shadow mode. Never raises and never changes the append.

    CALLED AFTER THE ROW IS CONFIRMED, never before the append. The post is
    already on the board when this runs, so a slow referee costs the caller
    time but cannot delay, hold or reorder a single post.

    Unset or empty GOV_REFEREE_URL skips the call with no log line. A URL whose
    scheme is not https is refused before a token is minted and before any
    network call; that refusal is one line, shadow-check verdict=skipped.
    The ID token is cached in memory for its lifetime, about an hour, and
    refreshed five minutes early. It is never printed or written to disk.
    The 2s cap covers only the HTTP call. A mint that overruns that bound is
    dropped. Every other outcome, including a failed token mint, is one
    verdict line on stderr, and the same line is stored for the row.
    """
    try:
        referee = _gov_referee()
        if not referee:
            # GOV_HOOK=0 is the owner's off switch and stays silent (A5).
            # Anything else with no referee is a box that cannot check, and
            # says so on every post (A7) rather than passing as checked.
            if not _hook_off():
                _report_unchecked(str(row_id))
            return
        # This post has no verdict yet. An older line for the same row id
        # must not read as the result of this check.
        _begin_verdict(str(row_id))
        # Refuse first. _shadow_ask is what mints a token and opens a connection.
        if not _referee_is_https(referee):
            _report_verdict(str(row_id), "skipped")
            return
        verdict = _shadow_ask(
            referee, str(source_tag), str(row_id), _row_payload_sha256(payload))
        _report_verdict(str(row_id), verdict)
    except Exception:
        return


# Opt-in gcloud mint. Off unless GOV_CALLER_GCLOUD is exactly "1", and when it
# is off the in-process metadata path above is the whole check. When it is on,
# the https guard still runs in this process before any mint. The mint itself
# and the 2s shift call run in a child after the read-back confirms the row.
# The child writes one verdict line on its stdout. This process reads that
# line only until the shadow bound, then prints it. A line that is not back
# by then is "pending": the child is still working and will store its own
# answer for the row when it has one. The process does not wait for the
# child to exit, so a slow mint does not hold the append. The row is already
# confirmed. One lock in the temp dir keeps a second append from starting
# another mint while one is in flight. The child request travels on stdin,
# never on argv. The token is gcloud's stdout: it is not printed, logged,
# written to disk, or placed in another process's argv.
_SHADOW_CHILD_ARG = "--shadow-child"
# Measured on a Windows laptop: one impersonated mint took 8 to 30 seconds.
# At 15 the mint often timed out, so no post from that box was ever checked.
_GCLOUD_MINT_TIMEOUT_S = 45
# How long the parent waits for the child's one verdict line. Same bound as
# the in-process check. Past it the parent says pending and returns. The
# child is not joined; it records the row's verdict itself.
_SHADOW_CHILD_WAIT_S = _SHADOW_TIMEOUT_S
# A lock younger than this is a live child. At this age it is stale and
# replaced. It outlasts a child's whole life: the metadata probe (2s), the
# mint (45s) and the shift call (2s), with room for the interpreter to start.
_GCLOUD_SHADOW_LOCK_S = 60.0
_GCLOUD_SHADOW_LOCK_NAME = "blackboard-append-gcloud-shadow.lock"


def _gcloud_caller_requested():
    """True only for GOV_CALLER_GCLOUD=1. Unset, empty, and every other value are off."""
    return (_gov("GOV_CALLER_GCLOUD") or "").strip() == "1"


def _metadata_server_available(deadline):
    """True when the metadata server returns a usable access token.

    The token is not returned. A caller that only needs to know whether the
    server is up must not be handed a credential it could log or forward.
    Unreachable, non-200, and a body that is not an access token are all
    unavailable.
    """
    try:
        status, raw = _open(
            urllib.request.Request(
                _METADATA_TOKEN_URL,
                headers={"Metadata-Flavor": "Google"},
            ),
            _budget(deadline),
        )
        if status != 200 or not raw:
            return False
        access = json.loads(raw.decode("utf-8")).get("access_token")
    except Exception:
        return False
    if not isinstance(access, str) or not access.strip():
        return False
    if len(access) > _SHADOW_BODY_MAX or any(ch.isspace() for ch in access):
        return False
    return True


def _gcloud_prefix():
    """How to start gcloud. An argument-list prefix, never a shell.

    POSIX runs the `gcloud` executable on PATH. On Windows a fixed argument
    list runs gcloud.cmd itself, so that wrapper is the program. A gcloud.py
    beside the .cmd is the test shim (or a launcher dropped next to the SDK
    wrapper) and is still started with this interpreter. The Cloud SDK's
    lib/gcloud.py is not used: Python 3.14 is not a gcloud-supported
    interpreter. A Win32 gcloud.exe is used only when no .cmd is on PATH.
    """
    if os.name != "nt":
        return [shutil.which("gcloud") or "gcloud"]
    batch = shutil.which("gcloud.cmd") or shutil.which("gcloud.bat")
    if batch:
        beside = os.path.join(os.path.dirname(batch), "gcloud.py")
        if os.path.isfile(beside):
            return [sys.executable, beside]
        return [batch]
    py = shutil.which("gcloud.py")
    if py:
        return [sys.executable, py]
    exe = shutil.which("gcloud.exe") or shutil.which("gcloud")
    return [exe or "gcloud"]


def _gcloud_argv(account, audience):
    """The impersonation command. The token is not an argument; gcloud prints it."""
    return _gcloud_prefix() + [
        "auth",
        "print-identity-token",
        "--impersonate-service-account=" + account,
        "--audiences=" + audience,
        "--include-email",
    ]


def _mint_id_token_gcloud(audience):
    """One identity token from gcloud, or a fixed error that does not carry it.

    shell stays false. stderr is discarded. stdout is read and then dropped;
    it is never printed, logged, or written to a file. A timeout's captured
    stdout is cleared before the fixed error is raised, so the credential
    cannot ride out in the exception.
    """
    if not _gcloud_caller_requested():
        raise RuntimeError("caller identity unavailable")
    if not _referee_is_https(audience):
        raise RuntimeError("referee url refused")
    account = (_gov("GOV_CALLER_SA") or "").strip()
    if not account:
        raise RuntimeError("caller identity unavailable")
    run_kwargs = {
        "shell": False,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "timeout": _GCLOUD_MINT_TIMEOUT_S,
        "check": False,
    }
    # The shadow child is not a detached process, but it has no console of its
    # own. Without this flag the gcloud child opens a visible console on Windows.
    if os.name == "nt":
        run_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        done = subprocess.run(_gcloud_argv(account, audience), **run_kwargs)
    except subprocess.TimeoutExpired as exc:
        exc.stdout = None
        exc.stderr = None
        raise RuntimeError("id token unavailable") from None
    except Exception:
        raise RuntimeError("id token unavailable") from None
    raw = done.stdout or b""
    done.stdout = b""
    if done.returncode != 0:
        raise RuntimeError("id token unavailable")
    try:
        token = raw.decode("ascii").strip()
    except Exception:
        raise RuntimeError("id token unavailable") from None
    if (token.count(".") != 2 or not token or len(token) > _SHADOW_BODY_MAX
            or any(ch.isspace() for ch in token)):
        raise RuntimeError("id token unavailable")
    return token


def _mint_shadow_token(referee):
    """Metadata first. gcloud only when that server is unavailable and the flag is on.

    An http referee is refused here as well, before either mint. The token is
    returned to the shift call and nowhere else.
    """
    if not _referee_is_https(referee):
        return None
    if _metadata_server_available(time.monotonic() + _SHADOW_TIMEOUT_S):
        try:
            return _mint_id_token(referee, time.monotonic() + _SHADOW_TIMEOUT_S)
        except Exception:
            return None
    if not _gcloud_caller_requested():
        return None
    try:
        return _mint_id_token_gcloud(referee)
    except Exception:
        return None


def _prepare_gcloud_shadow(source_tag, row_id, payload):
    """The child request, or None. Does not mint and does not spawn.

    Unset GOV_REFEREE_URL skips with no log line, matching the in-process
    check. A URL that is not https is refused before any child exists.
    The payload hash is computed here, in this process, and rides in the
    child's JSON. The child does not hash the payload itself.
    """
    try:
        referee = _gov_referee()
        if not referee:
            return None
        if not _referee_is_https(referee):
            _report_verdict(str(row_id), "skipped")
            return None
        return {
            "referee": referee,
            "source_tag": str(source_tag),
            "row_id": str(row_id),
            "payload_sha256": _row_payload_sha256(payload),
        }
    except Exception:
        return None


def _shadow_lock_path():
    """The single-flight lock. One file, in the temp dir, for every append."""
    return os.path.join(tempfile.gettempdir(), _GCLOUD_SHADOW_LOCK_NAME)


def _acquire_shadow_lock():
    """Take the lock. Return its nonce, or None when a live child already holds it.

    The file is opened with O_CREAT|O_EXCL. A lock younger than
    _GCLOUD_SHADOW_LOCK_S (60s) means a mint is in flight, and the caller
    skips the spawn. An older lock is stale and replaced. The nonce is what this owner
    writes; only that owner may remove the file.
    """
    path = _shadow_lock_path()
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    nonce = "%s-%s" % (os.getpid(), time.time_ns())

    def create():
        fd = os.open(path, flags, 0o600)
        try:
            os.write(fd, nonce.encode("ascii"))
        finally:
            os.close(fd)

    try:
        create()
        return nonce
    except FileExistsError:
        pass
    except OSError:
        return None
    try:
        age = time.time() - os.path.getmtime(path)
    except FileNotFoundError:
        try:
            create()
        except (FileExistsError, OSError):
            return None
        return nonce
    except OSError:
        return None
    if age < _GCLOUD_SHADOW_LOCK_S:
        return None
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        return None
    try:
        create()
    except (FileExistsError, OSError):
        return None
    return nonce


def _release_shadow_lock(nonce):
    """Remove the lock if `nonce` is still the owner. Missing or replaced is fine."""
    if not isinstance(nonce, str) or not nonce:
        return
    path = _shadow_lock_path()
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError:
        return
    try:
        owned = os.read(fd, 256)
    except OSError:
        owned = b""
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if owned != nonce.encode("ascii"):
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _verdict_from_line(raw):
    """The word after a child verdict line, or the raw text when it is not one.

    The reporter accepts only a verdict word, so a token or any other line
    the child wrote is not printed.
    """
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = raw.decode("ascii").strip()
        except Exception:
            return "unavailable"
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        return "unavailable"
    prefix = "shadow-check verdict="
    if text.startswith(prefix):
        return text[len(prefix):]
    return text


def _child_word(verdict):
    """The word a shadow child's result may be, on its line and in the record.

    "unavailable" is the child's own word for a check it could not make: no
    token, or the call failed. It is kept as is, so the record says the
    check was not made rather than that the referee was unreachable. Every
    other value is judged as a referee answer: a reserved word, "pending"
    included, or anything that is not a verdict word, is unreachable, so an
    unfinished check can never be the final word and a token is never
    printed or stored.
    """
    if verdict == "unavailable":
        return verdict
    return _verdict_for_caller(verdict)


def _write_child_verdict(verdict, out=None):
    """One stdout line for the parent. A non-word becomes unreachable."""
    verdict = _child_word(verdict)
    out = out if out is not None else sys.stdout.buffer
    out.write(("shadow-check verdict=%s\n" % verdict).encode("ascii"))
    out.flush()


def _kill_shadow_child(proc):
    """Stop a child that did not write its verdict line. Already gone is fine."""
    if proc is None:
        return
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _read_child_verdict(proc):
    """One verdict word from the child, or None while the child is still working.

    None means the bound passed with the child's line not yet written: a
    mint can take far longer than the bound, and the child stores its own
    answer when it has one. A child with no stdout, or one that closed it
    without a line, failed outright, and that is unreachable.

    The process does not wait for the child to exit and does not stop it.
    A slow mint cannot hold the append. The row is already confirmed.
    """
    stdout = getattr(proc, "stdout", None)
    if stdout is None or not hasattr(stdout, "readline"):
        return "unreachable"
    holder = []

    def read():
        try:
            holder.append(stdout.readline(256))
        except Exception:
            holder.append(b"")

    worker = threading.Thread(target=read, name="shadow-verdict", daemon=True)
    worker.start()
    worker.join(_SHADOW_CHILD_WAIT_S)
    if worker.is_alive():
        # Closing a real pipe here waits on the read still in progress, which
        # would hold the append until the child finished. A stand-in with no
        # fd can be closed; that only wakes the stand-in.
        try:
            stdout.fileno()
        except Exception:
            try:
                stdout.close()
            except Exception:
                pass
        return None
    if not holder or not holder[0]:
        return "unreachable"
    return _verdict_from_line(holder[0])


def _report_pending():
    """Say that this post's check is still running. The record already says so.

    The row's file was set to "pending" before the child started, so it is
    not written again here: the child may have stored its answer in the
    moment since the bound passed, and that answer must stand. Nothing goes
    to the fleet copy, which only ever holds a final word.
    """
    print("shadow-check verdict=%s" % _VERDICT_PENDING, file=sys.stderr)


def _report_child_verdict(row_id, verdict):
    """Print the child's word and record it, unless the row has moved on.

    The child stores its own answer before it writes its line, so this
    usually finds the record already settled and writes nothing.
    """
    verdict = _child_word(verdict)
    print("shadow-check verdict=%s" % verdict, file=sys.stderr)
    if _settle_verdict(row_id, verdict):
        _store_verdict_fleet(row_id, verdict)


def _shadow_child_creationflags():
    """Windows creation flags for the shadow child, most preferred first.

    CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP and not DETACHED_PROCESS:
    Windows ignores CREATE_NO_WINDOW when DETACHED_PROCESS is set, and a
    detached child has no console, so its gcloud subprocess opens a visible
    one. CREATE_BREAKAWAY_FROM_JOB first: a parent run inside a job that
    kills its processes when it closes takes a child in the same job down
    with it, and the child has to outlive the parent to record its answer.
    Measured: in a kill-on-close job that allows breakaway, the child without
    the flag died with the job and the child with it lived. A job that does
    not allow breakaway refuses the spawn, so the plain flags come second.
    """
    base = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
    if breakaway:
        return [base | breakaway, base]
    return [base]


def _spawn_shadow_child(request):
    """Start the shadow child, read its verdict line, and print that line.

    A single-flight lock is taken first. A live lock means a child is
    already minting, so this spawn is skipped and nothing will ever answer
    for this post: it is reported and recorded as unreachable, a final word,
    never as pending. A stale lock is replaced. The row's record is set to
    pending before the child starts, so an answer the child stores later is
    never written over by this process. The request bytes, including the
    lock nonce, go to stdin. argv is only the interpreter, this file, and a
    mode flag. Windows creation flags: _shadow_child_creationflags. On POSIX
    the child is a new session, so it outlives this process. Stdout is a
    pipe carrying one verdict line. Stderr is discarded so a mint error
    cannot join the append's output. The parent waits, bounded, for that
    line and prints it; with no line by then it prints pending and returns,
    and the child records its own answer. The child releases the lock when
    it finishes. If the child never starts, this process releases the lock.
    """
    row_id = request.get("row_id") if isinstance(request, dict) else None
    nonce = _acquire_shadow_lock()
    if nonce is None:
        # Another child holds the lock, so this post is not checked. Say so and record it, so a reader
        # never takes the silence for a check (Blackboard 520, Gemini HOLD at c56f5e5c). Not pending:
        # no child was started for this post, so nothing would ever replace it.
        _report_verdict(row_id, "unreachable")
        return
    try:
        body = dict(request)
        body["lock"] = nonce
        payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
    except Exception:
        _release_shadow_lock(nonce)
        _report_verdict(row_id, "unavailable")
        return
    argv = [sys.executable, os.path.abspath(__file__), _SHADOW_CHILD_ARG]
    kwargs = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "shell": False,
        "close_fds": True,
    }
    if os.name == "nt":
        tries = [dict(kwargs, creationflags=flags) for flags in _shadow_child_creationflags()]
    else:
        tries = [dict(kwargs, start_new_session=True)]
    # Pending before the child exists: the child stores its answer only over
    # this word, so the order is what keeps a fast answer from being lost.
    _begin_verdict(row_id)
    proc = None
    for each in tries:
        try:
            proc = subprocess.Popen(argv, **each)
            break
        except Exception:
            continue
    if proc is None:
        _release_shadow_lock(nonce)
        _report_verdict(row_id, "unavailable")
        return
    try:
        proc.stdin.write(payload)
        proc.stdin.flush()
        proc.stdin.close()
    except Exception:
        try:
            proc.stdin.close()
        except Exception:
            pass
        _kill_shadow_child(proc)
        _release_shadow_lock(nonce)
        _report_verdict(row_id, "unavailable")
        return
    verdict = _read_child_verdict(proc)
    if verdict is None:
        _report_pending()
        return
    _report_child_verdict(row_id, verdict)


def _shadow_child_main(stdin=None, stdout=None):
    """Read one shadow request from stdin, mint, call, record and write one verdict, exit.

    The https guard runs before either mint. A payload_sha256 that is not
    exactly 64 lowercase hex characters is refused before a mint and before
    a post: nothing is spawned, nothing is posted, and the refusal is one
    line on stderr. The token must not reach stdout, stderr, or a file.

    THE CHILD RECORDS ITS OWN ANSWER. The parent waits two seconds and a
    mint can take thirty, so the parent has usually said pending and exited
    by the time this child knows anything. The answer is stored for the row
    first, by _settle_verdict, which writes only over the pending line this
    check's parent left, so a newer verdict for the same row stands. Then it
    is one line on stdout for a parent that may still be listening; a parent
    that has gone makes that write fail, which changes nothing. A check
    that could not be made is "unavailable", never pending. The
    single-flight lock is released next, and only when this child still
    owns it, and the fleet copy is written last, after the lock, because it
    may go over the network and is not a mint.
    """
    nonce = None
    row_id = None
    verdict = "unavailable"
    try:
        raw = (stdin if stdin is not None else sys.stdin.buffer).read(_SHADOW_BODY_MAX + 1)
        if not raw or len(raw) > _SHADOW_BODY_MAX:
            return
        req = json.loads(raw.decode("utf-8"))
        if isinstance(req, dict):
            candidate = req.get("lock")
            if isinstance(candidate, str):
                nonce = candidate
            candidate = req.get("row_id")
            if isinstance(candidate, str) and candidate:
                row_id = candidate
        if not isinstance(req, dict):
            return
        payload_sha256 = req.get("payload_sha256")
        if not _payload_sha256_accepted(payload_sha256):
            print("shadow-check refused payload_sha256", file=sys.stderr)
            return
        referee = req.get("referee")
        source_tag = req.get("source_tag")
        if (not isinstance(referee, str) or not isinstance(source_tag, str)
                or row_id is None):
            return
        referee = referee.strip().rstrip("/")
        if not _referee_is_https(referee):
            verdict = "skipped"
            return
        token = _mint_shadow_token(referee)
        if not token:
            return
        deadline = time.monotonic() + _SHADOW_TIMEOUT_S
        # A referee answer is judged as one here, so a reserved word from the
        # referee, "unavailable" included, is unreachable and not this file's own.
        verdict = _verdict_for_caller(_shadow_post(
            referee, source_tag, row_id, deadline, token, payload_sha256))
    except Exception:
        verdict = "unavailable"
    finally:
        verdict = _child_word(verdict)
        settled = False
        if row_id is not None:
            try:
                settled = _settle_verdict(row_id, verdict)
            except Exception:
                settled = False
        try:
            _write_child_verdict(verdict, stdout)
        except Exception:
            pass
        _release_shadow_lock(nonce)
        if settled:
            try:
                _store_verdict_fleet(row_id, verdict)
            except (Exception, SystemExit):
                pass


def _append_body_rejected(body):
    """True when the bus body says the append did not land.

    Apps Script answers HTTP 200 and puts ok:false in the JSON, so fetch()
    returns that body instead of raising. A false ok is not a landed row.
    Anything that is not a JSON object with ok set to false is left for the
    read-back to decide.
    """
    if isinstance(body, bytes):
        try:
            body = body.decode("utf-8")
        except UnicodeDecodeError:
            return False
    if not isinstance(body, str):
        return False
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        return False
    return isinstance(parsed, dict) and parsed.get("ok") is False


def _conflicting_keys(payload):
    """Authority keys written more than once with DIFFERENT values."""
    bad = set()
    for key in AUTHORITY_KEYS:
        values = {m.strip() for m in re.findall(
            r"(?:^|\|)" + re.escape(key) + r"=([^|]*)", payload)}
        if len(values) > 1:
            bad.add(key)
    return bad


def main(require_sender_identity=False):
    if len(sys.argv) < 2:
        raise SystemExit(
            "usage: python scripts/append.py <row.json>\n"
            "The JSON object needs: row_id, source_tag, payload, and optionally\n"
            "target_surface, action_type, category, project_tag, gist, subgist."
        )
    env = load_env()
    with open(sys.argv[1], encoding="utf-8") as fh:
        spec = json.load(fh)
    if not isinstance(spec, dict):
        raise SystemExit(f"{sys.argv[1]} must contain one JSON object")
    for required in ("row_id", "source_tag", "payload"):
        if not isinstance(spec.get(required), str) or not spec[required].strip():
            raise SystemExit(f"{sys.argv[1]} needs non-empty string field: {required}")
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    row = [
        spec["row_id"],
        ts,
        spec["source_tag"],
        spec.get("target_surface", "ALL"),
        spec.get("action_type", "APPEND"),
        spec["payload"],
        spec["category"] if "category" in spec else default_category(spec["payload"]),
        spec.get("project_tag", ""),
        spec.get("gist", ""),
        spec.get("subgist", ""),
    ]

    # REFUSE AN AMBIGUOUS PAYLOAD BEFORE IT REACHES THE BOARD.
    #
    # BCB-1 is pipe-delimited with no escaping, so a `|` inside a VALUE is
    # indistinguishable from the start of a new key. Writing prose such as
    # "duplicate v=1|v=999 parsing" into a semantics field therefore publishes a
    # row that declares v=1 to a first-value reader and v=999 to a last-value
    # one. Two readers disagreeing about a row that can lift a safety hold is
    # the whole problem, and intent does not enter into it.
    #
    # Found by running the new reader against the live board: five rows were
    # flagged and THREE OF THEM WERE MINE, written while describing this very
    # defect. The reader was right; the writer was wrong. Fail here, at the
    # writer, the way scripts/bus.ps1 fails on a malformed timestamp - a row
    # already on an append-only board cannot be taken back.
    payload = spec["payload"]
    if not payload.startswith("BCB|"):
        raise SystemExit("payload must be a BCB envelope starting with 'BCB|'")
    # The ambiguity guard reads the ORIGINAL payload, before fit() replaces the tail with a summary.
    # A conflicting authority key past the summary cutoff would otherwise ride out inside the spill
    # and the posted row would look clean. Refusing here also means a rejected row never spills.
    conflicts = sorted(_conflicting_keys(payload))
    if conflicts:
        raise SystemExit(
            "BCB_PAYLOAD_AMBIGUOUS: these keys are written more than once with "
            "different values: " + ", ".join(conflicts) + ".\n"
            "BCB-1 has no escaping, so a '|' inside a value starts a new key as "
            "far as any reader is concerned. Rewrite the value without pipes "
            "(say 'v=1 then v=999' rather than 'v=1|v=999'). Refusing to append."
        )
    # WHO WROTE THIS, AND HOW DID IT GET HERE.
    #
    # Mr Salam, 2026-10-06: "signs should reflect who its from; claude mobile or claude code cli
    # makes a difference, also good to know who relayed the message, direct or by aya".
    #
    # Checked at the WRITER for the same reason the ambiguity check is: the board is append-only and
    # a row that misattributes itself cannot be taken back. See scripts/signature.py for the three
    # checks and for what this deliberately does NOT claim - it makes a signature unambiguous and
    # traceable, never true, because this board has no authenticated sender.
    #
    # NOTE ON MERGE ORDER: this refuses every row if scripts/agent_roster.json is missing, which is
    # correct - a guard that cannot run has not passed - but it means append.py and the roster must
    # land together.
    signature_problems = signature.check(spec.get("source_tag"), payload)
    if signature_problems:
        raise SystemExit(
            "ROW_ATTRIBUTION_UNCLEAR: refusing to append.\n  - "
            + "\n  - ".join(signature_problems))
    # NEVER TRIM SILENTLY (scripts/board_row.py). write=False only names the spill object. The
    # bytes go out in commit(), after the append below, so the store is not on the post.
    spill = board_row.store_spill()
    try:
        payload, fitted = board_row.fit("", payload, key=spec["row_id"], spill=spill, write=False)
    except board_row.RowRejected as exc:
        raise SystemExit(str(exc))
    if fitted["truncated"]:
        print("LONG PAYLOAD: %d chars -> truncated=1 (not stored)" % fitted["chars"])
    row[5] = payload
    # Shadow only, and NOTHING HERE TOUCHES THE NETWORK BEFORE THE POST.
    #
    # The in-process check used to run on this line, before the append. It was
    # bounded at 2s and fail-open, so it could not break a post, but a bound is
    # still a wait: every post paid whatever the referee took, and a referee
    # that merely answered slowly delayed every row on the board. The ruling is
    # that the check never holds a post, so both paths now run after the
    # read-back below confirms the row. A post is checked once it is a post.
    #
    # The arguments are taken here because `row` is final here and the check
    # must see what was actually written. Neither path receives `row`, so
    # neither can rewrite the bytes that go out.
    #
    # GOV_CALLER_GCLOUD=1 mints in a child. The https guard runs now, before
    # any child and before any mint, because it is local and costs nothing.
    # A live single-flight lock skips that spawn. Flag off is the in-process
    # check and nothing else: no child.
    #
    # THE WHOLE POST IS CHECKED, NOT THE ROW. A long post is fitted: row[5]
    # becomes a pointer and the rest is spilled. Hashing row[5] reviewed only
    # the pointer, so a long post's content was written with no referee
    # review at all (Blackboard 520, finding 3). fitted["full"] is the whole
    # payload, header included, the same bytes whose sha256 the spill stores,
    # so a reader can tie the verdict to the spilled object (A8).
    #
    # A box with no referee goes in-process even when the gcloud child is
    # requested: the in-process check is what reports "unchecked" (A7), and
    # with no referee it touches no network.
    checked_payload = fitted["full"]
    gcloud_shadow = None
    shadow_args = None
    if _gcloud_caller_requested() and _gov_referee():
        gcloud_shadow = _prepare_gcloud_shadow(row[2], row[0], checked_payload)
    else:
        shadow_args = (row[2], row[0], checked_payload)
    # tries=1 is deliberately explicit even though fetch() now enforces the same
    # rule for every append. The v1 bus does not dedup, and a googleusercontent
    # 404 on the redirect hop can be raised client-side AFTER the row has already
    # landed. On 2026-09-08 the old transport default replayed
    # WRK-vmccc-xray-blocker-20260908T1630Z onto the live board. Never let an
    # append retry itself; the read-back below is what closes the loop.
    # A reconciler receipt must carry the workload's own existing metadata
    # identity. This opt-in is an in-process argument, NOT a field supplied in the
    # row file. Missing identity stops before append; never persist/log its token.
    outbound = {"action": "append", "secret": env["BUS_SECRET"], "title": TITLE, "sheetRow": row}
    if require_sender_identity:
        outbound = with_sender_token(outbound, require_metadata=True)
    # A fetch return is not proof the row landed. An ok:false body is a bus
    # rejection, and an exception is not proof either. The child starts only
    # on the read-back success path below, and only when this body was not a
    # rejection. An ok=false body, a failed or unconfirmed read-back, or an
    # exception spawns nothing.
    append_accepted = False
    try:
        body = fetch(env["BUS_URL"], outbound, tries=1)
        append_accepted = not _append_body_rejected(body)
        if require_sender_identity:
            print("APPEND response received (authenticated request; body not logged)")
        else:
            print("APPEND response:", body[:300])
    except Exception as exc:  # noqa: BLE001 - the transport failure is not the answer
        append_accepted = False
        # An authenticated transport error/response may echo the credential sent.
        print("APPEND raised %s" % type(exc).__name__ if require_sender_identity
              else "APPEND raised %s: %s" % (type(exc).__name__, exc))
        print("This does NOT mean the row is absent. Reading back to find out.")

    if fitted.get("deferred"):
        try:
            board_row.commit(fitted, spill)
            print("LONG PAYLOAD: %d chars stored at %s" % (fitted["chars"], fitted["pointer"]))
        except Exception as exc:  # noqa: BLE001
            print("SPILL_UNCONFIRMED: %s: %s" % (type(exc).__name__, exc))
            print("The row is already posted. A later commit of the same text reuses the object.")

    # read back — ok:true is not proof, and an exception is not proof of absence
    # (ISSUE 020 and its inverse). Reads are idempotent, so retry those freely.
    #
    # THE READ-BACK IS FILTERED, AND THAT IS A CORRECTNESS FIX, NOT A SPEED TWEAK.
    # This loop used to call read_board(), pulling the whole sheet up to three
    # times. On 2026-09-19 the board was 2951 rows / 4.3 MB, the Azure lane took
    # over 120 s per unfiltered read, and appending row
    # VMCCC-SFDC-LEADS-UI-20260919T0750Z died on a timeout *inside this loop* —
    # AFTER the row had already landed. The operator therefore saw a failure for
    # a successful append, which is precisely the state that tempts a blind
    # re-run, and a blind re-run is how a duplicate reaches an append-only
    # board. A verification step slow enough to time out is a verification step
    # that produces the bug it exists to prevent.
    #
    # match= narrows the transport only. It is a case-insensitive substring over
    # the WHOLE row, so a later row that merely QUOTES this row_id in its payload
    # comes back too — measured at 3 hits for one id on 2026-09-19. The exact
    # Row_ID comparison below stays the authority and the duplicate check keeps
    # its original meaning; counting match hits instead would invent duplicates
    # and exit 2 on a healthy append.
    for attempt in range(3):
        try:
            obj = read_rows(env, match=spec["row_id"])
        except Exception as exc:  # noqa: BLE001
            print("read-back attempt %d failed: %s" % (attempt + 1, exc))
            continue
        hits = [r for r in obj["rows"] if r and r[0] == spec["row_id"]]
        if len(hits) == 1:
            r = hits[0]
            if len(r) < 10 or any(str(r[i] or "") != str(row[i] or "") for i in range(10) if i != 1):
                raise SystemExit("READ-BACK CONFLICT: row id exists with different content; do not retry")
            if require_sender_identity and (len(r) <= 11 or r[11] !=
                    "sender=verified;who=bus-reconciler@sfdc24.iam.gserviceaccount.com"):
                raise SystemExit("READ-BACK UNAUTHENTICATED: reconciler receipt has no verified server stamp")
            print("READ-BACK OK: row present exactly once, %d cells" % len(r))
            print("  ts=%s from=%s cat=%s tag=%s" % (r[1], r[2], r[6], r[7]))
            print("  payload starts: %s" % str(r[5])[:80])
            # One exact Row_ID match is the confirmation that the row landed,
            # and it is the only place either check starts. The row is already
            # on the board and already read back: whatever the referee does
            # now, the post is not waiting on it. A rejected body never
            # reaches this as accepted.
            if append_accepted and gcloud_shadow is not None:
                _spawn_shadow_child(gcloud_shadow)
            elif append_accepted and shadow_args is not None:
                _shadow_check(*shadow_args)
            return
        if len(hits) > 1:
            print("READ-BACK: DUPLICATE — %d copies of %s are on the board." % (len(hits), spec["row_id"]))
            print("  Do NOT re-run. Post a correction row naming the duplicate.")
            sys.exit(2)
        print("read-back attempt %d: row_id not found yet" % (attempt + 1))
    print("READ-BACK FAILED: row_id absent after 3 reads. Check the board by hand")
    print("before re-running — a blind re-run is how duplicates happen.")
    sys.exit(1)


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == _SHADOW_CHILD_ARG:
        _shadow_child_main()
    else:
        main()
