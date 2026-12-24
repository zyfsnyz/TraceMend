import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { RisksPage } from './RisksPage';
import { TracesPage } from './TracesPage';
import { getTrace, getTraces } from '../api/client';
import type { Trace, TraceListResponse } from '../api/types';

vi.mock('../api/client', () => ({ deleteTrace: vi.fn(), getTrace: vi.fn(), getTraces: vi.fn() }));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function makeTrace(id: string, name: string): Trace {
  return {
    id, name, source: 'test', status: 'completed', model: 'test-model', input: null, output: null,
    started_at: '2026-11-11T10:00:00Z', ended_at: null, duration_ms: 10,
    prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, tags: [], metadata: {}, error: null,
    risk_count: 1, span_count: 0,
  };
}

function makeList(trace: Trace): TraceListResponse {
  return { items: [trace], total: 1, page: 1, page_size: 20, pages: 1 };
}

function renderAt(ui: React.ReactNode, route: string) {
  return render(<MemoryRouter initialEntries={[route]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>{ui}</MemoryRouter>);
}

describe('异步请求只接受最新一代结果', () => {
  beforeEach(() => vi.clearAllMocks());

  it('TracesPage：A 慢 B 快且 A 最后完成时保留 B，并不恢复 loading', async () => {
    const user = userEvent.setup();
    const slowA = deferred<TraceListResponse>();
    const fastB = deferred<TraceListResponse>();
    vi.mocked(getTraces).mockReturnValueOnce(slowA.promise).mockReturnValueOnce(fastB.promise);
    renderAt(<TracesPage />, '/traces');
    await waitFor(() => expect(getTraces).toHaveBeenCalledTimes(1));

    await user.selectOptions(screen.getByRole('combobox', { name: '风险筛选' }), 'high');
    await waitFor(() => expect(getTraces).toHaveBeenCalledTimes(2));
    await act(async () => { fastB.resolve(makeList(makeTrace('b', '快速 B'))); await fastB.promise; });
    expect(await screen.findByText('快速 B')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '刷新' })).toBeEnabled();

    await act(async () => { slowA.resolve(makeList(makeTrace('a', '慢速 A'))); await slowA.promise; });
    expect(screen.getByText('快速 B')).toBeInTheDocument();
    expect(screen.queryByText('慢速 A')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '刷新' })).toBeEnabled();
  });

  it('RisksPage：旧一代列表最后完成时不覆盖新一代列表与风险徽标，且不请求详情', async () => {
    const user = userEvent.setup();
    const slowListA = deferred<TraceListResponse>();
    const fastListB = deferred<TraceListResponse>();
    const sharedA = { ...makeTrace('shared', '慢速 A'), risk_severities: ['low'] };
    const sharedB = { ...makeTrace('shared', '快速 B'), risk_severities: ['high'] };
    vi.mocked(getTraces).mockReturnValueOnce(slowListA.promise).mockReturnValueOnce(fastListB.promise);
    renderAt(<RisksPage />, '/risks');
    await waitFor(() => expect(getTraces).toHaveBeenCalledTimes(1));

    await user.click(screen.getByRole('button', { name: '高风险' }));
    await waitFor(() => expect(getTraces).toHaveBeenCalledTimes(2));
    await act(async () => {
      fastListB.resolve({ ...makeList(sharedB), items: [sharedB] });
      await fastListB.promise;
    });
    const link = await screen.findByRole('link', { name: '快速 B' });
    const row = link.closest('div.flex.flex-wrap.items-center.gap-4')!;
    expect(within(row as HTMLElement).getByText('高风险')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '刷新' })).toBeEnabled();

    await act(async () => {
      slowListA.resolve({ ...makeList(sharedA), items: [sharedA, makeTrace('a-2', '旧 A2')] });
      await slowListA.promise;
    });
    expect(screen.getByRole('link', { name: '快速 B' })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: '慢速 A' })).not.toBeInTheDocument();
    expect(within(row as HTMLElement).getByText('高风险')).toBeInTheDocument();
    expect(within(row as HTMLElement).queryByText('低风险')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: '刷新' })).toBeEnabled();
    expect(getTrace).not.toHaveBeenCalled();
  });
});
