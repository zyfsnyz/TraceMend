import { Component, type ReactNode } from 'react';

interface ErrorBoundaryProps {
  children: ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
}

export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { hasError: false };

  static getDerivedStateFromError(): ErrorBoundaryState {
    return { hasError: true };
  }

  render() {
    if (!this.state.hasError) return this.props.children;

    return (
      <div className="flex min-h-screen items-center justify-center bg-slate-950 p-6">
        <div role="alert" className="w-full max-w-lg rounded-2xl border border-slate-700 bg-ink-950 p-8 text-slate-100 shadow-2xl">
          <p className="text-xs font-semibold uppercase tracking-wider text-red-400">TraceMend · 渲染异常</p>
          <h1 className="mt-3 text-xl font-semibold">页面出现异常</h1>
          <p className="mt-2 text-sm leading-6 text-slate-400">应用遇到未预期的渲染错误，其他页面数据不会受到影响。可以刷新重试或返回首页。</p>
          <div className="mt-6 flex flex-wrap gap-3">
            <button type="button" className="btn-primary" onClick={() => window.location.reload()}>刷新页面</button>
            <a href="/" className="inline-flex items-center justify-center rounded-lg border border-slate-600 bg-slate-800 px-4 py-2 text-sm font-medium text-slate-100 hover:bg-slate-700">返回首页</a>
          </div>
        </div>
      </div>
    );
  }
}
