// A swarm worker inherits SANTA_SWARM=1 (and often a code-index token). Tests that spawn the CLI or the
// runner, or that call product code in-process, must not see that: SANTA_SWARM makes skill sync a no-op,
// and SANTA_CODE_INDEX_TOKEN wins over the token a fixture writes. Build the child env from process.env,
// drop every behaviour-changing var, then set only what this test needs.
const BEHAVIOUR_VARS = [
  'SANTA_SWARM', 'SANTA_ROLE', 'SANTA_PIPELINE_ID', 'SANTA_PARENT_SESSION', 'SANTA_PROJECT', 'SANTA_TASK_ID',
  'SANTA_RUN_ID', 'SANTA_WORKER_MEMORY_TOKEN', 'SANTA_STUDIO_HOST', 'SANTA_SKILL_RESOLVER_PORT',
  'SANTA_WORKER_MEMORY_PORT', 'SANTA_DASHBOARD_PORT', 'SANTA_NO_DELEGATE', 'SANTA_CODE_INDEX_TOKEN',
  'SANTA_CODE_INDEX_URL', 'SANTA_CODE_INDEX_PROJECT', 'SANTA_CODE_INDEX_WORKTREE', 'SANTA_TEST_CAPTURE',
  'SANTACLAUDE_ROOT', 'SANTACLAUDE_SKILL_SOURCES',
  'ANTIGRAVITY_CONVERSATION_ID', 'CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'ZCODE_SESSION_ID',
  'PI_SESSION_ID', 'PI_CODING_AGENT_DIR',
  'CLAUDE_CODE_SESSION_ID', 'CLAUDE_SESSION_ID', 'CLAUDE_CONFIG_DIR', 'CLAUDE_TOOL_NAME', 'CLAUDE_TOOL_INPUT',
  'CLAUDE_TOOL_OUTPUT', 'ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_MODEL', 'OPENCODE_API_KEY',
];

function cleanEnv(overrides = {}) {
  const env = { ...process.env };
  for (const key of Object.keys(env)) {
    if (key.startsWith('SANTA_') || BEHAVIOUR_VARS.includes(key)) delete env[key];
  }
  return Object.assign(env, overrides);
}

// Drop them from this process for the rest of the file. A test that needs one sets it afterwards;
// restoring the inherited value at the end would hand it to every test that follows.
function stripInheritedEnv() {
  for (const key of Object.keys(process.env)) {
    if (key.startsWith('SANTA_') || BEHAVIOUR_VARS.includes(key)) delete process.env[key];
  }
}

module.exports = { cleanEnv, stripInheritedEnv, BEHAVIOUR_VARS };
