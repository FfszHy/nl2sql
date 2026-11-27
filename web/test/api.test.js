import assert from 'node:assert/strict';
import test from 'node:test';
import { consumeEvents, getResult, isClarificationQuestion, isIsoDate, streamQuery } from '../src/api.js';

test('accepts a typed date question with no options and preserves choice questions', () => {
  const dateQuestion = { id: 'snapshot', prompt: 'As of which date?', input_type: 'date', options: [] };
  const choiceQuestion = { id: 'scope', prompt: 'What scope?', options: [{ id: 'all', label: 'All records' }] };
  assert.equal(isClarificationQuestion(dateQuestion), true);
  assert.equal(isClarificationQuestion(choiceQuestion), true);
  assert.equal(isClarificationQuestion({ ...choiceQuestion, input_type: 'choice', multiple: true }), true);
  assert.equal(isClarificationQuestion({ ...dateQuestion, options: choiceQuestion.options }), false);
  assert.equal(isClarificationQuestion({ ...dateQuestion, multiple: true }), false);
  assert.equal(isClarificationQuestion({ ...choiceQuestion, options: [] }), false);
});

test('validates the browser date value as a real ISO calendar day', () => {
  for (const value of ['0001-01-01', '2000-02-29', '2024-02-29', '9999-12-31']) {
    assert.equal(isIsoDate(value), true, value);
  }
  for (const value of ['', '0000-01-01', '1900-02-29', '2024-04-31', '2025-2-01', '2025-02-01T00:00:00Z', '10000-01-01']) {
    assert.equal(isIsoDate(value), false, value);
  }
});

test('decodes fragmented UTF-8 and CRLF, and handles comments and multi-line data', async () => {
  const text = ': ping\r\nevent: stage_progress\r\ndata: {"message":\r\ndata: "检索指标"}\r\n\r\n'
    + 'event: narrative_delta\ndata: {"delta":"完成"}\n\n'
    + 'event: error\ndata: {"message":"uncommitted frame"}';
  const encoded = new TextEncoder().encode(text);
  const body = new ReadableStream({
    start(controller) {
      for (const byte of encoded) controller.enqueue(Uint8Array.of(byte));
      controller.close();
    },
  });
  const events = [];
  await consumeEvents(body, (type, data) => events.push([type, data]));
  assert.deepEqual(events, [
    ['stage_progress', { message: '检索指标' }],
    ['narrative_delta', { delta: '完成' }],
  ]);
});

test('streams POST and fetches results with the same bearer in non-cacheable requests', async (t) => {
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push([url, options]);
    if (options.method === 'POST') {
      return new Response('event: data_ready\ndata: {"result_id":"query-1"}\n\n', {
        headers: { 'Content-Type': 'text/event-stream; charset=utf-8', 'X-Trace-Id': 'trace-1' },
      });
    }
    return Response.json({ columns: ['orders'], rows: [[27]], is_truncated: false });
  });

  const options = { token: 'example-test-token', locale: 'zh-CN' };
  const events = [];
  await streamQuery('/api/query', {
    ...options, body: { question: '订单量' }, onTrace: (trace) => events.push(['trace', { trace }]),
  }, (type, data) => events.push([type, data]));
  assert.deepEqual(events.shift(), ['trace', { trace: 'trace-1' }]);
  const result = await getResult(events[0][1].result_id, options);
  assert.deepEqual(result.rows, [[27]]);
  assert.deepEqual(calls.map(([url, request]) => [url, request.method]), [['/api/query', 'POST'], ['/api/results/query-1', 'GET']]);
  for (const [, request] of calls) {
    assert.equal(request.headers.Authorization, 'Bearer example-test-token');
    assert.equal(request.cache, 'no-store');
    assert.equal(request.redirect, 'error');
  }
});

test('distinguishes an expired token from an invalid stream type', async (t) => {
  const mockedFetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ detail: 'expired' }, { status: 401 }));
  const options = { token: 'example-test-token', locale: 'en-US', body: { question: 'Orders' } };
  await assert.rejects(streamQuery('/api/query', options, () => {}), { status: 401, message: 'expired' });
  mockedFetch.mock.mockImplementation(async () => new Response('<h1>Error</h1>', { headers: { 'Content-Type': 'text/html' } }));
  await assert.rejects(streamQuery('/api/query', options, () => {}), { status: 415 });
});

test('preserves the result error code for a missing result and a temporary failure', async (t) => {
  const mockedFetch = t.mock.method(globalThis, 'fetch', async () => (
    Response.json({ code: 'RESULT_NOT_FOUND', message: 'Result not found.' }, { status: 404 })
  ));
  const options = { token: 'example-test-token', locale: 'en-US' };
  await assert.rejects(getResult('result-1', options), { status: 404, code: 'RESULT_NOT_FOUND' });
  mockedFetch.mock.mockImplementation(async () => (
    Response.json({ code: 'RESULT_UNAVAILABLE', message: 'Try later.' }, { status: 503 })
  ));
  await assert.rejects(getResult('result-1', options), { status: 503, code: 'RESULT_UNAVAILABLE' });
});
