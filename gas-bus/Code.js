/**
 * SFDC24 BLACKBOARD BUS — Apps Script append/read endpoint
 * ============================================================
 *
 * Bound to abdus@sfdc24.com's Google account. Deploy as a Web App
 * (Execute as: Me · Who has access: Anyone). Runs on Google's own
 * servers, so nothing local has to stay awake for other instances
 * to use it.
 *
 * WHY THIS EXISTS
 * The Drive API every Claude instance uses (create/read/update/trash)
 * cannot edit a Doc or Sheet body in place — every revision today is
 * a create-replacement-verify-trash "swap" that mints a new file ID.
 * Apps Script's own DocumentApp / SpreadsheetApp services do NOT have
 * that limitation — they edit the live file directly. This script is
 * a thin, secret-gated HTTP wrapper around that native access, plus a
 * real server-side lock (LockService), so an append is one call and
 * one atomic operation instead of four calls and a new ID.
 *
 * THE ONLY GATE is a shared secret string every caller must send.
 * "Who has access" is set to Anyone specifically so instances with
 * no Google OAuth session (a bare HTTP client) can still call it —
 * that means the secret IS the entire security boundary. Treat it
 * like a password: long, random, never hardcoded below, never
 * pasted anywhere public.
 *
 * ------------------------------------------------------------
 * ONE-TIME SETUP (Project Settings ⚙ > Script Properties):
 *   FOLDER_ID   the Drive folder ID of "SFDC 24 - Claude"
 *   BUS_SECRET  a long random string — every caller must send it
 * ------------------------------------------------------------
 *
 * API
 * ---
 * GET  ?                                  -> health check, no secret needed
 * GET/POST {action:'time', secret}        -> current server timestamp
 * POST      {action:'append', secret, title, text, ...}
 * GET/POST {action:'read', secret, title} -> current file content
 *              sheets only, all optional and combinable:
 *              limit  N     the last N rows (a range read, not the whole sheet)
 *              match  text  only rows containing this text, case-insensitive
 *              since  ISO   only rows whose timestamp is at or after this
 *              -> adds total and filtered to the response so a narrow answer
 *                 can never be mistaken for an empty board
 *
 * See each handler below for full parameter docs.
 */

// ---- CONFIG --------------------------------------------------------

function getConfig_() {
  const props = PropertiesService.getScriptProperties();
  const folderId = props.getProperty('FOLDER_ID');
  const secret = props.getProperty('BUS_SECRET');
  if (!folderId || !secret) {
    throw new Error(
      'Script Properties FOLDER_ID and BUS_SECRET must be set first ' +
      '(Project Settings > Script Properties in the Apps Script editor).'
    );
  }
  return { folderId: folderId, secret: secret };
}

// ---- ENTRY POINTS ----------------------------------------------------

function doGet(e) {
  const params = (e && e.parameter) || {};
  const action = params.action || 'ping';

  if (action === 'ping') {
    return jsonOut_({ ok: true, service: 'sfdc24-blackboard-bus', time: nowStamp_() });
  }

  const cfg = getConfig_();
  if (params.secret !== cfg.secret) {
    return jsonOut_({ ok: false, error: 'Bad or missing secret.' }, 401);
  }

  try {
    if (action === 'time') return jsonOut_({ ok: true, time: nowStamp_(), iso: new Date().toISOString() });
    if (action === 'read') return handleRead_(params, cfg);
    return jsonOut_({ ok: false, error: 'Unknown action: ' + action }, 400);
  } catch (err) {
    return jsonOut_({ ok: false, error: String(err) }, 500);
  }
}

function doPost(e) {
  let body;
  try {
    body = JSON.parse((e && e.postData && e.postData.contents) || '{}');
  } catch (err) {
    return jsonOut_({ ok: false, error: 'Request body must be JSON.' }, 400);
  }

  const cfg = getConfig_();
  if (body.secret !== cfg.secret) {
    return jsonOut_({ ok: false, error: 'Bad or missing secret.' }, 401);
  }

  const action = body.action || 'append';
  try {
    if (action === 'append') return handleAppend_(body, cfg);
    if (action === 'read') return handleRead_(body, cfg);
    if (action === 'time') return jsonOut_({ ok: true, time: nowStamp_(), iso: new Date().toISOString() });
    if (action === 'status_write') return handleStatusWrite_(body, cfg);
    if (action === 'status_setup') return handleStatusSetup_(body, cfg);
    return jsonOut_({ ok: false, error: 'Unknown action: ' + action }, 400);
  } catch (err) {
    return jsonOut_({ ok: false, error: String(err) }, 500);
  }
}

// ---- APPEND — the core operation ------------------------------------
//
// POST body:
//   secret       required, must match BUS_SECRET
//   title        required — exact file title inside FOLDER_ID
//   text         for a Doc: the line(s) to append (split on \n, one
//                paragraph each). For a Sheet with no sheetRow given,
//                appended as a single-cell row.
//   sheetRow     optional array — if the target is a Sheet, appendRow()
//                this exactly instead of wrapping `text`.
//   sheetName    optional — a specific tab name; default is the first
//                sheet.
//   separator    optional bool, default true for Docs — appends one
//                blank paragraph before the new text so entries stay
//                visually separated, matching this folder's convention.
//
// This endpoint does NOT impose the four-line DATE/SOURCE/ACTION/FILES
// stamp format itself — that convention belongs to the callers (see
// SFDC24 — READ ME FIRST) and may evolve. Call action:'time' first (or
// use your own tool-fetched clock) to build your stamp, then send the
// fully-formed block as `text`. This keeps the endpoint a stable
// primitive instead of hard-coding a protocol detail that changes.

function handleAppend_(body, cfg) {
  if (!body.title) return jsonOut_({ ok: false, error: 'title is required.' }, 400);

  // SENDER CHECK: decided BEFORE the lock, because verifying a token is a network call and the lock
  // is held by every writer on the fleet. The stamp goes into the row; a caller cannot pre-fill it.
  const sender = Array.isArray(body.sheetRow) ? senderCheck_(body) : null;
  if (sender && sender.refuse) {
    return jsonOut_({ ok: false, error: 'SENDER_REFUSED', sender: sender.stamp }, 403);
  }

  const lock = LockService.getScriptLock();
  const gotLock = lock.tryLock(20000);
  if (!gotLock) {
    return jsonOut_({ ok: false, error: 'Could not acquire the lock within 20s — another append is in progress. Retry.' }, 423);
  }

  // `response` is set on every path below instead of returning directly, and `ringRow` is set
  // only when a sheetRow actually landed on the sheet. The shadow check only enqueues while
  // this lock is still held. The grok ring runs after releaseLock and does not wait on the referee.
  let response;
  let ringRow = null;
  try {
    const file = resolveFile_(body, cfg.folderId);
    const mime = file.getMimeType();

    if (mime === MimeType.GOOGLE_DOCS) {
      const doc = DocumentApp.openById(file.getId());
      const docBody = doc.getBody();
      if (body.separator !== false) docBody.appendParagraph('');
      String(body.text || '').split('\n').forEach(function (line) {
        docBody.appendParagraph(line);
      });
      doc.saveAndClose();
      response = jsonOut_({ ok: true, fileId: file.getId(), title: file.getName(), appendedAt: nowStamp_() });
    } else if (mime === MimeType.GOOGLE_SHEETS) {
      const ss = SpreadsheetApp.openById(file.getId());
      const sheet = body.sheetName ? ss.getSheetByName(body.sheetName) : ss.getSheets()[0];
      if (!sheet) {
        response = jsonOut_({ ok: false, error: 'Sheet tab not found: ' + body.sheetName }, 400);
      } else {
        const row = sender ? stampSender_(body.sheetRow, sender.stamp) : (body.sheetRow || [nowStamp_(), body.text || '']);
        // PY-01: checked UNDER THE LOCK, so two racing retries cannot both pass the check.
        const dup = Array.isArray(body.sheetRow) ? findDuplicate_(sheet, body.sheetRow) : null;
        if (dup) {
          response = jsonOut_({ ok: false, error: 'DUPLICATE', duplicate: dup.kind, id: dup.id,
                            existing_row: dup.row }, 409);
        } else {
          sheet.appendRow(row);
          if (Array.isArray(body.sheetRow)) ringRow = row;
          if (ringRow) {
            try { shadowEnqueue_(ringRow); } catch (err) { /* the row is already on the sheet */ }
          }
          if (Array.isArray(body.sheetRow)) {
            const trigger = maybeTriggerWorker_(body.sheetRow);
            if (trigger !== 'off' && trigger !== 'not-a-request') {
              response = jsonOut_({ ok: true, fileId: file.getId(), title: file.getName(), appendedAt: nowStamp_(),
                                worker: trigger, sender: sender ? sender.stamp : undefined });
            }
          }
          if (!response && sender) {
            response = jsonOut_({ ok: true, fileId: file.getId(), title: file.getName(), appendedAt: nowStamp_(),
                              sender: sender.stamp });
          }
          if (!response) {
            response = jsonOut_({ ok: true, fileId: file.getId(), title: file.getName(), appendedAt: nowStamp_() });
          }
        }
      }
    } else {
      response = jsonOut_({ ok: false, error: 'Unsupported file type for append: ' + mime }, 400);
    }
  } finally {
    lock.releaseLock();
  }

  // The enqueue above is cache only. The ring is not behind a referee call.
  if (ringRow) {
    try { maybeRingGrok_(ringRow); } catch (err) { /* the append already succeeded; never surface this */ }
  }

  return response;
}

// ---- W1 / OPTION A: RING GROK'S WEBHOOK ON WRITE --------------------------------------------
//
// fleet_ring polls the board every 120s; measured giving grok 53-201s wake latency for rows
// addressed to him (GROK-NOTE-W1-TEST-3-RECEIPT-20261110T1737Z). This rings his webhook right on
// the append that names him, instead of waiting for the next poll. Box-only pushring_watcher and
// fleet_ring both stay running as backstops — this is additive, not a replacement.
//
// Called from handleAppend_ strictly AFTER lock.releaseLock(): Apps Script's UrlFetchApp has no
// shorter-than-default timeout, so a slow or unreachable webhook held under the shared lock would
// stall every other writer on the fleet. Keeping it off the lock is the only real way to bound
// that risk - the fetch can still be slow, but only this one row's trigger pays for it, not the
// whole board.
//
// Scope exactly as ruled (CLAUDE-MOBILE-OWNER-RULING-W1-OPTION-A-20261110T2129Z):
//   - GROK_WEBHOOK_URL / GROK_WEBHOOK_KEY live ONLY in Script Properties, set by the owner's own
//     hand in the Apps Script editor (Project Settings > Script Properties). Never written here,
//     never logged, never echoed in a response. Absent either one, this does nothing - so Option A
//     can deploy before the owner pastes the key with zero behavior change until he does.
//   - rings only when the row's Target_Surface (column D) or the payload's cc= names grok.
//   - never for grok's own rows (from=grok), never for an info-phase row - the same set
//     fleet_ring / fleet_doorbell already treat as not worth waking him for.
const GROK_RING_INFO_PHASES = ['RESULT', 'AYA_RESULT', 'DONE', 'ACK', 'RECEIPT', 'AYA_RECEIPT'];

function maybeRingGrok_(row) {
  const props = PropertiesService.getScriptProperties();
  const url = props.getProperty('GROK_WEBHOOK_URL');
  const key = props.getProperty('GROK_WEBHOOK_KEY');
  if (!url || !key) return;

  const payload = String(row[5] == null ? '' : row[5]);
  const from = cleanTag_(bcbField_(payload, 'from')) || cleanTag_(row[2]);
  if (from === 'grok') return;

  const phase = String(bcbField_(payload, 'phase') || '').trim().toUpperCase();
  if (GROK_RING_INFO_PHASES.indexOf(phase) !== -1) return;
  // A waker's own reply (wakerreply=1) is never a wake, as scripts/fleet_doorbell.py also treats it.
  if (String(bcbField_(payload, 'wakerreply') || '').trim() === '1') return;

  // Split BEFORE cleaning: cleanTag_ strips ';' and ',', which is exactly what separates
  // multiple recipients in Target_Surface ("grok;codex") and cc= alike.
  // The payload's own to= counts too: most writers put ALL in Target_Surface and name the recipient
  // only in the BCB to= field, so a ring that read column D alone never fired for them (measured
  // 2026-11-14: a to=grok row with Target_Surface ALL did not ring; Target_Surface grok rang in 4 s).
  const to = String(row[3] == null ? '' : row[3]);
  const toField = bcbField_(payload, 'to');
  const cc = bcbField_(payload, 'cc');
  const names = (to + ';' + toField + ';' + cc).split(/[;,]/).map(function (s) { return cleanTag_(s); });
  if (names.indexOf('grok') === -1) return;

  UrlFetchApp.fetch(url, {
    method: 'post',
    contentType: 'application/json',
    payload: JSON.stringify({ row_id: row[0], sent_at: new Date().toISOString() }),
    headers: { Authorization: 'Bearer ' + key },
    muteHttpExceptions: true,
  });
}

// ---- SHADOW REFEREE CHECK ------------------------------------------------
//
// Option 1. A sheet row that lands is checked the way scripts/append.py checks
// one: shadow only. handleAppend_ does not call the referee and does not mint
// a token. It writes one cache record and returns. drainShadowQueue, on a
// one-minute trigger, sends the record. The append and the grok ring do not
// wait on either call.
//
// Script Properties GOV_REFEREE_URL and GOV_CALLER_SA name the referee and the
// caller service account. Both are required; without either, nothing is
// queued. GOV_HOOK of 0, off, false, or no turns the check off. Anything else,
// including an unset property, leaves it on. The gateway does not read
// GOV_CALLER_AGENT. It does not read an instance tag: the gateway is not one
// writer, so context is actor only.
//
// The queued record is {id, tag, sha}: column A, column C, and the sha256 of
// column F. The drain posts the same shift body as before. request.agent is
// board-append. context.actor is the stored Source_Tag. A blank tag, or one
// longer than 128 characters, omits actor. action is append_board_row, target
// is the row id, payload_sha256 is the stored hash, room is fleet, epoch is 0.
//
// ScriptApp.getOAuthToken() calls IAM Credentials generateIdToken for the
// caller account. The audience is the referee URL and includeEmail is true.
// The ID token is kept in the script cache for 50 minutes. The shift POST
// uses the cached token.
//
// Fail-open. A bad record, a mint failure, a non-2xx, or a throw is dropped
// and logged as one word. It is not put back on the queue. Error bodies are
// not read: a referee can echo the bearer token. Nothing else is logged.

const SHADOW_TOKEN_TTL_S = 50 * 60;
const SHADOW_QUEUE_TTL_S = 21600;
const SHADOW_BATCH = 8;
const SHADOW_QUEUE_MAX = 40;
const SHADOW_ACTOR_MAX = 128;
const SHADOW_ID_MAX = 256;
const SHADOW_TAG_STORE_MAX = 129;
const SHADOW_BODY_MAX = 16384;
const SHADOW_ROOM = 'fleet';
const SHADOW_EPOCH = '0';
const SHADOW_AGENT = 'board-append';
const SHADOW_QUEUE_KEY = 'shadow-queue';
const SHADOW_IAM_PREFIX = 'https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/';
const SHADOW_VERDICT_RE = /^[a-z][a-z0-9_-]{0,31}$/;
const SHADOW_SHA_RE = /^[0-9a-f]{64}$/;
const SHADOW_OFF_VALUES = { '0': true, 'off': true, 'false': true, 'no': true };

function shadowHookOff_(value) {
  if (value == null) return false;
  return Object.prototype.hasOwnProperty.call(
    SHADOW_OFF_VALUES, String(value).trim().toLowerCase());
}

function shadowNormalizeReferee_(raw) {
  if (raw == null) return '';
  return String(raw).trim().replace(/\/+$/, '');
}

function shadowAccount_(raw) {
  if (raw == null) return '';
  const account = String(raw).trim();
  if (!account || /\s/.test(account)) return '';
  return account;
}

function shadowRefereeIsHttps_(referee) {
  const m = /^https:\/\/([^\/?#\s]+)([\/?#][^\s]*)?$/.exec(referee);
  return !!(m && m[1] && m[1].indexOf('@') === -1);
}

function shadowLog_(verdict) {
  const word = (typeof verdict === 'string' && SHADOW_VERDICT_RE.test(verdict)) ? verdict : 'unavailable';
  console.log(word);
}

function sha256Hex_(text) {
  const bytes = Utilities.computeDigest(
    Utilities.DigestAlgorithm.SHA_256, String(text), Utilities.Charset.UTF_8);
  let out = '';
  for (let i = 0; i < bytes.length; i++) {
    let v = bytes[i];
    if (v < 0) v += 256;
    out += (v < 16 ? '0' : '') + v.toString(16);
  }
  return out;
}

function shadowCell_(row, index) {
  if (!row || row[index] == null) return '';
  return String(row[index]);
}

function shadowSettings_() {
  const props = PropertiesService.getScriptProperties();
  if (shadowHookOff_(props.getProperty('GOV_HOOK'))) return { state: 'off' };
  const referee = shadowNormalizeReferee_(props.getProperty('GOV_REFEREE_URL'));
  const account = shadowAccount_(props.getProperty('GOV_CALLER_SA'));
  if (!referee || !account) return { state: 'off' };
  if (!shadowRefereeIsHttps_(referee)) return { state: 'skipped' };
  return { state: 'on', referee: referee, account: account };
}

function shadowRecord_(row) {
  const id = shadowCell_(row, 0);
  if (id.length > SHADOW_ID_MAX) return null;
  let tag = shadowCell_(row, 2);
  if (tag.length > SHADOW_TAG_STORE_MAX) tag = tag.slice(0, SHADOW_TAG_STORE_MAX);
  const sha = sha256Hex_(shadowCell_(row, 5));
  if (!SHADOW_SHA_RE.test(sha)) return null;
  return { id: id, tag: tag, sha: sha };
}

function shadowRecordOk_(record) {
  return !!record
    && typeof record.id === 'string'
    && record.id.length <= SHADOW_ID_MAX
    && typeof record.tag === 'string'
    && record.tag.length <= SHADOW_TAG_STORE_MAX
    && typeof record.sha === 'string'
    && SHADOW_SHA_RE.test(record.sha);
}

function shadowReadQueue_() {
  try {
    const raw = CacheService.getScriptCache().get(SHADOW_QUEUE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : null;
  } catch (err) {
    return null;
  }
}

function shadowWriteQueue_(queue) {
  const cache = CacheService.getScriptCache();
  if (!queue || !queue.length) {
    cache.remove(SHADOW_QUEUE_KEY);
    return;
  }
  cache.put(SHADOW_QUEUE_KEY, JSON.stringify(queue), SHADOW_QUEUE_TTL_S);
}

function shadowEnqueue_(row) {
  try {
    const settings = shadowSettings_();
    if (settings.state === 'off') return;
    if (settings.state !== 'on') {
      shadowLog_('skipped');
      return;
    }
    const record = shadowRecord_(row);
    if (!record) {
      shadowLog_('unavailable');
      return;
    }
    let queue = shadowReadQueue_();
    if (queue === null) {
      shadowLog_('unavailable');
      queue = [];
    }
    if (queue.length >= SHADOW_QUEUE_MAX) {
      shadowLog_('unavailable');
      return;
    }
    queue.push(record);
    shadowWriteQueue_(queue);
  } catch (err) {
    shadowLog_('unavailable');
  }
}

// Takes one batch off the queue. The script lock covers only that read and
// write. The caller sends after the lock is released, so an append is not
// held behind the referee. A second drain cannot see a batch already taken.
function shadowTakeBatch_() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(10000)) return null;
  try {
    const settings = shadowSettings_();
    let queue = shadowReadQueue_();
    if (queue === null) {
      shadowWriteQueue_([]);
      shadowLog_('unavailable');
      return null;
    }
    if (!queue.length) return null;
    if (settings.state !== 'on') {
      shadowWriteQueue_([]);
      return settings;
    }
    const batch = queue.slice(0, SHADOW_BATCH);
    shadowWriteQueue_(queue.slice(SHADOW_BATCH));
    return {
      state: 'on',
      referee: settings.referee,
      account: settings.account,
      batch: batch,
    };
  } catch (err) {
    shadowLog_('unavailable');
    return null;
  } finally {
    lock.releaseLock();
  }
}

function drainShadowQueue() {
  let taken;
  try {
    taken = shadowTakeBatch_();
  } catch (err) {
    shadowLog_('unavailable');
    return;
  }
  if (!taken || taken.state !== 'on') {
    if (taken && taken.state === 'skipped') shadowLog_('skipped');
    return;
  }
  const ready = [];
  for (let i = 0; i < taken.batch.length; i++) {
    if (shadowRecordOk_(taken.batch[i])) ready.push(taken.batch[i]);
    else shadowLog_('unavailable');
  }
  if (!ready.length) return;
  let token = '';
  try {
    token = shadowCachedToken_(taken.account, taken.referee);
    if (!token) token = shadowMintToken_(taken.account, taken.referee);
  } catch (err) {
    token = '';
  }
  if (!token) {
    shadowLog_('unavailable');
    return;
  }
  for (let i = 0; i < ready.length; i++) {
    try {
      shadowLog_(shadowPost_(taken.referee, ready[i], token));
    } catch (err) {
      shadowLog_('unavailable');
    }
  }
}

// Run by hand once, as the same account the web app deploys as. Nothing in
// this file calls it. A second run does not add a second trigger.
function installShadowDrainTrigger() {
  const handler = 'drainShadowQueue';
  const have = ScriptApp.getProjectTriggers();
  for (let i = 0; i < have.length; i++) {
    if (have[i].getHandlerFunction() === handler) return;
  }
  ScriptApp.newTrigger(handler).timeBased().everyMinutes(1).create();
}

function shadowContext_(sourceTag) {
  const context = {};
  if (typeof sourceTag === 'string' && sourceTag.trim() && sourceTag.length <= SHADOW_ACTOR_MAX) {
    context.actor = sourceTag;
  }
  return context;
}

function shadowRequest_(record) {
  return {
    agent: SHADOW_AGENT,
    action: 'append_board_row',
    target: record.id,
    payload_sha256: record.sha,
    context: shadowContext_(record.tag),
  };
}

function shadowTokenOk_(token) {
  if (typeof token !== 'string' || !token || token.length > SHADOW_BODY_MAX) return false;
  if (/\s/.test(token)) return false;
  const parts = token.split('.');
  return parts.length === 3 && parts[0] && parts[1] && parts[2];
}

function shadowAccessOk_(access) {
  return typeof access === 'string' && !!access.trim() && access.length <= SHADOW_BODY_MAX && !/\s/.test(access);
}

function shadowCacheKey_(account, audience) {
  return 'shadow-id-token-' + sha256Hex_(account + '\n' + audience);
}

function shadowFetch_(url, options) {
  const opts = options || {};
  opts.muteHttpExceptions = true;
  opts.followRedirects = false;
  return UrlFetchApp.fetch(url, opts);
}

function shadowCachedToken_(account, audience) {
  try {
    const hit = CacheService.getScriptCache().get(shadowCacheKey_(account, audience));
    return shadowTokenOk_(hit) ? hit : '';
  } catch (err) {
    return '';
  }
}

function shadowStoreToken_(account, audience, token) {
  try {
    CacheService.getScriptCache().put(shadowCacheKey_(account, audience), token, SHADOW_TOKEN_TTL_S);
  } catch (err) { /* this drain can still use the token */ }
}

function shadowMintToken_(account, audience) {
  const access = ScriptApp.getOAuthToken();
  if (!shadowAccessOk_(access)) return '';
  const resp = shadowFetch_(SHADOW_IAM_PREFIX + encodeURIComponent(account) + ':generateIdToken', {
    method: 'post',
    contentType: 'application/json',
    payload: JSON.stringify({ audience: audience, includeEmail: true }),
    headers: { Authorization: 'Bearer ' + access },
  });
  const code = Number(resp.getResponseCode());
  if (!(code >= 200 && code < 300)) return '';
  let parsed;
  try { parsed = JSON.parse(resp.getContentText() || ''); } catch (err) { return ''; }
  const token = parsed && parsed.token;
  if (!shadowTokenOk_(token)) return '';
  shadowStoreToken_(account, audience, token);
  return token;
}

function shadowPost_(referee, record, token) {
  const resp = shadowFetch_(referee + '/v1/shift', {
    method: 'post',
    contentType: 'application/json',
    payload: JSON.stringify({
      request: shadowRequest_(record),
      room: SHADOW_ROOM,
      epoch: SHADOW_EPOCH,
    }),
    headers: { Authorization: 'Bearer ' + token },
  });
  const code = Number(resp.getResponseCode());
  if (!(code >= 200 && code < 300)) return 'unavailable';
  let text = '';
  try { text = resp.getContentText() || ''; } catch (err) { return 'unavailable'; }
  if (text.length > SHADOW_BODY_MAX) return 'unavailable';
  let parsed;
  try { parsed = JSON.parse(text); } catch (err) { return 'unavailable'; }
  let verdict = parsed && typeof parsed.verdict === 'string' ? parsed.verdict.trim().toLowerCase() : '';
  if (!SHADOW_VERDICT_RE.test(verdict)) return 'unavailable';
  return verdict;
}

// ---- PY-01: NO ROW TWICE ---------------------------------------------
//
// Grok's poka-yoke audit, 2026-10-08: overnight a client POST retry appended five Grok rows TWICE,
// same Row_ID, same millisecond. The client was fixed at 2:12 PM ET; this makes it impossible at the
// one place every writer passes. A sheetRow whose Row_ID (column A) is already on the sheet, or whose
// BCB `id=` already appears as the id of an earlier payload (column F), is refused with DUPLICATE and
// the row it collides with - nothing is appended. Both lookups are server-side TextFinder searches
// over one column, not a read of the sheet. APPEND_DEDUP=off (Script Property) turns it off without
// a redeploy; absent, it is ON.
//
// What it does not catch, stated: a row written with a DIFFERENT Row_ID and NO BCB id. There is
// nothing to compare it on, and guessing from the text would refuse honest repeats.

// THE BCB-ID HALF CHANGES A HABIT, stated: an agent that re-asks by re-posting the SAME id= (the
// wakers collapse such re-asks) is now refused, and must re-ask under a new id. APPEND_DEDUP=rowid
// keeps the Row_ID check alone if that habit turns out to matter more than the retry it stops.

function findDuplicate_(sheet, sheetRow) {
  const mode = PropertiesService.getScriptProperties().getProperty('APPEND_DEDUP');
  if (mode === 'off') return null;
  const last = sheet.getLastRow();
  if (last < 1) return null;
  const rowId = String(sheetRow[0] == null ? '' : sheetRow[0]).trim();
  if (rowId) {
    const hit = sheet.getRange(1, 1, last, 1).createTextFinder(rowId).matchEntireCell(true)
      .matchCase(true).findNext();
    if (hit) return { kind: 'row_id', id: rowId, row: hit.getRow() };
  }
  const bcb = mode === 'rowid' ? '' : bcbId_(sheetRow[5]);
  if (bcb) {
    const pattern = '(^|\\|)id=' + bcb.replace(/[.\-]/g, '\\$&') + '(\\||$)';
    const hit = sheet.getRange(1, 6, last, 1).createTextFinder(pattern).useRegularExpression(true)
      .matchCase(true).findNext();
    if (hit) return { kind: 'bcb_id', id: bcb, row: hit.getRow() };
  }
  return null;
}

// The payload's own `id=` - the field, never a substring of another (answers=, req=, row_id=).
function bcbId_(payload) {
  const m = /(?:^|\|)id=([A-Za-z0-9._-]{1,200})(?:\||$)/.exec(String(payload == null ? '' : payload));
  return m ? m[1] : '';
}

// ---- SENDER CHECK: WHO ACTUALLY WROTE THIS ROW ------------------------------
//
// THE GAP (owner, 2026-10-24: "the board doesn't confirm which agent actually sent a row. fix that").
// Every writer holds the ONE shared BUS_SECRET, and handleAppend_ wrote sheetRow verbatim. So the
// Source_Tag in column C and the from= in the payload were whatever the caller typed: any agent
// could post as any other, and nothing on the row said so. docs/BUS-SECURITY-HARDENING.md calls
// this G2 and parks the real close (per-agent keys) on the GCP migration.
//
// THIS CLOSES WHAT CAN BE CLOSED WITH NOTHING NEW: no secret, no key, no IAM grant. The gateway
// now stamps column L (Sender_Check, the 12th cell, blank padding on every live row until now) and
// echoes the stamp as `sender` in the response. A caller cannot pre-fill it; column L is overwritten.
//
//   sender=verified;who=<email>        an ID token Google signed for THIS audience, for an account
//                                      SENDER_IDENTITIES allows to write under the column C tag
//   sender=mismatch;claimed=<C>;...    column C disagrees with the payload's from=, or a verified
//                                      account is not allowed the tag it claimed
//   sender=bad-token;why=<reason>      a token was sent and failed (never echoed: it is a credential)
//   sender=unverified                  the shared secret alone - today, every laptop and box writer
//
// FLAG, NOT REJECT, by default, so nothing breaks mid-day. Script Property SENDER_CHECK:
//   absent or 'flag'  stamp every row (default)
//   'enforce'         ALSO refuse mismatch and bad-token with 403 SENDER_REFUSED (unverified passes)
//   'off'             no token check, but overwrite column L with sender=disabled.
//                    Never pass through a caller's purported verified stamp.
//
// The token rides in the body as `id_token` (Apps Script cannot read request headers). It is checked
// with Google's own tokeninfo endpoint over the script.external_request scope this project already
// holds. Cloud Run and VM writers mint one from their metadata server with the service account they
// already run as (scripts/bus.py sender_token), which is what makes "no new IAM" true.

// Reviewable in git, deliberately NOT a Script Property: who may write under which tag is a reviewed
// decision, and a property can be edited in a browser by someone who never opens a PR. Emails are the
// service accounts scripts/agent_roster.json records as each instance's gcp_identity.
const SENDER_IDENTITIES = {
  'bus-reconciler@sfdc24.iam.gserviceaccount.com': ['bus-reconciler', 'redis-probe'],
  'waker-gemini@sfdc24.iam.gserviceaccount.com': ['gemini'],
  'waker-claude-api@sfdc24.iam.gserviceaccount.com': ['claude-api'],
  'pi1-cli@sfdc24.iam.gserviceaccount.com': ['pi1-cli'],
};
const SENDER_AUDIENCE_DEFAULT = 'sfdc24-blackboard-bus';
const SENDER_COLUMN = 11;   // L, zero-based
const GOOGLE_ISSUERS = ['accounts.google.com', 'https://accounts.google.com'];

function senderCheck_(body) {
  const props = PropertiesService.getScriptProperties();
  const mode = String(props.getProperty('SENDER_CHECK') || 'flag').trim().toLowerCase();
  if (mode === 'off') return { stamp: 'sender=disabled', refuse: false };
  const enforce = mode === 'enforce';
  const claimed = cleanTag_(body.sheetRow[2]);
  const from = cleanTag_(bcbField_(body.sheetRow[5], 'from'));

  if (from && claimed && from !== claimed) {
    return { stamp: 'sender=mismatch;claimed=' + claimed + ';from=' + from, refuse: enforce };
  }
  if (!body.id_token) return { stamp: 'sender=unverified', refuse: false };

  const audience = props.getProperty('SENDER_AUDIENCE') || SENDER_AUDIENCE_DEFAULT;
  const who = verifyIdToken_(String(body.id_token), audience);
  if (who.error) return { stamp: 'sender=bad-token;why=' + who.error, refuse: enforce };
  const allowed = Object.prototype.hasOwnProperty.call(SENDER_IDENTITIES, who.email)
    ? SENDER_IDENTITIES[who.email] : [];
  if (allowed.indexOf(claimed) === -1) {
    return { stamp: 'sender=mismatch;claimed=' + claimed + ';token=' + who.email, refuse: enforce };
  }
  return { stamp: 'sender=verified;who=' + who.email, refuse: false };
}

// {email} or {error}. The reason names the check, never the token or Google's raw answer.
function verifyIdToken_(token, audience) {
  if (!/^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/.test(token) || token.length > 4096) {
    return { error: 'shape' };
  }
  let resp;
  try {
    resp = UrlFetchApp.fetch('https://oauth2.googleapis.com/tokeninfo', {
      method: 'post', payload: { id_token: token }, muteHttpExceptions: true,
    });
  } catch (err) {
    return { error: 'tokeninfo-unreachable' };
  }
  if (resp.getResponseCode() !== 200) return { error: 'rejected-by-google' };
  let c;
  try { c = JSON.parse(resp.getContentText()); } catch (err) { return { error: 'tokeninfo-not-json' }; }
  if (GOOGLE_ISSUERS.indexOf(String(c.iss)) === -1) return { error: 'issuer' };
  if (String(c.aud) !== audience) return { error: 'audience' };
  // tokeninfo answers email_verified as the STRING "true"; the boolean is accepted too, nothing else.
  if (!(c.email_verified === 'true' || c.email_verified === true)) return { error: 'email-unverified' };
  const exp = Number(c.exp);
  if (!(exp * 1000 > Date.now())) return { error: 'expired' };
  const email = String(c.email || '').trim().toLowerCase();
  if (!email) return { error: 'no-email' };
  return { email: email };
}

// The row as written: at least 12 cells, column L overwritten with the stamp. Never shortens a row.
function stampSender_(sheetRow, stamp) {
  const row = sheetRow.slice();
  while (row.length <= SENDER_COLUMN) row.push('');
  row[SENDER_COLUMN] = stamp;
  return row;
}

// A BCB field by name - the field, never a substring of another (as bcbId_ does for id=).
function bcbField_(payload, name) {
  const re = new RegExp('(?:^|\\|)' + name + '=([^|]{0,200})(?:\\||$)');
  const m = re.exec(String(payload == null ? '' : payload));
  return m ? m[1] : '';
}

// Lower-case, trimmed, and only the characters a tag is made of, so a stamp cannot carry a | or ;.
function cleanTag_(v) {
  return String(v == null ? '' : v).trim().toLowerCase().replace(/[^a-z0-9._@-]/g, '').slice(0, 80);
}

// ---- PY-02: A REQUEST STARTS THE WORKER, NO POLLING ---------------------
//
// SHIPPED OFF. Grok's audit asked for it and said "the trigger and IAM need owner GO", so it does
// nothing unless the Script Property WORKER_TRIGGER is exactly 'on'. When on: an appended AYA_REQ row
// addressed to bus-reconciler starts ONE execution of the Cloud Run job bus-requests, as the script's
// owner (ScriptApp.getOAuthToken, which needs the cloud-platform scope in appsscript.json). At most
// one start per WORKER_DEBOUNCE_S (default 45 s): a burst of requests is served by the run already
// starting, which reads every unanswered request in its window. The append never fails because the
// trigger did - the row is on the board either way, and the response says what the trigger did.

function maybeTriggerWorker_(sheetRow) {
  const props = PropertiesService.getScriptProperties();
  if (props.getProperty('WORKER_TRIGGER') !== 'on') return 'off';
  const target = String(sheetRow[3] == null ? '' : sheetRow[3]).trim().toLowerCase();
  const action = String(sheetRow[4] == null ? '' : sheetRow[4]).trim().toUpperCase();
  if (action !== 'AYA_REQ' || target !== 'bus-reconciler') return 'not-a-request';
  const cache = CacheService.getScriptCache();
  if (cache.get('worker-trigger')) return 'debounced';
  const seconds = Math.max(10, Math.min(300, Number(props.getProperty('WORKER_DEBOUNCE_S')) || 45));
  cache.put('worker-trigger', String(Date.now()), seconds);
  const job = props.getProperty('WORKER_JOB') ||
    'projects/sfdc24/locations/us-central1/jobs/bus-requests';
  if (!/^projects\/[a-z0-9-]+\/locations\/[a-z0-9-]+\/jobs\/[a-z0-9-]+$/.test(job)) return 'bad-job-name';
  try {
    const resp = UrlFetchApp.fetch('https://run.googleapis.com/v2/' + job + ':run', {
      method: 'post', contentType: 'application/json', payload: '{}', muteHttpExceptions: true,
      headers: { Authorization: 'Bearer ' + ScriptApp.getOAuthToken() },
    });
    return 'started-http-' + resp.getResponseCode();
  } catch (err) {
    return 'start-failed';
  }
}

// ---- READ -----------------------------------------------------------
//
// params: secret, title (or fileId)
//         optional, sheets only: limit, match, since, sheetName
//
// Returns the Doc's full text, or rows of the first (or named) Sheet tab.
// For instances with no Drive connector of their own.
//
// WHY THE FILTERS EXIST, ADDED 2026-09-18
//   Every read of the operational board returned the whole sheet: measured the
//   same day at 2,831 rows and 4,297,598 bytes. Agents coordinate by posting a
//   row and reading it back, so one sentence between two agents cost a POST
//   plus four megabytes plus a second four megabytes to verify the row landed.
//   Mr Salam's words: "the board is taking multiple round trips and wasting
//   tokens".
//
//   `limit` also reads a RANGE rather than the whole sheet, so the script stops
//   paying for the rows it is about to throw away - that matters more as the
//   board grows, because getDataRange() on a sheet this size is the part that
//   will eventually meet the six-minute execution limit.
//
// BACKWARDS COMPATIBLE ON PURPOSE
//   No parameters means exactly the old behaviour, byte for byte. Five clients
//   on three machines call this endpoint and none of them may break today.
//
// WHAT A FILTERED RESPONSE SAYS ABOUT ITSELF
//   It carries `total` (rows in the sheet) and `filtered` (rows returned), so a
//   caller can never read a narrow answer as an empty board. That distinction
//   has already cost this project a false data-loss escalation.

function handleRead_(params, cfg) {
  if (!params.title && !params.fileId) return jsonOut_({ ok: false, error: 'title or fileId is required.' }, 400);

  const file = resolveFile_(params, cfg.folderId);
  const mime = file.getMimeType();

  if (mime === MimeType.GOOGLE_DOCS) {
    const text = DocumentApp.openById(file.getId()).getBody().getText();
    return jsonOut_({ ok: true, fileId: file.getId(), title: file.getName(), text: text });
  } else if (mime === MimeType.GOOGLE_SHEETS) {
    const ss = SpreadsheetApp.openById(file.getId());
    const sheet = params.sheetName ? ss.getSheetByName(params.sheetName) : ss.getSheets()[0];
    if (!sheet) return jsonOut_({ ok: false, error: 'Sheet tab not found: ' + params.sheetName }, 400);

    const total = sheet.getLastRow();
    const cols = sheet.getLastColumn();
    const limit = parseInt(params.limit, 10);
    const match = String(params.match || '').toLowerCase();
    const since = String(params.since || '');

    // A CLOSED PHYSICAL RANGE: start is 1-based and INCLUSIVE, count is how many rows.
    //
    // Gemini, architect lead, 2026-10-07: "Drop time completely. Physical index range is the
    // correct architectural boundary. Comparing a closed interval [start, end] turns an
    // indeterminate time query into an exact identity and count match, eliminating timestamp
    // jitter and lexical comparison bugs." Codex had shown that no predicate over a time-windowed
    // verdict can establish zero divergence, because this sheet's ROW ORDER IS NOT ITS TIMESTAMP
    // ORDER and both other filters lean on time.
    //
    // The machinery was already here - `limit` is getRange(total - n + 1, ...), a physical tail -
    // and simply not exposed. This exposes it without moving the tail path.
    //
    // ADDITIVE: a caller that does not send start behaves exactly as before.
    const start = parseInt(params.start, 10);
    const count = parseInt(params.count, 10);
    if (start > 0) {
      if (!(count > 0)) {
        return jsonOut_({ ok: false,
                          error: 'count must be a positive integer when start is given' }, 400);
      }
      if (start > total) {
        // Past the end is not an error and not an empty board: it is an empty RANGE, and the
        // caller needs `total` back to know that is why.
        return jsonOut_({ ok: true, fileId: file.getId(), title: file.getName(), rows: [],
                          total: total, filtered: 0, start: start, count: 0 });
      }
      const n = Math.min(count, total - start + 1);
      const rangedRows = sheet.getRange(start, 1, n, cols).getValues();
      // `total` travels with every ranged read ON PURPOSE. Gemini: "The reconciler must read total
      // first, freeze end_index to that snapshot, and query only that closed slice. A floating
      // upper bound reintroduces edge leaks." The caller freezes it; this tells it what the sheet
      // held at the moment of the read. The echoed start and count are how a caller knows the
      // gateway understood the question rather than ignoring it and answering with everything.
      return jsonOut_({ ok: true, fileId: file.getId(), title: file.getName(), rows: rangedRows,
                        total: total, filtered: rangedRows.length, start: start, count: n });
    }
    const filtered = (limit > 0) || !!match || !!since;

    if (!filtered) {
      // The old path, untouched.
      return jsonOut_({ ok: true, fileId: file.getId(), title: file.getName(),
                        rows: sheet.getDataRange().getValues() });
    }

    // A tail read when a limit is given, so the rows nobody asked for are never
    // loaded. With match or since and no limit, the whole sheet is still read -
    // there is no way to find a substring without looking at it - but only the
    // matching rows travel, which is where the four megabytes went.
    let rows;
    if (limit > 0 && !match && !since) {
      const n = Math.min(limit, total);
      rows = total > 0 ? sheet.getRange(Math.max(1, total - n + 1), 1, n, cols).getValues() : [];
    } else {
      rows = sheet.getDataRange().getValues();
      if (since) {
        const sinceMs = Date.parse(since);
        // jsonOut_, not respond(): a cutoff we cannot parse must not silently return everything or
        // nothing. 400 with ok:false, the way every other error path in this file answers.
        if (isNaN(sinceMs)) {
          return jsonOut_({ ok: false, error: 'since is not a parseable timestamp' }, 400);
        }
        rows = rows.filter(function (r) {
          for (let i = 0; i < r.length; i++) {
            const cell = r[i];
            // PARSED, NOT COMPARED AS TEXT. Codex found the same defect in the Python reconciler,
            // except this one is upstream of every `since` reader on the fleet and it is DEPLOYED.
            // An ISO string compare drops a row whose stamp carries sub-second precision at the
            // cutoff second:
            //     "2026-10-07T03:32:22.588753Z" >= "2026-10-07T03:32:22Z"   is FALSE
            // because "." sorts below "Z". scripts/append.py stamps microseconds, so this silently
            // excluded rows the caller asked for - and a row no reader receives is a row no
            // reconciler can find missing.
            if (cell instanceof Date) return cell.getTime() >= sinceMs;
            if (typeof cell === 'string' && /^\d{4}-\d{2}-\d{2}T/.test(cell)) {
              const t = Date.parse(cell);
              // Unparseable means UNKNOWN, and a filter cannot return unknown - so the row is KEPT.
              // Dropping it would hide it from every reader; keeping it costs one extra row.
              return isNaN(t) ? true : t >= sinceMs;
            }
          }
          return false;   // a row with no timestamp cannot satisfy a since
        });
      }
      if (match) {
        rows = rows.filter(function (r) {
          return r.join(' ').toLowerCase().indexOf(match) !== -1;
        });
      }
      if (limit > 0 && rows.length > limit) rows = rows.slice(rows.length - limit);
    }

    return jsonOut_({ ok: true, fileId: file.getId(), title: file.getName(),
                      rows: rows, total: total, filtered: rows.length });
  }
  return jsonOut_({ ok: false, error: 'Unsupported file type for read: ' + mime }, 400);
}

// ---- HELPERS ----------------------------------------------------------

// Resolves a target strictly within FOLDER_ID — the endpoint's whole
// trust boundary is "this one Drive folder", never the caller's entire
// Drive. Accepts either an exact `title` (the folder's own addressing
// contract — errors loudly on 0 or 2+ matches, never guesses) or a
// `fileId` (verified to actually live in the folder before use).
function resolveFile_(params, folderId) {
  const folder = DriveApp.getFolderById(folderId);

  if (params.fileId) {
    const file = DriveApp.getFileById(params.fileId);
    const parents = file.getParents();
    let inFolder = false;
    while (parents.hasNext()) {
      if (parents.next().getId() === folderId) { inFolder = true; break; }
    }
    if (!inFolder) throw new Error('fileId ' + params.fileId + ' is not inside the configured folder.');
    return file;
  }

  const it = folder.getFilesByName(params.title);
  const matches = [];
  while (it.hasNext()) matches.push(it.next());
  if (matches.length === 0) throw new Error('No file titled "' + params.title + '" in the folder.');
  if (matches.length > 1) {
    throw new Error(
      'AMBIGUOUS: ' + matches.length + ' files titled "' + params.title + '". IDs: ' +
      matches.map(function (f) { return f.getId(); }).join(', ')
    );
  }
  return matches[0];
}

function nowStamp_() {
  return Utilities.formatDate(new Date(), 'America/New_York', "EEEE, MMMM d, yyyy 'at' h:mm a 'EDT'");
}

// Apps Script web apps cannot set a real HTTP transport status code —
// the connection always reports 200. The intended status is echoed as
// `_httpStatus` in the JSON body; callers should check `ok` and
// `_httpStatus`/`error`, never the transport status code.
function jsonOut_(obj, code) {
  obj._httpStatus = code || 200;
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

// ---- R-STATUS: status_write / status_setup ----------------------------------------
//
// docs/BOARD-STATUS-FRAMEWORK.md. The reconciler (cloud/status-reconciler, a Cloud Run
// job) is the only writer of columns M to R. blackboard-5e's ruling, 2026-11-14: these
// two gateway actions, not a Sheets-API service account - the gateway can enforce ON
// ITS OWN SIDE that a status write touches only M to R, which is a stronger boundary
// than a credential with edit rights on the whole sheet, and it needs no new owner
// permission (sharing the sheet with a new account). Authenticated exactly like every
// other action: the shared secret, checked once in doPost/doGet before dispatch.
//
// The column arithmetic and the update-shape guard are PURE functions (no
// SpreadsheetApp, no PropertiesService) so they can be required and tested under
// plain Node (gas-bus/test_status_write.js) without an Apps Script runtime - there is
// no existing JS test harness in this repo to plug into instead.

const STATUS_FIRST_COL = 13;   // M, 1-based
const STATUS_LAST_COL = 18;    // R, 1-based
const STATUS_COLS = 6;         // R - M + 1
const STATUS_WRITE_MAX_ROWS = 500;
const STATUS_HEADER_NAMES = ['Status', 'Expected_From', 'Expected_Response', 'Due_UTC',
                              'Closed_By', 'Status_Updated_UTC'];
const STATUS_VALUES = ['INFO', 'OPEN', 'ACKED', 'ANSWERED', 'CLOSED', 'EXPIRED', 'HELD'];
const PROTECTED_RANGE_DESCRIPTION = 'R-STATUS: columns A to L, warning only';

// One update: {row_id, values: [Status, Expected_From, Expected_Response, Due_UTC,
// Closed_By, Status_Updated_UTC]}. Refuses an empty/oversized batch, a missing
// row_id, or a `values` array that is not exactly the six M-R cells - a caller
// cannot touch any OTHER column through this action, by construction, not by trust.
function validateStatusUpdates_(updates) {
  if (!Array.isArray(updates) || updates.length === 0) {
    return { ok: false, error: 'updates must be a non-empty array' };
  }
  if (updates.length > STATUS_WRITE_MAX_ROWS) {
    return { ok: false, error: 'updates has ' + updates.length + ' rows, max ' +
                              STATUS_WRITE_MAX_ROWS + ' per call' };
  }
  for (let i = 0; i < updates.length; i++) {
    const u = updates[i];
    if (!u || typeof u.row_id !== 'string' || !u.row_id.trim()) {
      return { ok: false, error: 'updates[' + i + '] is missing a non-empty row_id' };
    }
    if (!Array.isArray(u.values) || u.values.length !== STATUS_COLS) {
      return { ok: false, error: 'updates[' + i + '] (row_id ' + u.row_id + ') needs exactly ' +
                                  STATUS_COLS + ' values (M to R), got ' +
                                  (Array.isArray(u.values) ? u.values.length : typeof u.values) };
    }
  }
  return { ok: true };
}

// The A1 range for one sheet row's M:R cells - the only column arithmetic this
// feature has, so "outside M to R" cannot happen by a typo somewhere else.
function statusRangeA1_(sheetRowNumber) {
  if (!Number.isInteger(sheetRowNumber) || sheetRowNumber < 1) {
    throw new Error('sheetRowNumber must be a positive integer, got ' + sheetRowNumber);
  }
  return 'M' + sheetRowNumber + ':R' + sheetRowNumber;
}

// 1-based column number -> its A1 letter(s). Used only for an error message
// (which existing header cell was already something else).
function columnLetter_(col) {
  let letter = '';
  while (col > 0) {
    const rem = (col - 1) % 26;
    letter = String.fromCharCode(65 + rem) + letter;
    col = Math.floor((col - 1) / 26);
  }
  return letter;
}

function handleStatusWrite_(body, cfg) {
  if (!body.title) return jsonOut_({ ok: false, error: 'title is required.' }, 400);
  const check = validateStatusUpdates_(body.updates);
  if (!check.ok) return jsonOut_({ ok: false, error: check.error }, 400);

  const lock = LockService.getScriptLock();
  const gotLock = lock.tryLock(20000);
  if (!gotLock) {
    return jsonOut_({ ok: false, error: 'Could not acquire the lock within 20s - another status write is in progress. Retry.' }, 423);
  }
  let written = 0;
  const misses = [];
  try {
    const file = resolveFile_(body, cfg.folderId);
    const ss = SpreadsheetApp.openById(file.getId());
    const sheet = body.sheetName ? ss.getSheetByName(body.sheetName) : ss.getSheets()[0];
    if (!sheet) return jsonOut_({ ok: false, error: 'Sheet tab not found: ' + body.sheetName }, 400);

    // Match by Row_ID in column A, never by sheet row number alone - the sheet
    // can gain rows between the reconciler's read and its write, and a write by
    // position alone would then land on the wrong row's M:R cells.
    const last = sheet.getLastRow();
    const rowByRowId = {};
    if (last >= 1) {
      const idColumn = sheet.getRange(1, 1, last, 1).getValues();
      for (let r = 0; r < idColumn.length; r++) {
        const v = idColumn[r][0];
        if (v) rowByRowId[String(v)] = r + 1;
      }
    }
    body.updates.forEach(function (u) {
      const sheetRow = rowByRowId[u.row_id];
      if (!sheetRow) { misses.push(u.row_id); return; }
      sheet.getRange(statusRangeA1_(sheetRow)).setValues([u.values]);
      written++;
    });
  } finally {
    lock.releaseLock();
  }
  return jsonOut_({ ok: true, written: written, misses: misses });
}

function handleStatusSetup_(body, cfg) {
  if (!body.title) return jsonOut_({ ok: false, error: 'title is required.' }, 400);
  const lock = LockService.getScriptLock();
  const gotLock = lock.tryLock(20000);
  if (!gotLock) {
    return jsonOut_({ ok: false, error: 'Could not acquire the lock within 20s. Retry.' }, 423);
  }
  const report = { headers: false, validation: false, protection: false,
                   filter_view: false, filter_view_skipped_reason: null };
  try {
    const file = resolveFile_(body, cfg.folderId);
    const ss = SpreadsheetApp.openById(file.getId());
    const sheet = body.sheetName ? ss.getSheetByName(body.sheetName) : ss.getSheets()[0];
    if (!sheet) return jsonOut_({ ok: false, error: 'Sheet tab not found: ' + body.sheetName }, 400);

    // Headers - idempotent: a blank header cell is set, a cell that already
    // matches is left alone, and a cell holding anything ELSE refuses the
    // whole call rather than overwriting a column this setup does not own.
    const headerRange = sheet.getRange(1, STATUS_FIRST_COL, 1, STATUS_COLS);
    const existing = headerRange.getValues()[0];
    const mismatchAt = existing.findIndex(function (v, i) {
      return v && v !== STATUS_HEADER_NAMES[i];
    });
    if (mismatchAt !== -1) {
      return jsonOut_({ ok: false, error: 'Column ' + columnLetter_(STATUS_FIRST_COL + mismatchAt) +
                        '1 already holds ' + JSON.stringify(existing[mismatchAt]) + ', refusing to overwrite' }, 409);
    }
    headerRange.setValues([STATUS_HEADER_NAMES]);
    report.headers = true;

    // Data validation on column M, the WHOLE column (row 2 to the sheet's last
    // row, open-ended A1 notation) - not a snapshot of today's row count.
    // Finding #17: a range fixed at setup time (2..getLastRow()) left every
    // row the bus appends afterwards - the live asks the validation and the
    // "Open asks" view exist for - with no Status validation at all.
    const statusColumnLetter = columnLetter_(STATUS_FIRST_COL);
    const rule = SpreadsheetApp.newDataValidation()
      .requireValueInList(STATUS_VALUES, true).setAllowInvalid(false).build();
    sheet.getRange(statusColumnLetter + '2:' + statusColumnLetter).setDataValidation(rule);
    report.validation = true;

    // Protected range on A:L, WARNING ONLY, the WHOLE columns for the same
    // reason - this guards against an accidental manual edit, not against
    // another writer holding the shared secret (this gateway's own action
    // dispatch is already that boundary). Idempotent: a protection with this
    // exact description is never added twice.
    const already = sheet.getProtections(SpreadsheetApp.ProtectionType.RANGE)
      .filter(function (p) { return p.getDescription() === PROTECTED_RANGE_DESCRIPTION; });
    if (already.length === 0) {
      const protectedRange = sheet.getRange('A:L');
      const protection = protectedRange.protect().setDescription(PROTECTED_RANGE_DESCRIPTION);
      protection.setWarningOnly(true);
      report.protection = true;
    } else {
      report.protection = 'already present';
    }

    // Filter view "Open asks" - the Advanced Sheets service only; this Apps
    // Script project may not have it enabled, and setup must not fail outright
    // over a feature it does not need for the columns and validation above.
    // Idempotent (finding #12): a second --live call used to add a second
    // "Open asks" view every time; now it checks for one with this exact
    // title on this sheet first.
    if (typeof Sheets !== 'undefined' && Sheets.Spreadsheets && Sheets.Spreadsheets.batchUpdate) {
      try {
        if (openAsksFilterViewExists_(file.getId(), sheet.getSheetId())) {
          report.filter_view = 'already present';
        } else {
          addOpenAsksFilterView_(file.getId(), sheet.getSheetId());
          report.filter_view = true;
        }
      } catch (err) {
        report.filter_view_skipped_reason = 'Advanced Sheets call failed: ' + String(err);
      }
    } else {
      report.filter_view_skipped_reason = 'Advanced Sheets service not enabled on this Apps Script project';
    }
  } finally {
    lock.releaseLock();
  }
  return jsonOut_({ ok: true, report: report });
}

const OPEN_ASKS_FILTER_TITLE = 'Open asks';

function openAsksFilterViewExists_(fileId, sheetId) {
  const spreadsheet = Sheets.Spreadsheets.get(fileId, { fields: 'sheets(properties.sheetId,filterViews.title)' });
  const sheet = (spreadsheet.sheets || []).filter(function (s) {
    return s.properties && s.properties.sheetId === sheetId;
  })[0];
  return !!(sheet && (sheet.filterViews || []).some(function (fv) { return fv.title === OPEN_ASKS_FILTER_TITLE; }));
}

function addOpenAsksFilterView_(fileId, sheetId) {
  const request = {
    requests: [{
      addFilterView: {
        filter: {
          title: OPEN_ASKS_FILTER_TITLE,
          range: { sheetId: sheetId, startColumnIndex: 0 },
          criteria: {
            12: { condition: { type: 'ONE_OF_LIST', values: [
              { userEnteredValue: 'OPEN' }, { userEnteredValue: 'ACKED' },
            ] } },
          },
        },
      },
    }],
  };
  Sheets.Spreadsheets.batchUpdate(request, fileId);
}

// Node can require() this file for gas-bus/test_status_write.js; Apps Script
// has no `module`, so this is a no-op there and changes nothing in production.
if (typeof module !== 'undefined' && module.exports) {
  module.exports = {
    validateStatusUpdates_, statusRangeA1_, columnLetter_, handleStatusWrite_,
    openAsksFilterViewExists_, OPEN_ASKS_FILTER_TITLE,
    STATUS_FIRST_COL, STATUS_LAST_COL, STATUS_COLS, STATUS_WRITE_MAX_ROWS,
    STATUS_HEADER_NAMES, STATUS_VALUES,
  };
}
