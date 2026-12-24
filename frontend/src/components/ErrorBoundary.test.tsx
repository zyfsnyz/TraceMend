import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ErrorBoundary } from './ErrorBoundary';

function BrokenChild(): JSX.Element {
  throw new Error('子组件崩溃测试');
}

describe('ErrorBoundary 降级界面', () => {
  it('正常子内容直接渲染，不显示错误面板', () => {
    render(<ErrorBoundary><div>正常业务内容</div></ErrorBoundary>);

    expect(screen.getByText('正常业务内容')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('子组件抛错时渲染深色错误面板与刷新、返回按钮，而不是白屏', () => {
    // 抑制 React 预期的错误边界日志，避免干扰测试输出
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    try {
      render(<ErrorBoundary><BrokenChild /></ErrorBoundary>);
    } finally {
      spy.mockRestore();
    }

    const alert = screen.getByRole('alert');
    expect(alert).toBeInTheDocument();
    expect(alert.className).toMatch(/bg-(ink-950|slate-900|slate-950)/);
    expect(alert).toHaveTextContent('页面出现异常');
    expect(screen.getByRole('button', { name: /刷新/ })).toBeInTheDocument();
    const backLink = screen.getByRole('link', { name: /返回/ });
    expect(backLink).toHaveAttribute('href', '/');
  });
});
