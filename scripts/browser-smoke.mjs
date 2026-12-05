import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash, X509Certificate } from 'node:crypto';
import { once } from 'node:events';
import { readFile, readdir, writeFile, mkdir, mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { parseArgs } from 'node:util';

const { values } = parseArgs({ options: {
  chrome: { type: 'string', default: process.platform === 'darwin'
    ? '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' : 'google-chrome' },
  certificate: { type: 'string', default: '.local/tls/cert.pem' },
  help: { type: 'boolean' },
} });
if (values.help) {
  console.log('Test a disposable local demo at https://localhost:9443');
  console.log('Usage: node scripts/browser-smoke.mjs [--chrome <path>] [--certificate <path>]');
  process.exit(0);
}

const base = 'https://localhost:9443';
const certificate = new X509Certificate(await readFile(values.certificate));
const spki = createHash('sha256').update(certificate.publicKey.export({ type: 'spki', format: 'der' })).digest('base64');
const directory = await mkdtemp(join(tmpdir(), 'bap-browser-'));
const profile = join(directory, 'profile');
const downloads = join(directory, 'downloads');
const ownerFile = join(directory, 'browser-owner.bin');
const emptyFile = join(directory, 'browser-empty.bin');
const deniedFile = join(directory, 'browser-denied.bin');
const pendingFile = join(directory, 'browser-completion-pending.bin');
const payload = Buffer.from(Uint8Array.from({ length: 1048576 }, (_, index) => index & 255));

async function until(label, check, timeoutMs = 12000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const value = await check();
      if (value) return value;
    } catch (error) {
      if (error?.code !== 'ENOENT' && !/execution context|Cannot find context|fetch failed/i.test(String(error))) throw error;
    }
    await delay(100);
  }
  throw new Error(`Timed out: ${label}`);
}

let processHandle;
let socket;
try {
  await mkdir(downloads, { recursive: true });
  await writeFile(ownerFile, payload);
  await writeFile(emptyFile, '');
  await writeFile(deniedFile, 'synthetic denied file');
  await writeFile(pendingFile, 'synthetic file with unavailable completion hook');
  processHandle = spawn(values.chrome, [
    '--headless=new', '--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1',
    `--user-data-dir=${profile}`, `--ignore-certificate-errors-spki-list=${spki}`,
    '--disable-background-networking', '--disable-sync', '--no-first-run', '--no-default-browser-check',
    '--no-proxy-server', 'about:blank',
  ], { stdio: 'ignore' });
  let launchError;
  processHandle.on('error', (error) => { launchError = error; });
  const port = await until('Chrome started', async () => {
    if (launchError) throw new Error(`Could not start Chrome (${launchError.code})`);
    if (processHandle.exitCode !== null || processHandle.signalCode !== null) {
      throw new Error(`Chrome exited before DevTools was ready (${processHandle.signalCode ?? processHandle.exitCode})`);
    }
    const [value] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
    return /^\d+$/.test(value) ? Number(value) : null;
  });
  const endpoint = await (await fetch(`http://127.0.0.1:${port}/json/version`)).json();
  console.log(`Browser ${endpoint.Browser}`);
  socket = new WebSocket(endpoint.webSocketDebuggerUrl);
  await once(socket, 'open');

  let sequence = 0;
  const awaiting = new Map();
  const observed = [];
  socket.addEventListener('message', ({ data }) => {
    const result = JSON.parse(data);
    if (result.id !== undefined) {
      const pending = awaiting.get(result.id);
      if (!pending) return;
      awaiting.delete(result.id);
      clearTimeout(pending.timer);
      if (result.error) pending.reject(new Error(result.error.message));
      else pending.resolve(result.result);
      return;
    }
    const response = result.method === 'Network.responseReceived' ? result.params.response
      : result.method === 'Network.requestWillBeSent' ? result.params.redirectResponse : null;
    if (response) {
      const url = new URL(response.url);
      if (url.origin === base) observed.push({ session: result.sessionId, path: url.pathname, status: response.status });
    }
  });

  function call(method, params = {}, sessionId) {
    const id = ++sequence;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        awaiting.delete(id);
        reject(new Error(`DevTools did not complete ${method}`));
      }, 5000);
      awaiting.set(id, { resolve, reject, timer });
      socket.send(JSON.stringify({ id, method, params, sessionId }));
    });
  }

  async function page() {
    const { browserContextId } = await call('Target.createBrowserContext');
    const { targetId } = await call('Target.createTarget', { url: 'about:blank', browserContextId });
    const { sessionId } = await call('Target.attachToTarget', { targetId, flatten: true });
    await call('Network.enable', {}, sessionId);
    return { browserContextId, sessionId };
  }

  async function evaluate(page, expression) {
    const result = await call('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true, userGesture: true }, page.sessionId);
    if (result.exceptionDetails) throw new Error('Browser evaluation failed');
    return result.result.value;
  }

  async function contains(page, label) {
    return until(label, () => evaluate(page, `document.body?.textContent.includes(${JSON.stringify(label)})`));
  }

  async function click(page, text, selector = 'button,a') {
    const clicked = await evaluate(page, `Array.from(document.querySelectorAll(${JSON.stringify(selector)})).some(element => {
      if (element.textContent.trim() !== ${JSON.stringify(text)} || element.disabled) return false;
      element.click(); return true;
    })`);
    assert.equal(clicked, true, `control unavailable: ${text}`);
  }

  async function login(page, alias) {
    const destination = base + '/app/settings?tab=a%2Fb&tab=c';
    const start = observed.length;
    await call('Page.navigate', { url: destination }, page.sessionId);
    const response = await until(`${alias} receives the login response`, () => observed.slice(start).find(
      (row) => row.session === page.sessionId && row.path === '/app/settings'));
    assert.equal(response.status, 302, `${alias} login redirect returned HTTP ${response.status}`);
    const label = `${alias} でログイン`;
    await contains(page, label);
    await click(page, label, 'button');
    await contains(page, '認証済み');
    assert.equal(await evaluate(page, 'location.href'), destination);
  }

  async function choose(page, file) {
    const { root } = await call('DOM.getDocument', {}, page.sessionId);
    const { nodeId } = await call('DOM.querySelector', { nodeId: root.nodeId, selector: 'input[type=file]' }, page.sessionId);
    assert.ok(nodeId, 'the file picker is present');
    await call('DOM.setFileInputFiles', { files: [file], nodeId }, page.sessionId);
  }

  async function waitResponse(page, path, status, after) {
    await until(`${path} returns ${status}`, () => observed.slice(after).some(
      (row) => row.session === page.sessionId && row.path === path && row.status === status));
  }

  async function hookSettings(page, mode, completionFails = false) {
    await evaluate(page, `(() => { const select = document.querySelector('select'); select.value = ${JSON.stringify(mode)}; select.dispatchEvent(new Event('change', { bubbles: true })); })()`);
    await evaluate(page, `(() => {
      const checkbox = document.querySelector('input[type=checkbox]');
      if (checkbox.checked !== ${completionFails}) checkbox.click();
    })()`);
    const start = observed.length;
    await click(page, '試験設定を適用');
    await waitResponse(page, '/api/demo/control', 200, start);
  }

  async function admissionResults(page, button, path, rejection) {
    const start = observed.length;
    await click(page, button);
    const responses = await until(`${button} receives all 12 responses`, () => {
      const codes = observed.slice(start).filter((row) => row.session === page.sessionId && row.path === path)
        .map((row) => String(row.status));
      return codes.length === 12 ? codes.sort() : null;
    });
    assert.ok(responses.includes('200') && responses.includes(rejection), `${button} returns successes and ${rejection}`);
    assert.ok(responses.every((status) => status === '200' || status === rejection), `${button} returns no unexpected status`);
    await until(`${button} displays all 12 responses`, async () => {
      const codes = await evaluate(page, `Array.from(document.querySelectorAll('section')).filter(
        section => section.querySelector('h2')?.textContent === '04 / Admission control')
        .flatMap(section => Array.from(section.querySelectorAll('span'), node => node.textContent)).sort()`);
      return codes.join(',') === responses.join(',');
    });
  }

  async function upload(page, file, name) {
    await choose(page, file);
    const link = await until(`${name} completes`, () => evaluate(page, `Array.from(document.querySelectorAll('article')).find(
      article => article.querySelector('strong')?.textContent === ${JSON.stringify(name)})?.querySelector('a[download]')?.getAttribute('href') ?? null`));
    assert.match(link, /^\/storage\/files\/[A-Za-z0-9_-]+$/);
    return link;
  }

  async function download(page, link, expected) {
    const before = new Set(await readdir(downloads));
    assert.equal(await evaluate(page, `(() => { const a = Array.from(document.querySelectorAll('a[download]')).find(e => e.getAttribute('href') === ${JSON.stringify(link)}); if (!a) return false; a.click(); return true; })()`), true);
    const file = await until('the browser saved the attachment', async () => (await readdir(downloads)).find(
      (name) => !before.has(name) && !name.endsWith('.crdownload') && !name.startsWith('.')));
    assert.deepEqual(await readFile(join(downloads, file)), expected);
  }

  const alice = await page();
  await call('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: downloads, browserContextId: alice.browserContextId });
  await login(alice, 'Alice');
  const { cookies } = await call('Network.getCookies', { urls: [base] }, alice.sessionId);
  const session = cookies.find((cookie) => cookie.name === '__Host-session');
  assert.ok(session?.secure && session.httpOnly && session.sameSite === 'Lax' && session.path === '/' && session.domain === 'localhost');
  assert.equal(await evaluate(alice, `document.cookie.includes('__Host-session=')`), false);
  console.log('PASS browser login and Secure/HttpOnly/SameSite=Lax session cookie');

  const ownerLink = await upload(alice, ownerFile, 'browser-owner.bin');
  await download(alice, ownerLink, payload);
  const emptyLink = await upload(alice, emptyFile, 'browser-empty.bin');
  await download(alice, emptyLink, Buffer.alloc(0));
  console.log('PASS real file picker, completed uploads and exact downloads at 1 MiB and zero bytes');

  let after = observed.length;
  await click(alice, 'GETで確認');
  await waitResponse(alice, '/api/echo', 200, after);
  await contains(alice, '"demo": "1"');
  after = observed.length;
  await click(alice, 'POST + CSRF');
  await waitResponse(alice, '/api/echo', 200, after);
  after = observed.length;
  await click(alice, 'Sessionを更新');
  await waitResponse(alice, '/auth/refresh', 204, after);
  await waitResponse(alice, '/auth/me', 200, after);
  console.log('PASS browser reverse proxy with query, mutation with CSRF and session refresh');

  await admissionResults(alice, '12要求 / Queue', '/api/limited/work', '503');
  await admissionResults(alice, '12要求 / Rate', '/api/rate/ping', '429');
  console.log('PASS browser admission controls render 12 statuses including 503 for Queue and 429 for Rate');

  await click(alice, 'SSE開始');
  await contains(alice, 'SSE completed');
  await click(alice, 'WebSocket Echo');
  await contains(alice, 'WebSocket Hello through BareAppProxy');
  console.log('PASS event stream and WebSocket echo rendered in the browser');

  const bob = await page();
  await login(bob, 'Bob');
  await contains(bob, 'このユーザーの登録ファイルはありません。');
  assert.equal(await evaluate(bob, `fetch(${JSON.stringify(ownerLink)}).then(response => response.status)`), 404);
  console.log('PASS a separate logged-in browser cannot retrieve the owner attachment');

  try {
    await hookSettings(alice, 'deny');
    await choose(alice, deniedFile);
    await contains(alice, '403 ·');
    await until('the rejected attachment is pending and cannot be downloaded', () => evaluate(alice, `Array.from(document.querySelectorAll('article')).some(article => article.textContent.includes('browser-denied.bin') && article.textContent.includes('未完了') && !article.querySelector('a[download]'))`));
  } finally {
    await hookSettings(alice, 'normal');
  }
  console.log('PASS an authorization failure leaves no download action and reports 403');

  try {
    await hookSettings(alice, 'normal', true);
    const start = observed.length;
    await choose(alice, pendingFile);
    const id = await until('the file stays pending without a download action', () => evaluate(alice, `Array.from(document.querySelectorAll('article')).find(
      article => article.querySelector('strong')?.textContent === 'browser-completion-pending.bin' &&
        article.textContent.includes('未完了') && !article.querySelector('a[download]'))?.querySelector('code')?.textContent`));
    await waitResponse(alice, `/storage/files/${id}`, 201, start);
    await contains(alice, 'ストレージには保存済みです。完了通知を確認できませんでした。一覧を更新して状態を確認してください。');
    const refreshStart = observed.length;
    await click(alice, '一覧を更新');
    await waitResponse(alice, '/api/files', 200, refreshStart);
    assert.equal(await evaluate(alice, `Array.from(document.querySelectorAll('article')).some(article =>
      article.querySelector('strong')?.textContent === 'browser-completion-pending.bin' &&
      article.textContent.includes('未完了') && !article.querySelector('a[download]'))`), true);
  } finally {
    await hookSettings(alice, 'normal');
  }
  console.log('PASS a saved file with a failed completion hook is shown as pending even after refreshing the list');

  after = observed.length;
  await click(alice, 'ログアウト');
  await waitResponse(alice, '/auth/logout', 204, after);
  await contains(alice, 'デモIdPでログイン');
  assert.equal(await evaluate(alice, `fetch(${JSON.stringify(ownerLink)}).then(response => response.status)`), 401);
  assert.equal(await evaluate(bob, `fetch('/auth/me').then(response => response.status)`), 200);
  console.log('PASS logout revokes owner access while the other browser remains authenticated');
} finally {
  socket?.close();
  if (processHandle?.pid && processHandle.exitCode === null && processHandle.signalCode === null) {
    const exited = once(processHandle, 'exit');
    processHandle.kill();
    await Promise.race([exited, delay(2000)]);
    if (processHandle.exitCode === null && processHandle.signalCode === null) {
      processHandle.kill('SIGKILL');
      await exited;
    }
  }
  await rm(directory, { recursive: true, force: true, maxRetries: 5 });
}
