import { SwarmPipeline } from '../types';
import { providerFilterLabel } from '../supervisor/taskProviders';
import { taskSummaryPath } from '../supervisor/pipelineState';

export class MissionControlUI {
  /**
   * Render terminal & desktop UI block for Swarm Workers
   */
  public static renderDashboard(pipeline: SwarmPipeline): string {
    const lines: string[] = [];

    lines.push('╔══════════════════════════════════════════════════════════════════════════════╗');
    lines.push('║             🎅 SantaClaude Mission Control - Parallel Swarm View             ║');
    lines.push('╚══════════════════════════════════════════════════════════════════════════════╝');

    // Pipeline Info
    lines.push(`Pipeline: ${pipeline.name} [ID: ${pipeline.pipelineId}] | Status: ${pipeline.status.toUpperCase()}`);
    if (pipeline.resumedFrom) lines.push(`Resumed from: ${pipeline.resumedFrom}`);
    
    // Model Pool Transparency Badge
    const poolBadges = pipeline.activeModelPool.map((m, idx) => {
      const activeMarker = idx === pipeline.roundRobinIndex ? '▶ ' : '  ';
      return `${activeMarker}[${m.provider}/${m.model} (${m.effort})]`;
    }).join('  ');
    lines.push(`Active Model Pool: ${poolBadges}`);
    lines.push('────────────────────────────────────────────────────────────────────────────────');

    // Worker Cards
    pipeline.tasks.forEach((task, idx) => {
      const statusIcon = 
        task.status === 'completed' ? '🟢' :
        task.status === 'running'   ? '🟡' :
        task.status === 'failed'    ? '🔴' :
        task.status === 'handed_off'? '🔄' : '⚪';

      const typeLabel = task.type === 'script_only' ? '⚡ SCRIPT-ONLY (0-Token)' : '🤖 LLM-WORKER';
      const modelLabel = task.modelBadge ? ` | Model: [${task.modelBadge.provider}:${task.modelBadge.model}]` : '';
      const filter = providerFilterLabel(task);
      const why = [task.poolRemap, task.modeReason].filter(Boolean).join(' — ');
      const jobLabel = task.mode === 'pinned' && (task.pinnedJob || task.job) ? `, job ${task.pinnedJob || task.job}` : '';
      const poolLabel = task.type === 'llm_worker' && task.mode ? ` | Pool: ${task.mode}${jobLabel}${why ? ` (${why})` : ''}${filter ? ` — ${filter}` : ''}` : '';
      const duration = task.durationMs ? ` (${(task.durationMs / 1000).toFixed(2)}s)` : '';

      lines.push(`${statusIcon} Card #${idx + 1}: ${task.title} [${task.status.toUpperCase()}]${duration}`);
      lines.push(`   Type: ${typeLabel}${modelLabel}${poolLabel}`);
      lines.push(`   Summary: ${taskSummaryPath(pipeline.pipelineId, task.id)}`);
      if (task.worktreeDir) {
        lines.push(`   Worktree: ${task.worktreeDir}`);
      }
      if (task.dependsOn.length > 0) {
        lines.push(`   Depends on: [${task.dependsOn.join(', ')}]`);
      }

      // Live Log stream (last 2 lines)
      if (task.liveLog.length > 0) {
        const recentLogs = task.liveLog.slice(-2);
        lines.push('   ┌─ Live Stream ──────────────────────────────────────────');
        recentLogs.forEach(log => {
          lines.push(`   │ > ${log.trim()}`);
        });
        lines.push('   └────────────────────────────────────────────────────────');
      }
      lines.push('');
    });

    lines.push('────────────────────────────────────────────────────────────────────────────────');
    lines.push('Actions: [Native /diff] Review Code  |  [/santa rotate] Next Model  |  [/santa abort]');
    return lines.join('\n');
  }
}
