import * as fs from 'fs';
import * as path from 'path';

/**
 * A long-lived Claude session keeps CLAUDE_PLUGIN_ROOT pinned to the plugin version it loaded at start,
 * so `/santaclaude:run` keeps launching swarms with old code after the plugin is updated (e.g. a 1.3.4
 * session spawning workers without workerBaseEnv → "Not logged in"). Returns the installed version's
 * dist/index.js when `distDir` lives in an older cache dir of the same plugin, else null.
 */
export function newerInstalledEntry(distDir: string, home: string = process.env.HOME || ''): string | null {
  try {
    const ownRoot = path.resolve(distDir, '..');
    const manifest = JSON.parse(fs.readFileSync(path.join(home, '.claude', 'plugins', 'installed_plugins.json'), 'utf8'));
    for (const entries of Object.values<any>(manifest.plugins || {})) {
      for (const e of Array.isArray(entries) ? entries : []) {
        const installed = e?.installPath && path.resolve(e.installPath);
        if (!installed || installed === ownRoot || path.dirname(installed) !== path.dirname(ownRoot)) continue;
        const entry = path.join(installed, 'dist', 'index.js');
        if (fs.existsSync(entry)) return entry;
      }
    }
  } catch { /* no manifest (dev checkout): run the code we are */ }
  return null;
}
