import { SantaServicesBridge } from '../services/bridgeClient';
import { memoryContext } from './memoryContext';

/** Read-only semantic recall plus a line scan of every exported skill file. */
export async function scan(args: string[]): Promise<number> {
  const patterns: RegExp[] = [], queries: string[] = [];
  let limit = 20;
  try {
    for (let i = 0; i < args.length; i++) {
      const flag = args[i], value = args[++i];
      if (!value || value.startsWith('--')) throw new Error('missing value');
      if (flag === '--pattern') patterns.push(new RegExp(value, 'i'));
      else if (flag === '--query') queries.push(value);
      else if (flag === '--limit' && /^\d+$/.test(value) && Number.isSafeInteger(Number(value)) && Number(value) > 0) limit = Number(value);
      else throw new Error('invalid argument');
    }
    if (!patterns.length || !queries.length) throw new Error('pattern and query required');
  } catch {
    console.error('usage: scan --pattern <regex> [--pattern ...] --query <text> [--query ...] [--limit N]');
    return 2;
  }

  try {
    const bridge = new SantaServicesBridge(), project = memoryContext().project;
    const memories = new Map<string, string>();
    let hits = 0;
    for (const query of queries) {
      const result = await bridge.recall(query, project, limit, 15000);
      if (!result || result.detail || result.error || !Array.isArray(result.results || result.memories)) {
        throw new Error(`recall failed for "${query}": ${JSON.stringify(result).slice(0, 200)}`);
      }
      for (const m of result.results || result.memories) memories.set(m.mem_id || m.id, String(m.text || m.content || ''));
    }
    console.log(`# memories scanned: ${memories.size}`);
    for (const [id, text] of memories) {
      const why = patterns.filter(re => re.test(text)).map(String);
      if (!why.length) continue;
      hits++;
      console.log(`MEMORY ${id} matches ${why.join(' ')}\n  ${text.replace(/\s+/g, ' ').slice(0, 400)}`);
    }
    const ids = await bridge.listStoreSkills();
    if (!ids) throw new Error('skill store listing failed');
    console.log(`# skills scanned: ${ids.length}`);
    for (const id of ids) {
      const exported = await bridge.exportSkill(id);
      if (!exported) throw new Error(`skill export failed: ${id}`);
      const files: string[][] = [['SKILL.md', exported.skill_md], ...(exported.companion_files || []).map(c =>
        [c.rel_path, Buffer.from(c.content_base64 || '', 'base64').toString('utf8')])];
      for (const [file, text] of files) {
        text.split('\n').forEach((line, n) => {
          const why = patterns.filter(re => re.test(line)).map(String);
          if (!why.length) return;
          hits++;
          console.log(`SKILL ${id}/${file}:${n + 1} matches ${why.join(' ')}\n  ${line.trim().slice(0, 200)}`);
        });
      }
    }
    console.log(hits ? `# ${hits} hit(s): review each one (a hit can be a correct "no longer" statement)` : '# no hits');
    return hits ? 1 : 0;
  } catch (err: any) {
    console.error('scan error:', err.message);
    return 2;
  }
}
