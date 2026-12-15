import { StringDecoder } from 'string_decoder';

const credential = /(?:[\w-]{1,128}[_-])?(?:token|secret|password|passwd|key|apiKey|gatewayKey|access[_-]?key[_-]?id|authToken|accessToken|refreshToken|privateKey|clientSecret|memoryKey|ninerouterKey|(?:santa)?(?:maki|pi)gatewayKey)/;
const secretField = new RegExp(`^(?:${credential.source}|authorization|google_application_credentials|ssh_auth_sock|(?:[\\w-]+_)?credential)$`, 'i');
const quoted = /"(?:\\.|[^"\\])*(?:"|$)|'[^']*(?:'|$)/;
const assignment = new RegExp(String.raw`\b(${credential.source})\s*=\s*(?:${quoted.source}|[^\s'"\x60]+)`, 'gi');
const field = new RegExp(String.raw`(["']?\b${credential.source}["']?\s*:\s*)(?:${quoted.source}|[^\s,}]+)`, 'gi');

export function childEnv(base: NodeJS.ProcessEnv = process.env): NodeJS.ProcessEnv {
  const env = { ...base };
  for (const name of Object.keys(env)) {
    if (secretField.test(name) || /_credentials$/i.test(name) || name === 'NINEROUTER_URL') delete env[name];
  }
  return env;
}

function redactText(text: string): string {
  return text.replace(/Bearer\s+[^\s'"`]+/gi, 'Bearer [REDACTED]')
    .replace(assignment, '$1=[REDACTED]')
    .replace(field, '$1"[REDACTED]"');
}

export function redactField(key: string, item: unknown): unknown {
  if (secretField.test(key)) return '[REDACTED]';
  return typeof item === 'string' ? redactText(item) : item;
}

export function redactWorkerSecrets(line: string): string {
  if (!/bearer|token|key|secret|passw|authorization|credential|ssh_auth_sock/i.test(line)) return line;
  if (/^\s*[\[{]/.test(line)) {
    try {
      let changed = false;
      const safe = JSON.stringify(JSON.parse(line), (key, item) => {
        const value = redactField(key, item);
        if (value !== item) changed = true;
        return value;
      });
      return changed ? safe : line;
    } catch {}
  }
  return redactText(line);
}

export class WorkerDecoder {
  private decoder = new StringDecoder('utf8');
  private tail = '';
  private overflow = false;
  private readonly values: string[];

  constructor(env: NodeJS.ProcessEnv, private limit = 8 * 1024 * 1024) {
    this.values = Object.entries(env).flatMap(([key, value]) => secretField.test(key) && value ? [value] : []).sort((a, b) => b.length - a.length);
  }

  private clean(line: string): string {
    line = redactWorkerSecrets(line);
    for (const value of this.values) line = line.replaceAll(value, '[REDACTED]');
    return line;
  }

  public write(chunk: Buffer): string {
    const parts = this.decoder.write(chunk).split('\n');
    let output = '';
    for (let i = 0; i < parts.length; i++) {
      if (!this.overflow) this.tail += parts[i];
      if (this.tail.length > this.limit) {
        this.tail = '[oversized record omitted]';
        this.overflow = true;
      }
      if (i < parts.length - 1) {
        output += this.clean(this.tail) + '\n';
        this.tail = '';
        this.overflow = false;
      }
    }
    return output;
  }

  public end(): string {
    const tail = this.tail + this.decoder.end();
    this.tail = '';
    return this.clean(tail);
  }
}
