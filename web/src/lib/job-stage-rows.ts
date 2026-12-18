const stages: Array<[string, string]> = [
  ['queued', '排队等待'], ['queue', '排队等待'], ['prep_cache', '准备共享缓存'],
  ['allocate', '分配算力'], ['restore_env', '恢复运行环境'],
  ['restore_weights', '恢复模型权重'], ['restore_runtime', '并行恢复环境与模型'],
  ['warm_reuse', '复用已就绪环境'],
  ['start_comfy', '启动 ComfyUI'], ['comfy_start', '启动 ComfyUI'],
  ['sampling', '采样生成'], ['upload', '保存产物'], ['cleanup', '释放算力'], ['delete', '释放算力'],
  ['prep_env', '准备运行环境'], ['prep_weights', '准备模型权重'],
];

const stageLabels = new Map([
  ...stages,
  ['validating', '校验任务'], ['waiting_for_capacity', '等待算力'],
  ['allocating', '分配算力'], ['preparing', '准备运行环境'], ['loading', '加载运行环境'],
  ['running', '运行中'], ['uploading', '保存产物'], ['cleaning_up', '释放算力'],
  ['cleanup_pending', '等待释放算力'],
]);

const stateLabels = new Map([
  ['queued', '排队中'], ['validating', '校验中'], ['waiting_for_capacity', '等待算力'],
  ['allocating', '分配中'], ['preparing', '准备中'], ['loading', '加载中'],
  ['running', '运行中'], ['uploading', '上传中'], ['cleaning_up', '清理中'],
  ['cleanup_pending', '待清理'], ['completed', '已完成'], ['failed', '失败'],
  ['succeeded', '已完成'], ['failed_final', '失败'], ['blocked', '已阻止'], ['cancelled_local', '已取消'],
  ['cancelled', '已取消'], ['canceled', '已取消'], ['cancelling', '取消中'],
]);

export function jobStageLabel(value: unknown): string {
  const key = String(value ?? '');
  return stageLabels.get(key) || key || '阶段未知';
}

export function jobStateLabel(
  value: unknown,
  job?: { awaiting_prep?: boolean; queue_gpu?: string | null; queue_state?: string | null },
): string {
  const raw = String(value ?? '').trim();
  const key = raw.toLowerCase();
  if (job?.queue_state === 'waiting_shared_instance' && ['queued', 'validating', 'waiting_for_capacity'].includes(key)) return '等待共享热机接力';
  if (key === 'waiting_for_capacity') {
    if (job?.awaiting_prep) return '准备缓存';
    if (job?.queue_state === 'allocation_retry') return job?.queue_gpu ? `重试申请 ${job.queue_gpu}` : '自动重试中';
    if (job?.queue_state === 'runtime_retry') return job?.queue_gpu ? `自动重试 ${job.queue_gpu}` : '自动重试中';
    if (job?.queue_gpu) return `排队等 ${job.queue_gpu}`;
    if (job?.queue_state) return '排队等待';
  }
  return stateLabels.get(key) || raw || '状态未知';
}

export function jobStageRows(value: unknown): Array<{key: string; label: string; seconds: number}> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return [];
  const data = value as Record<string, unknown>;
  const orderedKeys = stages.map(([key]) => key);
  const knownKeys = new Set(orderedKeys);
  const keys = [...orderedKeys, ...Object.keys(data).filter((key) => !knownKeys.has(key))];
  return keys.flatMap((key) => {
    const seconds = data[key];
    return typeof seconds === 'number' && Number.isFinite(seconds) && seconds >= 0
      ? [{ key, label: jobStageLabel(key), seconds }] : [];
  });
}
