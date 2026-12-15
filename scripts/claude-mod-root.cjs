'use strict';

const fs = require('node:fs');
const path = require('node:path');

// Adapters need to locate Core before its compiled path resolver can be loaded.
module.exports = function claudeModRoot(santaRoot, env = process.env) {
  if (env.SANTA_CLAUDE_MOD_ROOT) return env.SANTA_CLAUDE_MOD_ROOT;
  const current = path.join(santaRoot, 'mods', 'claude-mod');
  const legacy = path.join(santaRoot, 'claude-mod');
  return fs.existsSync(current) || !fs.existsSync(legacy) ? current : legacy;
};
