const VALUATION_GITHUB = 'https://api.github.com/repos/biyosi77/biyosi77';
const VALUATION_TIME_ZONE = 'Asia/Seoul';
const VALUATION_WORKFLOWS = ['valuation.yml', 'valuation-recovery.yml'];
const VALUATION_TOKEN_PROPERTY = 'VALUATION_GITHUB_TOKEN';
const VALUATION_ATTEMPT_PROPERTY = 'VALUATION_LAST_DISPATCH_DATE';
const VALUATION_RETRYABLE_STATUSES = [429, 500, 502, 503, 504];

function clearValuationDispatchLock() {
  PropertiesService.getScriptProperties().deleteProperty(VALUATION_ATTEMPT_PROPERTY);
  console.info('Cleared ' + VALUATION_ATTEMPT_PROPERTY + '.');
}

function installValuationTrigger() {
  checkValuationConnection();
  const hasTrigger = ScriptApp.getProjectTriggers().some(
    (trigger) => trigger.getHandlerFunction() === 'dispatchValuationClose');
  if (!hasTrigger) {
    ScriptApp.newTrigger('dispatchValuationClose').timeBased().everyMinutes(5).create();
  }
}

function checkValuationConnection() {
  const token = valuationToken_(PropertiesService.getScriptProperties());
  const response = valuationRequest_(token, '/actions/workflows/valuation.yml');
  if (response.getResponseCode() !== 200) {
    throw new Error('GitHub workflow read failed: HTTP ' + response.getResponseCode());
  }
  const workflow = JSON.parse(response.getContentText());
  if (workflow.state !== 'active') throw new Error('GitHub valuation workflow is not active');
  console.info('GitHub valuation workflow is active.');
}

function dispatchValuationClose() {
  const [day, weekday, clock] = Utilities.formatDate(
    new Date(), VALUATION_TIME_ZONE, 'yyyy-MM-dd u HHmm').split(' ');
  if (Number(weekday) > 5 || clock < '2000' || clock >= '2030') return 'outside_window';

  const lock = LockService.getScriptLock();
  if (!lock.tryLock(5000)) return 'already_checking';
  try {
    const properties = PropertiesService.getScriptProperties();
    if (properties.getProperty(VALUATION_ATTEMPT_PROPERTY) === day) return 'already_requested';
    const token = valuationToken_(properties);
    if (valuationHasLedgerRecord_(token, day)) return 'ledger_record_exists';
    if (VALUATION_WORKFLOWS.some((workflow) => valuationIsActive_(token, workflow, day))) {
      return 'workflow_running';
    }

    // Record the attempt before POST so a lost response never causes a second dispatch.
    properties.setProperty(VALUATION_ATTEMPT_PROPERTY, day);
    const response = valuationRequest_(token, '/actions/workflows/valuation.yml/dispatches', {
      ref: 'main',
      inputs: {
        trade_date: day, slot: 'close', dry_run: 'false', test_send: 'false',
        resend: 'false', dispatch_source: 'apps_script',
      },
    });
    const code = response.getResponseCode();
    if (code !== 200 && code !== 204) {
      if (VALUATION_RETRYABLE_STATUSES.includes(code)) {
        properties.deleteProperty(VALUATION_ATTEMPT_PROPERTY);
      }
      throw new Error('GitHub valuation dispatch failed: HTTP ' + code);
    }
    console.info('GitHub valuation dispatch accepted for ' + day);
    return 'requested';
  } finally {
    lock.releaseLock();
  }
}

function valuationHasLedgerRecord_(token, day) {
  const key = day.replace(/-/g, '') + '_close';
  const response = valuationRequest_(
    token, '/contents/valuation-sends/' + key + '.json?ref=valuation-delivery-ledger');
  const code = response.getResponseCode();
  if (code === 200) return true;
  if (code === 404) return false;
  throw new Error('GitHub valuation ledger check failed: HTTP ' + code);
}

function valuationIsActive_(token, workflow, day) {
  const kstMidnight = new Date(day + 'T00:00:00+09:00').toISOString().slice(0, 19) + 'Z';
  const created = encodeURIComponent('>=' + kstMidnight);
  const basePath = '/actions/workflows/' + workflow + '/runs?branch=main&per_page=100&created=' + created;
  let seen = 0;
  for (let page = 1; page <= 3; page++) {
    const path = page === 1 ? basePath : basePath + '&page=' + page;
    const response = valuationRequest_(token, path);
    if (response.getResponseCode() !== 200) {
      throw new Error('GitHub valuation run check failed: HTTP ' + response.getResponseCode());
    }
    const body = JSON.parse(response.getContentText());
    if (!Array.isArray(body.workflow_runs)) {
      throw new Error('GitHub valuation run list was incomplete');
    }
    if (body.workflow_runs.some((run) => run.status !== 'completed')) return true;
    seen += body.workflow_runs.length;
    if (body.workflow_runs.length === 0 || seen >= body.total_count) return false;
  }
  throw new Error('GitHub valuation run list was incomplete');
}

function valuationToken_(properties) {
  const token = properties.getProperty(VALUATION_TOKEN_PROPERTY);
  if (!token || !token.trim()) throw new Error('Set the VALUATION_GITHUB_TOKEN script property');
  return token.trim();
}

function valuationRequest_(token, path, payload) {
  const options = {
    method: payload ? 'post' : 'get',
    headers: {
      Accept: 'application/vnd.github+json',
      Authorization: 'Bearer ' + token,
      'X-GitHub-Api-Version': '2026-03-10',
    },
    muteHttpExceptions: true,
    followRedirects: false,
  };
  if (payload) {
    options.contentType = 'application/json';
    options.payload = JSON.stringify(payload);
  }
  try {
    return UrlFetchApp.fetch(VALUATION_GITHUB + path, options);
  } catch (_) {
    throw new Error('GitHub valuation API response unavailable');
  }
}
