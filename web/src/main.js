import '@fontsource-variable/bricolage-grotesque/wght.css';
import '@fontsource-variable/geist/wght.css';
import './style.css';
import { getQueryStatus, getResult, isClarificationQuestion, isIsoDate, streamQuery } from './api.js';
import { buildChartModel, chartLimit, columnIndex, displayNumber, formatScalarResult, isNumeric, resultNumericColumns } from './chart-model.js';
import { translations } from './i18n.js';
import { clearExpiredAttempt, exchangeSignIn, loadOidcConfig, prepareSignIn, readCallback } from './oidc.js';

const byId = (id) => document.getElementById(id);
const form = byId('composer');
const questionInput = byId('question');
const connectDialog = byId('connection-dialog');
const progressDialog = byId('progress-dialog');
const auditDialog = byId('audit-dialog');
let locale = /^zh\b/i.test(navigator.language) ? 'zh-CN' : 'en-US';
let token = '';
let verified = false;
let pendingQuestion = '';
let session = null;
let oidcConfig = null;
let stopChart;
let chartVersion = 0;

const copy = () => translations(locale);

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function replaceText(id, text) {
  byId(id).textContent = text;
}

function showScalarConclusion(conclusion) {
  const element = byId('narrative-conclusion');
  element.textContent = conclusion?.text ?? '';
  if (conclusion?.raw !== undefined) element.title = conclusion.raw;
  else element.removeAttribute('title');
  element.hidden = !conclusion;
  if (conclusion) byId('narrative').hidden = false;
}

function syncConnection() {
  replaceText('connection-label', copy()[verified ? 'connected' : token ? 'tokenLoaded' : 'connect']);
  byId('connection').dataset.connection = verified ? 'verified' : token ? 'pending' : '';
  byId('disconnect').hidden = !token;
}

function loadToken(candidate) {
  if (token !== candidate) {
    resetWorkspace({ clearDraft: false });
    verified = false;
  }
  token = candidate;
  syncConnection();
}

const redirectUri = () => `${location.origin}${location.pathname}`;

function signInError() {
  replaceText('connection-error', copy().signInFailed);
  byId('connection-error').hidden = false;
  if (!connectDialog.open) connectDialog.showModal();
}

async function initializeSso() {
  const callback = readCallback(location.href);
  if (callback) history.replaceState(history.state, '', callback.cleanUrl);
  if (!window.isSecureContext || !crypto.subtle) {
    if (callback) signInError();
    return;
  }

  oidcConfig = await loadOidcConfig().catch(() => null);
  byId('sso-option').hidden = !oidcConfig;
  try {
    if (callback) {
      const accessToken = await exchangeSignIn(oidcConfig, { ...callback, redirectUri: redirectUri(), storage: sessionStorage });
      loadToken(accessToken);
      if (connectDialog.open) connectDialog.close();
    } else clearExpiredAttempt(sessionStorage);
  } catch {
    if (callback) signInError();
  }
}

function localize() {
  const words = copy();
  document.documentElement.lang = locale;
  document.title = `${words.brand} · ${words.workspace}`;
  for (const element of document.querySelectorAll('[data-copy]')) element.textContent = words[element.dataset.copy];
  for (const element of document.querySelectorAll('[data-aria]')) element.setAttribute('aria-label', words[element.dataset.aria]);
  for (const element of document.querySelectorAll('[data-placeholder]')) element.placeholder = words[element.dataset.placeholder];
  replaceText('language', locale === 'zh-CN' ? 'EN' : '中');
  syncConnection();
  if (!session) return;
  renderProgress(session);
  if (session.clarification) renderClarification(session, selectedAnswers());
  if (session.result) renderResult(session);
  else if (session.resultStatus) renderResultStatus(session);
  if (session.audit) renderAudit(session);
}

function clearChart() {
  chartVersion += 1;
  stopChart?.();
  stopChart = undefined;
  byId('chart').replaceChildren();
}

function resetWorkspace({ clearDraft = true } = {}) {
  session?.controller.abort();
  session = null;
  pendingQuestion = '';
  clearChart();
  for (const id of ['conversation', 'current-query', 'result', 'narrative', 'clarification', 'query-error', 'clarification-error', 'reconnect', 'audit', 'mobile-audit']) byId(id).hidden = true;
  for (const id of ['result-table', 'clarification-fields', 'audit-content', 'question-title', 'current-question', 'narrative-text']) byId(id).replaceChildren();
  showScalarConclusion();
  byId('welcome').hidden = false;
  byId('submit').disabled = false;
  if (clearDraft) questionInput.value = '';
  renderProgress();
}

function renderProgress(current) {
  const steps = current?.steps ?? [];
  const last = steps.length - 1;
  const phase = current?.phase ?? 'idle';
  byId('progress-state').dataset.phase = phase;
  byId('mobile-progress').dataset.phase = phase;
  for (const [list, empty] of [['steps', 'progress-empty'], ['mobile-steps', 'mobile-progress-empty']]) {
    byId(empty).hidden = steps.length > 0;
    byId(list).replaceChildren(...steps.map((step, index) => {
      const item = node('li', step.key ? copy()[step.key] : step.message);
      item.dataset.phase = index === last ? phase : 'complete';
      return item;
    }));
  }
}

function recordProgress(current, step) {
  if (step.message && current.steps.at(-1)?.message === step.message) return;
  current.steps.push(step);
  renderProgress(current);
}

function showError(error) {
  const words = copy();
  if (error.status === 401) {
    verified = false;
    token = '';
    syncConnection();
  }
  replaceText('query-error', error.status === 401 ? words.unauthorized : error.status === 415 ? words.invalidStream : error.message || words.requestFailed);
  byId('query-error').hidden = false;
}

function showRecovery(current, error) {
  showError(error);
  const terminal = error.code === 'CATALOG_CHANGED' || (error.status >= 400 && error.status < 500 && ![409, 415].includes(error.status));
  byId('reconnect').hidden = !token || !current.traceId || terminal;
}

function selectedAnswers() {
  const answerData = new FormData(byId('clarification-form'));
  return Object.fromEntries((session?.clarification ?? []).map((question, index) => [question.id, answerData.getAll(`answer-${index}`)]));
}

function renderClarification(current, selected = {}) {
  const fields = current.clarification.map((question, index) => {
    const group = node('fieldset');
    group.append(node('legend', question.prompt));
    const values = Object.hasOwn(selected, question.id) ? selected[question.id] : [];
    if (question.input_type === 'date') {
      const label = node('label', undefined, 'clarification-date');
      const control = node('input');
      control.type = 'date';
      control.name = `answer-${index}`;
      control.min = '0001-01-01';
      control.max = '9999-12-31';
      control.required = true;
      control.value = values[0] ?? '';
      control.setAttribute('aria-describedby', 'clarification-error');
      control.addEventListener('input', () => {
        if (control.hasAttribute('aria-invalid') && isIsoDate(control.value)) {
          control.removeAttribute('aria-invalid');
          byId('clarification-error').hidden = true;
        }
      });
      label.append(node('span', copy().clarificationDate), control);
      group.append(label);
      return group;
    }
    for (const option of question.options) {
      const label = node('label', undefined, 'clarification-option');
      const control = node('input');
      control.type = question.multiple ? 'checkbox' : 'radio';
      control.name = `answer-${index}`;
      control.value = option.id;
      control.checked = values.includes(option.id);
      label.append(control, node('span', option.label));
      if (question.recommended?.includes(option.id) || option.recommended === true) label.append(node('small', copy().recommended));
      group.append(label);
    }
    return group;
  });
  byId('clarification-fields').replaceChildren(...fields);
  byId('clarification').hidden = false;
}

function renderAudit(current) {
  const audit = current.audit;
  const entries = audit.audit_payload ?? audit;
  const words = copy();
  const columns = [];
  if (current.traceId) columns.push(['trace_id', current.traceId]);
  for (const [key, value] of Object.entries(entries)) {
    if (key !== 'trace_id' && value !== null && value !== undefined) columns.push([key, value]);
  }
  if (entries !== audit && typeof audit.sql === 'string') columns.push(['sql', audit.sql]);
  byId('audit-content').replaceChildren(...columns.map(([key, value]) => {
    const block = node('section');
    const plain = typeof value === 'string' ? value : JSON.stringify(value, null, 2);
    block.append(node('h3', Object.hasOwn(words, key) && typeof words[key] === 'string' ? words[key] : key));
    block.append(node('pre', plain));
    return block;
  }));
  byId('audit').hidden = false;
  byId('mobile-audit').hidden = false;
}

function renderResult(current) {
  const result = current.result;
  const meta = current.resultMeta;
  const resultLocale = safeLocale(meta.locale);
  const m = copy();
  showScalarConclusion(formatScalarResult(result, meta, resultLocale, m.noSample));
  const roles = new Map([
    [columnIndex(result.columns, meta.numerator_column), 'numerator'],
    [columnIndex(result.columns, meta.denominator_column), 'denominator'],
    [columnIndex(result.columns, meta.ratio_column), 'ratio'],
  ]);
  const numericColumns = resultNumericColumns(result, meta);
  const heading = node('tr');
  result.columns.forEach((name, index) => {
    const th = node('th', name);
    th.scope = 'col';
    if (roles.has(index)) th.append(node('small', m[roles.get(index)], 'column-role'));
    heading.append(th);
  });
  const head = node('thead');
  head.append(heading);
  const body = node('tbody');
  for (const row of result.rows) {
    const tr = node('tr');
    row.forEach((value, index) => {
      const isRatio = roles.get(index) === 'ratio';
      const isNumericColumn = numericColumns.has(result.columns[index]);
      const td = node('td');
      if (value === null) {
        td.append(node('span', isRatio ? m.noSample : '—', 'empty-value'));
      } else if ((isNumericColumn || typeof value === 'number') && isNumeric(value)) {
        td.textContent = displayNumber(value, resultLocale, { ratio: isRatio, compact: !isRatio });
        td.className = 'numeric';
        td.title = String(value);
      } else {
        td.textContent = typeof value === 'object' ? JSON.stringify(value) : String(value);
      }
      tr.append(td);
    });
    body.append(tr);
  }
  byId('result-table').replaceChildren(head, body);
  replaceText('result-status', result.rows.length ? [m.rowCount(result.rows.length), (result.is_truncated || meta.is_truncated) && m.truncated].filter(Boolean).join(' · ') : m.noRows);
  byId('retry-result').hidden = true;
  byId('result').hidden = false;
  current.chartModel = buildChartModel(meta.chart_spec, result, meta.ratio_column);
  byId('view-actions').hidden = !current.chartModel;
  setResultView(current, Boolean(current.chartModel && current.chartVisible));
}

function safeLocale(value) {
  try {
    return typeof value === 'string' ? (Intl.getCanonicalLocales(value)[0] ?? locale) : locale;
  } catch {
    return locale;
  }
}

async function setResultView(current, showChart) {
  clearChart();
  const version = chartVersion;
  current.chartVisible = showChart;
  byId('table-view').setAttribute('aria-pressed', String(!showChart));
  byId('chart-view').setAttribute('aria-pressed', String(showChart));
  byId('table-scroll').hidden = showChart || !current.result?.rows.length;
  byId('chart-area').hidden = !showChart;
  if (!showChart) return;

  const model = current.chartModel;
  byId('chart').setAttribute('aria-label', model.title || copy().chart);
  byId('chart-note').hidden = !model.truncated;
  replaceText('chart-note', model.truncated ? copy().chartLimit(chartLimit) : '');
  try {
    const { mountChart } = await import('./chart.js');
    if (session !== current || chartVersion !== version) return;
    stopChart = mountChart(byId('chart'), model, safeLocale(current.resultMeta.locale));
  } catch {
    if (session !== current || chartVersion !== version) return;
    setResultView(current, false);
    byId('view-actions').hidden = true;
  }
}

function renderResultStatus(current) {
  replaceText('result-status', copy()[current.resultStatus]);
  byId('retry-result').hidden = current.resultStatus !== 'loadFailed' || !token;
}

async function loadResult(current) {
  current.result = null;
  showScalarConclusion();
  byId('result').hidden = false;
  byId('view-actions').hidden = true;
  byId('table-scroll').hidden = true;
  byId('chart-area').hidden = true;
  current.resultStatus = 'loading';
  renderResultStatus(current);
  const meta = current.resultMeta;
  try {
    const result = await getResult(meta.result_id, { token, locale, signal: current.controller.signal });
    if (session !== current || meta !== current.resultMeta) return;
    if (!Array.isArray(result.columns) || !result.columns.every((name) => typeof name === 'string')
      || !Array.isArray(result.rows) || !result.rows.every((row) => Array.isArray(row) && row.length === result.columns.length)) {
      throw new Error(copy().resultInvalid);
    }
    current.result = result;
    renderResult(current);
  } catch (error) {
    if (session !== current || meta !== current.resultMeta || error.name === 'AbortError') return;
    if (error.status === 401) showError(error);
    current.resultStatus = error.status === 404 && error.code === 'RESULT_NOT_FOUND' ? 'resultUnavailable' : 'loadFailed';
    renderResultStatus(current);
  }
}

function handleEvent(current, type, data) {
  if (session !== current || !data || typeof data !== 'object') return;
  if (!verified) {
    verified = true;
    syncConnection();
  }
  if (typeof data.trace_id === 'string' && !current.traceId) current.traceId = data.trace_id;

  switch (type) {
    case 'stage_progress':
      if (typeof data.message === 'string') recordProgress(current, { message: data.message });
      break;
    case 'clarification_required':
      if (!Array.isArray(data.questions) || !data.questions.length || !data.questions.every(isClarificationQuestion)) {
        current.phase = 'error';
        showError({ message: copy().invalidStream });
        break;
      }
      current.clarification = data.questions;
      current.phase = 'clarification';
      byId('clarification-error').hidden = true;
      renderClarification(current);
      break;
    case 'data_ready':
      if (typeof data.result_id === 'string') {
        const alreadyLoaded = current.result && current.resultMeta?.result_id === data.result_id;
        current.resultMeta = data;
        if (alreadyLoaded) renderResult(current);
        else loadResult(current);
      }
      break;
    case 'narrative_delta':
      if (typeof data.delta === 'string' && data.delta) {
        byId('narrative').hidden = false;
        byId('narrative-text').append(document.createTextNode(data.delta));
      }
      break;
    case 'audit_summary':
      current.audit = data;
      renderAudit(current);
      break;
    case 'done':
      current.finished = true;
      break;
    case 'error': {
      current.phase = 'error';
      const error = { code: data.code, message: typeof data.message === 'string' ? data.message : '' };
      if (data.recoverable === true) showRecovery(current, error);
      else showError(error);
      break;
    }
  }
}

async function run(current, path, body, operation = 'starting') {
  const resuming = operation === 'resuming';
  const previous = current.clarification;
  if (resuming) current.clarification = null;
  current.phase = 'running';
  current.working = true;
  byId('submit').disabled = true;
  byId('resume').disabled = true;
  byId('query-error').hidden = true;
  byId('reconnect').hidden = true;
  recordProgress(current, { key: operation });
  try {
    await streamQuery(path, {
      token, locale, body, signal: current.controller.signal,
      onTrace(traceId) { if (session === current && !current.traceId) current.traceId = traceId; },
    }, (type, data) => {
      if (resuming && !current.clarification && ['stage_progress', 'data_ready', 'narrative_delta', 'audit_summary'].includes(type)) byId('clarification').hidden = true;
      handleEvent(current, type, data);
    });
    if (session !== current) return;
    if (current.phase === 'running') {
      if (!current.audit && !current.finished) throw new Error(copy().incomplete);
      current.phase = 'complete';
      recordProgress(current, { key: 'completed' });
    }
  } catch (error) {
    if (session !== current || error.name === 'AbortError') return;
    current.phase = 'error';
    showRecovery(current, error);
  } finally {
    if (session === current) {
      if (resuming && current.phase === 'error' && !current.clarification && !byId('clarification').hidden) current.clarification = previous;
      current.working = false;
      byId('submit').disabled = false;
      byId('resume').disabled = false;
      renderProgress(current);
    }
  }
}

async function recoverQuery(current) {
  if (!token || !current?.traceId || current.working) return;
  current.working = true;
  current.result = null;
  current.resultMeta = null;
  current.resultStatus = null;
  showScalarConclusion();
  byId('result').hidden = true;
  clearChart();
  byId('reconnect').disabled = true;
  byId('submit').disabled = true;
  byId('resume').disabled = true;
  try {
    const status = await getQueryStatus(current.traceId, { token, locale, signal: current.controller.signal });
    if (session !== current) return;
    if (status.status === 'clarification') {
      byId('query-error').hidden = true;
      byId('reconnect').hidden = true;
      handleEvent(current, 'clarification_required', status);
    } else if (status.status === 'running' || status.status === 'completed') {
      current.clarification = null;
      current.finished = false;
      current.audit = null;
      byId('clarification').hidden = true;
      byId('narrative').hidden = true;
      replaceText('narrative-text', '');
      await run(current, `/api/query/${encodeURIComponent(current.traceId)}/continue`, {}, 'reconnecting');
    } else if (status.status === 'failed') {
      byId('reconnect').hidden = true;
      handleEvent(current, 'error', typeof status.error === 'string' ? { message: status.error } : status.error ?? {});
    } else throw new Error(copy().invalidStream);
  } catch (error) {
    if (session !== current || error.name === 'AbortError') return;
    showRecovery(current, error);
  } finally {
    if (session === current) {
      current.working = false;
      byId('reconnect').disabled = false;
      byId('submit').disabled = false;
      byId('resume').disabled = false;
      renderProgress(current);
    }
  }
}

function startQuestion(question) {
  if (session?.working) return;
  if (!token) {
    pendingQuestion = question;
    connectDialog.showModal();
    return;
  }
  resetWorkspace();
  const current = { traceId: '', steps: [], phase: 'idle', controller: new AbortController() };
  session = current;
  replaceText('question-title', question);
  replaceText('current-question', question);
  byId('welcome').hidden = true;
  byId('conversation').hidden = false;
  byId('current-query').hidden = false;
  byId('question-title').focus({ preventScroll: true });
  byId('question-title').scrollIntoView({ block: 'nearest' });
  run(current, '/api/query', { question });
}

form.addEventListener('submit', (event) => {
  event.preventDefault();
  const question = questionInput.value.trim();
  if (question) startQuestion(question);
});
questionInput.addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && (event.metaKey || event.ctrlKey) && !event.isComposing) {
    event.preventDefault();
    form.requestSubmit();
  }
});

byId('clarification-form').addEventListener('submit', (event) => {
  event.preventDefault();
  if (!session?.clarification || session.working || !session.traceId) return;
  if (!token) {
    connectDialog.showModal();
    return;
  }
  const answers = selectedAnswers();
  const invalid = session.clarification.findIndex((question) => {
    const values = answers[question.id];
    return question.input_type === 'date' ? values.length !== 1 || !isIsoDate(values[0]) : !values.length;
  });
  const error = byId('clarification-error');
  error.hidden = invalid === -1;
  if (invalid !== -1) {
    const dateInput = session.clarification[invalid].input_type === 'date';
    const field = byId('clarification-form').querySelector(`[name="answer-${invalid}"]`);
    error.dataset.copy = dateInput ? 'clarificationInvalidDate' : 'clarificationMissing';
    error.textContent = copy()[error.dataset.copy];
    if (dateInput) field.setAttribute('aria-invalid', 'true');
    field.focus();
    return;
  }
  run(session, `/api/query/${encodeURIComponent(session.traceId)}/resume`, { answers }, 'resuming');
});

byId('connection-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const input = byId('token');
  const candidate = input.value.trim();
  if (!candidate) return;
  const question = pendingQuestion;
  loadToken(candidate);
  input.value = '';
  connectDialog.close();
  if (question) startQuestion(question);
});

connectDialog.addEventListener('close', () => {
  byId('token').value = '';
  byId('connection-error').hidden = true;
  pendingQuestion = '';
});
byId('connection').addEventListener('click', () => connectDialog.showModal());
byId('sso-login').addEventListener('click', async (event) => {
  if (!oidcConfig) return;
  const button = event.currentTarget;
  button.disabled = true;
  byId('connection-error').hidden = true;
  try {
    const target = await prepareSignIn(oidcConfig, { redirectUri: redirectUri(), storage: sessionStorage });
    location.assign(target);
  } catch {
    signInError();
  } finally {
    button.disabled = false;
  }
});
byId('disconnect').addEventListener('click', () => {
  token = '';
  verified = false;
  resetWorkspace();
  syncConnection();
  connectDialog.close();
});
window.addEventListener('pagehide', (event) => {
  if (!event.persisted) return;
  token = '';
  verified = false;
  byId('token').value = '';
  resetWorkspace();
  syncConnection();
});

for (const id of ['new-query', 'new-mobile']) byId(id).addEventListener('click', () => {
  resetWorkspace();
  questionInput.focus();
});
byId('current-question').addEventListener('click', () => {
  byId('question-title').focus({ preventScroll: true });
  byId('question-title').scrollIntoView({ block: 'start' });
});
byId('language').addEventListener('click', () => {
  locale = locale === 'zh-CN' ? 'en-US' : 'zh-CN';
  localize();
});
byId('mobile-progress').addEventListener('click', () => progressDialog.showModal());
for (const id of ['audit', 'mobile-audit']) byId(id).addEventListener('click', () => {
  if (progressDialog.open) progressDialog.close();
  auditDialog.showModal();
});
byId('retry-result').addEventListener('click', () => { if (session?.resultMeta) loadResult(session); });
byId('reconnect').addEventListener('click', () => recoverQuery(session));
byId('table-view').addEventListener('click', () => { if (session?.result) setResultView(session, false); });
byId('chart-view').addEventListener('click', () => { if (session?.chartModel) setResultView(session, true); });
for (const button of document.querySelectorAll('[data-close]')) button.addEventListener('click', () => button.closest('dialog').close());

localize();
initializeSso();
