import { afterEach, describe, expect, it, vi } from 'vitest';
import { patchFindingFeedback } from './client';

describe('patchFindingFeedback', () => {
  afterEach(() => vi.restoreAllMocks());

  it('调用后端反馈端点并发送标记或撤销状态', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ id: 'f-1', feedback: 'false_positive', feedback_note: '误报' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    vi.stubGlobal('fetch', fetchMock);
    const result = await patchFindingFeedback('f-1', 'false_positive', '误报');
    expect(result.feedback).toBe('false_positive');
    expect(fetchMock).toHaveBeenCalledWith('/api/findings/f-1/feedback', expect.objectContaining({
      method: 'PATCH',
      body: JSON.stringify({ feedback: 'false_positive', note: '误报' }),
    }));
  });
});
