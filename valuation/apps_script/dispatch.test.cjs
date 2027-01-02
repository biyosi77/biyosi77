const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, 'Code.gs'), 'utf8');

function environment({ timestamp = '2026-12-11 5 2000', ledger = 404, overseasLedger = 404,
  mainRuns = [], recoveryRuns = [], overseasRuns = [], dispatch = 200, token = 'test-token' } = {}) {
  const values = new Map([['VALUATION_GITHUB_TOKEN', token]]);
  const calls = [];
  const triggers = [];
  let dispatchIndex = 0;
  const response = (code, content) => ({
    getResponseCode: () => code,
    getContentText: () => JSON.stringify(content),
  });
  const context = vm.createContext({
    console: { info() {} },
    Utilities: { formatDate: (_, zone) => {
      assert.equal(zone, 'Asia/Seoul');
      return timestamp;
    } },
    PropertiesService: { getScriptProperties: () => ({
      getProperty: (key) => values.get(key),
      setProperty: (key, value) => values.set(key, value),
      deleteProperty: (key) => values.delete(key),
    }) },
    LockService: { getScriptLock: () => ({ tryLock: () => true, releaseLock() {} }) },
    ScriptApp: {
      getProjectTriggers: () => triggers,
      newTrigger: (handler) => ({ timeBased: () => ({
        everyMinutes: (minutes) => ({
          create: () => triggers.push({ getHandlerFunction: () => handler, minutes }),
        }),
      }) }),
    },
    UrlFetchApp: { fetch: (url, options) => {
      calls.push({ url, options });
      if (url.includes('/contents/valuation-sends/overseas_')) return response(overseasLedger);
      if (url.includes('/contents/')) return response(ledger);
      if (url.endsWith('/valuation.yml') || url.endsWith('/overseas-valuation.yml')) {
        return response(200, { state: 'active' });
      }
      if (url.endsWith('/dispatches')) {
        const next = Array.isArray(dispatch)
          ? dispatch[Math.min(dispatchIndex++, dispatch.length - 1)]
          : dispatch;
        if (next === 'lost') throw new Error('simulated lost response');
        return response(next);
      }
      assert.match(url, /\/runs\?branch=main&per_page=100&created=/);
      const expectedCreated = new Date(timestamp.split(' ')[0] + 'T00:00:00+09:00').toISOString().slice(0, 19) + 'Z';
      assert.equal(decodeURIComponent(url.split('created=')[1]), '>=' + expectedCreated);
      const runs = url.includes('overseas-valuation.yml')
        ? overseasRuns
        : url.includes('valuation-recovery.yml') ? recoveryRuns : mainRuns;
      return response(200, { workflow_runs: runs, total_count: runs.length });
    } },
  });
  vm.runInContext(source, context);
  return {
    calls,
    triggers,
    run: context.dispatchValuationClose,
    install: context.installValuationTrigger,
    clearLock: context.clearValuationDispatchLock,
    runOverseas: context.dispatchOverseasValuation,
    installOverseas: context.installOverseasTrigger,
    installAll: context.installAllValuationTriggers,
    clearOverseasLock: context.clearOverseasDispatchLock,
  };
}

test('weekends and times outside the dispatch window make no GitHub requests', () => {
  for (const timestamp of ['2026-12-11 5 1959', '2026-12-11 5 2030', '2026-12-12 6 0805', '2026-12-12 6 2005']) {
    const env = environment({ timestamp });
    assert.equal(env.run(), 'outside_window');
    assert.equal(env.calls.length, 0);
  }
});

test('any existing delivery claim stops before looking for runs', () => {
  const env = environment({ ledger: 200 });
  assert.equal(env.run(), 'ledger_record_exists');
  assert.equal(env.calls.length, 1);
  assert.match(env.calls[0].url, /20261211_close\.json\?ref=valuation-delivery-ledger$/);
});

test('a queued main run or running recovery suppresses dispatch', () => {
  for (const opts of [{ mainRuns: [{ status: 'queued' }] }, { recoveryRuns: [{ status: 'in_progress' }] }]) {
    const env = environment(opts);
    assert.equal(env.run(), 'workflow_running');
    assert.ok(env.calls.every(({ options }) => options.method === 'get'));
  }
});

for (const dispatch of [200, 204]) {
  test('dispatches the exact KST date in production mode only once (HTTP ' + dispatch + ')', () => {
    const env = environment({ dispatch, mainRuns: [{ status: 'completed', conclusion: 'failure' }] });
    assert.equal(env.run(), 'requested');
    assert.equal(env.run(), 'already_requested');
    assert.equal(env.calls.length, 4);
    assert.deepEqual(JSON.parse(env.calls[3].options.payload), {
      ref: 'main',
      inputs: {
        trade_date: '2026-12-11', slot: 'close', dry_run: 'false', test_send: 'false',
        resend: 'false', dispatch_source: 'apps_script',
      },
    });
  });
}

test('a ledger API error prevents dispatch and leaves no dispatch attempt', () => {
  const env = environment({ ledger: 503 });
  assert.throws(env.run, /ledger check failed: HTTP 503/);
  assert.throws(env.run, /ledger check failed: HTTP 503/);
  assert.ok(env.calls.every(({ options }) => options.method === 'get'));
});

test('a lost POST response never causes another POST', () => {
  const env = environment({ dispatch: 'lost' });
  assert.throws(env.run, /response unavailable/);
  assert.equal(env.run(), 'already_requested');
  assert.equal(env.calls.filter(({ options }) => options.method === 'post').length, 1);
});

test('install registers a single timer after checking the workflow connection', () => {
  const env = environment();
  env.install();
  env.install();
  assert.equal(env.triggers.length, 1);
  assert.equal(env.triggers[0].minutes, 5);
  assert.throws(environment({ token: '' }).install, /VALUATION_GITHUB_TOKEN/);
});

test('a retryable HTTP 503 dispatch error clears the attempt lock for the next trigger', () => {
  const env = environment({ dispatch: [503, 204] });
  assert.throws(env.run, /dispatch failed: HTTP 503/);
  assert.equal(env.run(), 'requested');
  assert.equal(env.run(), 'already_requested');
  assert.equal(env.calls.filter(({ options }) => options.method === 'post').length, 2);
});

test('a non-retryable HTTP 422 dispatch error keeps the attempt lock', () => {
  const env = environment({ dispatch: 422 });
  assert.throws(env.run, /dispatch failed: HTTP 422/);
  assert.equal(env.run(), 'already_requested');
  assert.equal(env.calls.filter(({ options }) => options.method === 'post').length, 1);
});

test('clearValuationDispatchLock resets the daily dispatch lock', () => {
  const env = environment({ dispatch: 204 });
  assert.equal(env.run(), 'requested');
  assert.equal(env.run(), 'already_requested');
  env.clearLock();
  assert.equal(env.run(), 'requested');
});

test('overseas dispatch checks overseas ledger, suppresses active runs, and dispatches apps_script', () => {
  for (const timestamp of [
    '2026-12-11 5 1959',
    '2026-12-11 5 2000',
    '2026-12-11 5 2004',
    '2026-12-11 5 2035',
    '2026-12-12 6 0759',
    '2026-12-12 6 0830',
    '2026-12-12 6 2005',
    '2026-12-13 7 0805',
  ]) {
    const out = environment({ timestamp });
    assert.equal(out.runOverseas(), 'outside_window');
    assert.equal(out.calls.length, 0);
  }
  const lateEnv = environment({ timestamp: '2026-12-11 5 2034', dispatch: 204 });
  assert.equal(lateEnv.runOverseas(), 'requested');

  const satEnv = environment({ timestamp: '2026-12-12 6 0805', dispatch: 204 });
  assert.equal(satEnv.runOverseas(), 'requested');
  assert.deepEqual(JSON.parse(satEnv.calls[2].options.payload), {
    ref: 'main',
    inputs: {
      kis_preview: 'off', report_date: '2026-12-12', dry_run: 'false',
      test_send: 'false', resend: 'false', dispatch_source: 'apps_script',
    },
  });
  const sent = environment({ timestamp: '2026-12-11 5 2005', overseasLedger: 200 });
  assert.equal(sent.runOverseas(), 'ledger_record_exists');
  assert.match(sent.calls[0].url, /overseas_20261211\.json\?ref=valuation-delivery-ledger$/);

  const running = environment({ timestamp: '2026-12-11 5 2005', overseasRuns: [{ status: 'in_progress' }] });
  assert.equal(running.runOverseas(), 'workflow_running');

  const env = environment({ timestamp: '2026-12-11 5 2005', dispatch: 204 });
  assert.equal(env.runOverseas(), 'requested');
  assert.equal(env.runOverseas(), 'already_requested');
  assert.match(env.calls[2].url, /\/actions\/workflows\/overseas-valuation\.yml\/dispatches$/);
  assert.deepEqual(JSON.parse(env.calls[2].options.payload), {
    ref: 'main',
    inputs: {
      kis_preview: 'off', report_date: '2026-12-11', dry_run: 'false',
      test_send: 'false', resend: 'false', dispatch_source: 'apps_script',
    },
  });
});

test('overseas lock rollback, non-retryable retention, and trigger installation work independently', () => {
  const retryEnv = environment({ timestamp: '2026-12-11 5 2005', dispatch: [503, 204] });
  assert.throws(retryEnv.runOverseas, /dispatch failed: HTTP 503/);
  assert.equal(retryEnv.runOverseas(), 'requested');

  const failEnv = environment({ timestamp: '2026-12-11 5 2005', dispatch: 422 });
  assert.throws(failEnv.runOverseas, /dispatch failed: HTTP 422/);
  assert.equal(failEnv.runOverseas(), 'already_requested');
  failEnv.clearOverseasLock();
  assert.equal(failEnv.runOverseas(), 'requested');

  const env = environment();
  env.installAll();
  env.installOverseas();
  assert.equal(env.triggers.length, 2);
  assert.deepEqual(
    env.triggers.map((t) => t.getHandlerFunction()),
    ['dispatchValuationClose', 'dispatchOverseasValuation'],
  );
});
