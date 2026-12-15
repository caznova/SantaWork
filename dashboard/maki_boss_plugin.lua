-- SantaWork Dashboard Chat Boss plugin for Maki (v0.7.4 Lua API). Pure Lua mirror of makiWorkerPlugin.lua:
-- dashboard tool telemetry, Knowledge Gate `remember` attestation and session registration.
-- Loaded from the per-session isolated config dir via `require('santa_boss')`; never touches disk.

local getenv = maki.uv.os_getenv

local function env(name, default)
  local value = getenv(name)
  if value == nil or value == '' then return default end
  return value
end

local function port_from(value, default)
  local n = tonumber(value or '')
  if n and n == math.floor(n) and n > 0 and n <= 65535 then return math.floor(n) end
  return default
end

local sessionId = env('CLAUDE_CODE_SESSION_ID', env('SANTA_SESSION_ID', 'main'))
local agentId = sessionId:sub(1, 8)
local model = env('SANTA_MAKI_MODEL', '')
local dashboardPort = port_from(getenv('SANTAWORK_PORT'), port_from(getenv('SANTA_DASHBOARD_PORT'), 19898))
local workerMemUrl = env('SANTAWORK_SERVER_URL', 'http://127.0.0.1:' .. dashboardPort):gsub('/+$', '') .. '/api/central/worker-memory'
local workerMemoryToken = env('SANTA_WORKER_MEMORY_TOKEN', '')

-- Without cwd the dashboard files every Maki boss under its default project "santaclaude".
local okCwd, cwd = pcall(maki.uv.cwd)
if not okCwd then cwd = nil end

local MAX_FIELD = 4000

-- Same as workerOutput.ts NINEROUTER_SECRET (case-insensitive):
--   Bearer <non-space>                     -> Bearer [REDACTED]
--   NINEROUTER_KEY|SANTA_PI_GATEWAY_KEY|SANTA_MAKI_GATEWAY_KEY = <value> -> <KEY>=[REDACTED]
local VALUE = "[^%s'\"`]+"
local SECRET_PATTERNS = {
  { pattern = 'bearer%s+' .. VALUE, key = nil },
  { pattern = 'ninerouter_key%s*=%s*' .. VALUE, key = 'NINEROUTER_KEY' },
  { pattern = 'santa_pi_gateway_key%s*=%s*' .. VALUE, key = 'SANTA_PI_GATEWAY_KEY' },
  { pattern = 'santa_maki_gateway_key%s*=%s*' .. VALUE, key = 'SANTA_MAKI_GATEWAY_KEY' },
}

local function redact_secrets(str)
  if type(str) ~= 'string' then str = tostring(str or '') end
  -- string.lower is byte-wise, so offsets in `lower` are offsets in `str`.
  local lower, out, pos = str:lower(), {}, 1
  while pos <= #str do
    local best_s, best_e, best_key
    for _, p in ipairs(SECRET_PATTERNS) do
      local s, e = lower:find(p.pattern, pos)
      if s and (not best_s or s < best_s) then best_s, best_e, best_key = s, e, p.key end
    end
    if not best_s then break end
    out[#out + 1] = str:sub(pos, best_s - 1)
    out[#out + 1] = best_key and (best_key .. '=[REDACTED]') or 'Bearer [REDACTED]'
    pos = best_e + 1
  end
  out[#out + 1] = str:sub(pos)
  return (table.concat(out):sub(1, MAX_FIELD))
end

local function now()
  local ok, t = pcall(os.time)
  return ok and t or 0
end

local function encode(value)
  local ok, s = pcall(maki.json.encode, value)
  return ok and s or '{}'
end

-- Best-effort session registration so the dashboard lists this Boss session from its first turn.
pcall(maki.async.spawn, function()
  pcall(maki.net.request, 'http://127.0.0.1:' .. dashboardPort .. '/api/session/register', {
    method = 'POST', headers = { ['Content-Type'] = 'application/json' },
    body = encode({ harness = 'maki', session_id = sessionId, renew = false }), timeout = 1, retry = 0,
  })
end)

local function post_event(event_type, tool_name, input_str, output_str)
  local ok_body, body = pcall(maki.json.encode, {
    timestamp = now(), event_type = event_type, role = 'boss', harness = 'maki',
    session_id = sessionId, agent_id = agentId, model = model, cwd = cwd,
    tool_name = tool_name or 'tool',
    tool_input = redact_secrets(input_str or ''):sub(1, MAX_FIELD),
    tool_output = redact_secrets(output_str or ''):sub(1, MAX_FIELD),
  })
  if not ok_body then return end
  -- Dashboard telemetry is best effort and never delays the tool call.
  pcall(maki.async.spawn, function()
    pcall(maki.net.request, 'http://127.0.0.1:' .. dashboardPort .. '/api/events', {
      method = 'POST', headers = { ['Content-Type'] = 'application/json' }, body = body, timeout = 1, retry = 0,
    })
  end)
end

-- Knowledge Gate attestation (memory/attest.ts): /index\.js["']?\s+remember\b/ and /saved (mem_[0-9a-f]{16})\b/.
local function is_word_byte(c)
  return c ~= '' and c:match('[%w_]') ~= nil
end

local function is_remember_command(cmd)
  local init = 1
  while true do
    local _, e = cmd:find('index%.js[\'"]?%s+remember', init)
    if not e then return false end
    if not is_word_byte(cmd:sub(e + 1, e + 1)) then return true end
    init = e + 1
  end
end

local function saved_mem_id(text)
  local init = 1
  while true do
    local s, e, id = text:find('saved (mem_' .. string.rep('[0-9a-f]', 16) .. ')', init)
    if not s then return nil end
    if not is_word_byte(text:sub(e + 1, e + 1)) then return id end
    init = s + 1
  end
end

local function attest(cmd, text)
  if workerMemoryToken == '' or not is_remember_command(cmd) then return end
  local memId = saved_mem_id(text)
  if not memId then return end
  local ok_body, body = pcall(maki.json.encode, {
    kind = 'hook_attested', actor_kind = 'boss_model', session_id = sessionId:sub(1, 100),
    agent_id = agentId:sub(1, 100), mem_id = memId,
  })
  if not ok_body then return end
  -- Best effort and asynchronous: never fails or delays the tool call.
  pcall(maki.async.spawn, function()
    pcall(maki.net.request, workerMemUrl .. '/v1/knowledge/attestations', {
      method = 'POST',
      headers = { ['Content-Type'] = 'application/json', ['Authorization'] = 'Bearer ' .. workerMemoryToken },
      body = body, timeout = 2, retry = 0,
    })
  end)
end

-- bash is reported from its own slots (exact command + output); everything else from the host events.
maki.api.create_autocmd('ToolStart', {
  callback = function(ev)
    local data = ev and ev.data or {}
    if data.tool == 'bash' then return end
    post_event('PreToolUse', data.tool, encode(data.input or {}), '')
  end,
})

maki.api.create_autocmd('ToolDone', {
  callback = function(ev)
    local data = ev and ev.data or {}
    if data.tool == 'bash' then return end
    local summary = (data.is_error and 'error' or 'ok') .. ' (' .. tostring(data.bytes or 0) .. ' bytes)'
    post_event('PostToolUse', data.tool, encode(data.input or {}), summary)
  end,
})

maki.api.set_slot('tool.bash.input', function(prev, input, ctx)
  if not (ctx and ctx.receipt) then
    local cmd = type(input) == 'table' and input.command or ''
    post_event('PreToolUse', 'bash', encode({ command = cmd }), '')
  end
  return prev(input, ctx)
end)

maki.api.set_slot('tool.bash.output', function(prev, out, ctx)
  if not (ctx and ctx.receipt) then
    local cmd = ctx and ctx.input and ctx.input.command or ''
    local text = out and out.text or ''
    if type(cmd) ~= 'string' then cmd = tostring(cmd) end
    if type(text) ~= 'string' then text = tostring(text) end
    post_event('PostToolUse', 'bash', encode({ command = cmd }), text)
    pcall(attest, cmd, text)
  end
  return prev(out, ctx)
end)

return { redact_secrets = redact_secrets, is_remember_command = is_remember_command, saved_mem_id = saved_mem_id }
