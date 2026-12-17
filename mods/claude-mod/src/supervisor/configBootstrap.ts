import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { randomBytes } from 'crypto';

export function hasSantaConfig(root: string): boolean {
  return ['santawork.json', 'santawork-example.json']
    .some(name => fs.existsSync(path.join(root, 'config', name)));
}

/** SantaWork state home: SANTAWORK_HOME, else <home|~>/.santawork. */
export function santaworkHome(env: NodeJS.ProcessEnv = process.env, home?: string): string {
  const explicit = env.SANTAWORK_HOME?.trim();
  return explicit ? path.resolve(explicit) : path.join(home || env.HOME || os.homedir(), '.santawork');
}

export function santaConfigPath(root: string): string {
  return path.join(root, 'config', 'santawork.json');
}

/** Publish a complete template only if no live config already exists. */
export function bootstrapConfig(configPath: string): void {
  const base = path.basename(configPath);
  if (!base.endsWith('.json') || base.endsWith('-example.json') || fs.existsSync(configPath)) return;
  const example = path.join(path.dirname(configPath), base.replace(/\.json$/, '-example.json'));
  if (!fs.existsSync(example)) return;
  const tmp = `${configPath}.${process.pid}.${randomBytes(8).toString('hex')}.tmp`;
  try {
    fs.copyFileSync(example, tmp, fs.constants.COPYFILE_EXCL);
    try {
      // link is atomic and fails if another writer already created the destination.
      fs.linkSync(tmp, configPath);
      console.log(`SantaClaude: bootstrapped ${configPath} from template`);
    } catch (error: any) {
      if (error.code !== 'EEXIST') throw error;
    }
  } finally {
    try { fs.unlinkSync(tmp); } catch (error: any) { if (error.code !== 'ENOENT') throw error; }
  }
}
