import { fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { ActivityView } from './ActivityView';

afterEach(() => vi.unstubAllGlobals());

function row(id: number, actor_name = 'Google user') {
  return { cursor: 'time|' + id, at: '2026-12-17T10:00:00Z', actor_name,
    node_id: 'node A', action: 'approve', target: 'repo-' + id, outcome: 'succeeded' };
}

function reply(records: unknown[], status = 200) {
  return new Response(JSON.stringify({ records }), { status });
}

it('keeps reported claims separate from all four actors', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply([
    { ...row(4, 'admin@example.org'), actor_kind: 'google' },
    { ...row(3, 'Approval key'), reported_by: { agent: 'robot', session: 'abc', person: 'Pat' },
      reported_approved_by: 'script', outcome: 'refused' },
    { ...row(2, 'Automatic update'), outcome: 'failed' }, row(1, 'Local page'),
  ])));
  render(<ActivityView refresh={0} nodes={[]} />);
  const rows = await screen.findAllByRole('article');
  expect(rows.map(r => r.querySelector('strong')?.textContent)).toEqual([
    'admin@example.org', 'Approval key', 'Automatic update', 'Local page',
  ]);
  expect(within(rows[1]).getByText(/^reported:/)).toHaveTextContent('agent robot · session abc · person Pat · script');
  expect(rows[1]).toHaveTextContent('Refused');
  expect(rows[2]).toHaveTextContent('Failed');
});

it('pages by cursor, keeps older rows on refresh and scopes requests to a machine', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(reply(Array.from({ length: 50 }, (_, i) => row(51 - i))))
    .mockResolvedValueOnce(reply([row(2), row(1)]))
    .mockResolvedValueOnce(reply([row(52), row(51)]))
    .mockResolvedValueOnce(reply([]));
  vi.stubGlobal('fetch', fetch);
  const view = render(<ActivityView refresh={0} nodes={[]} />);
  fireEvent.click(await screen.findByText('Load older'));
  await screen.findByText('repo-1');
  expect(fetch.mock.calls[1][0]).toContain('before=time%7C2');
  view.rerender(<ActivityView refresh={1} nodes={[]} />);
  await screen.findByText('repo-52');
  expect(screen.getAllByRole('article')).toHaveLength(52);
  expect(screen.getByText('repo-1')).toBeVisible();
  fireEvent.change(screen.getByLabelText('Machine'), { target: { value: 'node A' } });
  await screen.findByText('No activity');
  expect(fetch.mock.calls[3][0]).toContain('node_id=node+A');
  expect(fetch.mock.calls[3][0]).not.toContain('before');
});

it('shows loading, retry, unavailable and empty states', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(reply([], 500))
    .mockResolvedValueOnce(reply([], 404)).mockResolvedValueOnce(reply([])));
  const view = render(<ActivityView refresh={0} nodes={[]} />);
  expect(view.container.querySelector('[aria-busy=true]')).toBeTruthy();
  await screen.findByRole('alert');
  fireEvent.click(screen.getByText('Retry'));
  await screen.findByText(/not available/);
  view.rerender(<ActivityView refresh={1} nodes={[]} />);
  await screen.findByText('No activity');
});

it('inserts a late offline replay inside the second page and keeps paging', async () => {
  const first = Array.from({ length: 50 }, (_, i) => row(150 - i));
  const second = Array.from({ length: 50 }, (_, i) => row(100 - i));
  const replay = { ...row(80), cursor: 'time|151', target: 'offline replay' };
  const refreshed = [...second.slice(0, 20), replay, ...second.slice(20, 49)];
  const fetch = vi.fn()
    .mockResolvedValueOnce(reply(first))
    .mockResolvedValueOnce(reply(second))
    .mockResolvedValueOnce(reply(first))
    .mockResolvedValueOnce(reply(refreshed))
    .mockResolvedValueOnce(reply([row(51), row(50)]))
    .mockResolvedValueOnce(reply([row(50)]));
  vi.stubGlobal('fetch', fetch);
  const view = render(<ActivityView refresh={0} nodes={[]} />);
  fireEvent.click(await screen.findByText('Load older'));
  await screen.findByText('repo-51');
  view.rerender(<ActivityView refresh={1} nodes={[]} />);
  await screen.findByText('offline replay');
  const rows = screen.getAllByRole('article');
  expect(rows[69]).toHaveTextContent('repo-81');
  expect(rows[70]).toHaveTextContent('offline replay');
  expect(rows[71]).toHaveTextContent('repo-80');
  expect(screen.getAllByText('repo-51')).toHaveLength(1);
  expect(fetch.mock.calls[4][0]).toContain('before=time%7C52');
  fireEvent.click(screen.getByText('Load older'));
  await screen.findByText('repo-50');
  expect(fetch.mock.calls[5][0]).toContain('before=time%7C51');
  expect(screen.getAllByRole('article')).toHaveLength(102);
});

it('distinguishes service commands and keeps machine detail apart from attribution', async () => {
  const command = { action: 'service_command', target: 'web', outcome: 'sent' };
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply([
    { ...row(4), ...command, detail: 'restart' },
    { ...row(3), ...command, detail: 'stop' },
    { ...row(2), detail: 'Local page: timeout', reported_by: { agent: 'robot' } },
    { ...row(1), detail: null },
  ])));
  render(<ActivityView refresh={0} nodes={[]} />);
  const rows = await screen.findAllByRole('article');
  expect(rows[0]).toHaveTextContent('service command · restart · web');
  expect(rows[1]).toHaveTextContent('service command · stop · web');
  expect(within(rows[2]).getByText('Local page: timeout')).toBeVisible();
  expect(within(rows[2]).getByText('reported: agent robot')).toBeVisible();
  expect(within(rows[2]).getByText('Google user')).toBeVisible();
  expect(within(rows[3]).getByText('repo-1').parentElement).toHaveTextContent(/^approve · repo-1$/);
});

it('shows the API method and distinguishes refusals, approvals and machine success', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(reply([
    { ...row(3), action: 'api', target: '/api/orch/approve', detail: 'POST', outcome: 'refused' },
    { ...row(2), outcome: 'approved' },
    { ...row(1, 'Local page'), outcome: 'ok' },
  ])));
  render(<ActivityView refresh={0} nodes={[]} />);
  const rows = await screen.findAllByRole('article');
  expect(within(rows[0]).getByText('POST')).toBeVisible();
  expect(within(rows[0]).getByText('Refused')).toHaveClass('st-fail');
  expect(within(rows[1]).getByText('Approved')).toHaveClass('st-ok');
  expect(within(rows[2]).getByText('OK')).toHaveClass('st-ok');
});
