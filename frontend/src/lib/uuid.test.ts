import { afterEach, describe, expect, it, vi } from 'vitest';
import { createUuidV4 } from './uuid';

const UUID_V4_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

describe('createUuidV4 非安全上下文回退', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('优先使用原生 crypto.randomUUID', () => {
    const expected = '11111111-2222-4333-8444-555555555555';
    const randomUUID = vi.fn(() => expected);
    vi.stubGlobal('crypto', { randomUUID });

    expect(createUuidV4()).toBe(expected);
    expect(randomUUID).toHaveBeenCalledTimes(1);
  });

  it('randomUUID undefined 时回退 crypto.getRandomValues 生成合法 v4 UUID', () => {
    const getRandomValues = vi.fn((bytes: Uint8Array) => {
      for (let i = 0; i < bytes.length; i += 1) bytes[i] = i * 16;
      return bytes;
    });
    vi.stubGlobal('crypto', { randomUUID: undefined, getRandomValues });

    const uuid = createUuidV4();

    expect(uuid).toMatch(UUID_V4_PATTERN);
    expect(getRandomValues).toHaveBeenCalledTimes(1);
  });

  it('getRandomValues 也不可用时安全降级为合法 v4 UUID', () => {
    vi.stubGlobal('crypto', { randomUUID: undefined, getRandomValues: undefined });

    const first = createUuidV4();
    const second = createUuidV4();

    expect(first).toMatch(UUID_V4_PATTERN);
    expect(second).toMatch(UUID_V4_PATTERN);
    expect(second).not.toBe(first);
  });
});
