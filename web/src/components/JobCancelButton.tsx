import { useState } from 'react';
import { Square } from 'lucide-react';
import type { GpuJob } from '../lib/gpu-api';
import styles from '../gpu.module.css';

// Scheduler waiting states. A job with an assigned machine still requires confirmation.
export const waitingStates = new Set(['queued', 'validating', 'waiting_for_capacity', 'allocating']);

export function JobCancelButton({ job, onCancel }: { job: GpuJob; onCancel: (id: string) => void }) {
  const [confirming, setConfirming] = useState(false);
  const queued = waitingStates.has(String(job.state).toLowerCase())
    && (!job.instance_id || job.runtime_deleted || job.instance_state === 'deleted');

  if (confirming) {
    return (
      <span className="actions" role="group" aria-label="确认取消任务">
        <span className="small">任务将中断，已消耗的 CU 不退回。</span>
        <button className="button secondary small" type="button" onClick={() => setConfirming(false)}>暂不</button>
        <button className="button danger small" type="button" onClick={() => {
          setConfirming(false);
          onCancel(job.id);
        }}>确认取消</button>
      </span>
    );
  }
  return (
    <button className={`button secondary small ${styles.jobMainAction}`} type="button"
      onClick={() => queued ? onCancel(job.id) : setConfirming(true)}>
      <Square size={13} strokeWidth={1.8} aria-hidden />取消
    </button>
  );
}
