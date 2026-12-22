import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { ApprovalStrip } from './ApprovalStrip';
import type { PendingApproval, VoiceApprovalState } from '../types/app';

const BASE_APPROVAL: PendingApproval = {
  callId: 'conf_test_1',
  toolName: 'computer_use:close_window',
  args: { reason: 'Close Notepad' },
  risk: 'destructive',
  createdAt: Date.now(),
  kind: 'tool',
  approveHint: 'Approve',
  denyHint: 'Deny',
};

describe('ApprovalStrip (instant click + voice approval HUD)', () => {
  it('renders instant Allow/Deny buttons alongside voice status when handlers are bound', () => {
    const html = renderToStaticMarkup(
      <ApprovalStrip
        approval={BASE_APPROVAL}
        voiceStatus={{ state: 'listening', message: 'Click Allow, press Enter, or say "OK"' }}
        onApprove={vi.fn()}
        onDeny={vi.fn()}
      />
    );
    expect(html).toContain('<button');
    expect(html).toContain('Approve');
    expect(html).toContain('Deny');
    expect(html).toContain('role="status"');
  });

  it.each<[VoiceApprovalState, string]>([
    ['speaking_prompt', 'Speaking prompt…'],
    ['listening', 'Click Allow, press Enter, or say'],
    ['hearing', 'Hearing you…'],
    ['checking', 'Checking voice…'],
    ['approved', 'Approved'],
    ['denied', 'Denied'],
  ])('renders status message cleanly for %s', (state, expectedText) => {
    const html = renderToStaticMarkup(
      <ApprovalStrip approval={BASE_APPROVAL} voiceStatus={{ state }} />
    );
    expect(html).toContain(expectedText);
  });
});
