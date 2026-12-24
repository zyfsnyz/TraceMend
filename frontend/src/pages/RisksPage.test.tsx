import { render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { RisksPage } from './RisksPage';
import { getTrace, getTraces } from '../api/client';
import type { Trace, TraceListResponse } from '../api/types';

vi.mock('../api/client', () => ({ getTrace: vi.fn(), getTraces: vi.fn() }));

function makeTrace(id: string, name: string, extra: Partial<Trace> = {}): Trace {
  return {
    id, name, source: 'test', status: 'completed', model: 'test-model', input: null, output: null,
    started_at: '2026-11-11T10:00:00Z', ended_at: null, duration_ms: 10,
    prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, tags: [], metadata: {}, error: null,
    risk_count: 2, span_count: 0, ...extra,
  };
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/risks']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <RisksPage />
    </MemoryRouter>,
  );
}

describe('RisksPage 风险严重度列表契约', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('直接用 trace.risk_severities 渲染去重徽标和高风险边框，getTrace 调用 0 次', async () => {
    const highTrace = makeTrace('high-1', '高风险链路', { risk_severities: ['high', 'high'] });
    const mediumTrace = makeTrace('medium-1', '中风险链路', { risk_severities: ['medium'] });
    const list: TraceListResponse = { items: [highTrace, mediumTrace], total: 2, page: 1, page_size: 20, pages: 1 };
    vi.mocked(getTraces).mockResolvedValue(list);

    renderPage();

    const highLink = await screen.findByRole('link', { name: '高风险链路' });
    const highRow = highLink.closest('div.flex.flex-wrap.items-center.gap-4') as HTMLElement;
    const mediumRow = (screen.getByRole('link', { name: '中风险链路' })).closest('div.flex.flex-wrap.items-center.gap-4') as HTMLElement;

    expect(getTrace).not.toHaveBeenCalled();
    expect(within(highRow).getAllByText('高风险')).toHaveLength(1);
    expect(within(highRow).queryByText('中风险')).not.toBeInTheDocument();
    expect(highRow.className).toContain('border-l-red-400');
    expect(within(mediumRow).getByText('中风险')).toBeInTheDocument();
    expect(mediumRow.className).not.toContain('border-l-red-400');
  });

  it('缺少 risk_severities 的旧列表项不发起详情请求也不崩溃', async () => {
    const legacy = makeTrace('legacy-1', '旧契约链路');
    vi.mocked(getTraces).mockResolvedValue({ items: [legacy], total: 1, page: 1, page_size: 20, pages: 1 });

    renderPage();

    expect(await screen.findByRole('link', { name: '旧契约链路' })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: '刷新' })).toBeEnabled());
    expect(getTrace).not.toHaveBeenCalled();
    const row = screen.getByRole('link', { name: '旧契约链路' }).closest('div.flex.flex-wrap.items-center.gap-4') as HTMLElement;
    expect(within(row).queryByText('高风险')).not.toBeInTheDocument();
    expect(within(row).queryByText('中风险')).not.toBeInTheDocument();
  });

  it('把含特殊字符的 trace.id 编码进链接 path，hash 保持在 #findings', async () => {
    const trickyId = 'trace/abc?x=1#frag 中';
    const trace = makeTrace(trickyId, '特殊 ID 链路', { risk_severities: ['high'] });
    vi.mocked(getTraces).mockResolvedValue({ items: [trace], total: 1, page: 1, page_size: 20, pages: 1 });

    renderPage();

    const links = await screen.findAllByRole('link', { name: /特殊 ID 链路|复核证据/ });
    const expectedHref = `/traces/${encodeURIComponent(trickyId)}#findings`;
    expect(links.length).toBe(2);
    for (const link of links) {
      expect(link).toHaveAttribute('href', expectedHref);
    }
  });
});
