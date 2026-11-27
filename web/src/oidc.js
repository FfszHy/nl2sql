const pendingKey = 'enterprise-data-agent:pkce:1';
const lifetime = 10 * 60 * 1000;
const callbackKeys = ['code', 'state', 'iss', 'error', 'error_description', 'error_uri', 'session_state'];

function secureUrl(value) {
  const url = new URL(value);
  if (url.protocol !== 'https:' || url.username || url.password || url.hash) throw new Error('Invalid SSO endpoint');
  return url;
}

export async function loadOidcConfig() {
  const response = await fetch('/api/auth/config', { cache: 'no-store', redirect: 'error', credentials: 'omit' });
  if (!response.ok) return null;
  const config = await response.json();
  if (config.enabled !== true || typeof config.client_id !== 'string' || !config.client_id) return null;
  secureUrl(config.authorization_endpoint);
  secureUrl(config.token_endpoint);
  secureUrl(config.issuer);
  return config;
}

function base64Url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '');
}

function configKey(config) {
  return JSON.stringify([config.client_id, config.issuer, config.authorization_endpoint, config.token_endpoint]);
}

export async function prepareSignIn(config, { redirectUri, storage, now = Date.now() }) {
  const state = base64Url(crypto.getRandomValues(new Uint8Array(32)));
  const verifier = base64Url(crypto.getRandomValues(new Uint8Array(32)));
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier));
  const endpoint = secureUrl(config.authorization_endpoint);
  const parameters = {
    response_type: 'code', client_id: config.client_id, redirect_uri: redirectUri,
    scope: config.scope || 'openid profile', state,
    code_challenge_method: 'S256', code_challenge: base64Url(new Uint8Array(digest)),
  };
  if (config.audience) parameters.audience = config.audience;
  for (const [key, value] of Object.entries(parameters)) endpoint.searchParams.set(key, value);
  storage.setItem(pendingKey, JSON.stringify({ state, verifier, redirectUri, configKey: configKey(config), expires: now + lifetime }));
  return endpoint;
}

export function readCallback(currentUrl) {
  const url = new URL(currentUrl);
  if (!url.searchParams.has('code') && !url.searchParams.has('error')) return null;
  const parameters = new URLSearchParams();
  for (const key of callbackKeys) {
    for (const value of url.searchParams.getAll(key)) parameters.append(key, value);
    url.searchParams.delete(key);
  }
  return { parameters, cleanUrl: url };
}

export function clearExpiredAttempt(storage, now = Date.now()) {
  const pending = storage.getItem(pendingKey);
  if (!pending) return;
  try {
    if (JSON.parse(pending).expires > now) return;
  } catch {
    // Remove incomplete or incompatible attempts.
  }
  storage.removeItem(pendingKey);
}

export async function exchangeSignIn(config, { parameters, redirectUri, storage, now = Date.now() }) {
  const attempt = storage.getItem(pendingKey);
  storage.removeItem(pendingKey);
  if (!config || !attempt) throw new Error('SSO request expired');
  const pending = JSON.parse(attempt);
  const code = parameters.get('code');
  const issuer = parameters.get('iss');
  if (parameters.has('error') || !code || parameters.getAll('code').length !== 1
    || parameters.getAll('state').length !== 1 || parameters.getAll('iss').length > 1
    || pending.state !== parameters.get('state') || pending.redirectUri !== redirectUri
    || (issuer !== null && issuer !== config.issuer) || pending.configKey !== configKey(config)
    || typeof pending.expires !== 'number' || pending.expires <= now
    || !/^[A-Za-z0-9_-]{43}$/.test(pending.verifier)) {
    throw new Error('SSO response did not match the request');
  }

  const response = await fetch(secureUrl(config.token_endpoint), {
    method: 'POST', cache: 'no-store', credentials: 'omit', redirect: 'error', referrerPolicy: 'no-referrer',
    headers: { Accept: 'application/json' },
    body: new URLSearchParams({
      grant_type: 'authorization_code', client_id: config.client_id, code,
      redirect_uri: redirectUri, code_verifier: pending.verifier,
    }),
  });
  if (!response.ok) throw new Error('SSO token exchange failed');
  const { access_token, token_type } = await response.json();
  if (typeof token_type !== 'string' || token_type.toLowerCase() !== 'bearer'
    || typeof access_token !== 'string' || access_token.length > 16000 || !/^[A-Za-z0-9._~+/-]+=*$/.test(access_token)) {
    throw new Error('The authorization server did not return a bearer access token');
  }
  return access_token;
}
