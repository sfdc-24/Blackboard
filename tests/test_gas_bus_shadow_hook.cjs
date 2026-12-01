/*
  gas-bus/Code.js shadow referee check on the append path.

  Default on when GOV_REFEREE_URL and GOV_CALLER_SA are set. GOV_HOOK of
  0, off, false, or no is the off switch. A referee error, a timeout, and a
  token-mint failure leave the append unchanged. context.actor is the row's
  Source_Tag. A cached ID token is not minted again.

  No network. UrlFetchApp, CacheService, and ScriptApp are stubs.

  Run: node tests/test_gas_bus_shadow_hook.cjs
*/
'use strict';

const assert = require('node:assert');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(path.join(__dirname, '..', 'gas-bus', 'Code.js'), 'utf8');

const ID_TOKEN = 'hdr.shadowtoken.sig';
const OAUTH = 'oauth-access-shadow';
const CALLER = 'caller@example.com';
const REFEREE = 'https://referee.example/hook/';
const REFEREE_BARE = 'https://referee.example/hook';

function sha256Hex(text) {
  return crypto.createHash('sha256').update(String(text), 'utf8').digest('hex');
}

function world(props, mode) {
  const rows = [];
  const fetches = [];
  const logs = [];
  const cache = {};
  const puts = [];
  let held = false;
  let oauthCalls = 0;
  let errorBodyReads = 0;
  const finder = (col) => (text) => {
    let entire = false;
    let regex = false;
    const self = {
      matchEntireCell(v) { entire = v; return self; },
      useRegularExpression(v) { regex = v; return self; },
      matchCase() { return self; },
      findNext() {
        for (let i = 0; i < rows.length; i++) {
          const cell = String(rows[i][col - 1] == null ? '' : rows[i][col - 1]);
          const hit = regex ? new RegExp(text).test(cell) : (entire ? cell === text : cell.includes(text));
          if (hit) return { getRow: () => i + 1 };
        }
        return null;
      },
    };
    return self;
  };
  const sheet = {
    getLastRow: () => rows.length,
    getRange: (r, c) => ({ createTextFinder: finder(c) }),
    appendRow: (row) => rows.push(row.slice()),
  };
  const file = { getMimeType: () => 'sheet', getId: () => 'id1', getName: () => 'Blackboard - Alpha DB' };
  const reply = (url, code, body, readBody) => ({
    getResponseCode: () => code,
    getContentText: () => {
      if (!readBody) {
        errorBodyReads += 1;
        return body;
      }
      return body;
    },
  });
  const ctx = {
    PropertiesService: { getScriptProperties: () => ({
      getProperty: (k) => (Object.prototype.hasOwnProperty.call(props, k) ? props[k] : null),
    }) },
    LockService: { getScriptLock: () => ({
      tryLock: () => { held = true; return true; },
      releaseLock: () => { held = false; },
    }) },
    CacheService: { getScriptCache: () => ({
      get: (k) => (Object.prototype.hasOwnProperty.call(cache, k) ? cache[k] : null),
      put: (k, v, ttl) => { cache[k] = v; puts.push({ key: k, ttl: ttl }); },
    }) },
    UrlFetchApp: { fetch: (url, opts) => {
      fetches.push({ url: url, opts: opts, held: held, rows: rows.length });
      if (mode === 'mint-throw' && String(url).indexOf(':generateIdToken') !== -1) {
        throw new Error('mint down');
      }
      if (mode === 'shift-throw' && String(url).indexOf('/v1/shift') !== -1) {
        throw new Error('referee down');
      }
      if (String(url).indexOf(':generateIdToken') !== -1) {
        if (mode === 'mint-500') return reply(url, 500, '{"token":"nope.nope.nope"}', false);
        return reply(url, 200, JSON.stringify({ token: ID_TOKEN }), true);
      }
      if (String(url).indexOf('/v1/shift') !== -1) {
        if (mode === 'shift-500') return reply(url, 500, JSON.stringify({ detail: ID_TOKEN }), false);
        return reply(url, 200, JSON.stringify({ verdict: 'allow' }), true);
      }
      throw new Error('unexpected fetch ' + url);
    } },
    ScriptApp: { getOAuthToken: () => { oauthCalls += 1; return OAUTH; } },
    MimeType: { GOOGLE_DOCS: 'doc', GOOGLE_SHEETS: 'sheet' },
    SpreadsheetApp: { openById: () => ({ getSheets: () => [sheet], getSheetByName: () => sheet }) },
    DocumentApp: {},
    DriveApp: {
      getFolderById: () => ({ getFilesByName: () => {
        let done = false;
        return { hasNext: () => !done, next: () => { done = true; return file; } };
      } }),
      getFileById: () => file,
    },
    ContentService: {
      MimeType: { JSON: 'json' },
      createTextOutput: (s) => ({ setMimeType: () => ({ body: JSON.parse(s) }) }),
    },
    Utilities: {
      formatDate: () => '2026-12-01 12:00:00',
      DigestAlgorithm: { SHA_256: 'SHA_256' },
      Charset: { UTF_8: 'UTF_8' },
      computeDigest: (alg, text) => {
        const buf = crypto.createHash('sha256').update(String(text), 'utf8').digest();
        return Array.from(buf).map((b) => (b > 127 ? b - 256 : b));
      },
    },
    console: { log: (line) => logs.push(String(line)) },
  };
  vm.createContext(ctx);
  vm.runInContext(SOURCE, ctx, { filename: 'gas-bus/Code.js' });
  const post = (sheetRow) => ctx.doPost({ postData: { contents: JSON.stringify(
    { secret: 's', action: 'append', title: 'Blackboard - Alpha DB', sheetRow }) } }).body;
  return { rows, fetches, logs, puts, post, oauthCalls: () => oauthCalls, errorBodyReads: () => errorBodyReads };
}

function configured(extra, mode) {
  const props = Object.assign({
    FOLDER_ID: 'f',
    BUS_SECRET: 's',
    GOV_REFEREE_URL: REFEREE,
    GOV_CALLER_SA: CALLER,
  }, extra || {});
  return world(props, mode || 'ok');
}

function row(id, tag, payload) {
  return [id, '2026-12-01T00:00:00Z', tag, 'ALL', 'APPEND', payload, 'OPEN', 'Blackboard', 'g', ''];
}

const PAYLOAD = 'BCB|v=1|id=ROW-1|phase=RESULT|from=codex|to=codex';

function quiet(w) {
  return { ok: w.rows.length === 1 && w.fetches.length === 0 && w.logs.length === 0 && w.oauthCalls() === 0 };
}

function noSecrets(w, body) {
  const blob = JSON.stringify({ body: body, rows: w.rows, logs: w.logs });
  assert.strictEqual(blob.indexOf(ID_TOKEN), -1);
  assert.strictEqual(blob.indexOf(OAUTH), -1);
  assert.strictEqual(blob.indexOf(CALLER), -1);
  assert.strictEqual(blob.indexOf('referee.example'), -1);
}

const tests = {
  'default on: a configured append mints once and posts the shift'() {
    const w = configured();
    const sheetRow = row('ROW-1', 'codex', PAYLOAD);
    const out = w.post(sheetRow);
    assert.strictEqual(out.ok, true);
    assert.strictEqual(out.sender, 'sender=unverified');
    assert.strictEqual(w.rows.length, 1);
    assert.strictEqual(JSON.stringify(w.rows[0].slice(0, 10)), JSON.stringify(sheetRow));
    assert.strictEqual(w.rows[0][11], 'sender=unverified');
    assert.strictEqual(w.fetches.length, 2);
    assert.ok(w.fetches.every((f) => f.held === false && f.rows === 1));
    const mint = w.fetches[0];
    const shift = w.fetches[1];
    assert.ok(mint.url.indexOf(':generateIdToken') !== -1);
    assert.strictEqual(mint.url, 'https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/'
      + encodeURIComponent(CALLER) + ':generateIdToken');
    assert.strictEqual(mint.opts.timeoutSeconds, 1);
    assert.strictEqual(mint.opts.muteHttpExceptions, true);
    assert.strictEqual(mint.opts.followRedirects, false);
    assert.strictEqual(mint.opts.headers.Authorization, 'Bearer ' + OAUTH);
    assert.deepStrictEqual(JSON.parse(mint.opts.payload), { audience: REFEREE_BARE, includeEmail: true });
    assert.strictEqual(shift.url, REFEREE_BARE + '/v1/shift');
    assert.strictEqual(shift.opts.timeoutSeconds, 1);
    assert.strictEqual(shift.opts.muteHttpExceptions, true);
    assert.strictEqual(shift.opts.followRedirects, false);
    assert.strictEqual(shift.opts.headers.Authorization, 'Bearer ' + ID_TOKEN);
    assert.deepStrictEqual(JSON.parse(shift.opts.payload), {
      request: {
        agent: 'board-append',
        action: 'append_board_row',
        target: 'ROW-1',
        payload_sha256: sha256Hex(PAYLOAD),
        context: { actor: 'codex' },
      },
      room: 'fleet',
      epoch: '0',
    });
    assert.deepStrictEqual(w.logs, ['shadow-check verdict=allow']);
    assert.strictEqual(w.puts.length, 1);
    assert.strictEqual(w.puts[0].ttl, 50 * 60);
    assert.strictEqual(w.oauthCalls(), 1);
    noSecrets(w, out);
  },

  'default on stays silent until both the referee and the caller are set'() {
    const bare = world({ FOLDER_ID: 'f', BUS_SECRET: 's' });
    const out = bare.post(row('ROW-1', 'codex', PAYLOAD));
    assert.strictEqual(out.ok, true);
    assert.deepStrictEqual(quiet(bare), { ok: true });
    const half = world({ FOLDER_ID: 'f', BUS_SECRET: 's', GOV_REFEREE_URL: REFEREE });
    half.post(row('ROW-2', 'codex', PAYLOAD));
    assert.deepStrictEqual(quiet(half), { ok: true });
  },

  'off switch beats a configured referee and does not change the append'() {
    const skipped = world({ FOLDER_ID: 'f', BUS_SECRET: 's' });
    const baseRow = row('ROW-1', 'codex', PAYLOAD);
    const base = skipped.post(baseRow);
    for (const value of ['0', 'off', 'false', 'no', ' OFF ', 'No']) {
      const w = configured({ GOV_HOOK: value });
      const out = w.post(row('ROW-1', 'codex', PAYLOAD));
      assert.strictEqual(JSON.stringify(out), JSON.stringify(base), value);
      assert.strictEqual(JSON.stringify(w.rows[0]), JSON.stringify(skipped.rows[0]), value);
      assert.deepStrictEqual(w.fetches, [], value);
      assert.deepStrictEqual(w.logs, [], value);
      assert.strictEqual(w.oauthCalls(), 0, value);
    }
  },

  'fail-open: a referee error or timeout does not block the append'() {
    const skipped = configured({ GOV_HOOK: 'off' });
    const base = skipped.post(row('ROW-1', 'codex', PAYLOAD));
    for (const mode of ['shift-500', 'shift-throw']) {
      const w = configured({}, mode);
      const out = w.post(row('ROW-1', 'codex', PAYLOAD));
      assert.strictEqual(JSON.stringify(out), JSON.stringify(base), mode);
      assert.strictEqual(JSON.stringify(w.rows[0]), JSON.stringify(skipped.rows[0]), mode);
      assert.strictEqual(out.ok, true, mode);
      assert.deepStrictEqual(w.logs, ['shadow-check verdict=unavailable'], mode);
      assert.ok(w.fetches.some((f) => String(f.url).indexOf('/v1/shift') !== -1), mode);
      assert.strictEqual(w.errorBodyReads(), 0, mode);
      noSecrets(w, out);
    }
  },

  'fail-open: a token-mint failure does not block and does not call the shift'() {
    const skipped = configured({ GOV_HOOK: 'off' });
    const base = skipped.post(row('ROW-1', 'codex', PAYLOAD));
    for (const mode of ['mint-500', 'mint-throw']) {
      const w = configured({}, mode);
      const out = w.post(row('ROW-1', 'codex', PAYLOAD));
      assert.strictEqual(JSON.stringify(out), JSON.stringify(base), mode);
      assert.strictEqual(JSON.stringify(w.rows[0]), JSON.stringify(skipped.rows[0]), mode);
      assert.strictEqual(out.ok, true, mode);
      assert.deepStrictEqual(w.logs, ['shadow-check verdict=unavailable'], mode);
      assert.ok(w.fetches.some((f) => String(f.url).indexOf(':generateIdToken') !== -1), mode);
      assert.ok(!w.fetches.some((f) => String(f.url).indexOf('/v1/shift') !== -1), mode);
      assert.strictEqual(w.errorBodyReads(), 0, mode);
      noSecrets(w, out);
    }
  },

  'a cleartext referee is skipped before a mint'() {
    const w = configured({ GOV_REFEREE_URL: 'http://referee.example/hook' });
    const out = w.post(row('ROW-1', 'codex', PAYLOAD));
    assert.strictEqual(out.ok, true);
    assert.strictEqual(w.rows.length, 1);
    assert.deepStrictEqual(w.fetches, []);
    assert.strictEqual(w.oauthCalls(), 0);
    assert.deepStrictEqual(w.logs, ['shadow-check verdict=skipped']);
    noSecrets(w, out);
  },

  'actor is the source tag, and a blank or overlong tag omits it'() {
    const sent = configured();
    sent.post(row('ROW-1', 'codex', PAYLOAD));
    const request = JSON.parse(sent.fetches[1].opts.payload).request;
    assert.strictEqual(request.agent, 'board-append');
    assert.deepStrictEqual(request.context, { actor: 'codex' });

    const blank = configured();
    blank.post(row('ROW-2', '   ', PAYLOAD));
    assert.deepStrictEqual(JSON.parse(blank.fetches[1].opts.payload).request.context, {});

    const long = configured();
    long.post(row('ROW-3', 'x'.repeat(129), PAYLOAD));
    assert.deepStrictEqual(JSON.parse(long.fetches[1].opts.payload).request.context, {});

    const fit = configured();
    const tag = 'x'.repeat(128);
    fit.post(row('ROW-4', tag, PAYLOAD));
    assert.deepStrictEqual(JSON.parse(fit.fetches[1].opts.payload).request.context, { actor: tag });

    const flagged = configured({ GOV_INSTANCE_TAG: 'codex' });
    flagged.post(row('ROW-5', 'codex', PAYLOAD));
    assert.deepStrictEqual(JSON.parse(flagged.fetches[1].opts.payload).request.context, {
      actor: 'codex',
      sender_tag_matches_instance: true,
    });
  },

  'a token cache hit avoids a second mint'() {
    const w = configured();
    w.post(row('ROW-1', 'codex', 'BCB|v=1|id=ROW-1|phase=RESULT|from=codex|to=codex'));
    w.post(row('ROW-2', 'codex', 'BCB|v=1|id=ROW-2|phase=RESULT|from=codex|to=codex'));
    const mints = w.fetches.filter((f) => String(f.url).indexOf(':generateIdToken') !== -1);
    const shifts = w.fetches.filter((f) => String(f.url).indexOf('/v1/shift') !== -1);
    assert.strictEqual(mints.length, 1);
    assert.strictEqual(shifts.length, 2);
    assert.strictEqual(w.oauthCalls(), 1);
    assert.strictEqual(w.puts.length, 1);
    assert.strictEqual(w.puts[0].ttl, 50 * 60);
    assert.strictEqual(shifts[0].opts.headers.Authorization, 'Bearer ' + ID_TOKEN);
    assert.strictEqual(shifts[1].opts.headers.Authorization, shifts[0].opts.headers.Authorization);
    assert.strictEqual(mints[0].opts.timeoutSeconds, 1);
    assert.strictEqual(shifts[0].opts.timeoutSeconds, 1);
    assert.strictEqual(shifts[1].opts.timeoutSeconds, 2);
    assert.strictEqual(shifts[1].opts.muteHttpExceptions, true);
    assert.deepStrictEqual(w.logs, ['shadow-check verdict=allow', 'shadow-check verdict=allow']);
    assert.strictEqual(w.rows.length, 2);
    noSecrets(w, {});
  },
};

let failed = 0;
for (const [name, fn] of Object.entries(tests)) {
  try {
    fn();
    console.log('ok   ' + name);
  } catch (err) {
    failed += 1;
    console.log('FAIL ' + name + '\n     ' + (err && err.stack ? err.stack : err));
  }
}
console.log(failed ? ('FAILED ' + failed + ' of ' + Object.keys(tests).length) : ('OK ' + Object.keys(tests).length));
process.exit(failed ? 1 : 0);
