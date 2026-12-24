import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { Finding } from '../api/types';
import { FindingsPanel } from './FindingsPanel';

const finding: Finding = {
  id: 'f-1',
  span_id: 's-1',
  source: 'rule',
  rule_code: 'tool_error',
  severity: 'high',
  category: '工具',
  title: '工具执行失败',
  explanation: '工具返回错误',
  evidence: {},
  created_at: '2026-12-24T00:00:00Z',
};

describe('FindingsPanel 误报反馈', () => {
  it('可以标记误报与撤销误报，并展示误报状态', () => {
    const onFeedback = vi.fn().mockResolvedValue(undefined);
    const { rerender } = render(<FindingsPanel findings={[finding]} onLocate={() => {}} onFeedback={onFeedback} />);
    fireEvent.click(screen.getByRole('button', { name: '标记误报' }));
    expect(onFeedback).toHaveBeenCalledWith('f-1', 'false_positive');

    rerender(<FindingsPanel findings={[{ ...finding, feedback: 'false_positive', feedback_note: '预期重试' }]} onLocate={() => {}} onFeedback={onFeedback} />);
    expect(screen.getByText('误报')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '撤销误报' }));
    expect(onFeedback).toHaveBeenCalledWith('f-1', null);
  });
});
