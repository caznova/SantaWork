import { childEnv } from '../supervisor/workerSecrets';
import { execSync } from 'child_process';

/**
 * Pre-hook: Injects git diff & git status directly into the prompt context.
 * Saves 1 full turn by giving Claude the immediate state of the repository.
 */
export function injectGitState(promptText: string, cwd: string = process.cwd()): string {
  try {
    const isGit = execSync('git rev-parse --is-inside-work-tree', { cwd, env: childEnv(), stdio: ['ignore', 'pipe', 'ignore'] })
      .toString().trim() === 'true';

    if (!isGit) return promptText;

    const status = execSync('git status --short -uno | head -n 25', { cwd, env: childEnv(), stdio: ['ignore', 'pipe', 'ignore'] })
      .toString().trim();

    if (!status) return promptText;

    let diff = '';
    try {
      // Get brief diff, bounded to 80 lines to preserve token economy
      diff = execSync('git diff --no-color -U1 | head -n 80', { cwd, env: childEnv(), stdio: ['ignore', 'pipe', 'ignore'] })
        .toString().trim();
    } catch {
      // Non-critical if diff fails
    }

    const stateBlock = [
      '',
      '--- [SantaClaude Auto-Injected Git State] ---',
      `Modified files:\n${status}`,
      diff ? `Recent diff:\n${diff}` : '',
      '--------------------------------------------'
    ].filter(Boolean).join('\n');

    return promptText ? `${promptText}\n\n${stateBlock}` : stateBlock;
  } catch {
    return promptText;
  }
}
