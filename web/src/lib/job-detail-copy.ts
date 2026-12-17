import { formatInstanceTime } from './instance-time';
import { friendlyLabel } from './labels';
import { terminalStates } from './ui-helpers';

export function taskStatusNote(job: { state?: string; workflow_smoke?: boolean; awaiting_prep?: boolean; prep?: boolean }): string {
  const done = ['completed', 'succeeded', 'success'].includes(String(job.state || '').toLowerCase());
  if (job.state === 'waiting_for_capacity' && job.awaiting_prep) {
    return '正在等待 CPU 准备环境和模型缓存，完成后会继续申请 GPU。下方显示关联缓存任务的进度与日志。';
  }
  if (job.prep) {
    if (done) return 'CPU 缓存准备已完成。';
    return terminalStates.has(job.state || '') ? 'CPU 缓存准备已结束。' : '正在使用 CPU 准备环境和模型文件。';
  }
  if (job.workflow_smoke === true) {
    return done
      ? '管理员首次试跑验证已完成，工作流是否发布请查看工作流设置。'
      : '这是工作流启用前的管理员试跑，这里只显示本次试跑的进度。';
  }
  return '';
}

export function paramRows(params: Record<string, unknown> | null | undefined): Array<{ key: string; label: string; value: string }> {
  if (!params) return [];
  return Object.entries(params).flatMap(([key, value]) => {
    if (value === null || value === undefined || value === '') return [];
    const text = typeof value === 'object' ? JSON.stringify(value) : String(value);
    return [{ key, label: friendlyLabel(key, key), value: text }];
  });
}

export function cleanLog(text: string) {
  return text
    .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, '')
    .replace(/(?:\x1b\[|\x9b|\\(?:u001b|x1b)\[)[0-?]*[ -/]*[@-~]/gi, '')
    .replace(/[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]/g, '');
}

export function errorSummary(text: string) {
  const lines = cleanLog(text).split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  const reason = lines.slice().reverse().find(line => /(?:Error|Exception|Failure):|显存不足|无法分配|失败原因/i.test(line))
    || lines.find(line => !/^(Traceback|File "|.*comfy\.log|last \d+ lines)/i.test(line))
    || lines[lines.length - 1] || '';
  return reason.length > 160 ? reason.slice(0, 159) + '…' : reason;
}

export function localLog(text: string, reference?: string | number) {
  // A snapshot has a UTC collection date even when individual lines only carry the time.
  const date = new Date(typeof reference === 'number' ? reference * 1000 : reference || Date.now());
  const day = (Number.isNaN(date.getTime()) ? new Date() : date).toISOString().slice(0, 10);
  return cleanLog(text)
    .replace(/\b\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)/g, stamp => formatInstanceTime(stamp))
    .replace(/\[(\d\d:\d\d:\d\d) UTC\]/g, (stamp, time) => {
      const instant = new Date(day + 'T' + time + 'Z');
      return Number.isNaN(instant.getTime()) ? stamp : '[' + instant.toLocaleTimeString(undefined, { hourCycle: 'h23' }) + ']';
    });
}
