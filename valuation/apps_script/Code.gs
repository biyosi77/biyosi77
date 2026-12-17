const VALUATION_GITHUB = 'https://api.github.com/repos/biyosi77/biyosi77';
const VALUATION_TIME_ZONE = 'Asia/Seoul';
const VALUATION_WORKFLOWS = ['valuation.yml', 'valuation-recovery.yml'];
const VALUATION_TOKEN_PROPERTY = 'VALUATION_GITHUB_TOKEN';
const VALUATION_ATTEMPT_PROPERTY = 'VALUATION_LAST_DISPATCH_DATE';
const OVERSEAS_WORKFLOW = 'overseas-valuation.yml';
const OVERSEAS_ATTEMPT_PROPERTY = 'OVERSEAS_LAST_DISPATCH_DATE';
const VALUATION_RETRYABLE_STATUSES = [429, 500, 502, 503, 504];

function clearValuationDispatchLock() {
  PropertiesService.getScriptProperties().deleteProperty(VALUATION_ATTEMPT_PROPERTY);
  console.info('Cleared ' + VALUATION_ATTEMPT_PROPERTY + '.');
}

function clearOverseasDispatchLock() {
  PropertiesService.getScriptProperties().deleteProperty(OVERSEAS_ATTEMPT_PROPERTY);
  console.info('Cleared ' + OVERSEAS_ATTEMPT_PROPERTY + '.');
}

function installValuationTrigger() {
  checkValuationConnection();
  installTriggerIfMissing_('dispatchValuationClose');
}

function installOverseasTrigger() {
  checkOverseasConnection();
  installTriggerIfMissing_('dispatchOverseasValuation');
}

function installAllValuationTriggers() {
  installValuationTrigger();
  installOverseasTrigger();
}

function installTriggerIfMissing_(handlerName) {
  const hasTrigger = ScriptApp.getProjectTriggers().some(
    (trigger) => trigger.getHandlerFunction() === handlerName);
  if (!hasTrigger) {
    ScriptApp.newTrigger(handlerName).timeBased().everyMinutes(5).create();
  }
}

function checkValuationConnection() {
  return checkWorkflowConnection_('valuation.yml', 'GitHub valuation workflow is active.');
}

function checkOverseasConnection() {
  return checkWorkflowConnection_(OVERSEAS_WORKFLOW, 'GitHub overseas valuation workflow is active.');
}

function checkWorkflowConnection_(workflowFile, okMessage) {
  const token = valuationToken_(PropertiesService.getScriptProperties());
  const response = valuationRequest_(token, '/actions/workflows/' + workflowFile);
  if (response.getResponseCode() !== 200) {
    throw new Error('GitHub workflow read failed: HTTP ' + response.getResponseCode());
  }
  const workflow = JSON.parse(response.getContentText());
  if (workflow.state !== 'active') throw new Error('GitHub valuation workflow is not active');
  console.info(okMessage);
}

function isDomesticWindow_(weekday, clock) {
  return weekday >= 1 && weekday <= 5 && clock >= '2000' && clock < '2030';
}

function isOverseasWindow_(weekday, clock) {
  if (weekday >= 1 && weekday <= 5) return clock >= '2000' && clock < '2030';
  if (weekday === 6) return clock >= '0800' && clock < '0830';
  return false;
}

function dispatchValuationClose() {
  return dispatchWindow_({
    isInWindow: isDomesticWindow_,
    attemptProperty: VALUATION_ATTEMPT_PROPERTY,
    ledgerKeyForDay: (day) => day.replace(/-/g, '') + '_close',
    workflowsToCheck: VALUATION_WORKFLOWS,
    dispatchWorkflow: 'valuation.yml',
    inputsForDay: (day) => ({
      trade_date: day, slot: 'close', dry_run: 'false', test_send: 'false',
      resend: 'false', dispatch_source: 'apps_script',
    }),
    label: 'valuation',
  });
}

function dispatchOverseasValuation() {
  return dispatchWindow_({
    isInWindow: isOverseasWindow_,
    attemptProperty: OVERSEAS_ATTEMPT_PROPERTY,
    ledgerKeyForDay: (day) => 'overseas_' + day.replace(/-/g, ''),
    workflowsToCheck: [OVERSEAS_WORKFLOW],
    dispatchWorkflow: OVERSEAS_WORKFLOW,
    inputsForDay: (day) => ({
      kis_preview: 'off', report_date: day, dry_run: 'false', test_send: 'false',
      resend: 'false', dispatch_source: 'apps_script',
    }),
    label: 'overseas valuation',
  });
}

function dispatchWindow_(config) {
  const [day, weekdayText, clock] = Utilities.formatDate(
    new Date(), VALUATION_TIME_ZONE, 'yyyy-MM-dd u HHmm').split(' ');
  const weekday = Number(weekdayText);
  if (!config.isInWindow(weekday, clock)) return 'outside_window';

  const lock = LockService.getScriptLock();
  if (!lock.tryLock(10000)) return 'already_checking';
  try {
    const properties = PropertiesService.getScriptProperties();
    if (properties.getProperty(config.attemptProperty) === day) return 'already_requested';
    const token = valuationToken_(properties);
    if (hasLedgerKey_(token, config.ledgerKeyForDay(day))) return 'ledger_record_exists';
    if (config.workflowsToCheck.some((workflow) => valuationIsActive_(token, workflow, day))) {
      return 'workflow_running';
    }

    // Record the attempt before POST so a lost response never causes a second dispatch.
    properties.setProperty(config.attemptProperty, day);
    const response = valuationRequest_(token, '/actions/workflows/' + config.dispatchWorkflow + '/dispatches', {
      ref: 'main',
      inputs: config.inputsForDay(day),
    });
    const code = response.getResponseCode();
    if (code !== 200 && code !== 204) {
      if (VALUATION_RETRYABLE_STATUSES.includes(code)) {
        properties.deleteProperty(config.attemptProperty);
      }
      throw new Error('GitHub valuation dispatch failed: HTTP ' + code);
    }
    console.info('GitHub ' + config.label + ' dispatch accepted for ' + day);
    return 'requested';
  } finally {
    lock.releaseLock();
  }
}

function valuationHasLedgerRecord_(token, day) {
  return hasLedgerKey_(token, day.replace(/-/g, '') + '_close');
}

function overseasHasLedgerRecord_(token, day) {
  return hasLedgerKey_(token, 'overseas_' + day.replace(/-/g, ''));
}

function hasLedgerKey_(token, key) {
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
