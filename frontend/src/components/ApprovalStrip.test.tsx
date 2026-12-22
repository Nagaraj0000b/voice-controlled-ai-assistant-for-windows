import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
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

describe('ApprovalStrip (hands-free voice-only HUD)', () => {
  it('renders zero clickable Allow or Deny buttons and no click-fallback copy', () => {
    const html = renderToStaticMarkup(
      <ApprovalStrip
        approval={BASE_APPROVAL}
        voiceStatus={{ state: 'listening', message: 'Listening · Say "Approve" or "Deny"' }}
      />
    );
    expect(html).not.toContain('<button');
    expect(html.toLowerCase()).not.toContain('click allow');
    expect(html.toLowerCase()).not.toContain('or click');
    expect(html).toContain('Voice: “Approve / OK” · “No / Deny”');
    expect(html).toContain('role="status"');
  });

  it.each<[VoiceApprovalState, string]>([
    ['speaking_prompt', 'Speaking prompt…'],
    ['listening', 'Listening · Say'],
    ['hearing', 'Hearing you…'],
    ['checking', 'Checking voice…'],
    ['approved', 'Approved by voice'],
    ['denied', 'Denied by voice'],
  ])('renders status message cleanly for %s', (state, expectedText) => {
    const html = renderToStaticMarkup(
      <ApprovalStrip approval={BASE_APPROVAL} voiceStatus={{ state }} />
    );
    expect(html).toContain(expectedText);
    expect(html).not.toContain('<button');
  });
});
