import { loadTemplate } from '../harness/harnessRuntime';

export function toolNoteForHarness(content: string, harness = 'claude'): string {
  const registry = loadTemplate('harnesses');
  const profile = registry.harnesses?.[harness];
  const aliases: Record<string, string[]> = registry.toolAliases || {};
  if (!profile?.tools || !Array.isArray(profile.blockedFanout)) return '';
  const hits: string[] = [];
  for (const [key, names] of Object.entries(aliases)) {
    const target = profile.tools[key];
    if (typeof target !== 'string' || !target || profile.blockedFanout.includes(target)) continue;
    const sources = names.filter(name => !target.split('/').includes(name) && new RegExp(`\\b${name}\\b`).test(content));
    if (!sources.length) continue;
    const tool = ['claude', 'maki', 'zcode'].includes(harness) ? target : `\`${target}\``;
    const hint = profile.toolHints?.[key] || '';
    hits.push(`${sources.map(name => `\`${name}\``).join('/')} → ${tool}${hint}`);
  }
  return hits.length ? `[Tool mapping for this skill: ${hits.join('; ')}]\n` : '';
}

export const claudeToolNote = (content: string) => toolNoteForHarness(content, 'claude');
export const antigravityToolNote = (content: string) => toolNoteForHarness(content, 'agy');
export const codexToolNote = (content: string) => toolNoteForHarness(content, 'codex');
export const piToolNote = (content: string) => toolNoteForHarness(content, 'pi');
