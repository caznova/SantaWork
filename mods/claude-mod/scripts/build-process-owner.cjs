const { mkdirSync } = require('node:fs');
const { join } = require('node:path');
const { spawnSync } = require('node:child_process');
// The ownership reader is macOS-specific. Other platforms fail closed at runtime.
if (process.platform === 'darwin') {
  const output = join(__dirname, '../dist/supervisor');
  mkdirSync(output, { recursive: true });
  const result = spawnSync('/usr/bin/clang', ['-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
    join(__dirname, '../native/processOwner.c'), '-o', join(output, 'process-owner')], { stdio: 'inherit' });
  if (result.error) console.error('process-owner compiler unavailable:', result.error.code);
  process.exitCode = result.status === 0 ? 0 : 1;
}
