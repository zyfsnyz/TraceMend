import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SettingsPage } from './SettingsPage';
import type { AppSettings, GatewayRoute } from '../api/types';

const api = vi.hoisted(() => ({
  getSettings: vi.fn(), saveSettings: vi.fn(), testConnection: vi.fn(),
  getGatewayRoutes: vi.fn(), createGatewayRoute: vi.fn(), updateGatewayRoute: vi.fn(),
  deleteGatewayRoute: vi.fn(), resetGatewayRoute: vi.fn(),
}));
vi.mock('../api/client', () => api);

const settings: AppSettings = {
  default_upstream_base: 'https://api.example.com/v1?key=REDACTED',
  default_upstream_model: 'demo',
  default_upstream_key_configured: false,
  default_mcp_upstream: '',
  default_mcp_key_configured: false,
  enable_llm_check: false,
  check_model_base: '',
  check_model_key_configured: false,
  check_model_name: '',
  check_model_timeout: 60,
  gateway_daily_token_budget: 0,
  gateway_failure_threshold: 2,
  gateway_cooldown_seconds: 30,
  default_input_price_per_million: 0,
  default_output_price_per_million: 0,
};

const route: GatewayRoute = {
  id: 'route-redacted',
  name: '脱敏上游路由',
  match_model: '*',
  target_model: 'demo',
  upstream_base: 'http://up.internal/v1?token=REDACTED',
  api_key_configured: false,
  priority: 10,
  enabled: true,
  input_price_per_million: 0,
  output_price_per_million: 0,
  circuit: { status: 'closed', failures: 0, open_remaining_seconds: 0 },
};

afterEach(() => vi.clearAllMocks());

describe('SettingsPage 路由 URL 防 REDACTED 回写', () => {
  it('编辑路由只改名称时不回传未改动的脱敏 upstream_base，新建默认预填也不带 REDACTED', async () => {
    api.getSettings.mockResolvedValue(settings);
    api.getGatewayRoutes.mockResolvedValue({ items: [route] });
    api.updateGatewayRoute.mockResolvedValue(route);
    const user = userEvent.setup();
    render(<SettingsPage />);

    await user.click(await screen.findByRole('button', { name: `编辑路由 ${route.name}` }));
    await user.clear(screen.getByLabelText('规则名称'));
    await user.type(screen.getByLabelText('规则名称'), '新名称');
    await user.click(screen.getByRole('button', { name: /保存规则/ }));

    await waitFor(() => expect(api.updateGatewayRoute).toHaveBeenCalled());
    const payload = api.updateGatewayRoute.mock.calls[0][1] as Record<string, unknown>;
    expect('upstream_base' in payload).toBe(false);

    await user.click(await screen.findByRole('button', { name: /添加路由规则/ }));
    expect((screen.getByLabelText('路由上游 Base URL') as HTMLInputElement).value.includes('REDACTED')).toBe(false);
  });
});
