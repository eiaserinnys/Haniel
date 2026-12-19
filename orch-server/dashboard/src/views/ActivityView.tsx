import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Empty, LoadError, Skeleton } from '@/components/shared/LoadStates';
import { Status } from '@/components/shared/Status';
import { ACTIVITY_LIMIT, ApiError, fetchRecords } from '@/lib/api';
import { timeOfDay } from '@/lib/utils';
import type { ActivityRecord, OrchestratorNode } from '@/types';

interface Props {
  refresh: number;
  nodes: OrchestratorNode[];
}

export function ActivityView({ refresh, nodes }: Props) {
  const [machine, setMachine] = useState('');
  const [seen, setSeen] = useState<string[]>([]);
  const options = new Set([...nodes.map(n => n.node_id), ...seen]);

  return <>
    <div className="page-head">
      <h1 className="page-title">Activity</h1>
      <select className="btn btn-outline" aria-label="Machine" style={{ maxWidth: '100%' }}
        value={machine} onChange={e => setMachine(e.target.value)}>
        <option value="">All machines</option>
        {[...options].map(id => <option key={id}>{id}</option>)}
      </select>
    </div>
    <Records key={machine} machine={machine} refresh={refresh} onMachines={setSeen} />
  </>;
}

function Records({ machine, refresh, onMachines }: {
  machine: string;
  refresh: number;
  onMachines: (ids: string[]) => void;
}) {
  const [rows, setRows] = useState<ActivityRecord[]>();
  const [more, setMore] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<'missing' | 'refresh' | 'older'>();
  const loading = useRef(false);
  const loaded = useRef(new Map<string, ActivityRecord>());

  const ledger = useRef<HTMLDivElement>(null);
  const anchor = useRef<{ row: Element; scroller: HTMLElement; top: number } | null>(null);

  useLayoutEffect(() => {
    const saved = anchor.current;
    anchor.current = null;
    if (!saved) return;
    // Native scroll anchoring may already have kept this row in place.
    const shift = saved.row.getBoundingClientRect().top - saved.top;
    if (shift) saved.scroller.scrollTop += shift;
  }, [rows]);

  const load = useCallback(async (older = false) => {
    if (loading.current) return;
    loading.current = true;
    setBusy(true);
    setError(undefined);
    try {
      const current = loaded.current;
      const oldest = Array.from(current.keys()).at(-1);
      let before = older ? oldest : undefined;
      const incoming: ActivityRecord[] = [];
      // Offline machines can replay events anywhere in the loaded time range.
      // Follow server order through the oldest visible cursor, even on overlap.
      while (true) {
        const { records } = await fetchRecords(machine, before);
        const full = records.length === ACTIVITY_LIMIT;
        const boundary = older ? -1 : records.findIndex(r => r.cursor === oldest);
        // Keep the same paging boundary when new events shift the last page.
        if (boundary >= 0) {
          incoming.push(...records.slice(0, boundary + 1));
          setMore(full || boundary < records.length - 1);
          break;
        }
        incoming.push(...records);
        if (older || !oldest || !full) {
          setMore(full);
          break;
        }
        before = records.at(-1)?.cursor;
      }
      const entries = incoming.map(row => [row.cursor, row] as const);
      const merged = new Map(older ? [...current, ...entries] : [...entries, ...current]);
      loaded.current = merged;
      const list = [...merged.values()];
      const scroller = ledger.current?.closest('main');
      if (!older && scroller && scroller.scrollTop > 0 && ledger.current) {
        const top = scroller.getBoundingClientRect().top;
        const row = Array.from(ledger.current.children).find(el => el.getBoundingClientRect().bottom > top);
        if (row) anchor.current = { row, scroller, top: row.getBoundingClientRect().top };
      }
      setRows(list);
      if (!machine) onMachines([...new Set(list.flatMap(r => r.node_id ? [r.node_id] : []))]);
    } catch (err) {
      setError(err instanceof ApiError && err.status === 404 ? 'missing' : older ? 'older' : 'refresh');
    } finally {
      loading.current = false;
      setBusy(false);
    }
  }, [machine, onMachines]);

  useEffect(() => { void load(); }, [load, refresh]);

  if (error === 'missing') return <Empty text="Activity is not available on this hub." />;
  return <>
    {error && <LoadError what="activity" detail="The hub did not return records."
      onRetry={() => load(error === 'older')} />}
    {!rows && !error && <Skeleton rows={5} />}
    {rows && <div ref={ledger} className="ledger">
      {!rows.length && <Empty title="No activity" text="No changes recorded." />}
      {rows.map(row => <ActivityRow key={row.cursor} row={row} />)}
    </div>}
    {more && <button className="btn btn-outline" disabled={busy}
      onClick={() => load(true)}>Load older</button>}
  </>;
}

function ActivityRow({ row }: { row: ActivityRecord }) {
  const claims = Object.entries(row.reported_by ?? {}).map(([field, value]) => `${field} ${value}`);
  if (row.reported_approved_by) claims.push(row.reported_approved_by);
  const label = row.outcome.charAt(0).toUpperCase() + row.outcome.slice(1);
  return (
    <article className="row h-row sel" style={{ overflowWrap: 'anywhere' }}>
      <time className="h-time mono" dateTime={row.at}>{timeOfDay(row.at)}</time>
      <span className="h-state">
        <Status state={row.outcome === 'succeeded' ? 'success' : row.outcome} label={label} />
      </span>
      <div className="h-main">
        <strong>{row.actor_name}</strong>
        <div>
          {row.action.replaceAll('_', ' ')} · {row.action === 'service_command' && row.detail && <>{row.detail} · </>}
          <span>{row.target}</span>
        </div>
        {row.action !== 'service_command' && row.detail && <div>{row.detail}</div>}
        <div className="r-meta">
          {row.node_id && <span>{row.node_id}</span>}
        </div>
        {claims.length > 0 && <div className="r-meta">reported: {claims.join(' · ')}</div>}
      </div>
      <div className="r-metric"><span className="m-label">{new Date(row.at).toLocaleDateString()}</span></div>
    </article>
  );
}
