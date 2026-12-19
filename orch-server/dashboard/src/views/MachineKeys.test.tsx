import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { MachineKeys } from './MachineKeys';

it('shows a newly issued key once and confirms removal', async () => {
  const policy = { enabled: true, machines: [{ machine: 'edge', created: '2026-01-01', last_auth: 'own' }] };
  const fetcher = vi.fn(async (_url: string, init: RequestInit) =>
    Response.json(init.method ? { key: 'only-once' } : policy));
  vi.stubGlobal('fetch', fetcher);
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
  try {
    render(<MachineKeys />);
    fireEvent.change(await screen.findByLabelText('Machine name'), { target: { value: 'new' } });
    fireEvent.click(screen.getByText('Create key'));
    expect(await screen.findByText('only-once')).toBeVisible();
    fireEvent.click(screen.getByText('Done'));
    expect(screen.queryByText('only-once')).toBeNull();
    fireEvent.click(screen.getByText('Remove'));
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('edge'));
    expect(fetcher.mock.calls.some(([url]) => url.endsWith('/remove'))).toBe(false);
    confirm.mockReturnValue(true);
    fireEvent.click(screen.getByText('Remove'));
    await waitFor(() => expect(fetcher.mock.calls.some(([url]) => url.endsWith('/remove'))).toBe(true));
  } finally {
    vi.unstubAllGlobals();
    confirm.mockRestore();
  }
});
