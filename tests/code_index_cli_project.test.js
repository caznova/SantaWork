// Exercise project/worktree selection through the built read-only CLI and its real MCP request path.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const { execFileSync, spawn } = require('node:child_process');
const { cleanEnv } = require('./helpers/env');

test('code-index CLI can target another indexed project safely', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'santa-code-index-project-'));
  const home = path.join(root, 'home');
  const cwd = path.join(root, 'AnotherRepo');
  const calls = [];
  fs.mkdirSync(home);
  fs.mkdirSync(cwd);
  execFileSync('git', ['init', '-q'], { cwd });
  const server = http.createServer((req, res) => {
    let body = '';
    req.setEncoding('utf8');
    req.on('data', chunk => body += chunk);
    req.on('end', () => {
      const payload = JSON.parse(body);
      const { name, arguments: args } = payload.params;
      calls.push({ name, args });
      const text = name === 'list_projects'
        ? JSON.stringify([
          { project_id: 'otherrepo', worktree_id: 'main' },
          { project_id: 'webapp', worktree_id: 'main' },
          { project_id: 'webapp', worktree_id: 'feature' },
          { project_id: 'webapp', worktree_id: 'remote-main' },
        ])
        : 'FrontendModel.cs:27';
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ jsonrpc: '2.0', id: payload.id,
        result: { content: [{ type: 'text', text }] } }));
    });
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(async () => {
    await new Promise(resolve => server.close(resolve));
    fs.rmSync(root, { recursive: true, force: true });
  });
  const port = server.address().port;
  const configDir = path.join(home, '.santaclaude', 'code-index');
  fs.mkdirSync(configDir, { recursive: true });
  fs.writeFileSync(path.join(configDir, 'host.json'), JSON.stringify({ worktree_id: 'remote-main', source_instance: 'remote' }));
  for (const projectId of ['otherrepo', 'anotherrepo']) {
    fs.writeFileSync(path.join(configDir, `${projectId}.json`), JSON.stringify({
      server_url: `http://127.0.0.1:${port}`, project_id: projectId, worktree_id: 'main',
    }));
  }
  const entry = path.resolve(__dirname, '../mods/claude-mod/dist/index.js');
  const runCli = (args, envOverrides = {}) => new Promise(resolve => {
    const childEnv = cleanEnv({ HOME: home, SANTA_CODE_INDEX_TOKEN: 'q-test',
      SANTA_CODE_INDEX_URL: `http://127.0.0.1:${port}`, SANTA_CODE_INDEX_PROJECT: 'otherrepo', SANTA_CODE_INDEX_WORKTREE: 'main',
      ...envOverrides });
    if (envOverrides.SANTA_CODE_INDEX_URL === '') {
      childEnv.SANTA_CODE_INDEX_URL = '';
      childEnv.SANTA_CODE_INDEX_PROJECT = '';
      childEnv.SANTA_CODE_INDEX_WORKTREE = '';
    }
    const child = spawn(process.execPath, [entry, 'code-index', ...args], {
      cwd, env: childEnv,
    });
    let stdout = '', stderr = '';
    child.stdout.on('data', chunk => stdout += chunk);
    child.stderr.on('data', chunk => stderr += chunk);
    child.on('close', code => resolve({ code, stdout, stderr }));
  });

  const crossProject = await runCli(['def', '--project', 'webapp', 'Assets/WebApp/Frontend/Runtime/FrontendFlow.cs', '38', '43']);
  assert.equal(crossProject.code, 0, crossProject.stderr);
  assert.match(crossProject.stdout, /FrontendModel\.cs:27/);
  assert.deepEqual(calls.slice(0, 2).map(call => call.name), ['list_projects', 'lsp_definition']);
  assert.deepEqual(calls[1].args, { project_id: 'webapp', worktree_id: 'main',
    path: 'Assets/WebApp/Frontend/Runtime/FrontendFlow.cs', line: 38, col_utf16: 43 });

  const unknown = await runCli(['def', '--project', 'missing', 'a.cs', '1', '0']);
  assert.equal(unknown.code, 1);
  assert.match(unknown.stderr, /unknown project.*otherrepo.*webapp/i);
  assert.equal(calls.length, 3, 'unknown project is rejected after listing projects but before a project-scoped query');
  assert.equal(calls[2].name, 'list_projects');

  const taskId = await runCli(['def', '--project', 'task_x', 'a.cs', '1', '0']);
  assert.equal(taskId.code, 1);
  assert.match(taskId.stderr, /task_.*not allowed/i);
  const taskWorktree = await runCli(['def', '--project', 'webapp', '--worktree', 'task_x', 'a.cs', '1', '0']);
  assert.equal(taskWorktree.code, 1);
  assert.match(taskWorktree.stderr, /task_.*not allowed/i);
  assert.equal(calls.length, 3, 'task_* ids are rejected before contacting the server');

  const alternateWorktree = await runCli(['def', '--project', 'webapp', '--worktree', 'feature', 'a.cs', '1', '0']);
  assert.equal(alternateWorktree.code, 0, alternateWorktree.stderr);
  assert.deepEqual(calls.at(-1).args, { project_id: 'webapp', worktree_id: 'feature', path: 'a.cs', line: 1, col_utf16: 0 });

  const envTarget = await runCli(['def', 'a.cs', '1', '0']);
  assert.equal(envTarget.code, 0, envTarget.stderr);
  assert.deepEqual(calls.at(-1).args, { project_id: 'otherrepo', worktree_id: 'main', path: 'a.cs', line: 1, col_utf16: 0 });

  const flagBeatsEnv = await runCli(['def', '--project', 'webapp', 'a.cs', '1', '0'],
    { SANTA_CODE_INDEX_PROJECT: 'otherrepo', SANTA_CODE_INDEX_WORKTREE: 'main' });
  assert.equal(flagBeatsEnv.code, 0, flagBeatsEnv.stderr);
  assert.deepEqual(calls.at(-1).args, { project_id: 'webapp', worktree_id: 'main', path: 'a.cs', line: 1, col_utf16: 0 });

  const hostDefault = await runCli(['def', '--project', 'webapp', 'a.cs', '1', '0'],
    { SANTA_CODE_INDEX_URL: '', SANTA_CODE_INDEX_PROJECT: '', SANTA_CODE_INDEX_WORKTREE: '' });
  assert.equal(hostDefault.code, 0, hostDefault.stderr);
  assert.deepEqual(calls.at(-1).args, { project_id: 'webapp', worktree_id: 'remote-main', path: 'a.cs', line: 1, col_utf16: 0 });

  const flagBeatsHost = await runCli(['def', '--project', 'webapp', '--worktree', 'feature', 'a.cs', '1', '0'],
    { SANTA_CODE_INDEX_URL: '', SANTA_CODE_INDEX_PROJECT: '', SANTA_CODE_INDEX_WORKTREE: '' });
  assert.equal(flagBeatsHost.code, 0, flagBeatsHost.stderr);
  assert.deepEqual(calls.at(-1).args, { project_id: 'webapp', worktree_id: 'feature', path: 'a.cs', line: 1, col_utf16: 0 });

  fs.unlinkSync(path.join(configDir, 'host.json'));
  const cwdTarget = await runCli(['def', 'a.cs', '1', '0'],
    { SANTA_CODE_INDEX_URL: '', SANTA_CODE_INDEX_PROJECT: '', SANTA_CODE_INDEX_WORKTREE: '' });
  assert.equal(cwdTarget.code, 0, cwdTarget.stderr);
  assert.deepEqual(calls.at(-1).args, { project_id: 'anotherrepo', worktree_id: 'main', path: 'a.cs', line: 1, col_utf16: 0 });
});
