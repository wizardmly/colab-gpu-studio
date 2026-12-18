import { cuNumber } from '../lib/ui-helpers';
import styles from '../gpu.module.css';

type MeterProps = { label: string; used?: number | null; limit?: number | null; alert?: boolean };

function percentage({ used, limit }: MeterProps) {
  if (used == null || limit == null || limit <= 0) return null;
  return Math.max(0, used / limit * 100);
}

export function Meter(props: MeterProps) {
  const pct = percentage(props);
  if (pct === null) return null;
  const tone = props.alert || pct > 90 ? 'danger' : pct >= 75 ? 'warn' : 'good';
  return <div className={styles.meter} role="progressbar" aria-label={props.label} data-tone={tone}
    aria-valuenow={Math.min(100, Number(pct.toFixed(1)))}>
    <span style={{ width: `${Math.min(100, pct)}%` }} />
  </div>;
}

export function Quota(props: MeterProps) {
  const { label, used, limit } = props;
  const pct = percentage(props);
  return <div className={styles.quota}>
    <span>{label}</span>
    <strong>{cuNumber(used)} / {limit === null ? '不限额' : (limit ?? '—') + ' CU'}{pct !== null && ` · ${Number(pct.toFixed(1))}%`}</strong>
    <Meter {...props} />
    {used != null && limit != null && <small className="muted">配额余量（未扣预留） {cuNumber(Math.max(0, limit - used))} CU</small>}
  </div>;
}
