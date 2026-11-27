export class RequestError extends Error {
  constructor(message, status = 0, code = '') {
    super(message);
    this.status = status;
    this.code = code;
  }
}

export function isClarificationQuestion(question) {
  if (typeof question?.id !== 'string' || typeof question.prompt !== 'string' || !Array.isArray(question.options)) {
    return false;
  }
  if (question.input_type === 'date') return !question.multiple && question.options.length === 0;
  return (question.input_type === undefined || question.input_type === 'choice')
    && question.options.length > 0
    && question.options.every((option) => typeof option?.id === 'string' && typeof option.label === 'string');
}

export function isIsoDate(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value) || value.startsWith('0000-')) return false;
  const day = new Date(`${value}T00:00:00.000Z`);
  return Number.isFinite(day.getTime()) && day.toISOString().slice(0, 10) === value;
}

async function request(path, { token, locale, signal, body, stream = false }) {
  const headers = {
    Authorization: `Bearer ${token}`,
    'Accept-Language': locale,
    Accept: stream ? 'text/event-stream' : 'application/json',
  };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch(path, {
    method: body === undefined ? 'GET' : 'POST',
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
    cache: 'no-store',
    credentials: 'omit',
    redirect: 'error',
  });
  if (!response.ok) {
    const details = await response.json().catch(() => null);
    const message = [details?.error?.message, details?.detail?.message, details?.message, details?.detail]
      .find((value) => typeof value === 'string');
    throw new RequestError(message, response.status, details?.code);
  }
  return response;
}

export async function consumeEvents(body, onEvent) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let name = '';
  let data = [];
  let buffer = '';
  let complete = false;

  function consumeLine(line) {
    if (!line) {
      const type = name || 'message';
      const raw = data.join('\n');
      name = '';
      data = [];
      if (raw) onEvent(type, JSON.parse(raw));
      return;
    }
    const separator = line.indexOf(':');
    const field = separator < 0 ? line : line.slice(0, separator);
    const value = separator < 0 ? '' : line.slice(separator + 1).replace(/^ /, '');
    if (field === 'event') name = value;
    if (field === 'data') data.push(value);
  }

  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      let start = 0;
      for (const match of buffer.matchAll(/\r\n|\r|\n/g)) {
        const end = match.index + match[0].length;
        if (!done && match[0] === '\r' && end === buffer.length) break;
        consumeLine(buffer.slice(start, match.index));
        start = end;
      }
      buffer = buffer.slice(start);
      if (done) break;
    }
    complete = true;
  } finally {
    if (!complete) await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export async function streamQuery(path, options, onEvent) {
  const response = await request(path, { ...options, stream: true });
  const mediaType = response.headers.get('content-type')?.split(';')[0].trim().toLowerCase();
  if (mediaType !== 'text/event-stream' || !response.body) throw new RequestError('', 415);
  const traceId = response.headers.get('x-trace-id');
  if (traceId) options.onTrace?.(traceId);
  try {
    await consumeEvents(response.body, onEvent);
  } catch (error) {
    if (error instanceof SyntaxError) throw new RequestError('', 415);
    throw error;
  }
}

export async function getResult(id, options) {
  const response = await request(`/api/results/${encodeURIComponent(id)}`, options);
  return response.json();
}

export async function getQueryStatus(traceId, options) {
  const response = await request(`/api/query/${encodeURIComponent(traceId)}`, options);
  return response.json();
}
