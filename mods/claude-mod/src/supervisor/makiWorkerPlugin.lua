-- SantaClaude swarm worker plugin for Maki (v0.7.4 Lua API). Pure Lua mirror of piWorkerExtension.ts:
-- dashboard tool telemetry, Knowledge Gate `remember` attestation and the staged-skill allowlist.
-- Loaded from the per-attempt isolated config dir via `require('santa_worker')`; never touches disk.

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

local sessionId = env('SANTA_PARENT_SESSION', 'main')
local rawTaskId = env('SANTA_TASK_ID', '')
local subId = 'w-' .. rawTaskId
local agentId = sessionId:sub(1, 8) .. ':' .. subId:sub(1, 8)
local model = env('SANTA_MAKI_MODEL_BADGE', nil) or env('SANTA_MAKI_MODEL', '')
local serverUrl = env('SANTAWORK_SERVER_URL', env('SANTAWORK_URL', '')):gsub('/+$', '')
if not serverUrl:match('^https?://[^/]+') then
  local port = port_from(env('SANTAWORK_PORT', getenv('SANTA_DASHBOARD_PORT')), 19898)
  serverUrl = 'http://127.0.0.1:' .. port
end
local authToken = env('SANTAWORK_AUTH_TOKEN', '')
local explicitMemUrl = env('SANTA_WORKER_MEMORY_URL', ''):gsub('/+$', '')
local attestUrl = (explicitMemUrl:match('^https?://[^/]+') and explicitMemUrl or (serverUrl .. '/api/central/worker-memory'))
  .. '/v1/knowledge/attestations'
-- A swarm worker only ever uses its own run token; it never falls back to the boss's token file.
local workerMemoryToken = env('SANTA_WORKER_MEMORY_TOKEN', '')

local MAX_FIELD = 4000

local function redact_secrets(str)
  if type(str) ~= 'string' then str = tostring(str or '') end
  local lower = str:lower():gsub('\\[rnt]', ' '):gsub('\\', '')
  if lower:find('bearer%s+') or lower:find('authorization%s+') then return '[REDACTED]' end
  for field in lower:gmatch([=[%f[%w_-]([%w_-]+)["']?%s*[:=]]=]) do
    local key = field:gsub('[_-]', '')
    if key:match('key$') or key:match('token$') or key:match('authorization$')
        or key:match('secret$') or key:match('passw%a*$') or key:match('credentials?$')
        or key:match('accesskeyid$') or key == 'sshauthsock' then
      return '[REDACTED]'
    end
  end
  return str:sub(1, MAX_FIELD)
end

local function now()
  local ok, t = pcall(os.time)
  return ok and t or 0
end

local function post_event(event_type, tool_name, input_str, output_str)
  local ok_body, body = pcall(maki.json.encode, {
    timestamp = now(), event_type = event_type, role = 'swarm', session_id = redact_secrets(sessionId), agent_id = redact_secrets(agentId),
    model = redact_secrets(model), worker_cli = 'maki', tool_name = redact_secrets(tool_name or 'tool'),
    tool_input = redact_secrets(input_str or ''),
    tool_output = redact_secrets(output_str or ''),
  })
  if not ok_body then return end
  -- Dashboard telemetry is best effort and never delays the tool call.
  pcall(maki.async.spawn, function()
    local headers = { ['Content-Type'] = 'application/json' }
    if authToken ~= '' then headers['Authorization'] = 'Bearer ' .. authToken end
    pcall(maki.net.request, serverUrl .. '/api/events', {
      method = 'POST', headers = headers, body = body, timeout = 1, retry = 0,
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
    kind = 'hook_attested', actor_kind = 'swarm', session_id = sessionId:sub(1, 100),
    agent_id = agentId:sub(1, 100), mem_id = memId,
  })
  if not ok_body then return end
  local headers = { ['Content-Type'] = 'application/json', ['Authorization'] = 'Bearer ' .. workerMemoryToken }
  if authToken ~= '' then headers['X-SantaWork-Token'] = authToken end
  pcall(maki.net.request, attestUrl, {
    method = 'POST', headers = headers,
    body = body, timeout = 2, retry = 0,
  })
end

local function encode(value)
  local ok, s = pcall(maki.json.encode, value)
  return ok and s or '{}'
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

-- Staged task skills only: the skill tool also discovers ~/.claude/skills and project skill dirs.
local allowedRaw = env('SANTA_MAKI_ALLOWED_SKILLS', '')
if allowedRaw ~= '' then
  local allowed = {}
  for name in allowedRaw:gmatch('[^,]+') do
    local trimmed = name:match('^%s*(.-)%s*$')
    if trimmed ~= '' then allowed[trimmed] = true end
  end
  maki.api.set_slot('tool.skill.input', function(prev, input, ctx)
    local name = type(input) == 'table' and input.name or nil
    if type(name) ~= 'string' or not allowed[name] then
      return nil, 'skill not allowed for this swarm task'
    end
    return prev(input, ctx)
  end)
end

return { redact_secrets = redact_secrets, is_remember_command = is_remember_command, saved_mem_id = saved_mem_id }
