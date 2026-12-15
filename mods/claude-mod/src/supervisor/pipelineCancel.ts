import * as fs from 'fs';
import { pipelineStatePath } from './pipelineState';
import { parentSessionId } from '../memory/memoryContext';

export interface CancelRequest { task: string | null; reason: string; by: string; at: string }
export const cancelPath = (id: string) => pipelineStatePath(id).replace(/\.json$/, '.cancel.json');

/** Publish a complete request without overwriting another operator's unconsumed request. */
export function requestCancel(args: string[]): string {
  const [id, ...flags] = args;
  let task: string | null = null, reason = '';
  for (let i = 0; i < flags.length; i += 2) {
    if (!flags[i + 1] || !['--task', '--reason'].includes(flags[i])) throw new Error('usage: cancel <pipelineId> [--task <taskId>] --reason "<text>"');
    if (flags[i] === '--task') task = flags[i + 1]; else reason = flags[i + 1].trim();
  }
  if (!reason || [...reason].length > 200) throw new Error('--reason is required (1–200 characters)');
  if (!id || !/^[a-zA-Z0-9_-][a-zA-Z0-9._-]*$/.test(id)) throw new Error('invalid pipeline id');
  const file = pipelineStatePath(id);
  if (!fs.existsSync(file)) throw new Error(`unknown pipeline ${id}`);
  const state = JSON.parse(fs.readFileSync(file, 'utf8'));
  if (['completed', 'failed'].includes(state.status)) throw new Error(`pipeline ${id} is finished`);
  if (!Number.isInteger(state.runner_pid) || state.runner_pid <= 1) throw new Error('runner is not alive');
  try { process.kill(state.runner_pid, 0); }
  catch (err: any) { if (err.code !== 'EPERM') throw new Error('runner is not alive'); }
  if (task !== null) {
    const target = state.tasks?.find((t: any) => t.id === task);
    if (!target) throw new Error(`unknown task ${task}`);
    if (['completed', 'failed'].includes(target.status)) throw new Error(`task ${task} is finished`);
  }
  const session = parentSessionId();
  const request: CancelRequest = { task, reason, by: session ? `cli (${session})` : 'cli', at: new Date().toISOString() };
  const marker = cancelPath(id), tmp = `${marker}.${process.pid}.tmp`;
  try {
    fs.writeFileSync(tmp, JSON.stringify(request), { flag: 'wx', mode: 0o600 });
    fs.linkSync(tmp, marker); // atomic no-clobber publication, including concurrent CLI callers
  } catch (err: any) {
    if (err.code === 'EEXIST') throw new Error('cancellation already pending; retry after it is consumed');
    throw err;
  } finally { if (fs.existsSync(tmp)) fs.unlinkSync(tmp); }
  return `Cancellation requested: pipeline ${id}${task ? ` task ${task}` : ' (all tasks)'} by ${request.by}: ${reason}`;
}

export function consumeCancel(id: string): CancelRequest | undefined {
  const file = cancelPath(id);
  try { fs.renameSync(file, `${file}.done`); }
  catch (err: any) { if (err.code === 'ENOENT') return; throw err; }
  const request = JSON.parse(fs.readFileSync(`${file}.done`, 'utf8')) as CancelRequest;
  if ((request.task !== null && typeof request.task !== 'string') || typeof request.reason !== 'string'
      || !request.reason.trim() || [...request.reason].length > 200 || typeof request.by !== 'string' || !request.by
      || typeof request.at !== 'string') throw new Error('invalid cancellation marker');
  return request;
}

/** PID-scoped marker: a late dashboard click cannot attribute a later relay's death. */
export function consumeRelay(id: string, task: string, pid: number): string | undefined {
  const file = `${pipelineStatePath(id)}.${pid}.relay.json`;
  try {
    const marker = JSON.parse(fs.readFileSync(file, 'utf8'));
    fs.unlinkSync(file);
    if (marker.task === task && marker.pid === pid && marker.action === 'relay' && marker.by === 'dashboard') {
      return 'killed from the dashboard (relay)';
    }
  } catch (err: any) { if (err.code !== 'ENOENT') throw err; }
}
