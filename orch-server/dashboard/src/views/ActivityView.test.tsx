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
