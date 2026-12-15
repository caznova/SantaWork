import * as http from 'http';
import { attestationForToolCall } from '../memory/attest';
import { SantaServicesBridge } from '../services/bridgeClient';
import { redactWorkerSecrets } from './workerOutput';

/** Explicitly loaded even with Pi's ambient extension discovery disabled. */
function santaPiWorkerExtension(pi: any): void {
  const sessionId = process.env.SANTA_PARENT_SESSION || 'main';
  const rawTaskId = process.env.SANTA_TASK_ID || '';
  const subId = `w-${rawTaskId}`;
  const agentId = `${sessionId.slice(0, 8)}:${subId.slice(0, 8)}`;
  const model = process.env.SANTA_PI_MODEL_BADGE || process.env.SANTA_PI_MODEL || '', maxTurns = Number(process.env.SANTA_PI_MAX_TURNS);
  const serverUrl = (process.env.SANTAWORK_SERVER_URL || '').trim();
  let host = '127.0.0.1';
  let port = 19898;
  if (serverUrl) {
    try { const u = new URL(serverUrl); host = u.hostname; port = Number(u.port) || (u.protocol === 'https:' ? 443 : 80); } catch { /* defaults */ }
  } else {
    const configuredPort = Number(process.env.SANTAWORK_PORT || process.env.SANTA_DASHBOARD_PORT);
    if (Number.isInteger(configuredPort) && configuredPort > 0 && configuredPort <= 65535) port = configuredPort;
  }
  const authToken = (process.env.SANTAWORK_AUTH_TOKEN || '').trim();
  const commands = new Map<string, string>();
  let turns = 0;

  function post(eventType: string, toolName: string, input: string, output = ''): void {
    const body = JSON.stringify({ timestamp: Date.now() / 1000, event_type: eventType, role: 'swarm',
      session_id: sessionId, agent_id: agentId, model, worker_cli: 'pi', tool_name: toolName,
      tool_input: redactWorkerSecrets(input).slice(0, 4000), tool_output: redactWorkerSecrets(output).slice(0, 4000) });
    const req = http.request({ hostname: host, port, path: '/api/events', method: 'POST', agent: false,
      headers: { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body),
        ...(authToken ? { Authorization: `Bearer ${authToken}` } : {}) } }, res => res.resume());
    const timer = setTimeout(() => req.destroy(), 700).unref();
    req.once('socket', socket => socket.unref());
    req.once('close', () => clearTimeout(timer));
    req.on('error', () => { /* dashboard telemetry is best effort */ });
    req.end(body);
  }

  pi.on('turn_start', () => { turns++; });
  pi.on('tool_call', (event: any) => {
    post('PreToolUse', event.toolName, JSON.stringify(event.input || {}));
    if (maxTurns > 0 && turns > maxTurns) return { block: true, reason: 'maxTurns reached' };
    if (event.toolName === 'bash' && typeof event.input?.command === 'string') commands.set(event.toolCallId, event.input.command);
  });
  pi.on('tool_execution_end', async (event: any) => {
    const cmd = commands.get(event.toolCallId);
    commands.delete(event.toolCallId);
    const result = event.result;
    const text = Array.isArray(result?.content) ? result.content.filter((c: any) => c?.type === 'text').map((c: any) => c.text).join('\n')
      : typeof result === 'string' ? result : JSON.stringify(result ?? '');
    post('PostToolUse', event.toolName, cmd ? JSON.stringify({ command: cmd }) : '', text);
    if (event.toolName !== 'bash' || !cmd) return;
    const att = attestationForToolCall({ tool_name: 'Bash', tool_input: { command: cmd }, tool_response: text }, 'swarm', agentId, sessionId);
    if (!att) return;
    let timer: NodeJS.Timeout | undefined;
    try {
      await Promise.race([new SantaServicesBridge().attest(att, 1200),
        new Promise<void>(resolve => { timer = setTimeout(resolve, 1200).unref(); })]);
    } finally { clearTimeout(timer); }
  });
}

export = santaPiWorkerExtension;
