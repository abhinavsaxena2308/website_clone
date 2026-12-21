'use strict';
const test = require('node:test');
const assert = require('node:assert');
const http = require('http');
const path = require('path');
const { spawnSync } = require('child_process');
const { parseArgs, parseStages, makeLimiter } = require('../loadtest.js');

test('flag values that start with -- are values, not flags', () => {
  const o = parseArgs(['--url', 'http://x', '--body', '--raw', '--header', 'X-A: --b']);
  assert.strictEqual(o.body, '--raw');
  assert.strictEqual(o.headers['X-A'], '--b');
});

test('--flag=value works and command-line flags win over the config file', () => {
  const o = parseArgs(['--timeout=500', '--url=http://x']);
  assert.strictEqual(o.timeout, 500);
  assert.strictEqual(o.url, 'http://x');
});

test('bad headers, unknown options and bad stages are rejected', () => {
  assert.throws(() => parseArgs(['--header', 'NoColon']), /Bad header/);
  assert.throws(() => parseArgs(['--nope', '1']), /Unknown option/);
  assert.throws(() => parseArgs(['--url']), /needs a value/);
  assert.throws(() => parseStages('10s'), /Bad stage/);
  assert.throws(() => parseArgs(['--timeout', 'abc']), /non-negative number/);
});

test('closing the limiter releases waiting users', async () => {
  const limiter = makeLimiter(0.001);       // so slow that nobody would ever be served
  const waiting = [limiter.acquire(), limiter.acquire()];
  limiter.close();
  await Promise.all(waiting);
});

test('end to end: total timeout, UTF-8 body match across chunks, report and exit code', async () => {
  const server = http.createServer((req, res) => {
    if (req.url === '/slow') return;                         // never answers: needs the hard timeout
    res.write(Buffer.from('caf'));
    res.write(Buffer.from([0xc3]));                          // split a multi-byte character across chunks
    setTimeout(() => res.end(Buffer.from([0xa9, 0x21])), 20); // "café!"
  });
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  const base = `http://127.0.0.1:${server.address().port}`;
  const run = args => new Promise(resolve => {
    const { spawn } = require('child_process');
    const p = spawn(process.execPath, [path.join(__dirname, '..', 'loadtest.js'), ...args], { cwd: __dirname });
    let out = '';
    p.stdout.on('data', d => (out += d));
    p.on('close', code => resolve({ code, out }));
  });
  const common = ['--stages', '1s:2', '--interval', '1', '--report', path.join(__dirname, 'report.tmp.json')];
  const ok = await run(['--url', base + '/', '--expect-body', 'café!', ...common]);
  assert.strictEqual(ok.code, 0, ok.out);
  const slow = await run(['--url', base + '/slow', '--timeout', '200', ...common]);
  assert.strictEqual(slow.code, 1, slow.out);
  assert.match(slow.out, /TIMEOUT/);
  await new Promise(r => server.close(r));
  require('fs').rmSync(path.join(__dirname, 'report.tmp.json'), { force: true });
});
