import { render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import App from './App';

vi.mock('./pages/OverviewPage', () => ({
  OverviewPage: () => { throw new Error('模拟首页渲染崩溃'); },
}));

describe('App 根路由错误边界', () => {
  afterEach(() => vi.restoreAllMocks());

  it('路由内子页面抛错时被根级 ErrorBoundary 接住并显示降级面板', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    window.history.pushState({}, '', '/');

    render(<App />);

    const alert = screen.getByRole('alert');
    expect(alert).toHaveTextContent('页面出现异常');
    expect(screen.getByRole('button', { name: /刷新/ })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /返回/ })).toBeInTheDocument();
  });
});
