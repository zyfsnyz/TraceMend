import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { TracesPage } from './TracesPage';
import { getTraces } from '../api/client';
import type { Trace } from '../api/types';

vi.mock('../api/client', () => ({ deleteTrace: vi.fn(), getTrace: vi.fn(), getTraces: vi.fn() }));

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location-pathname">{location.pathname}</div>;
}

describe('TracesPage 链路链接与导航编码', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('Link href 与行点击 navigate 都对 trace.id 做 encodeURIComponent', async () => {
    const trickyId = 'tr/ace?x=1#frag 中';
    const trace: Trace = {
      id: trickyId, name: '特殊链路', source: 'test', status: 'completed', model: null,
      input: null, output: null, started_at: '2026-11-11T10:00:00Z', ended_at: null, duration_ms: 5,
      prompt_tokens: 1, completion_tokens: 1, total_tokens: 2, tags: [], metadata: {}, error: null,
      risk_count: 0, span_count: 0,
    };
    vi.mocked(getTraces).mockResolvedValue({ items: [trace], total: 1, page: 1, page_size: 20, pages: 1 });

    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={['/traces']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <TracesPage />
        <LocationProbe />
      </MemoryRouter>,
    );

    const link = await screen.findByRole('link', { name: '特殊链路' });
    const expectedPath = `/traces/${encodeURIComponent(trickyId)}`;
    expect(link).toHaveAttribute('href', expectedPath);

    const row = link.closest('tr')!;
    await user.click(row);
    await waitFor(() => expect(screen.getByTestId('location-pathname')).toHaveTextContent(expectedPath));
  });
});
