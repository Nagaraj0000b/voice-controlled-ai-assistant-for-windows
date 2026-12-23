import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { WindowsBridgeClient } from './bridgeClient';

class MockWebSocket {
  static OPEN = 1;
  static CONNECTING = 0;
  static CLOSED = 3;
  static instances: MockWebSocket[] = [];

  readyState = MockWebSocket.CONNECTING;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  onclose: ((ev: { code?: number; reason?: string }) => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(public url: string) {
    MockWebSocket.instances.push(this);
  }

  open(): void {
    this.readyState = MockWebSocket.OPEN;
    this.onopen?.();
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(code = 1000, reason = ''): void {
    this.readyState = MockWebSocket.CLOSED;
    this.onclose?.({ code, reason });
  }
}

describe('WindowsBridgeClient resilience', () => {
  const originalWs = globalThis.WebSocket;
  const originalWindow = (globalThis as unknown as { window?: unknown }).window;

  beforeEach(() => {
    vi.useFakeTimers();
    MockWebSocket.instances = [];
    (globalThis as unknown as { WebSocket: unknown }).WebSocket = MockWebSocket;
    (globalThis as unknown as { window: unknown }).window = globalThis;
  });

  afterEach(() => {
    (globalThis as unknown as { WebSocket: unknown }).WebSocket = originalWs;
    (globalThis as unknown as { window: unknown }).window = originalWindow;
    vi.useRealTimers();
  });

  it('ignores stale socket close events after reconnect', () => {
    const onConnectionChange = vi.fn();
    const client = new WindowsBridgeClient({ onConnectionChange });
    client.connect();
    const ws1 = MockWebSocket.instances[0];
    ws1.open();
    expect(onConnectionChange).toHaveBeenLastCalledWith(true);

    // Simulate disconnect -> reconnect -> new socket opens
    ws1.close(1006, 'drop');
    expect(onConnectionChange).toHaveBeenLastCalledWith(false);
    vi.advanceTimersByTime(1500);
    expect(MockWebSocket.instances.length).toBe(2);
    const ws2 = MockWebSocket.instances[1];
    ws2.open();
    expect(onConnectionChange).toHaveBeenLastCalledWith(true);

    // Late close event on ws1 must NOT clobber ws2
    ws1.onclose?.({ code: 1006, reason: 'late' });
    expect(client.isConnected()).toBe(true);
    expect(onConnectionChange).toHaveBeenLastCalledWith(true);
    client.disconnect();
  });

  it('closes half-open socket after 2 missed pings and schedules backoff reconnect', () => {
    const onDebugEvent = vi.fn();
    const client = new WindowsBridgeClient({ onDebugEvent });
    client.connect();
    const ws1 = MockWebSocket.instances[0];
    ws1.open();

    // 1st ping at 15s, 2nd ping at 30s, timeout triggered at 45s
    vi.advanceTimersByTime(45_000);
    expect(onDebugEvent).toHaveBeenCalledWith('warn', 'ws_ping_timeout', { missed_pongs: 2 });
    expect(ws1.readyState).toBe(MockWebSocket.CLOSED);

    // Reconnect fires after backoff (~800-1050ms)
    vi.advanceTimersByTime(1200);
    expect(MockWebSocket.instances.length).toBe(2);
    client.disconnect();
  });
});
