export type WorkerType = 'script_only' | 'llm_worker';

export type TaskStatus = 
  | 'pending'
  | 'queued'
  | 'running'
  | 'completed'
  | 'failed'
  | 'handed_off';

export interface ModelBadge {
  provider: string;
  model: string;
  effort: 'minimal' | 'low' | 'medium' | 'high' | 'xhigh' | 'max';
  backend: 'direct' | '9router' | 'custom';
}

export interface CustomProviderProxyConfig {
  enabled?: boolean;
  url?: string;
  no_proxy?: string;
}

export interface CustomProviderConfig {
  id: string;
  name?: string;
  enabled?: boolean;
  api_format?: 'openai-completions' | 'openai-responses' | 'anthropic-messages';
  base_url: string;
  models?: string[];
  /** Entries of the config's proxy_pool this provider egresses through (routes it via the provider gateway). */
  proxy_ids?: string[];
  /** Model ids never offered for this provider. */
  ignored_models?: string[];
  proxy?: CustomProviderProxyConfig;
}

export interface WorkerTask {
  id: string;
  title: string;
  type: WorkerType;
  command?: string;
  prompt?: string;
  skills?: string[];
  /** Task-local provider eligibility; a pinned model must satisfy these too. */
  excludeProviders?: string[];
  allowProviders?: string[];
  /** Capabilities needed by a task; main-checkout and sockets are unavailable in Muse's sandbox. */
  needs?: string[];
  scope: string[];
  readOnly?: boolean;
  allowCommit?: boolean;
  dependsOn: string[];
  /** Run after failed dependencies, but never after an operator cancellation. Default: cancel. */
  onUpstreamFailure?: 'cancel' | 'run';
  status: TaskStatus;
  modelBadge?: ModelBadge;
  workerCli?: 'claude' | 'codex' | 'pi' | 'maki' | 'agy' | 'muse';
  worktreeDir?: string;
  /** No checkout or caches: private scratch cwd, with SANTA_REPO pointing to the main checkout. */
  worktree?: 'none';
  /** Explicitly retain an earlier task's HEAD/branch and uncommitted work. */
  continueWorktree?: boolean;
  /** Host-wide task mutex; true uses the key "default". */
  exclusive?: true | string;
  /** Start a fresh worktree at this direct dependency's final pinned commit. */
  base?: string;
  headSha?: string;
  hasUncommittedChanges?: boolean;
  /** Original summary location, retained across resumes. */
  summaryPath?: string;
  /** Transient continuation context: never persisted or sent to the job picker. */
  continuationNote?: string;
  previousOutcome?: string;
  diffSummary?: string;
  liveLog: string[];
  startedAt?: number;
  durationMs?: number;
  /** Attempt outcomes for pipeline snapshots and task summaries (never the prompt). */
  attempts?: Array<{ cli?: string; provider: string; model: string; pool: string; outcome: string;
    exitCode: number | null; durationMs: number; reason: string | null }>;
  finalResult?: string;
  /** Maximum silence between complete stdout events for an LLM worker (default: engine step timeout). */
  idleTimeoutMinutes?: number;
  /** Wall-clock budget for the whole task across model relays. `0` (or null) = explicitly unlimited
   *  (valid in `/santa run` specs as well as at runner level). When
   *  omitted, llm_worker tasks get the runner-side default wall cap (DEFAULT_MAX_DURATION_MINUTES). */
  maxDurationMinutes?: number | null;
  /** Optional Claude parent-conversation turn cap; omitted leaves the CLI unlimited. */
  maxTurns?: number;
  /** Paths (relative to the task worktree, absolute allowed) that must contain non-whitespace content
   *  when an llm_worker attempt finishes. Pre-existing files must change during the task unless its
   *  worktree was reused via continueWorktree. Missing/empty/stale artifacts trigger relay failover
   *  (max 20). The pre-task baseline is shared across relay attempts. */
  expectedArtifacts?: string[];
  /** On a leftover worktree holding unmerged work: allocate a unique sibling
   *  (`.worktrees/task_<id>_<suffix>`) and preserve the old worktree untouched, instead of failing. */
  uniqueWorktreeOnCollision?: boolean;
  /** Opt-in MCP server names for claude workers, resolved like the Claude CLI; agy/muse ignore this and get the synced set. */
  mcpServers?: string[];
  exitCode?: number;
  /** Durable operator attribution, including cancellations before an attempt exists. */
  cancellation?: { task: string | null; reason: string; by: string; at: string };
  /** live worker process (group leader) — the dashboard's SIGKILL button targets it */
  pid?: number;
  /** pool this task draws from and why (see supervisor/swarmMode.ts): fast | pinned.
   *  Set at launch from the current ticks; the runner re-resolves `requestedMode` at every pick and updates it. */
  mode?: 'fast' | 'pinned';
  modeReason?: string;
  /** what the spec/flags/dependency rule asked for (null = nothing); undefined = take `mode` as the request */
  requestedMode?: 'fast' | 'pinned' | null;
  /** "requested fast, fast disabled" while the ticks keep the task off its requested pool */
  poolRemap?: string;
  /** pinned job name from the spec task (with Jev on it is only a hint) */
  job?: string;
  /** spec task effort ('low' | 'medium' | 'high'); only used in the pinned pool */
  effort?: string;
  /** the job name actually in use, chosen once per task at its first pinned pick (relays reuse it) */
  pinnedJob?: string;
  /** the card label for pinnedJob */
  pinnedCard?: string;
  /** the Jev pick (or fallback) line for this task, also written to each attempt's ledger record */
  jevLine?: string;
  /** structured Jev pick or fallback fields for the attempt ledger */
  jevMeta?: {
    jev_name?: string;
    jev_card?: string;
    jev_p?: number;
    jev_ms?: number;
    jev_fallback?: string;
  };
}

export interface SwarmPipeline {
  launchHarness?: string;
  pipelineId: string;
  /** Cross-pipeline gate; waiting consumes no task or preparation permit. */
  after?: string[];
  afterPolicy?: 'completed' | 'finished';
  resumedFrom?: string;
  name: string;
  tasks: WorkerTask[];
  status: 'idle' | 'running' | 'completed' | 'failed';
  activeModelPool: ModelBadge[];
  roundRobinIndex: number;
  /** the pipeline-wide pool request (--mode / spec "mode") resolved under the launch-time ticks; each task's
   *  own `mode` says where it actually draws from */
  mode?: 'fast' | 'pinned';
  /** spec top-level "job": the pinned job for tasks without their own (a hint when Jev is on) */
  job?: string;
  /** spec top-level "effort": the pinned effort for tasks without their own ('low' | 'medium' | 'high') */
  effort?: string;
}

export interface SantaClaudeConfig {
  codeIndexUrl: string;
  skillResolverUrl: string;
  workerMemoryUrl: string;
  defaultModelPool: ModelBadge[];
  maxParallelWorkers: number;
  stepTimeoutSeconds: number;
}
