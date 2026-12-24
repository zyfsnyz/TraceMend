import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import { GuidePage } from './GuidePage';

describe('GuidePage MCP 接入地址', () => {
  it('展示并复制同源 /mcp 地址，而不是 /v1/mcp', async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    render(<MemoryRouter><GuidePage /></MemoryRouter>);

    const card = screen.getByRole('heading', { name: 'MCP 工具代理' }).closest('section');
    expect(card).not.toBeNull();
    await user.click(within(card!).getByRole('button', { name: '复制代码' }));

    const mcpUrl = `${window.location.origin}/mcp`;
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining(`"url": "${mcpUrl}"`));
    expect(writeText.mock.calls[0][0]).not.toContain('/v1/mcp');
    expect(card).toHaveTextContent(`"url": "${mcpUrl}"`);
  });
});

describe('GuidePage 占位认证', () => {
  it('OpenAI 与 LangChain 示例保留可复制的 agenttrace 占位并说明替换规则', async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    render(<MemoryRouter><GuidePage /></MemoryRouter>);

    for (const title of ['Python OpenAI SDK', 'LangChain / LangGraph']) {
      const card = screen.getByRole('heading', { name: title }).closest('section');
      expect(card).not.toBeNull();
      expect(card).toHaveTextContent('agenttrace 占位');
      await user.click(within(card!).getByRole('button', { name: '复制代码' }));
      expect(writeText).toHaveBeenLastCalledWith(
        expect.stringContaining('api_key=os.environ.get("OPENAI_API_KEY", "agenttrace")'),
      );
      expect(writeText).toHaveBeenLastCalledWith(
        expect.stringContaining(`base_url="${window.location.origin}/v1"`),
      );
    }
  });

  it('模型示例使用明确占位，curl 可省略 model 以使用服务端默认模型', () => {
    render(<MemoryRouter><GuidePage /></MemoryRouter>);

    const pythonCard = screen.getByRole('heading', { name: 'Python OpenAI SDK' }).closest('section');
    expect(pythonCard).toHaveTextContent('model="your-configured-model"');
    expect(pythonCard).not.toHaveTextContent('deepseek-chat');

    const curlCard = screen.getByRole('heading', { name: '直接调用已配置代理' }).closest('section');
    expect(curlCard).not.toHaveTextContent('deepseek-chat');
    expect(curlCard).not.toHaveTextContent('"model":');
  });
});

describe('GuidePage 后端健康检查链接', () => {
  it('指向后端豁免 ADMIN_KEY 的 /api/health，且 URL 不携带密钥参数', () => {
    render(<MemoryRouter><GuidePage /></MemoryRouter>);

    const link = screen.getByRole('link', { name: /检查后端连接/ });
    expect(link).toHaveAttribute('href', '/api/health');
    expect(link.getAttribute('href')).not.toMatch(/key|token|secret/i);
  });
});
