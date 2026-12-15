import * as fs from 'fs';
import * as path from 'path';
import { santaworkHome } from '../supervisor/configBootstrap';
import { createHash, randomUUID } from 'crypto';

const MAX_SPOOL_LINE = 4096;

export type MailClaim = Readonly<{
  root: string;
  sessionId: string;
  file: string;
  additionalContext: string;
  managed: boolean;
}>;

function busRoot(home = process.env.HOME || ''): string {
  return path.join(santaworkHome(process.env, home), 'agent-bus');
}

function countError(root: string): void {
  try {
    fs.mkdirSync(root, { recursive: true });
    fs.appendFileSync(path.join(root, 'hook-errors.count'), '1\n', { encoding: 'utf8', flag: 'a' });
  } catch { /* hook failures must not affect Claude Code */ }
}

/** The only work when disabled is one stat of client.json. */
function enabledBus(): string | null {
  const root = busRoot();
  const configPath = path.join(root, 'client.json');
  try {
    // One stat is the complete disabled path, including SANTA_BUS=0.
    fs.statSync(configPath);
    if (process.env.SANTA_BUS === '0') return null;
    const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
    return config?.enabled === true ? root : null;
  } catch (error: any) {
    if (error?.code === 'ENOENT') return null;
    countError(root);
    return null;
  }
}

function safeSessionId(value: unknown): string {
  const id = typeof value === 'string' ? value : '';
  return /^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$/.test(id) ? id : '';
}

function appendSpool(root: string, record: Record<string, unknown>): void {
  const line = JSON.stringify({ id: randomUUID(), ts: Date.now() / 1000, ...record });
  if (Buffer.byteLength(line) + 1 > MAX_SPOOL_LINE) throw new Error('spool line exceeded write limit');
  const spool = path.join(root, 'spool.jsonl');
  fs.mkdirSync(root, { recursive: true });
  const fd = fs.openSync(spool, fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_APPEND, 0o600);
  try {
    if (fs.writeSync(fd, `${line}\n`) !== Buffer.byteLength(line) + 1) throw new Error('short mail spool write');
  } finally { fs.closeSync(fd); }
}

interface DeliveryItem {
  id: string;
  text: string;
}

const active = new WeakSet<MailClaim>();

function currentKeyGen(root: string): string | null {
  try {
    const cfg = JSON.parse(fs.readFileSync(path.join(root, 'client.json'), 'utf8'));
    if (typeof cfg?.host === 'string' && cfg.host && typeof cfg?.mail_key === 'string' && cfg.mail_key) {
      return createHash('sha256').update(`mail-key-gen:${cfg.host}:${cfg.mail_key}`).digest('hex').slice(0, 32);
    }
  } catch { /* unreadable config handled by caller */ }
  return null;
}

export function claimPendingMail(payload: { session_id?: string }): MailClaim | undefined {
  const root = enabledBus();
  const sessionId = safeSessionId(payload?.session_id);
  if (!root || !sessionId) return;
  const deliver = path.join(root, 'deliver', `${sessionId}.json`);
  const file = `${sessionId}.${process.pid}_${randomUUID()}.taken`;
  const claimed = path.join(root, 'deliver', file);
  try {
    fs.renameSync(deliver, claimed);
    const doc = JSON.parse(fs.readFileSync(claimed, 'utf8'));
    const items: DeliveryItem[] = doc.items;
    if (doc.v !== 1 || doc.session_id !== sessionId || !Array.isArray(items) || !items.length ||
        items.some(item => typeof item.id !== 'string' || typeof item.text !== 'string' || !item.text)) {
      throw new Error('invalid delivery cache');
    }
    let additionalContext = items.map(item => item.text).join('\n\n');
    const footer = doc.managed === true && doc.reply_footer;
    if (doc.managed === true && doc.reply_token && !footer) {
      fs.renameSync(claimed, `${claimed}.released`);
      return;
    }
    let reply = typeof footer?.receive_only === 'string' ? footer.receive_only : '';
    if (doc.reply_token && footer && typeof footer.authenticated === 'string' && footer.authenticated) {
      const dir = path.join(root, 'sessions');
      const tmp = path.join(dir, `.${randomUUID()}`);
      try {
        if (typeof doc.reply_token !== 'string' || !/^[0-9a-f]{64}$/.test(doc.reply_token)) throw new Error('Invalid reply credential');
        const current = () => {
          if (typeof footer.lifetime !== 'string') return false;
          if (JSON.parse(fs.readFileSync(path.join(root, 'deliver', `${sessionId}.lifetime`), 'utf8')) !== footer.lifetime) return false;
          if (fs.existsSync(path.join(root, 'pending_rotation.json'))) return false;
          const expectedGen = currentKeyGen(root);
          const genPath = path.join(root, 'deliver', '.key_gen');
          let sidecarGen: string | null = null;
          if (fs.existsSync(genPath)) sidecarGen = JSON.parse(fs.readFileSync(genPath, 'utf8'));
          if (expectedGen !== null || sidecarGen !== null || footer.key_gen !== undefined) {
            if (typeof footer.key_gen !== 'string' || !/^[0-9a-f]{32}$/.test(footer.key_gen)) return false;
            if (expectedGen !== null && footer.key_gen !== expectedGen) return false;
            if (sidecarGen !== null && footer.key_gen !== sidecarGen) return false;
          }
          return true;
        };
        if (!current()) throw new Error('Expired reply credential');
        fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
        try {
          fs.writeFileSync(tmp, doc.reply_token, { flag: 'wx', mode: 0o600 });
          fs.renameSync(tmp, path.join(dir, `${sessionId}.reply`));
          if (current()) reply = footer.authenticated;
        } finally { fs.rmSync(tmp, { force: true }); }
      } catch {
        countError(root);
      }
    }
    additionalContext += reply;
    const handle = Object.freeze({ root, sessionId, file, managed: doc.managed === true, additionalContext });
    active.add(handle);
    return handle;
  } catch (err: any) {
    if (err.code !== 'ENOENT') countError(root);
    return;
  }
}

export function acknowledgeMailClaim(handle: MailClaim) {
  if (!active.delete(handle)) return;
  const { root, sessionId, file } = handle;
  try { appendSpool(root, { type: 'delivered', session_id: sessionId, file }); }
  catch (err) { countError(root); console.error('Mail acknowledgement failed:', err); }
}

export function releaseMailClaim(handle: MailClaim) {
  if (!active.delete(handle)) return;
  const { root, sessionId, file, managed } = handle;
  const claimed = path.join(root, 'deliver', file);
  try {
    if (!managed) {
      try {
        fs.linkSync(claimed, path.join(root, 'deliver', `${sessionId}.json`));
        fs.unlinkSync(claimed);
        return;
      } catch (err: any) { if (err.code !== 'EEXIST') throw err; }
    }
    fs.renameSync(claimed, `${claimed}.released`);
  } catch (err) { countError(root); console.error('Mail release failed:', err); }
}
