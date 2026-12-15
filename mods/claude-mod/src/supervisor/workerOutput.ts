import { redactField, redactWorkerSecrets } from './workerSecrets';
export { redactWorkerSecrets } from './workerSecrets';
import * as fs from 'fs';
import * as path from 'path';
import { randomUUID } from 'crypto';
import { WorkerTask } from '../types';
import { taskLogPath } from './pipelineState';

const MAX_LOG_LINES = 2000;

/** One live-log line is a rendered summary, never verbatim event text: pi occasionally emits one malformed
 * multi-MB NDJSON record (a ~2 MB truncated agent_end once bloated a pipeline state file to 6 MB), and the
 * full output already lands in ~/.santawork/runs/<pipelineId>/<taskId>.log. */
export const MAX_LIVE_LOG_LINE_CHARS = 2000;

export const short = (s: string, n: number) => (s.length > n ? `${s.slice(0, n)}…` : s);

/** liveLog is kept for the whole pipeline; a chatty worker must not grow it without bound. */
export function appendLog(task: WorkerTask, line: string): void {
  task.liveLog.push(short(redactWorkerSecrets(String(line)), MAX_LIVE_LOG_LINE_CHARS)); // per-line bound: one broken NDJSON line must not reach memory or disk
  if (task.liveLog.length > MAX_LOG_LINES) task.liveLog.splice(0, task.liveLog.length - MAX_LOG_LINES + 500);
}

/**
 * Claude Code prints this for every model id outside its built-in list (any 9router model) and carries on;
 * muse announces its workspace and that delegation is off in an untrusted workspace on every run.
 * None is an error: left in the log as [ERR] it reads like the cause of whatever failed next.
 */
const HARMLESS_STDERR = [/^\[claude-code:unrecognized_model\]/, /^muse: workspace root: /, /^muse: Agent delegation: auto unavailable/];
export function stderrLines(chunk: string): string[] {
  return chunk.split('\n').map(l => redactWorkerSecrets(l.trimEnd()))
    .filter(l => l.trim() && !HARMLESS_STDERR.some(rx => rx.test(l)));
}

/** 9router per-upstream/missing-model errors (e.g. 404 "No active credentials for provider: openai" / "model_not_found")
 * affect only that model/provider; relaying to another model on the same gateway succeeds. */
export const PER_MODEL_CREDENTIAL_ERROR = /No active credentials for provider:|model_not_found/i;

/** The failure is about the gateway/credentials, not the model: relaying to another model cannot help. */
export function isAuthFailure(lines: string[]): boolean {
  // Match HTTP 401/Unauthorized explicitly without matching arbitrary numbers like "401ms" or "line 401".
  return lines.some(l =>
    !PER_MODEL_CREDENTIAL_ERROR.test(l)
    && /Not logged in|Please run \/login|Invalid API key|authentication_error|\b401\s+Unauthorized\b|\bHTTP\s*401\b|\bUnauthorized\b|No active credentials/i.test(l),
  );
}

/** Atomic private outcome record. Never serialize the task itself: it contains the private prompt. */
export function writeTaskSummary(pipelineId: string, task: WorkerTask): void {
  const logPath = taskLogPath(pipelineId, task.id), file = logPath.replace(/\.log$/, '.summary.json');
  const tmp = `${file}.${randomUUID()}.tmp`, endedAt = Date.now(), startedAt = task.startedAt ?? endedAt;
  const attempts = task.attempts || [], last = attempts[attempts.length - 1];
  const title = task.prompt?.startsWith(task.title) ? task.id : task.title; // inline titles are prompt excerpts
  const reason = task.cancellation?.reason || last?.reason || (task.status === 'completed' ? 'completed' : task.liveLog[task.liveLog.length - 1] || 'failed');
  const handoff = task.liveLog.filter(l => l.startsWith('📦 handoff:')).pop();
  const summary = { taskId: task.id, title: redactWorkerSecrets(title), status: task.status,
    headSha: task.headSha, hasUncommittedChanges: task.hasUncommittedChanges,
    reason: redactWorkerSecrets(reason), startedAt, endedAt, durationMs: endedAt - startedAt,
    attempts: attempts.map(a => ({ ...a, reason: a.reason ? redactWorkerSecrets(String(a.reason)) : null })),
    worktree: { path: task.worktreeDir || null, kept: !!task.worktreeDir && fs.existsSync(task.worktreeDir) },
    handoff: handoff ? redactWorkerSecrets(handoff) : null,
    liveLog: task.liveLog.slice(-10).map(l => short(redactWorkerSecrets(String(l)), 2000)),
    finalResult: redactWorkerSecrets(task.finalResult || '').slice(0, 4000), logPath };
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(tmp, JSON.stringify(summary, redactField), { mode: 0o600, flag: 'wx' });
    fs.renameSync(tmp, file);
  } catch (err: any) {
    appendLog(task, `⚠️ task summary: ${err.code || 'write failed'}`);
    try { fs.unlinkSync(tmp); } catch (cleanup: any) {
      if (cleanup.code !== 'ENOENT') appendLog(task, `⚠️ task summary cleanup: ${cleanup.code}`);
    }
  }
}

/**
 * The full-output record of one task: ~/.santawork/runs/<pipelineId>/<taskId>.log, appended live by an
 * fs.WriteStream so nothing is buffered whole in memory and a reader sees the run while it happens. The live
 * log stays a rendered/capped view. Opening (or writing) must never fail a task: any failure becomes exactly one ⚠️ line via onWarn.
 */
export class TaskLogWriter {
  private stream: fs.WriteStream | null = null;
  private ended = false;
  private endPromise: Promise<void> | null = null;
  private warned = false;
  private stdout = '';
  private stderr = '';
  public readonly file: string;

  constructor(pipelineId: string | undefined, taskId: string, private onWarn: (message: string) => void) {
    this.file = pipelineId ? taskLogPath(pipelineId, taskId) : '';
    if (!this.file) return; // no pipeline context (direct executeScriptTask calls): no file, no warning
    try {
      fs.mkdirSync(path.dirname(this.file), { recursive: true });
      this.stream = fs.createWriteStream(this.file, { flags: 'a', mode: 0o600 });
      this.stream.on('error', (e: Error) => this.warn(e.message));
    } catch (e: any) {
      this.warn(e?.message || String(e));
    }
  }

  /** false when the file could not be opened: callers skip the 📄 line instead of advertising a dead path. */
  public get active(): boolean { return !!this.stream; }

  private warn(message: string): void {
    if (this.warned || !this.file) return; // one ⚠️ per writer
    this.warned = true;
    this.onWarn(`task log: ${message}`);
  }

  public write(chunk: string): void {
    this.deltaType = '';
    this.writeFiltered(chunk, false);
  }

  private deltaType = '';

  public writeClaude(chunk: string, flush = false): void {
    this.deltaType = 'stream_event';
    this.writeFiltered(chunk, flush);
  }

  public writePi(chunk: string, flush = false): void {
    this.deltaType = 'message_update';
    this.writeFiltered(chunk, flush);
  }

  /** Retain exact line bytes except parsed partial events. Parsing/liveness still sees everything. */
  private writeFiltered(chunk: string, flush: boolean): void {
    this.stdout += chunk;
    let end: number;
    while ((end = this.stdout.indexOf('\n')) >= 0 || (flush && this.stdout.length > 0)) {
      const line = this.stdout.slice(0, end < 0 ? undefined : end);
      this.stdout = end < 0 ? '' : this.stdout.slice(end + 1);
      if (this.deltaType) {
        try {
          const parsed = JSON.parse(line);
          if (parsed?.type === this.deltaType && !(this.deltaType === 'message_update' && parsed.assistantMessageEvent?.type === 'thinking_end')) continue;
        } catch {}
      }
      this.stream?.write(redactWorkerSecrets(line) + (end < 0 ? '' : '\n'));
    }
  }

  public writeErr(chunk: string, flush = false): void {
    if (!this.stream || (!chunk && !this.stderr)) return;
    const lines = (this.stderr + chunk).split('\n');
    this.stderr = flush ? '' : lines.pop()!;
    const output = lines.map(line => line ? `[ERR] ${redactWorkerSecrets(line)}` : '').join('\n');
    if (lines.length) this.stream.write(output + (flush ? '' : '\n'));
  }

  /** A header or footer line. */
  public line(text: string): void {
    this.stream?.write(`${redactWorkerSecrets(text)}\n`);
  }

  /**
   * The closing footer line, then the stream. Idempotent (a repeat call returns the first end's promise);
   * everything after it is dropped. The promise resolves once the footer and every buffered chunk are really
   * flushed ('finish'/'close') — a task's outcome must not settle while its file is still short — and never
   * rejects: an error settles after the one ⚠️ warn, and a bounded 5 s wait keeps a stuck filesystem from
   * hanging the task (warn once, resolve).
   */
  public end(text: string): Promise<void> {
    if (this.ended) return this.endPromise || Promise.resolve();
    this.ended = true;
    this.writeFiltered('', true);
    this.writeErr('', true);
    const stream = this.stream;
    this.stream = null;
    if (!stream) return (this.endPromise = Promise.resolve());
    this.endPromise = new Promise<void>(resolve => {
      let timer: NodeJS.Timeout | undefined;
      let done = false;
      const settle = () => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        resolve();
      };
      stream.write(`${redactWorkerSecrets(text)}\n`);
      stream.end();
      stream.once('finish', settle);
      stream.once('close', settle);
      stream.once('error', settle); // the constructor's error handler has already fired the ⚠️ warn
      timer = setTimeout(() => {
        this.warn('log flush did not finish within 5s; the file may be incomplete');
        settle();
      }, 5000);
    });
    return this.endPromise;
  }
}

/** How a worker CLI says its turn ended. agy and muse exit 0 even when the turn failed, and claude can exit 0
 * with an empty result, so the exit code cannot. */
export interface Verdict { ok: boolean; reason: string; auth?: boolean }

/** NDJSON stdout → readable log lines. Subclasses render one complete line; partial lines wait for the next chunk. */
export abstract class NdjsonLog {
  private buf = '';
  /** the CLI's terminal event arrived */
  public resultEvent = false;
  /** set by the CLI's terminal event (claude: only on a failed or empty result) */
  public verdict?: Verdict;
  /** The CLI's final answer, not the tool/progress lines kept in liveLog. */
  public finalAnswer?: string;
  /** A resumable conversation from the terminal/init event, if the CLI supplied one. */
  public sessionId?: string;
  /** Complete stdout lines, including events that render no live-log text. */
  public completedLines = 0;
  /** Set on a non-retryable API error, even when it appears before a result event. */
  public terminalError?: string;
  /** Only this attempt's stderr and structurally identified CLI errors, never rendered task content. */
  public diagnostics: string[] = [];
  private stderrBuf = '';
  /** P1 repetition-loop guard sink: receives ONLY assistant prose (never tool results or raw stdout),
   *  wired by the runner to a RepetitionDetector. */
  public assistantTextSink?: (text: string) => void;

  /** Notify the repetition detector about assistant text; a no-op without a sink. */
  protected emitAssistantText(text: string): void {
    const t = text.trim();
    if (t && this.assistantTextSink) this.assistantTextSink(t);
  }

  public feedStderr(chunk: string): void {
    this.stderrBuf += chunk;
    let i: number;
    while ((i = this.stderrBuf.indexOf('\n')) >= 0) {
      this.diagnostic(this.stderrBuf.slice(0, i));
      this.stderrBuf = this.stderrBuf.slice(i + 1);
    }
  }

  public flushStderr(): void {
    this.diagnostic(this.stderrBuf);
    this.stderrBuf = '';
  }

  protected diagnostic(...values: unknown[]): void {
    const text = values.filter(v => v != null).map(v => typeof v === 'string' ? v : JSON.stringify(v)).join('\n').trim();
    if (text) this.diagnostics.push(text);
  }

  public feed(chunk: string): string[] {
    this.buf += chunk;
    const out: string[] = [];
    let i: number;
    while ((i = this.buf.indexOf('\n')) >= 0) {
      const line = this.buf.slice(0, i).trim();
      this.buf = this.buf.slice(i + 1);
      if (line) { this.completedLines++; out.push(...this.render(line)); }
    }
    return out;
  }

  /** Whatever is left when the stream closes without a trailing newline. */
  public flush(): string[] {
    const rest = this.buf.trim();
    this.buf = '';
    if (rest) this.completedLines++;
    return rest ? this.render(rest) : [];
  }

  protected abstract render(line: string): string[];

  /** assistant text streamed as deltas, emitted as one line once the message (or turn) is complete */
  protected text = '';
  private textFedOffset = 0;

  /**
   * Append a streaming text delta and incrementally feed complete word-bounded chunks
   * to the repetition detector so single-message loops are caught mid-stream.
   */
  protected appendTextDelta(delta: string): void {
    if (!delta) return;
    this.text += delta;
    while (this.text.length - this.textFedOffset >= 256) {
      let cut = -1;
      for (let i = this.text.length - 1; i >= this.textFedOffset + 128; i--) {
        if (/\s/.test(this.text[i])) {
          cut = i + 1;
          break;
        }
      }
      if (cut < 0) {
        if (this.text.length - this.textFedOffset >= 512) {
          cut = this.text.length;
        } else {
          break;
        }
      }
      this.emitAssistantText(this.text.slice(this.textFedOffset, cut));
      this.textFedOffset = cut;
    }
  }

  /**
   * Flush a completed message (e.g. Pi `message_end`), emitting only the unsent tail
   * when chunks were already streamed so completed messages are never double-fed.
   */
  protected finishStreamedMessage(joined: string): void {
    // A terminal message may replace the streamed text. Never drop its prefix using a stale offset.
    const unsent = this.textFedOffset > 0 && joined.startsWith(this.text.slice(0, this.textFedOffset))
      ? joined.slice(this.textFedOffset) : joined;
    this.resetStreamedText();
    this.emitAssistantText(unsent);
  }

  protected resetStreamedText(): void {
    this.text = '';
    this.textFedOffset = 0;
  }

  protected takeText(): string[] {
    const t = this.text.trim();
    const unsent = this.text.slice(this.textFedOffset);
    this.resetStreamedText();
    if (!t) return [];
    this.emitAssistantText(unsent);
    return [t];
  }
}

const TERMINAL_API_ERROR = /context window limit|context_length_exceeded|prompt is too long|maximum context length|insufficient_quota|exceeded your (?:current )?quota|credit balance is too low|usage limit reached/i;

/** First matching line only; transient rate limits and overloaded retries are not terminal. */
export function terminalApiError(text: string): string | undefined {
  return text.split(/\r?\n/).map(line => line.trim()).find(line => TERMINAL_API_ERROR.test(line));
}

/** Claude stream-json stdout: complete events provide progress; assistant text and tools provide live-log lines. */
export class StreamJsonLog extends NdjsonLog {
  /** any assistant text or tool_use seen: a turn that did work may end without final prose */
  private sawContent = false;

  protected render(line: string): string[] {
    let ev: any;
    try { ev = JSON.parse(line); } catch { return [short(line, MAX_LIVE_LOG_LINE_CHARS)]; } // not an event (older CLI, plain text): keep it, bounded like appendLog
    if (typeof ev?.session_id === 'string') this.sessionId = ev.session_id;
    if (ev?.type === 'assistant') {
      if (ev.is_api_error_message === true) this.diagnostic(ev.error, ev.status, ev.status_code);
      const out: string[] = [];
      for (const b of ev.message?.content || []) {
        if (b?.type === 'tool_use') this.sawContent = true;
        if (b?.type === 'text' && String(b.text || '').trim()) {
          this.sawContent = true;
          const text = String(b.text).trim();
          this.emitAssistantText(text); // P1: assistant prose → repetition detector, never tool output
          if (ev.is_api_error_message === true) this.diagnostic(text);
          // Only Claude Code's own API Error lines are terminal; worker prose can mention the same limits.
          const apiErrorLines = text.split(/\r?\n/).filter(line => line.trim().startsWith('API Error'));
          this.terminalError ||= terminalApiError(apiErrorLines.join('\n'));
          out.push(text);
        }
        else if (b?.type === 'tool_use') out.push(`🔧 ${b.name}: ${short(JSON.stringify(b.input ?? {}), 200)}`);
      }
      return out;
    }
    if (ev?.type === 'error' || (ev?.type === 'system' && /^(?:api_error|error)$/.test(ev.subtype))) {
      this.diagnostic(ev.error, ev.errors, ev.message, ev.status, ev.status_code);
    }
    if (ev?.type === 'result') {
      this.resultEvent = true;
      if (ev.is_error || /^error(?:_|$)/.test(ev.subtype)) {
        this.diagnostic(ev.result, ev.error, ev.errors, ev.status, ev.status_code);
        const reason = String(ev.result || (Array.isArray(ev.errors) ? ev.errors.join('\n') : ev.errors)
          || ev.error?.message || ev.subtype || 'worker reported an error');
        this.verdict = { ok: false, reason };
        this.terminalError ||= terminalApiError(reason);
        return [`❌ ${short(reason, 500)}`];
      }
      if (typeof ev.result === 'string') this.finalAnswer = ev.result;
      // exit 0 + is_error false + nothing produced (seen: gpt-6-astra[1m] via 9router) is not a success
      const tokens = ev.usage?.output_tokens;
      const empty = typeof ev.result !== 'string' || !ev.result.trim();
      if (empty && (tokens === 0 || (typeof tokens !== 'number' && !this.sawContent))) {
        const reason = `empty result: the model returned no text (output_tokens ${tokens ?? 'absent'})`;
        this.verdict = { ok: false, reason };
        return [`❌ ${reason}`];
      }
    }
    return [];
  }
}
