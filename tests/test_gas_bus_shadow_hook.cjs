/*
  gas-bus/Code.js shadow referee check on the append path.

  The append enqueues {id, tag, sha} and does not call the network. A drain
  sends the batch in shadow mode. Default on when GOV_REFEREE_URL and
  GOV_CALLER_SA are set. GOV_HOOK of 0, off, false, or no is the off switch.
  A referee error and a token-mint failure drop the record. context.actor is
  the row's Source_Tag. A cached ID token is not minted again.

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
const DESIGN = fs.readFileSync(path.join(__dirname, '..', 'docs', 'gateway-board-hook-design.md'), 'utf8');
const MANIFEST = fs.readFileSync(path.join(__dirname, '..', 'gas-bus', 'appsscript.json'), 'utf8');

const ID_TOKEN = 'hdr.shadowtoken.sig';
const OAUTH = 'oauth-access-shadow';
const CALLER = 'caller@example.com';
const REFEREE = 'https://referee.example/hook/';
const REFEREE_BARE = 'https://referee.example/hook';
const GROK_URL = 'https://grok.example/hook';

function sha256Hex(text) {
  return crypto.createHash('sha256').update(String(text), 'utf8').digest('hex');
}

function world(props, mode) {
  const rows = [];
  const fetches = [];
  const logs = [];
  const cache = {};
  const puts = [];
  const removes = [];
  const triggers = [];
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
      put: (k, v, ttl) => { cache[k] = v; puts.push({ key: k, value: v, ttl: ttl, held: held }); },
      remove: (k) => { delete cache[k]; removes.push({ key: k, held: held }); },
    }) },
    UrlFetchApp: { fetch: (url, opts) => {
      fetches.push({ url: url, opts: opts, held: held, rows: rows.length });
      if (String(url).indexOf(GROK_URL) === 0) return reply(url, 200, '{}', true);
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
    ScriptApp: {
      getOAuthToken: () => { oauthCalls += 1; return OAUTH; },
      getProjectTriggers: () => triggers.map((t) => ({ getHandlerFunction: () => t.handler })),
      newTrigger: (handler) => ({
        timeBased: () => ({
          everyMinutes: (minutes) => ({
            create: () => { triggers.push({ handler: handler, minutes: minutes }); },
          }),
        }),
      }),
    },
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
  return {
    rows, fetches, logs, puts, removes, props, post,
    oauthCalls: () => oauthCalls,
    errorBodyReads: () => errorBodyReads,
    drain: () => ctx.drainShadowQueue(),
    install: () => ctx.installShadowDrainTrigger(),
    cache: () => Object.assign({}, cache),
    triggers: () => triggers.map((t) => Object.assign({}, t)),
  };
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

function payloadFor(id, tag) {
  return 'BCB|v=1|id=' + id + '|phase=RESULT|from=' + tag + '|to=codex';
}

const PAYLOAD = payloadFor('ROW-1', 'codex');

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

function shifts(w) {
  return w.fetches.filter((f) => String(f.url).indexOf('/v1/shift') !== -1);
}

function mints(w) {
  return w.fetches.filter((f) => String(f.url).indexOf(':generateIdToken') !== -1);
}

function assertNoTimeout(opts) {
  assert.strictEqual(opts.muteHttpExceptions, true);
  assert.strictEqual(opts.followRedirects, false);
  assert.strictEqual(Object.prototype.hasOwnProperty.call(opts, 'timeoutSeconds'), false);
}

function between(source, start, end) {
  const at = source.indexOf(start);
  const to = source.indexOf(end);
  assert.ok(at !== -1 && to > at, start);
  return source.slice(at, to);
}

const tests = {
  'the source does not pass a fetch deadline or an instance tag'() {
    assert.strictEqual(SOURCE.includes('timeoutSeconds'), false);
    assert.strictEqual(SOURCE.includes('GOV_INSTANCE_TAG'), false);
    assert.strictEqual(SOURCE.includes('sender_tag_matches_instance'), false);
    assert.strictEqual(SOURCE.includes('shadowCheckAppend_'), false);
    assert.strictEqual(SOURCE.includes(".replace(/^https:"), false);
    assert.strictEqual(SOURCE.includes(".replace(/^http:"), false);
    assert.strictEqual(DESIGN.includes('timeoutSeconds'), false);
    assert.strictEqual(DESIGN.includes('wall-clock cap'), false);
    assert.ok(DESIGN.includes('At go-live, `GOV_HOOK=0` must be set for `append.py`.'));
    assert.ok(DESIGN.includes('The gateway does not read `GOV_INSTANCE_TAG`.'));
    assert.ok(DESIGN.includes('installShadowDrainTrigger'));
    assert.strictEqual(SOURCE.split('installShadowDrainTrigger').length, 2);
    const appendFn = between(SOURCE, 'function handleAppend_', '// ---- W1');
    assert.ok(appendFn.includes('shadowEnqueue_'));
    assert.strictEqual(appendFn.includes('drainShadowQueue'), false);
    assert.strictEqual(appendFn.includes('UrlFetchApp'), false);
    assert.strictEqual(appendFn.includes('getOAuthToken'), false);
    const enqueueFn = between(SOURCE, 'function shadowEnqueue_', 'function shadowTakeBatch_');
    assert.strictEqual(enqueueFn.includes('UrlFetchApp'), false);
    assert.strictEqual(enqueueFn.includes('getOAuthToken'), false);
    assert.ok(MANIFEST.includes('https://www.googleapis.com/auth/script.scriptapp'));
  },

  'default on: a post only enqueues, and the drain mints once and posts the shift'() {
    const w = configured();
    const sheetRow = row('ROW-1', 'codex', PAYLOAD);
    const out = w.post(sheetRow);
    assert.strictEqual(out.ok, true);
    assert.strictEqual(out.sender, 'sender=unverified');
    assert.strictEqual(w.rows.length, 1);
    assert.strictEqual(JSON.stringify(w.rows[0].slice(0, 10)), JSON.stringify(sheetRow));
    assert.strictEqual(w.rows[0][11], 'sender=unverified');
    assert.deepStrictEqual(w.fetches, []);
    assert.strictEqual(w.oauthCalls(), 0);
    assert.deepStrictEqual(w.logs, []);
    assert.deepStrictEqual(JSON.parse(w.cache()['shadow-queue']), [
      { id: 'ROW-1', tag: 'codex', sha: sha256Hex(PAYLOAD) },
    ]);
    const queued = w.puts.filter((p) => p.key === 'shadow-queue');
    assert.strictEqual(queued.length, 1);
    assert.strictEqual(queued[0].ttl, 21600);
    assert.strictEqual(queued[0].held, true);
    w.drain();
    assert.strictEqual(w.fetches.length, 2);
    assert.ok(w.fetches.every((f) => f.held === false && f.rows === 1));
    assert.ok(w.removes.some((r) => r.key === 'shadow-queue' && r.held === true));
    const mint = mints(w)[0];
    const shift = shifts(w)[0];
    assert.strictEqual(mint.url, 'https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/'
      + encodeURIComponent(CALLER) + ':generateIdToken');
    assertNoTimeout(mint.opts);
    assert.strictEqual(mint.opts.headers.Authorization, 'Bearer ' + OAUTH);
    assert.deepStrictEqual(JSON.parse(mint.opts.payload), { audience: REFEREE_BARE, includeEmail: true });
    assert.strictEqual(shift.url, REFEREE_BARE + '/v1/shift');
    assertNoTimeout(shift.opts);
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
    assert.deepStrictEqual(w.logs, ['allow']);
    const tokenPuts = w.puts.filter((p) => p.ttl === 50 * 60);
    assert.strictEqual(tokenPuts.length, 1);
    assert.strictEqual(tokenPuts[0].held, false);
    assert.strictEqual(w.oauthCalls(), 1);
    assert.strictEqual(w.cache()['shadow-queue'], undefined);
    noSecrets(w, out);
  },

  'the grok ring is not behind the referee'() {
    const w = configured({ GROK_WEBHOOK_URL: GROK_URL, GROK_WEBHOOK_KEY: 'ring-key' });
    const ask = 'BCB|v=1|id=ROW-1|phase=ASK|from=codex|to=grok';
    const out = w.post(row('ROW-1', 'codex', ask));
    assert.strictEqual(out.ok, true);
    assert.strictEqual(w.fetches.length, 1);
    assert.strictEqual(w.fetches[0].url, GROK_URL);
    assert.strictEqual(w.fetches[0].held, false);
    assert.strictEqual(w.oauthCalls(), 0);
    assert.strictEqual(JSON.parse(w.cache()['shadow-queue'])[0].tag, 'codex');
    w.drain();
    assert.strictEqual(mints(w).length, 1);
    assert.strictEqual(shifts(w).length, 1);
    assert.strictEqual(w.fetches[0].url, GROK_URL);
    assert.ok(w.fetches.slice(1).every((f) => f.held === false));
    noSecrets(w, out);
  },

  'default on stays silent until both the referee and the caller are set'() {
    const bare = world({ FOLDER_ID: 'f', BUS_SECRET: 's' });
    const out = bare.post(row('ROW-1', 'codex', PAYLOAD));
    assert.strictEqual(out.ok, true);
    assert.deepStrictEqual(quiet(bare), { ok: true });
    assert.strictEqual(bare.cache()['shadow-queue'], undefined);
    bare.drain();
    assert.deepStrictEqual(quiet(bare), { ok: true });
    const half = world({ FOLDER_ID: 'f', BUS_SECRET: 's', GOV_REFEREE_URL: REFEREE });
    half.post(row('ROW-2', 'codex', payloadFor('ROW-2', 'codex')));
    assert.strictEqual(half.cache()['shadow-queue'], undefined);
    assert.deepStrictEqual(half.fetches, []);
    assert.deepStrictEqual(half.logs, []);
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
      assert.strictEqual(w.cache()['shadow-queue'], undefined, value);
      w.drain();
      assert.deepStrictEqual(w.fetches, [], value);
      assert.deepStrictEqual(w.logs, [], value);
    }
  },

  'turning the hook off drops a queued record without sending'() {
    const w = configured();
    w.post(row('ROW-1', 'codex', PAYLOAD));
    assert.ok(w.cache()['shadow-queue']);
    w.props.GOV_HOOK = 'off';
    w.drain();
    assert.deepStrictEqual(w.fetches, []);
    assert.deepStrictEqual(w.logs, []);
    assert.strictEqual(w.oauthCalls(), 0);
    assert.strictEqual(w.cache()['shadow-queue'], undefined);
  },

  'fail-open: a referee error does not block the append and is not retried'() {
    const skipped = configured({ GOV_HOOK: 'off' });
    const base = skipped.post(row('ROW-1', 'codex', PAYLOAD));
    for (const mode of ['shift-500', 'shift-throw']) {
      const w = configured({}, mode);
      const out = w.post(row('ROW-1', 'codex', PAYLOAD));
      assert.strictEqual(JSON.stringify(out), JSON.stringify(base), mode);
      assert.strictEqual(JSON.stringify(w.rows[0]), JSON.stringify(skipped.rows[0]), mode);
      assert.strictEqual(out.ok, true, mode);
      assert.deepStrictEqual(w.fetches, [], mode);
      w.drain();
      assert.deepStrictEqual(w.logs, ['unavailable'], mode);
      assert.ok(w.fetches.some((f) => String(f.url).indexOf('/v1/shift') !== -1), mode);
      assert.strictEqual(w.errorBodyReads(), 0, mode);
      assert.strictEqual(w.cache()['shadow-queue'], undefined, mode);
      const sent = w.fetches.length;
      w.drain();
      assert.strictEqual(w.fetches.length, sent, mode);
      assert.deepStrictEqual(w.logs, ['unavailable'], mode);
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
      assert.deepStrictEqual(w.fetches, [], mode);
      w.drain();
      assert.deepStrictEqual(w.logs, ['unavailable'], mode);
      assert.ok(w.fetches.some((f) => String(f.url).indexOf(':generateIdToken') !== -1), mode);
      assert.ok(!w.fetches.some((f) => String(f.url).indexOf('/v1/shift') !== -1), mode);
      assert.strictEqual(w.errorBodyReads(), 0, mode);
      assert.strictEqual(w.cache()['shadow-queue'], undefined, mode);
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
    assert.deepStrictEqual(w.logs, ['skipped']);
    assert.strictEqual(w.cache()['shadow-queue'], undefined);
    w.drain();
    assert.deepStrictEqual(w.fetches, []);
    assert.deepStrictEqual(w.logs, ['skipped']);
    noSecrets(w, out);
  },

  'actor is the source tag, and a blank or overlong tag omits it'() {
    const sent = configured();
    sent.post(row('ROW-1', 'codex', PAYLOAD));
    sent.drain();
    const request = JSON.parse(shifts(sent)[0].opts.payload).request;
    assert.strictEqual(request.agent, 'board-append');
    assert.deepStrictEqual(request.context, { actor: 'codex' });

    const blank = configured();
    blank.post(row('ROW-2', '   ', payloadFor('ROW-2', 'codex')));
    blank.drain();
    assert.deepStrictEqual(JSON.parse(shifts(blank)[0].opts.payload).request.context, {});

    const long = configured();
    long.post(row('ROW-3', 'x'.repeat(129), payloadFor('ROW-3', 'codex')));
    long.drain();
    assert.deepStrictEqual(JSON.parse(shifts(long)[0].opts.payload).request.context, {});

    const fit = configured();
    const tag = 'x'.repeat(128);
    fit.post(row('ROW-4', tag, payloadFor('ROW-4', 'codex')));
    fit.drain();
    assert.deepStrictEqual(JSON.parse(shifts(fit)[0].opts.payload).request.context, { actor: tag });

    const flagged = configured({ GOV_INSTANCE_TAG: 'codex' });
    flagged.post(row('ROW-5', 'codex', payloadFor('ROW-5', 'codex')));
    flagged.drain();
    assert.deepStrictEqual(JSON.parse(shifts(flagged)[0].opts.payload).request.context, { actor: 'codex' });
  },

  'a duplicate row is not queued again'() {
    const w = configured();
    w.post(row('ROW-1', 'codex', PAYLOAD));
    const dup = w.post(row('ROW-1', 'codex', PAYLOAD));
    assert.strictEqual(dup.ok, false);
    assert.strictEqual(dup.error, 'DUPLICATE');
    assert.strictEqual(JSON.parse(w.cache()['shadow-queue']).length, 1);
    assert.deepStrictEqual(w.fetches, []);
  },

  'a drain sends a bounded batch and leaves the rest'() {
    const w = configured();
    for (let n = 1; n <= 9; n++) {
      const id = 'ROW-' + n;
      w.post(row(id, 'codex', payloadFor(id, 'codex')));
    }
    assert.strictEqual(JSON.parse(w.cache()['shadow-queue']).length, 9);
    assert.deepStrictEqual(w.fetches, []);
    w.drain();
    assert.strictEqual(shifts(w).length, 8);
    assert.strictEqual(mints(w).length, 1);
    assert.strictEqual(JSON.parse(w.cache()['shadow-queue']).length, 1);
    w.drain();
    assert.strictEqual(shifts(w).length, 9);
    assert.strictEqual(mints(w).length, 1);
    assert.strictEqual(w.oauthCalls(), 1);
    assert.strictEqual(w.cache()['shadow-queue'], undefined);
    assert.ok(shifts(w).every((f) => !Object.prototype.hasOwnProperty.call(f.opts, 'timeoutSeconds')));
  },

  'a full queue drops the new record and still keeps the row'() {
    const w = configured();
    for (let n = 1; n <= 41; n++) {
      const id = 'ROW-' + n;
      const out = w.post(row(id, 'codex', payloadFor(id, 'codex')));
      assert.strictEqual(out.ok, true, id);
    }
    assert.strictEqual(w.rows.length, 41);
    assert.strictEqual(JSON.parse(w.cache()['shadow-queue']).length, 40);
    assert.deepStrictEqual(w.logs, ['unavailable']);
    assert.deepStrictEqual(w.fetches, []);
    assert.strictEqual(w.oauthCalls(), 0);
  },

  'a token cache hit avoids a second mint'() {
    const w = configured();
    w.post(row('ROW-1', 'codex', payloadFor('ROW-1', 'codex')));
    w.post(row('ROW-2', 'codex', payloadFor('ROW-2', 'codex')));
    w.drain();
    w.post(row('ROW-3', 'codex', payloadFor('ROW-3', 'codex')));
    w.drain();
    assert.strictEqual(mints(w).length, 1);
    assert.strictEqual(shifts(w).length, 3);
    assert.strictEqual(w.oauthCalls(), 1);
    const tokenPuts = w.puts.filter((p) => p.ttl === 50 * 60);
    assert.strictEqual(tokenPuts.length, 1);
    assert.strictEqual(shifts(w)[2].opts.headers.Authorization, shifts(w)[0].opts.headers.Authorization);
    assert.deepStrictEqual(w.logs, ['allow', 'allow', 'allow']);
    assert.strictEqual(w.rows.length, 3);
    noSecrets(w, {});
  },

  'install creates one one-minute trigger and a post does not'() {
    const w = configured();
    w.post(row('ROW-1', 'codex', PAYLOAD));
    assert.deepStrictEqual(w.triggers(), []);
    w.install();
    assert.deepStrictEqual(w.triggers(), [{ handler: 'drainShadowQueue', minutes: 1 }]);
    w.install();
    assert.strictEqual(w.triggers().length, 1);
    assert.deepStrictEqual(w.fetches, []);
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
