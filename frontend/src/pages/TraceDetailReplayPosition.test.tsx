import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { TraceDetailPage } from './TraceDetailPage';
import { createComment, getTrace } from '../api/client';
import type { Comment, Span, TraceDetail } from '../api/types';

vi.mock('../api/client', () => ({
  ApiError: class ApiError extends Error {},
  createComment: vi.fn(),
  patchComment: vi.fn(),
  downloadReport: vi.fn(),
  getTrace: vi.fn(),
  llmCheckTrace: vi.fn(),
  reanalyzeTrace: vi.fn(),
  replaySpan: vi.fn(),
}));
vi.mock('../components/TraceDAG', () => ({ TraceDAG: () => <div>执行 DAG</div> }));
vi.mock('../components/ReplayStudio', () => ({ ReplayStudio: () => <div>真实重放</div> }));
vi.mock('../components/SpanInspector', () => ({ SpanInspector: () => <div>Span 详情</div> }));
vi.mock('../components/TraceTimeline', () => ({ TraceTimeline: () => <div>时间线</div> }));
vi.mock('../components/FindingsPanel', () => ({ FindingsPanel: () => <div>风险发现</div> }));

const spans: Span[] = [0, 1, 2].map((seq) => ({
  id: `span-${seq + 1}`, trace_id: 'trace-1', parent_span_id: null, sequence: seq, kind: 'tool',
  name: `节点 ${seq + 1}`, status: 'completed', started_at: null, ended_at: null, duration_ms: 1,
  input: null, output: null, content: null, reasoning: null, tool_name: null, tool_arguments: null,
  tool_result: null, prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, error: null, metadata: {},
}));

function detailWithComments(comments: Comment[]): TraceDetail {
  return {
    trace: {
      id: 'trace-1', name: '评论回放链路', source: 'test', status: 'completed', model: null,
      input: null, output: null, started_at: '2026-11-11T10:00:00Z', ended_at: null, duration_ms: 10,
      prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, tags: [], metadata: {}, error: null,
      risk_count: 0, span_count: 3,
    },
    // 模拟后端每次 GET 返回全新数组与对象引用
    spans: spans.map((span) => ({ ...span })),
    findings: [],
    comments,
  };
}

describe('TraceDetailPage 发表评论后回放位置保持', () => {
  afterEach(() => vi.unstubAllGlobals());

  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('localStorage', { getItem: vi.fn(() => null), setItem: vi.fn(), removeItem: vi.fn(), clear: vi.fn() });
    const comment: Comment = {
      id: 'c-1', span_id: null, author: '复核员', body: '已核对第 2 步', status: 'open',
      created_at: '2026-11-11T10:00:00Z', updated_at: '2026-11-11T10:00:00Z',
    };
    vi.mocked(getTrace).mockResolvedValueOnce(detailWithComments([])).mockResolvedValueOnce(detailWithComments([comment]));
    vi.mocked(createComment).mockResolvedValue(comment);
  });

  it('在回放条前进到第 2 步后发表评论，位置仍是 2 / 3 而不是重置回 1 / 3', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={['/traces/trace-1']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <Routes><Route path="/traces/:traceId" element={<TraceDetailPage />} /></Routes>
      </MemoryRouter>,
    );

    const nextButton = await screen.findByRole('button', { name: '下一步' });
    await screen.findByText('1 / 3');
    await user.click(nextButton);
    expect(screen.getByText('2 / 3')).toBeInTheDocument();

    await user.type(screen.getByLabelText('评论作者'), '复核员');
    await user.type(screen.getByLabelText('评论内容'), '已核对第 2 步');
    await user.click(screen.getByRole('button', { name: /发表评论/ }));

    await waitFor(() => expect(getTrace).toHaveBeenCalledTimes(2));
    expect(createComment).toHaveBeenCalledWith('trace-1', null, '复核员', '已核对第 2 步');
    await screen.findByText('已核对第 2 步');
    expect(screen.getByText('2 / 3')).toBeInTheDocument();
  });
});
