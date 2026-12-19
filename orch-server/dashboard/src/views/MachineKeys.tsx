import { LoadError, Skeleton } from "@/components/shared/LoadStates";
import { useEffect, useState } from 'react';
import { request } from '@/lib/api';
import { absTime } from '@/lib/utils';

type Machine = {
  machine: string;
  connected: boolean;
  last_auth: 'own' | 'shared' | null;
  created: string | null;
  first_used: string | null;
};
type Policy = { machines: Machine[]; enabled: boolean };
const path = '/api/orch/machine-keys';

export interface MachineKeysProps {
  pushToast?: (text: string, kind: "success" | "error") => void;
}

export function MachineKeys({ pushToast }: MachineKeysProps) {
  const [policy, setPolicy] = useState<Policy>();
  const [loadFailed, setLoadFailed] = useState(false);
  const [name, setName] = useState('');
  const [issued, setIssued] = useState<{ machine: string; key: string }>();
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    let active = true;
    async function refresh() {
      try {
        const data = await request<Policy>(path);
        if (active && Array.isArray(data.machines)) {
          setPolicy(data);
          setLoadFailed(false);
        }
      } catch {
        if (active) setLoadFailed(true);
      }
    }
    void refresh();
    const timer = setInterval(refresh, 10000);
    return () => { active = false; clearInterval(timer); };
  }, [revision]);

  async function change(action: '' | '/remove' | '/shared', machine = '') {
    if (!policy || busy) return;
    setBusy(true);
    try {
      if (action === '/shared' && policy.enabled) {
        const latest = await request<Policy>(path);
        const names = latest.machines.filter(m => m.connected && m.last_auth === 'shared');
        if (!window.confirm('Turn off the shared secret? Machines to disconnect: ' +
          (names.map(m => m.machine).join(', ') || 'none'))) return;
      }
      if (action === '/remove' && !window.confirm('Remove the key for ' + machine + '? A machine using it will disconnect.')) return;
      if (!action && policy.machines.some(m => m.machine === machine && m.created) &&
          !window.confirm('Replace the key for ' + machine + '? A machine using it will disconnect.')) return;
      const result = await request<{ key?: string }>(path + action, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(action === '/shared' ? { enabled: !policy.enabled } : { machine }),
      });
      if (result.key) {
        setIssued({ machine, key: result.key });
        setName('');
      } else if (issued?.machine === machine) setIssued(undefined);
      setRevision(r => r + 1);
    } catch {
      const operation = { '': 'create the key', '/remove': 'remove the key', '/shared': 'change the shared secret setting' }[action];
      pushToast?.('Could not ' + operation + '. Try again.', 'error');
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="machine-keys" aria-label="Machine keys">
      <h2 className="page-title">Machine keys</h2>
      {loadFailed && <LoadError what="machine keys" detail="Could not refresh machine key settings." onRetry={() => setRevision(r => r + 1)} />}
      {!policy ? (!loadFailed && <Skeleton rows={2} />) : <>
        <div className="key-line">
          <span>Shared secret {policy.enabled ? 'on' : 'off'}</span>
          <button className="btn btn-outline" disabled={busy} onClick={() => change('/shared')}>
            {policy.enabled ? 'Turn off' : 'Turn on'}
          </button>
        </div>
        {issued ? <div className="key-line">
          <strong>Save this key for {issued.machine} now. It appears only once.</strong>
          <code className="sel">{issued.key}</code>
          <button className="btn btn-primary" onClick={async () => {
            try {
              await navigator.clipboard.writeText(issued.key);
              pushToast?.('Key copied.', 'success');
            } catch {
              pushToast?.('Select and copy the key manually.', 'error');
            }
          }}>Copy</button>
          <button className="btn btn-outline" onClick={() => setIssued(undefined)}>Done</button>
        </div> : <form className="key-line" onSubmit={e => { e.preventDefault(); void change('', name.trim()); }}>
          <input className="input" aria-label="Machine name" placeholder="Machine name" value={name} onChange={e => setName(e.target.value)} />
          <button className="btn btn-primary" disabled={!name.trim() || busy}>Create key</button>
        </form>}
        {policy.machines.map(m => <div key={m.machine} className="key-line">
          <div>
            <strong>{m.machine}</strong> · {m.connected ? 'Connected' : 'Offline'} · {m.last_auth === 'shared' ? 'Shared secret' : m.last_auth ? 'Own key' : 'Never joined'}
            <div>{m.created ? 'Created ' + absTime(m.created) + (m.first_used ? ' · First used ' + absTime(m.first_used) : ' · Unused') : m.last_auth === 'own' ? 'Key removed' : 'No key'}</div>
          </div>
          {m.created && <button className="btn btn-danger" disabled={busy} onClick={() => change('/remove', m.machine)}>Remove</button>}
        </div>)}
      </>}
    </section>
  );
}
