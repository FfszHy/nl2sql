import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import test from 'node:test';
import { clearExpiredAttempt, exchangeSignIn, prepareSignIn, readCallback } from '../src/oidc.js';

const config = {
  client_id: 'enterprise-analytics', issuer: 'https://sso.example.test',
  authorization_endpoint: 'https://sso.example.test/authorize', token_endpoint: 'https://sso.example.test/token',
  scope: 'openid profile', audience: 'enterprise-data',
};
const redirectUri = 'https://workspace.example.test/';

function storageFixture() {
  const contents = new Map();
  return {
    getItem: (key) => contents.get(key), setItem: (key, value) => contents.set(key, value), removeItem: (key) => contents.delete(key),
    contents,
  };
}

test('auth code callback consumes the one-time verifier, exchanges the code, and does not store tokens', async (t) => {
  const storage = storageFixture();
  const authorization = await prepareSignIn(config, { redirectUri, storage });
  assert.equal(authorization.searchParams.get('code_challenge_method'), 'S256');
  assert.equal(authorization.searchParams.get('audience'), 'enterprise-data');
  assert.equal(authorization.searchParams.get('redirect_uri'), redirectUri);
  const state = authorization.searchParams.get('state');
  const callback = readCallback(`${redirectUri}?lang=zh&code=synthetic-code&state=${state}&iss=https%3A%2F%2Fsso.example.test`);
  assert.equal(callback.cleanUrl.href, `${redirectUri}?lang=zh`);

  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url.href, config.token_endpoint);
    assert.equal(options.redirect, 'error');
    assert.equal(options.body.get('code'), 'synthetic-code');
    const challenge = createHash('sha256').update(options.body.get('code_verifier')).digest('base64url');
    assert.equal(challenge, authorization.searchParams.get('code_challenge'));
    assert.equal(storage.contents.size, 0);
    return Response.json({ access_token: 'synthetic-access-token', token_type: 'Bearer', refresh_token: 'ignored' });
  });

  const options = { parameters: callback.parameters, redirectUri, storage };
  assert.equal(await exchangeSignIn(config, options), 'synthetic-access-token');
  await assert.rejects(exchangeSignIn(config, options), /expired/);
  assert.equal(storage.contents.size, 0);
});

test('invalid state or issuer is discarded before a token request', async (t) => {
  const storage = storageFixture();
  const noNetwork = t.mock.method(globalThis, 'fetch', async () => { throw new Error('unexpected token request'); });
  for (const [key, value] of [['state', 'unmatched-state'], ['iss', 'https://different.example.test']]) {
    const authorization = await prepareSignIn(config, { redirectUri, storage });
    const parameters = new URLSearchParams({ code: 'synthetic-code', state: authorization.searchParams.get('state'), iss: config.issuer });
    parameters.set(key, value);
    await assert.rejects(exchangeSignIn(config, { parameters, redirectUri, storage }), /did not match/);
  }
  assert.equal(noNetwork.mock.callCount(), 0);
  assert.equal(storage.contents.size, 0);
});

test('expired attempts are removed and configuration requires HTTPS endpoints', async () => {
  const storage = storageFixture();
  await prepareSignIn(config, { redirectUri, storage, now: 0 });
  assert.equal(storage.contents.size, 1);
  clearExpiredAttempt(storage, 600_001);
  assert.equal(storage.contents.size, 0);
  await assert.rejects(prepareSignIn({ ...config, authorization_endpoint: 'http://sso.example.test/authorize' }, { redirectUri, storage }), /Invalid SSO endpoint/);
});
