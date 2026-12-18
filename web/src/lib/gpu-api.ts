import type {
  AccountRuntime, KeepaliveRequest, SharedCreateRequest, SharingRequest, StopOptions, WarmupRequest,
  GoogleAccount,
  GoogleAccountCreateRequest,
  GoogleAccountUpdateRequest,
  GoogleAuthPurpose,
  GpuExecutionPolicyV020,
  GpuInstance,
  GpuInstanceFilters,
  GpuJobRequestV020,
  InstanceRetentionRequest,
  RetentionMode,
  Workbench,
  WorkbenchAction,
  WorkbenchActionRequest,
  WorkbenchActionResult,
} from './v020-types';

export type {
  AccountRuntime,
  GoogleAccount,
  GoogleAccountCreateRequest,
  GoogleAccountUpdateRequest,
  GoogleAuthPurpose,
  GpuInstance,
  GpuInstanceFilters,
  InstanceRetentionRequest,
  RetentionMode,
  Workbench,
  WorkbenchAction,
  WorkbenchActionRequest,
  WorkbenchActionResult,
} from './v020-types';

export type Provider = 'mock' | 'colab';
export type ParamType = 'string' | 'text' | 'integer' | 'number' | 'boolean' | 'image' | 'video' | 'audio' | 'file' | string;

export interface ApiEnvelope<T> { data?: T; error?: { code?: string; message?: string; detail?: unknown } | string | null; request_id?: string; }
export interface Project { id: string; title: string; [key: string]: unknown; }
export interface GpuModel { model_id: string; display_name: string; enabled: boolean; reason?: string; [key: string]: unknown; }
export interface GpuOption { value: string | number | boolean; label?: string; }
export interface GpuParameter { id?: string; key?: string; name?: string; label?: string; type: ParamType; widget?: string; options?: Array<GpuOption | string | number | boolean>; default?: unknown; min?: number; max?: number; step?: number; group?: string; advanced?: boolean; required?: boolean; description?: string; [key: string]: unknown; }
export interface Attribution { text?: string; url?: string; notice?: string; }
export interface GpuManifest { attribution?: Attribution; modality?: string; model_id?: string; title?: string; description?: string; parameters?: GpuParameter[] | Record<string, Omit<GpuParameter, 'id'>>; [key: string]: unknown; }
export interface GpuWorkflow { modality?: string; id: string; workflow_key: string; workflow_version: string | number; model_id: string; state: string; active?: boolean; manifest?: GpuManifest; title?: string; description?: string; [key: string]: unknown; }
export interface GpuPreset { id: string; name: string; workflow_version_id: string; overrides: Record<string, unknown>; [key: string]: unknown; }
export type GpuExecutionPolicy = GpuExecutionPolicyV020;
export interface LoraPick { id: string; strength: number }
export interface CuratedLora extends LoraPick {
  label: string;
  note: string;
  workflows: string[];
  url: string;
  size: number;
}
export interface DriveLora { id: string; name: string; size: number; modified_at: string | null; md5: string | null }
export interface LoraCatalog {
  curated: CuratedLora[];
  files: DriveLora[];
  folder: string;
  max_bytes: number;
  error: string | null;
}
export interface GpuJobRequest extends GpuJobRequestV020 { loras?: LoraPick[] }
export interface RuntimeLogSnapshot { collected_at?: number; worker?: string; comfyui?: string; }
export interface GpuJob {
  shared_instance?: boolean;
  loras?: LoraPick[];
  id: string;
  job_id?: string;
  project_id: string;
  model_id?: string;
  workflow_key?: string;
  workflow_version?: string | number;
  state?: string;
  provider?: Provider;
  params?: Record<string, unknown>;
  resolved_params?: Record<string, unknown>;
  asset_ids?: string[];
  output_asset_ids?: string[];
  error?: string;
  error_code?: string | null;
  error_message?: string;
  max_runtime_minutes?: number | null;
  message?: string;
  progress?: number;
  idempotency_key?: string;
  estimated_units?: number | null;
  actual_units?: number | null;
  actual_cu?: number | null;
  unit_rate?: number | null;
  account_id?: string | null;
  requested_account_id?: string | null;
  requested_instance_id?: string | null;
  account_alias_snapshot?: string | null;
  instance_id?: string | null;
  instance_label?: string | null;
  instance_state?: string | null;
  gpu_reported?: string | null;
  runtime_spec_requested?: { accelerator?: string; variant?: string; shape?: string } | null;
  execution_policy?: {
    provider?: Provider;
    max_runtime_minutes?: number;
    allocation?: 'auto' | 'existing' | 'reuse_instance';
    gpu_selection?: 'workflow' | 'auto' | 'specific';
    requested_spec?: { variant?: string; accelerator?: string; shape?: string } | null;
    queue_mode?: 'queue' | 'new_instance';
    failure_retry?: 'none' | 'alloc' | 'all';
    failure_retry_max?: number;
    account_id?: string | null;
    instance_id?: string | null;
    lifecycle?: 'save' | 'batch' | 'smart' | 'retain';
    retain_idle_minutes?: number | null;
  } | null;
  retained_until?: string | number | null;
  idle_deadline_at?: string | number | null;
  retention_mode?: string | null;
  runtime_deleted?: boolean | null;
  stage?: string | null;
  queue_state?: string | null;
  queue_gpu?: string | null;
  queue_message?: string | null;
  created_at?: string;
  updated_at?: string;
  archived_at?: string | null;
  deletion_blocked?: boolean;
  workflow_smoke?: boolean;
  smoke_accepted?: boolean;
  events?: GpuEvent[];
  prep?: boolean;
  awaiting_prep?: boolean;
  prep_job_id?: string;
  cache_prep?: GpuJob;
  runtime_logs?: RuntimeLogSnapshot;
  poll_retry_count?: number;
  mcp_rate_limited?: boolean;
  poll_retry_at?: number;
  poll_last_error?: string | null;
  [key: string]: unknown;
}
export interface GpuEvent { id?: string; state?: string; event_type?: string; message?: string; progress?: number; created_at?: string; payload?: Record<string, unknown>; [key: string]: unknown; }
export interface GalleryAsset {
  id: string;
  project_id: string;
  mime: string;
  filename?: string;
  size?: number;
  width?: number | null;
  height?: number | null;
  created_at?: string;
  updated_at?: string;
  thumbnail_url?: string;
  download_url?: string;
  duration_seconds?: number;
  sample_rate?: number;
  channels?: number;
  storage_provider?: string;
  drive_verified?: boolean;
  local_state?: string;
  local_cached?: boolean;
  storage_location?: 'drive_only' | 'drive_cached' | 'local';
  favorite?: boolean;
  gpu_job_id?: string;
  source_job_id?: string;
  mock?: boolean;
  metadata?: Record<string, unknown>;
  [key: string]: unknown;
}
export type Period = 'daily' | 'monthly';
export type Budget = Partial<Record<Period, number | 'unlimited' | null>>;
export interface BudgetUsage {
  daily?: number | null; monthly?: number | null;
  daily_committed?: number; monthly_committed?: number;
}
export interface CcuSnapshot extends BudgetUsage {
  status?: 'never' | 'failed' | 'fresh' | 'stale'; stale?: boolean; configured?: boolean;
  alias?: string | null; balance?: number | null; rate?: number | null; assignments?: number | null; active_jobs?: number | null; active_leases?: number | null; sampled_at?: number | null; error?: string; }
export interface CcuAnomaly { account_id: string; alias?: string | null; assignments?: number | null; first_seen?: number | null; last_seen?: number | null; resolved_at?: number | null; }
export interface UsageReconciliationRow { pending?: boolean; job_id?: string; state?: string | null; estimated_units?: number | null; actual_units?: number | null; ccu_attribution?: string | null; ccu_source?: string | null; }
export interface GpuUsage {
  global_budget?: BudgetUsage & { overrides: Budget; daily_jobs: number; monthly_jobs: number };
  personal_committed?: Record<Period, number>;
  max_job_units?: number | null;
  daily_estimated_units?: number | null;
  monthly_estimated_units?: number | null;
  estimated_units?: number | null;
  actual_units?: number | null;
  unit_rate?: number | null;
  daily_limit?: number | null;
  monthly_limit?: number | null;
  max_runtime_minutes?: number | null;
  active_runtimes?: number | null;
  reconciliation?: {
    measured_jobs?: number;
    unmeasured_jobs?: number;
    measured_actual_units?: number | null;
    measured_estimated_units?: number | null;
    variance_units?: number | null;
    recent?: UsageReconciliationRow[];
  };
  ccu?: {
    accounts?: number;
    total_balance?: number | null;
    assignments?: number;
    sampled_at?: number | null;
    snapshots?: Record<string, CcuSnapshot>;
    anomalies?: CcuAnomaly[];
  };
  [key: string]: unknown;
}
export interface ComputePolicy {
  allow_real_gpu: boolean;
  account_access: 'all' | 'assigned' | 'none';
  allowed_account_ids: string[];
  daily_units: number | null;
  monthly_units: number | null;
  max_job_units: number | null;
  max_runtime_minutes: number | null;
  max_concurrent_instances: number | null;
}
export interface UserProfile {
  id: string;
  username: string;
  display_name: string;
  role: 'admin' | 'user' | string;
  is_super_admin?: boolean;
  enabled?: boolean;
  compute_policy?: ComputePolicy;
  effective_limits?: Partial<ComputePolicy> & { is_registered?: boolean; is_super_admin?: boolean };
  created_at?: string;
  updated_at?: string;
  last_login_at?: string | null;
}
export interface AdminUserStats {
  project_count: number;
  total_jobs: number;
  active_jobs: number;
  active_instances: number;
  daily_estimated_units: number;
  monthly_estimated_units: number;
}
export interface AdminUserRecord extends UserProfile {
  stats: AdminUserStats;
}
export interface AdminComputeOverview {
  total_users: number;
  enabled_users: number;
  total_accounts: number;
  connected_accounts: number;
  allocatable_accounts: number;
  active_instances: number;
  active_jobs: number;
  global_limits: {
    real_enabled?: boolean;
    daily_units?: number;
    monthly_units?: number;
    max_job_units?: number;
    max_runtime_minutes?: number;
    unit_rate?: number | null;
  };
  account_usage: Record<string, { assigned_users: number; active_instances: number; active_jobs: number }>;
}
export interface CreateAdminUserRequest {
  username: string;
  password: string;
  display_name?: string;
  enabled?: boolean;
  compute_policy?: Partial<ComputePolicy>;
}
export interface UpdateAdminUserRequest {
  username?: string;
  display_name?: string;
  enabled?: boolean;
  compute_policy?: Partial<ComputePolicy>;
}
export interface StorageStatus {
  mode: 'drive_hot_cache' | 'drive_keep_local' | 'local';
  eviction_enabled: boolean;
  cache_max_bytes?: number;
  cache_target_bytes?: number;
  cache_used_bytes?: number;
  cached_artifact_count?: number;
  evicted_artifact_count?: number;
  last_run_at?: number | null;
  last_evicted_at?: number | null;
  evicted_bytes_last_run?: number;
  disk_total_bytes?: number | null;
  disk_used_bytes?: number | null;
  disk_free_bytes?: number | null;
  disk_low_warning?: boolean | null;
}
export interface GpuSettings {
  offline_mode?: boolean;
  provider_default?: Provider;
  real_enabled?: boolean;
  server_real_enabled?: boolean;
  allow_real_gpu?: boolean;
  role?: string;
  is_super_admin?: boolean;
  effective_limits?: Partial<ComputePolicy>;
  google?: { colab?: { connected?: boolean; configured?: boolean; scopes?: string[] }; drive?: { connected?: boolean; configured?: boolean; scopes?: string[] } };
  budget?: Record<string, unknown>;
  storage?: string;
  storage_status?: StorageStatus;
  [key: string]: unknown;
}
export interface ComputeSpec {
  id?: string;
  name?: string;
  provider?: Provider;
  gpu?: string;
  vram_gb?: number;
  available?: boolean;
  eligible?: boolean;
  key?: Record<string, unknown> | string;
  reason?: string;
  [key: string]: unknown;
}
export interface WorkflowCacheItem {
  target: string;
  filename: string;
  size?: number | null;
  cached: boolean;
  drive_file_id?: string | null;
}
export interface WorkflowPrepSummary {
  id: string;
  state: string;
  stage?: string | null;
  error_code?: string | null;
  error_message?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}
export interface WorkflowCacheStatus {
  workflow_id: string;
  workflow_key: string;
  workflow_version: string | number;
  available: boolean;
  reason?: string | null;
  drive_account_id?: string | null;
  can_prepare: boolean;
  env_cached: boolean;
  env_portable: boolean;
  env_archive_count?: number;
  cached_count: number;
  total_count: number;
  cached_bytes: number;
  total_bytes: number;
  all_cached: boolean;
  items: WorkflowCacheItem[];
  latest_prep?: WorkflowPrepSummary | null;
}
export interface WorkflowBundle { manifest: GpuManifest; api_graph: Record<string, unknown>; object_info: Record<string, unknown>; editable_graph?: Record<string, unknown>; }

const TOKEN_KEY = 'colab-gpu-studio-token';
const API_BASE = (import.meta.env.VITE_API_BASE_URL as string | undefined) ?? '';

export class ApiError extends Error {
  constructor(message: string, public status = 0, public code = 'API_ERROR', public requestId?: string, public detail?: unknown) { super(message); this.name = 'ApiError'; }
}
function isRecord(value: unknown): value is Record<string, unknown> { return Boolean(value && typeof value === 'object' && !Array.isArray(value)); }
function sessionToken(): string { try { return sessionStorage.getItem(TOKEN_KEY) || ''; } catch { return ''; } }
export function isLoggedIn(): boolean { return Boolean(sessionToken()); }
export function logout(): void { try { sessionStorage.removeItem(TOKEN_KEY); } catch { /* storage can be unavailable in private mode */ } if (typeof window !== 'undefined') window.dispatchEvent(new Event('gpu-auth-expired')); }

/** GPU APIs use {data,error,request_id}; direct responses remain readable during backend rollout. */
export function unwrapGpuResponse<T>(value: ApiEnvelope<T> | T): T {
  if (!isRecord(value) || (!Object.prototype.hasOwnProperty.call(value, 'data') && !Object.prototype.hasOwnProperty.call(value, 'error'))) return value as T;
  const envelope = value as ApiEnvelope<T>;
  if (envelope.error) {
    const error = typeof envelope.error === 'string' ? { message: envelope.error } : envelope.error;
    throw new ApiError(error.message || 'GPU 服务请求失败', 200, error.code || 'GPU_API_ERROR', envelope.request_id, error.detail);
  }
  return envelope.data as T;
}

export async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body && !(init.body instanceof FormData)) headers.set('Content-Type', 'application/json');
  const token = sessionToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 45000);
  const abortParent = () => controller.abort();
  init.signal?.addEventListener('abort', abortParent, { once: true });
  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, { ...init, headers, credentials: 'include', signal: controller.signal });
  } catch (cause) {
    if (controller.signal.aborted) throw new ApiError(init.signal?.aborted ? '请求已取消' : '请求超时或网络中断，请刷新后再试', 0, 'NETWORK_TIMEOUT');
    throw cause;
  } finally {
    window.clearTimeout(timeout);
    init.signal?.removeEventListener('abort', abortParent);
  }
  const text = await response.text();
  let body: unknown = undefined;
  try { body = text ? JSON.parse(text) : undefined; } catch { body = text; }
  if (!response.ok) {
    const data = isRecord(body) ? body : {};
    const error = isRecord(data.error) ? data.error : data;
    if (token && token === sessionToken() && (response.status === 401 || error.code === 'USER_DISABLED')) logout();
    throw new ApiError(String(error.message || `请求失败（${response.status}）`), response.status, String(error.code || 'HTTP_ERROR'), typeof data.request_id === 'string' ? data.request_id : undefined, error.detail);
  }
  return unwrapGpuResponse<T>(body as ApiEnvelope<T> | T);
}
const post = (body: unknown): RequestInit => ({ method: 'POST', body: JSON.stringify(body) });
const write = (method: 'POST' | 'PATCH', body: unknown, idempotencyKey: string): RequestInit => ({
  method,
  headers: { 'Idempotency-Key': idempotencyKey },
  body: JSON.stringify(body),
});
export function apiMessage(error: unknown): string { return error instanceof Error ? error.message : '网络连接失败，请稍后重试'; }

export async function login(password: string, username?: string): Promise<{ access_token: string; user?: UserProfile }> {
  const payload = username && username.trim() ? { username: username.trim(), password } : { password };
  const result = await apiFetch<{ access_token?: string; user?: UserProfile }>('/api/auth/login', post(payload));
  if (!result.access_token) throw new ApiError('登录响应没有本站 access_token');
  sessionStorage.setItem(TOKEN_KEY, result.access_token);
  return { access_token: result.access_token, user: result.user };
}
export async function logoutSession(): Promise<void> {
  const token = sessionToken();
  try {
    await apiFetch('/api/auth/logout', post({}));
  } finally {
    if (token === sessionToken()) logout();
  }
}
export const getMe = () => apiFetch<UserProfile>('/api/me');
export async function changeOwnPassword(currentPassword: string, newPassword: string): Promise<UserProfile> {
  const token = sessionToken();
  const result = await apiFetch<{ access_token?: string; user: UserProfile }>(
    '/api/auth/change-password',
    post({ current_password: currentPassword, new_password: newPassword }),
  );
  if (result.access_token && token === sessionToken()) sessionStorage.setItem(TOKEN_KEY, result.access_token);
  return result.user;
}
export const listAdminUsers = () => apiFetch<AdminUserRecord[]>('/api/admin/users');
export const createAdminUser = (body: CreateAdminUserRequest) => apiFetch<AdminUserRecord>('/api/admin/users', post(body));
export const updateAdminUser = (userId: string, body: UpdateAdminUserRequest) =>
  apiFetch<AdminUserRecord>(`/api/admin/users/${encodeURIComponent(userId)}`, { method: 'PATCH', body: JSON.stringify(body) });
export const resetAdminUserPassword = (userId: string, newPassword: string) =>
  apiFetch<AdminUserRecord>(`/api/admin/users/${encodeURIComponent(userId)}/reset-password`, post({ new_password: newPassword }));
type StopComputeResult = { owner_id: string; cancelled: number; instances_stopping: number };
export const stopAdminUserJobs = (userId: string) =>
  apiFetch<StopComputeResult>(`/api/admin/users/${encodeURIComponent(userId)}/stop-jobs`, post({}));
export const deleteAdminUser = (userId: string) =>
  apiFetch<{ id: string; deleted: boolean }>(`/api/admin/users/${encodeURIComponent(userId)}`, { method: 'DELETE' });
export const getAdminComputeOverview = () => apiFetch<AdminComputeOverview>('/api/admin/compute/overview');
export const stopOwnGpuCompute = () => apiFetch<StopComputeResult>('/api/gpu/compute/stop', post({}));
export const getProjects = () => apiFetch<Project[]>('/api/gpu/projects');
export const createProject = (title: string) => apiFetch<Project>('/api/gpu/projects', post({ title }));
export const getGpuModels = () => apiFetch<GpuModel[]>('/api/gpu/models');
export const renameProject = (projectId: string, name: string) =>
  apiFetch<Project>(`/api/gpu/projects/${encodeURIComponent(projectId)}`, {
    method: 'PATCH', body: JSON.stringify({ title: name.trim() }),
  });
export const getGpuWorkflows = (modelId?: string) => apiFetch<GpuWorkflow[]>(`/api/gpu/workflows${modelId ? `?model_id=${encodeURIComponent(modelId)}` : ''}`);
export const getGpuWorkflowSchema = (id: string) => apiFetch<GpuManifest>(`/api/gpu/workflows/${encodeURIComponent(id)}/schema`);
export const importGpuWorkflow = (bundle: WorkflowBundle) => apiFetch<GpuWorkflow>('/api/gpu/workflows/import', post(bundle));
export const validateGpuWorkflow = (id: string) => apiFetch<GpuWorkflow>(`/api/gpu/workflows/${encodeURIComponent(id)}/validate`, post({}));
export const publishGpuWorkflow = (id: string) => apiFetch<GpuWorkflow>(`/api/gpu/workflows/${encodeURIComponent(id)}/publish`, post({ confirmed: true }));
export const rollbackGpuWorkflow = (workflow_key: string, version: string | number) => apiFetch<GpuWorkflow>('/api/gpu/workflows/rollback', post({ workflow_key, version }));
export const deactivateGpuWorkflow = (id: string) => apiFetch<GpuWorkflow>(`/api/gpu/workflows/${encodeURIComponent(id)}/deactivate`, post({ confirmed: true }));

export type ActivationStep = { key: string; label: string; done: boolean; next?: boolean; running?: boolean; failed?: boolean };
export type ActivationInput = { key: string; label: string; description?: string; type: string; required: boolean };
export type WorkflowActivation = {
  workflow: { id: string; workflow_key: string; version: string; state: string; active: boolean };
  model: null | { model_id: string; review_approved: boolean; license_accepted: boolean; enabled: boolean; license?: string; source?: string };
  steps: ActivationStep[];
  smoke: null | { job_id: string; project_id?: string | null; state: string; acceptance_state?: 'pending' | 'accepted' | 'published' | 'failed'; reusable?: boolean; error_code?: string; error_message?: string; max_runtime_minutes?: number | null };
  required_inputs?: ActivationInput[];
  smoke_job_completed: boolean;
  smoke_kind?: string;
  real_enabled: boolean;
  max_runtime_minutes?: number;
  blockers: string[];
  done: boolean;
};
export const getWorkflowActivation = (id: string) => apiFetch<WorkflowActivation>(`/api/gpu/workflows/${encodeURIComponent(id)}/activation`);
export const reviewGpuModel = (modelId: string) => apiFetch<unknown>(`/api/gpu/models/${encodeURIComponent(modelId)}/review`, post({ confirmed: true, license_accepted: true }));
export const reviewGpuWorkflow = (id: string) => apiFetch<GpuWorkflow>(`/api/gpu/workflows/${encodeURIComponent(id)}/review`, post({ confirmed: true }));
export interface RealSmokeGpuWorkflowRequest {
  confirmed: true;
  project_id: string;
  params: Record<string, unknown>;
  asset_ids: string[];
  account_id: string;
  spec?: ComputeSpec;
  gpu_selection?: 'workflow' | 'auto';
}
export const realSmokeGpuWorkflow = (
  id: string,
  body: RealSmokeGpuWorkflowRequest,
  idempotencyKey: string,
) => apiFetch<{ id: string; job_id: string; state: string; estimated_units: number | null; resumed: boolean }>(`/api/gpu/workflows/${encodeURIComponent(id)}/real-smoke`, {
  method: 'POST', headers: { 'Idempotency-Key': idempotencyKey }, body: JSON.stringify(body),
});
export const acceptGpuWorkflowSmoke = (id: string, jobId: string) => apiFetch<GpuWorkflow>(`/api/gpu/workflows/${encodeURIComponent(id)}/accept-smoke`, post({ confirmed: true, job_id: jobId }));
export const getWorkflowCacheStatus = (id: string, accountId?: string | null) => {
  const suffix = accountId ? `?account_id=${encodeURIComponent(accountId)}` : '';
  return apiFetch<WorkflowCacheStatus>(`/api/gpu/workflows/${encodeURIComponent(id)}/cache-status${suffix}`);
};
export const prepareWorkflowCache = (
  id: string,
  body: { project_id: string; confirmed: true; account_id?: string | null },
  idempotencyKey: string,
) => apiFetch<{ id: string; job_id: string; state: string }>(
  `/api/gpu/workflows/${encodeURIComponent(id)}/prepare`,
  { method: 'POST', headers: { 'Idempotency-Key': idempotencyKey }, body: JSON.stringify(body) },
);

export interface ComfyAnalyzedWeight {
  target: string;
  filename: string;
  folder: string;
  node_id?: string;
  class_type?: string;
  input_name?: string;
  source: 'huggingface' | 'drive';
  repo_id: string;
  revision: string;
  sha256: string;
  size: number | null;
  drive_file_id?: string;
  url?: string;
  license?: string;
  source_url?: string;
}

export interface ComfyAnalyzedParameter {
  key: string;
  label: string;
  type: string;
  default: unknown;
  binding: { node: string; input: string };
  selected: boolean;
  required?: boolean;
  node_class?: string;
  min?: number;
  max?: number;
  step?: number;
  description?: string;
}

export interface ComfyCustomNodeEntry {
  repo: string;
  commit: string;
  dir: string;
  install_requirements?: boolean;
}

export interface ComfyAnalysisResult {
  api_graph: Record<string, unknown>;
  node_count: number;
  node_types: string[];
  modality: 'image' | 'video' | 'audio';
  suggested_key: string;
  suggested_title: string;
  default_gpu: { variant: string; accelerator: string; shape: string };
  comfyui_commit: string;
  weights: ComfyAnalyzedWeight[];
  parameters: ComfyAnalyzedParameter[];
}

export interface ResolvedHfWeight {
  source: 'huggingface';
  repo_id: string;
  filename: string;
  revision: string;
  sha256: string;
  size: number;
  license: string;
  source_url: string;
}

export interface ComfyImportPayload {
  api_graph: Record<string, unknown>;
  workflow_key: string;
  model_id?: string;
  title: string;
  description?: string;
  version?: string;
  modality: 'image' | 'video' | 'audio';
  comfyui_commit: string;
  compute_spec: { variant: string; accelerator: string; shape: string };
  max_runtime_minutes?: number;
  license?: string;
  source_url?: string;
  weights: Array<{
    source: 'huggingface' | 'drive';
    target: string;
    sha256: string;
    size?: number | null;
    repo_id?: string;
    filename?: string;
    revision?: string;
    drive_file_id?: string;
  }>;
  custom_nodes?: ComfyCustomNodeEntry[];
  parameters: ComfyAnalyzedParameter[];
}

export const analyzeComfyWorkflow = (rawJson: string | Record<string, unknown>) =>
  apiFetch<ComfyAnalysisResult>('/api/gpu/workflows/analyze-comfy', post({ raw_json: rawJson }));

export const resolveHfWeight = (body: { url?: string; repo_id?: string; filename?: string; revision?: string }) =>
  apiFetch<ResolvedHfWeight>('/api/gpu/workflows/resolve-hf-weight', post(body));

export const importComfyWorkflow = (payload: ComfyImportPayload) =>
  apiFetch<{ workflow: GpuWorkflow; model: GpuModel }>('/api/gpu/workflows/import-comfy', post(payload));
export const getGpuPresets = () => apiFetch<GpuPreset[]>('/api/gpu/presets');
export const saveGpuPreset = (body: { name: string; workflow_version_id: string; overrides: Record<string, unknown> }) => apiFetch<GpuPreset>('/api/gpu/presets', post(body));

export async function createGpuJob(body: GpuJobRequest, idempotencyKey: string): Promise<GpuJob> {
  return apiFetch<GpuJob>('/api/gpu/jobs', { method: 'POST', headers: { 'Idempotency-Key': idempotencyKey }, body: JSON.stringify(body) });
}
export const getGpuJobs = (projectId: string) => apiFetch<GpuJob[]>(`/api/gpu/jobs?project_id=${encodeURIComponent(projectId)}`);
export const getGpuJob = (id: string) => apiFetch<GpuJob>(`/api/gpu/jobs/${encodeURIComponent(id)}`);
export const cancelGpuJob = (id: string) => apiFetch<GpuJob>(`/api/gpu/jobs/${encodeURIComponent(id)}/cancel`, post({}));
type DeletedOutputs = { deleted_output_ids: string[]; deleted_output_count: number };
export const deleteGpuJob = (jobId: string, deleteOutputs = false) =>
  apiFetch<DeletedOutputs & { deleted: boolean; job_id: string }>(
    `/api/gpu/jobs/${encodeURIComponent(jobId)}?delete_outputs=${deleteOutputs ? 'true' : 'false'}`,
    { method: 'DELETE' },
  );
export const batchDeleteGpuJobs = (jobIds: string[], deleteOutputs = false) =>
  apiFetch<DeletedOutputs & { deleted_ids: string[]; deleted_count: number }>(
    '/api/gpu/jobs/batch-delete', post({ job_ids: jobIds, delete_outputs: deleteOutputs }),
  );
export const setGpuJobArchived = (id: string, archived: boolean) => apiFetch<GpuJob>(`/api/gpu/jobs/${encodeURIComponent(id)}/archive`, {
  method: 'PATCH', body: JSON.stringify({ archived }),
});
export const retryGpuJob = (
  id: string,
  idempotencyKey: string,
  executionPolicy?: Record<string, unknown>,
) => apiFetch<GpuJob>(
  `/api/gpu/jobs/${encodeURIComponent(id)}/retry`,
  {
    method: 'POST',
    headers: { 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify(executionPolicy ? { execution_policy: executionPolicy } : {}),
  },
);
export const getGpuGallery = (projectId: string) => apiFetch<GalleryAsset[]>(`/api/gpu/gallery?project_id=${encodeURIComponent(projectId)}`);
export const saveGlobalBudget = (values: Budget) =>
  apiFetch<Budget>('/api/gpu/admin/compute/budget', { ...post(values), method: 'PATCH' });
export const refreshBalance = (id: string) =>
  apiFetch<CcuSnapshot>(`/api/gpu/accounts/${encodeURIComponent(id)}/balance`, post({}));
export const getGpuUsage = () => apiFetch<GpuUsage>('/api/gpu/usage');
export const getGpuSettings = () => apiFetch<GpuSettings>('/api/gpu/settings');
export const getGpuComputeSpecs = (provider: Provider, accountId?: string | null) => {
  const query = `provider=${encodeURIComponent(provider)}`;
  const bound = accountId ? `&account_id=${encodeURIComponent(accountId)}` : '';
  return apiFetch<ComputeSpec[]>(`/api/gpu/compute/specs?${query}${bound}`);
};
export async function startGoogleAuth(purpose: 'drive' | 'colab'): Promise<string> {
  const result = await apiFetch<{ authorization_url?: string }>('/api/gpu/auth/google/start', post({ purpose }));
  if (!result.authorization_url) throw new ApiError('Google OAuth 响应没有 authorization_url');
  return result.authorization_url;
}
type DisconnectStatus = 'confirmed' | 'remote_unconfirmed' | 'local_only_shared_client' | 'no_credential';
export type AccountDisconnectResult = { account_id: string; disconnected: boolean; remote_confirmed: boolean; status: DisconnectStatus };
export const disconnectGoogle = (purpose: 'drive' | 'colab') =>
  apiFetch<{ had_credential: boolean; remote_confirmed: boolean; disconnect_status: DisconnectStatus }>('/api/gpu/auth/google/disconnect', post({ purpose }));

// v0.2.0 account/instance/workbench contract. All mutating calls receive the
// stable idempotency key from the caller; the client never generates one.
export const getGoogleAccounts = () => apiFetch<GoogleAccount[]>('/api/gpu/accounts');
export const createGoogleAccount = (body: GoogleAccountCreateRequest, idempotencyKey: string) =>
  apiFetch<GoogleAccount>('/api/gpu/accounts', write('POST', body, idempotencyKey));
export const updateGoogleAccount = (accountId: string, body: GoogleAccountUpdateRequest, idempotencyKey: string) =>
  apiFetch<GoogleAccount>(`/api/gpu/accounts/${encodeURIComponent(accountId)}`, write('PATCH', body, idempotencyKey));
export const disconnectGoogleAccount = (accountId: string, idempotencyKey: string) =>
  apiFetch<AccountDisconnectResult>(`/api/gpu/accounts/${encodeURIComponent(accountId)}/disconnect`, write('POST', {}, idempotencyKey));
export const startGoogleAccountAuth = (accountId: string, purpose: GoogleAuthPurpose, idempotencyKey: string) =>
  apiFetch<{ authorization_url: string; state?: string }>(
    `/api/gpu/accounts/${encodeURIComponent(accountId)}/auth/${purpose}/start`,
    write('POST', { purpose }, idempotencyKey),
  );
export const getAccountRuntimes = (accountId: string) =>
  apiFetch<AccountRuntime[]>(`/api/gpu/accounts/${encodeURIComponent(accountId)}/runtimes`);

export const listGpuInstances = (filters: GpuInstanceFilters = {}) => {
  const query = new URLSearchParams();
  if (filters.state) query.set('state', filters.state);
  if (filters.account_id) query.set('account_id', filters.account_id);
  if (filters.provider) query.set('provider', filters.provider);
  const suffix = query.toString() ? `?${query.toString()}` : '';
  return apiFetch<GpuInstance[]>(`/api/gpu/instances${suffix}`);
};
export const getGpuInstance = (instanceId: string) =>
  apiFetch<GpuInstance>(`/api/gpu/instances/${encodeURIComponent(instanceId)}`);
export const getInstanceJobs = (instanceId: string) =>
  apiFetch<GpuJob[]>(`/api/gpu/instances/${encodeURIComponent(instanceId)}/jobs`);
export const getInstanceEvents = (instanceId: string) =>
  apiFetch<GpuEvent[]>(`/api/gpu/instances/${encodeURIComponent(instanceId)}/events`);
export const setInstanceRetention = (instanceId: string, body: InstanceRetentionRequest, idempotencyKey: string) =>
  apiFetch<GpuInstance>(`/api/gpu/instances/${encodeURIComponent(instanceId)}/retention`, write('PATCH', body, idempotencyKey));
export const createSharedInstance = (body: SharedCreateRequest, key: string) =>
  apiFetch<GpuInstance>('/api/gpu/instances/shared', write('POST', body, key));
export const hideSharedHistory = (ids: string[]) =>
  apiFetch<{ count: number }>('/api/gpu/instances/shared/history/hide', post({ instance_ids: ids, confirmed: true }));
export const updateSharedKeepalive = (id: string, body: KeepaliveRequest, key: string) =>
  apiFetch<GpuInstance>(`/api/gpu/instances/${encodeURIComponent(id)}/keepalive`, write('PATCH', body, key));
export const updateSharedSharing = (id: string, body: SharingRequest, key: string) =>
  apiFetch<GpuInstance>(`/api/gpu/instances/${encodeURIComponent(id)}/sharing`, write('PATCH', body, key));
export const triggerSharedWarmup = (id: string, body: WarmupRequest, key: string) =>
  apiFetch<GpuInstance>(`/api/gpu/instances/${encodeURIComponent(id)}/warmup`, write('POST', body, key));
export const stopGpuInstance = (instanceId: string, idempotencyKey: string, options?: StopOptions) =>
  apiFetch<GpuInstance>(`/api/gpu/instances/${encodeURIComponent(instanceId)}/stop`, write('POST', { confirmed: true, ...options }, idempotencyKey));
export const stopInstance = stopGpuInstance;
export const getWorkbench = (instanceId: string) =>
  apiFetch<Workbench>(`/api/gpu/instances/${encodeURIComponent(instanceId)}/workbench`);
export const workbenchAction = (instanceId: string, action: WorkbenchAction, params: Record<string, unknown> = {}, idempotencyKey: string) =>
  apiFetch<WorkbenchActionResult>(
    `/api/gpu/instances/${encodeURIComponent(instanceId)}/workbench/actions`,
    write('POST', { ...params, action }, idempotencyKey),
  );

// Short aliases keep the domain names usable from settings/compute pages.
export const getAccounts = getGoogleAccounts;
export const createAccount = createGoogleAccount;
export const updateAccount = updateGoogleAccount;
export const disconnectAccount = disconnectGoogleAccount;
export const startAccountAuth = startGoogleAccountAuth;
export const listInstances = listGpuInstances;
export const getInstance = getGpuInstance;
export const listInstanceJobs = getInstanceJobs;
export const listInstanceEvents = getInstanceEvents;
export const stopGpuCompute = () => apiFetch<Record<string, unknown>>('/api/gpu/admin/compute/stop', post({}));
export const smokeTestGpuWorkflow = (id: string) => apiFetch<GpuWorkflow>(`/api/gpu/workflows/${encodeURIComponent(id)}/smoke-test`, post({}));

export const getGpuLoras = (workflowKey: string) =>
  apiFetch<LoraCatalog>('/api/gpu/loras?workflow_key=' + encodeURIComponent(workflowKey));

export const MAX_LORA_BYTES = 1_500_000_000;
export function validLoraFile(file: Pick<File, 'name' | 'size'>, limit = MAX_LORA_BYTES) {
  return !/[\\/]/.test(file.name) && /\.safetensors$/i.test(file.name)
    && file.size > 0 && file.size <= Math.min(MAX_LORA_BYTES, limit);
}

export async function uploadDriveLora(file: File, onProgress?: (percent: number) => void, limit?: number) {
  if (!validLoraFile(file, limit)) throw new Error('请选择非空且不超过 1.5 GB 的 .safetensors 文件。');
  const { upload_url } = await apiFetch<{ upload_url: string }>('/api/gpu/loras/upload', post({ name: file.name, size: file.size }));
  // The Drive session URL authorizes a direct PUT. Never forward Studio credentials.
  await new Promise<void>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('PUT', upload_url);
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = event => onProgress?.(Math.min(99, Math.floor(100 * event.loaded / file.size)));
    xhr.onerror = xhr.onabort = () => reject(new Error('Drive 上传中断，请检查网络后重试。'));
    xhr.onload = () => {
      if (xhr.status < 200 || xhr.status >= 300) return reject(new Error('Drive 上传失败（HTTP ' + xhr.status + '），请检查账号权限与剩余空间。'));
      onProgress?.(100);
      resolve();
    };
    xhr.send(file);
  });
}

export async function uploadAsset(projectId: string, file: File, onProgress?: (progress: number) => void): Promise<GalleryAsset> {
  const body = new FormData(); body.append('project_id', projectId); body.append('file', file);
  const token = sessionToken();
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest(); xhr.open('POST', `${API_BASE}/api/assets`); xhr.withCredentials = true; xhr.timeout = 180000;
    if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`);
    xhr.upload.onprogress = (event) => { if (event.lengthComputable) onProgress?.(Math.round(event.loaded / event.total * 100)); };
    xhr.onload = () => {
      let data: unknown;
      try {
        data = JSON.parse(xhr.responseText);
      } catch {
        reject(new ApiError('上传服务响应异常'));
        return;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          resolve(unwrapGpuResponse<GalleryAsset>(data as ApiEnvelope<GalleryAsset> | GalleryAsset));
        } catch (error) {
          reject(error);
        }
        return;
      }
      const payload = isRecord(data) ? data : {};
      const error = isRecord(payload.error) ? payload.error : payload;
      if (token && token === sessionToken() && (xhr.status === 401 || error.code === 'USER_DISABLED')) logout();
      reject(new ApiError(String(error.message || '素材上传失败'), xhr.status, String(error.code || 'UPLOAD_FAILED')));
    };
    xhr.onerror = () => reject(new ApiError('网络中断，请检查素材列表后重试'));
    xhr.ontimeout = () => reject(new ApiError('素材上传超时，请检查网络或压缩素材后重试', 0, 'UPLOAD_TIMEOUT'));
    xhr.send(body);
  });
}
export const assetUrl = (asset: GalleryAsset, thumbnail = false) => thumbnail && !asset.mime?.startsWith('audio/') ? asset.thumbnail_url || `/api/assets/${asset.id}/thumbnail` : asset.download_url || `/api/assets/${asset.id}/download`;
export interface AssetMediaError { code: string; message: string; retryable: boolean }

export async function probeAssetMediaError(assetId: string, kind: 'preview' | 'download' = 'download'): Promise<AssetMediaError | null> {
  const headers = new Headers({ Range: 'bytes=0-0' });
  const token = sessionToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);
  try {
    const response = await fetch(`${API_BASE}/api/assets/${encodeURIComponent(assetId)}/${kind}`, {
      headers, credentials: 'include', signal: AbortSignal.timeout?.(45000),
    });
    if (response.ok) {
      // A server ignoring Range may be sending the entire video.
      void response.body?.cancel().catch(() => {});
      return null;
    }
    const body: unknown = await response.json().catch((cause) => {
      if (cause instanceof SyntaxError) return null;
      throw cause;
    });
    const data = isRecord(body) ? body : {};
    const error = isRecord(data.error) ? data.error : data;
    return {
      code: typeof error.code === 'string' ? error.code : 'HTTP_ERROR',
      message: typeof error.message === 'string' && error.message ? error.message : `媒体加载失败（${response.status}）`,
      retryable: typeof error.retryable === 'boolean' ? error.retryable : response.status >= 500 || response.status === 429,
    };
  } catch {
    return { code: 'NETWORK_ERROR', message: '网络连接异常，请稍后重试', retryable: true };
  }
}

export const updateAsset = (id: string, favorite: boolean) => apiFetch<GalleryAsset>(`/api/assets/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify({ favorite }) });
export const renameAsset = (id: string, filename: string) => apiFetch<GalleryAsset>(`/api/assets/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify({ filename }) });
export const deleteAsset = (id: string) => apiFetch<void>(`/api/assets/${encodeURIComponent(id)}`, { method: 'DELETE' });
export const batchDeleteAssets = (assetIds: string[]) => apiFetch<{ deleted_ids: string[]; deleted_count: number }>('/api/assets/batch-delete', post({ asset_ids: assetIds }));

export interface GoogleClientConfig { configured: boolean; client_id?: string; redirect_uri: string; source?: string; }
export const getGoogleClientConfig = (accountId?: string) => apiFetch<GoogleClientConfig>(`/api/gpu/auth/google/config${accountId ? `?account_id=${encodeURIComponent(accountId)}` : ''}`);
export const saveGoogleClientConfig = (body: {account_id?: string; client_id?: string; client_secret?: string; client_json?: Record<string, unknown>; confirmed: true}) => apiFetch<GoogleClientConfig>('/api/gpu/auth/google/config', post(body));
export const getReferenceAssets = (projectId: string) => apiFetch<GalleryAsset[]>(`/api/assets?project_id=${encodeURIComponent(projectId)}`);

export function createGpuBatch(jobs: GpuJobRequest[], mode: 'save'|'smart'|'batch'|'retain', idleSeconds: number, idempotencyKey: string) {
  return apiFetch<{ id: string; job_ids: string[] }>('/api/gpu/batches', {method:'POST',headers:{'Idempotency-Key':idempotencyKey},body:JSON.stringify({jobs,mode,idle_seconds:Math.min(1800, Math.max(0, idleSeconds))})});
}

export const retryGpuAttempt = (
  id: string,
  key: string,
  executionPolicy?: Record<string, unknown>,
) => apiFetch<GpuJob>(
  `/api/gpu/jobs/${encodeURIComponent(id)}/attempts`,
  {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
    body: JSON.stringify(executionPolicy ? { execution_policy: executionPolicy } : {}),
  },
);
