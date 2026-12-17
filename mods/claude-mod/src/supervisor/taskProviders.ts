import { ModelBadge, WorkerTask } from '../types';

export const PROVIDERS = ['a', 'agy', 'muse', 'claude', 'codex'] as const;
export const TASK_NEEDS = ['main-checkout', 'sockets', '9router', 'unity'] as const;
const MUSE_RESTRICTED_NEEDS = ['main-checkout', 'sockets'] as const;

export function providerEligible(task: Pick<WorkerTask, 'allowProviders' | 'excludeProviders' | 'needs'>,
                                 model: Pick<ModelBadge, 'provider'>): boolean {
  return (!task.allowProviders || task.allowProviders.includes(model.provider)) &&
    !task.excludeProviders?.includes(model.provider) &&
    !(model.provider === 'muse' && task.needs?.some(n => (MUSE_RESTRICTED_NEEDS as readonly string[]).includes(n)));
}

export function museRestrictedNeeds(task: Pick<WorkerTask, 'needs'>): string[] {
  return task.needs?.filter(n => (MUSE_RESTRICTED_NEEDS as readonly string[]).includes(n)) || [];
}

export function providerFilterLabel(task: Pick<WorkerTask, 'allowProviders' | 'excludeProviders' | 'needs'>): string {
  return [task.allowProviders?.length ? `allowProviders: ${task.allowProviders.join(', ')}` : '',
          task.excludeProviders?.length ? `excludeProviders: ${task.excludeProviders.join(', ')}` : '',
          task.needs?.length ? `needs: ${task.needs.join(', ')}` : ''].filter(Boolean).join('; ');
}
