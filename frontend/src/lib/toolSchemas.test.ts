import { describe, expect, it } from 'vitest';
import {
  buildSystemInstruction,
  buildToolDeclarations,
  classifyToolRisk,
  formatToolVerb,
  requiresUserConfirmation,
  validateToolArgs,
} from './toolSchemas';

describe('toolSchemas v1.0.0 universal harness, memory, and safety validation', () => {
  it('declares all 44 tools including app_manage, teach_task, record_correction, verified Calculator, and desktop/browser tools', () => {
    const blocking = buildToolDeclarations('BLOCKING');
    const nonBlocking = buildToolDeclarations('NON_BLOCKING');
    const omitted = buildToolDeclarations('OMIT');
    expect(blocking.length).toBe(45);
    expect(blocking[0].name).toBe('draw_in_canvas');
    expect(blocking.every((d) => d.behavior === 'BLOCKING')).toBe(true);
    expect(nonBlocking.every((d) => d.behavior === 'NON_BLOCKING')).toBe(true);
    expect(omitted.every((d) => !('behavior' in d))).toBe(true);
    for (const key of [
      'draw_in_canvas',
      'calculator_compute',
      'browser_task',
      'browser_tabs',
      'browser_read_page',
      'browser_act',
      'routine_manage',
      'memory_manage',
      'app_manage',
      'teach_task',
      'record_correction',
      'inspect_app_capabilities',
      'uia_set_value',
      'set_overlay_theme',
      'open_windows_setting',
      'organize_windows',
      'quick_read_screen',
      'deep_think',
      'computer_use',
      'agent_status',
      'agent_stop',
      'agent_steer',
      'open_url',
      'web_search',
      'draw_on_screen',
      'get_cursor_info',
      'file_action',
      'get_system_info',
      'run_command',
    ]) {
      expect(blocking.some((d) => d.name === key)).toBe(true);
    }
    expect(validateToolArgs('draw_in_canvas', { subject: 'a diagram', mode: 'render_paste', monitor_index: 2 }).ok).toBe(true);
    expect(validateToolArgs('browser_task', { goal: 'Search docs', use_visible_browser: true, browser: 'default' }).ok).toBe(true);
    expect(validateToolArgs('calculator_compute', { expression: '485 * 37' }).ok).toBe(true);
    expect(validateToolArgs('keyboard_type', { text: 'A poem', target_window: 'Notepad' }).ok).toBe(true);
    expect(validateToolArgs('memory_manage', { action: 'save', title: 'Browser', content: 'Prefer Chrome' }).ok).toBe(true);
    expect(
      validateToolArgs('app_manage', {
        action: 'bind_window',
        canonical_name: 'Antigravity IDE',
        aliases: ['antigravity ide'],
      }).ok
    ).toBe(true);
    expect(validateToolArgs('app_manage', { action: 'search_installed', query: 'antigravity' }).ok).toBe(true);
    expect(validateToolArgs('app_manage', { action: 'invalid_action' }).ok).toBe(false);
    expect(formatToolVerb('app_manage', { action: 'bind_window', canonical_name: 'Antigravity IDE' })).toContain('Binding');
    expect(requiresUserConfirmation('confirm_all', 'app_manage', { action: 'search_installed' })).toBe(false);
    expect(requiresUserConfirmation('confirm_all', 'app_manage', { action: 'list' })).toBe(false);
    expect(validateToolArgs('inspect_app_capabilities', { title_or_process: 'code.exe', deep: true }).ok).toBe(true);
    expect(validateToolArgs('uia_set_value', { name: 'Search', value: 'hello', press_enter: true }).ok).toBe(true);
    expect(validateToolArgs('set_overlay_theme', { bg_color: '#111827', text_color: '#F9FAFB' }).ok).toBe(true);
    expect(validateToolArgs('open_windows_setting', { page: 'wifi' }).ok).toBe(true);
    expect(validateToolArgs('open_windows_setting', { page: 'evil:cmd' }).ok).toBe(false);
    expect(validateToolArgs('organize_windows', { layout: 'side_by_side' }).ok).toBe(true);
    expect(validateToolArgs('quick_read_screen', { source: 'screen' }).ok).toBe(true);
    expect(validateToolArgs('deep_think', { prompt: 'Write a detailed system prompt', paste_into_active_app: true }).ok).toBe(true);
    const prompt = buildSystemInstruction({
      activeMonitorIndex: 2,
      languageMode: 'auto',
      preferredLanguageCode: 'en-US',
      preferredLanguageLabel: 'English (US)',
      customInstructions: 'Always use concise replies.',
      memoryContext: '- (USER_PREFERENCE) Browser: Chrome',
    });
    expect(prompt).toContain('monitor 2');
    expect(prompt).toContain('LANGUAGE STABILITY');
    expect(prompt).toContain('NEVER switch languages mid-conversation');
    expect(prompt).toContain('<custom_instructions>');
    expect(prompt).toContain('<memory>');
    expect(prompt).toContain('app_manage');
    expect(prompt).toContain('teach_task');
    expect(prompt).toContain('record_correction');
    expect(prompt).toContain('[INSTALLED APPS MAP]');
    expect(prompt).toContain('[LEARNED APP ALIASES]');
    expect(prompt).toContain('draw_in_canvas');
    expect(prompt).toContain('browser_task');
    expect(prompt).toContain('STRICT TRUTHFULNESS GATE');
    expect(prompt).toContain('claim_done_allowed');
    expect(validateToolArgs('teach_task', { action: 'start', task_name: 'Export report' }).ok).toBe(true);
    expect(validateToolArgs('record_correction', { mistake: 'Opened Edge', correct_behavior: 'Use Chrome', preferred_browser: 'chrome' }).ok).toBe(true);
  });

  it('validates multi-browser open_url & web_search and rejects unsafe schemes', () => {
    expect(validateToolArgs('open_url', { url: 'chess.com', browser: 'edge', same_tab: true }).ok).toBe(true);
    expect(validateToolArgs('open_url', { url: 'https://youtube.com', browser: 'brave', incognito: true }).ok).toBe(true);
    expect(
      validateToolArgs('open_url', { url: 'https://apps.microsoft.com/search?query=whatsapp&hl=en-us' }).ok
    ).toBe(true);
    expect(validateToolArgs('open_url', { url: 'localhost:5173/docs' }).ok).toBe(true);
    expect(validateToolArgs('open_url', { url: 'ms-windows-store:' }).ok).toBe(true);
    expect(validateToolArgs('open_url', { url: 'ms-windows-store://home' }).ok).toBe(true);
    expect(validateToolArgs('open_url', { url: 'ms-settings:display' }).ok).toBe(true);
    expect(validateToolArgs('launch_app', { target: 'Microsoft Store' }).ok).toBe(true);
    expect(validateToolArgs('launch_app', { target: 'ms-windows-store:' }).ok).toBe(true);
    expect(validateToolArgs('launch_app', { target: 'C:\\Windows\\notepad.exe' }).ok).toBe(true);
    expect(validateToolArgs('web_search', { query: 'gemini live', engine: 'youtube', browser: 'default', same_tab: true }).ok).toBe(true);
    expect(validateToolArgs('browser_task', { goal: 'Search on same tab', same_tab: true }).ok).toBe(true);
    expect(validateToolArgs('open_url', { url: 'javascript:alert(1)', browser: 'edge' }).ok).toBe(false);
    expect(validateToolArgs('open_url', { url: 'file:///C:/Windows/cmd.exe', browser: 'edge' }).ok).toBe(false);
    expect(validateToolArgs('open_url', { url: 'ms-msdt:/id' }).ok).toBe(false);
    expect(validateToolArgs('open_url', { url: 'shell:AppsFolder\\Microsoft.WindowsStore_8wekyb3d8bbwe!App' }).ok).toBe(false);
    expect(validateToolArgs('open_url', { url: 'chess.com && calc.exe' }).ok).toBe(false);
    expect(validateToolArgs('open_url', { url: 'https://example.com&&calc.exe' }).ok).toBe(false);
    expect(validateToolArgs('open_url', { url: 'Microsoft Store' }).ok).toBe(false);
    expect(validateToolArgs('launch_app', { target: 'javascript:alert(1)' }).ok).toBe(false);
    expect(validateToolArgs('launch_app', { target: 'shell:AppsFolder\\foo' }).ok).toBe(false);
  });

  it('supports computer_use, click-at-cursor, taskbar UIA scope, and pro on-screen drawing', () => {
    expect(validateToolArgs('computer_use', { goal: 'Send 10 min match on chess.com', max_steps: 14 }).ok).toBe(true);
    expect(validateToolArgs('computer_use', { goal: 'x' }).ok).toBe(false);
    expect(validateToolArgs('mouse_click', { at_cursor: true }).ok).toBe(true);
    expect(validateToolArgs('mouse_click', { x: -1, y: 10 }).ok).toBe(false);
    expect(validateToolArgs('inspect_ui', { scope: 'taskbar' }).ok).toBe(true);
    expect(validateToolArgs('click_ui_element', { name: 'YouTube', scope: 'all' }).ok).toBe(true);
    expect(
      validateToolArgs('draw_on_screen', {
        action: 'text_box',
        x: 150,
        y: 220,
        x2: 850,
        y2: 780,
        label: 'BIG YELLOW BOX',
        color: 'yellow',
        font_size: 120,
        auto_fit: true,
        thickness: 8,
      }).ok
    ).toBe(true);
    expect(validateToolArgs('draw_on_screen', { action: 'clear' }).ok).toBe(true);
    expect(validateToolArgs('draw_on_screen', { action: 'erase', shape_id: 'sh_1' }).ok).toBe(true);
    expect(
      validateToolArgs('draw_on_screen', {
        action: 'batch',
        items: [
          { action: 'highlight_box', x: 100, y: 100, x2: 300, y2: 200 },
          { action: 'label', x: 200, y: 80, label: 'Click here' },
        ],
      }).ok
    ).toBe(true);
    expect(
      validateToolArgs('draw_on_screen', {
        action: 'batch',
        items: Array.from({ length: 13 }, (_, i) => ({ action: 'circle', x: i * 50, y: 100 })),
      }).ok
    ).toBe(false);
    expect(formatToolVerb('open_url', { browser: 'edge' })).toBe('Opening URL in edge…');
    expect(formatToolVerb('computer_use', { goal: 'Play chess' })).toContain('Agent:');
  });

  it('enforces Tiered Safety on system_power, run_command, Win+L, and allows normal close_window/Alt+F4', () => {
    expect(classifyToolRisk('run_command', { command: 'Get-Process' })).toBe('destructive');
    expect(classifyToolRisk('system_power', { action: 'lock_screen' })).toBe('destructive');
    expect(classifyToolRisk('keyboard_hotkey', { keys: ['Win', 'L'] })).toBe('destructive');
    expect(classifyToolRisk('keyboard_hotkey', { keys: ['Ctrl', 'Shift', 'Delete'] })).toBe('destructive');
    expect(classifyToolRisk('close_window', { title_or_process: 'Edge' })).toBe('safe');
    expect(classifyToolRisk('keyboard_hotkey', { keys: ['Alt', 'F4'] })).toBe('safe');
    expect(classifyToolRisk('draw_on_screen', { action: 'circle', x: 500, y: 980 })).toBe('safe');

    expect(requiresUserConfirmation('tiered', 'run_command', { command: 'dir' })).toBe(true);
    expect(requiresUserConfirmation('tiered', 'system_power', { action: 'lock_screen' })).toBe(true);
    expect(requiresUserConfirmation('tiered', 'close_window', { title_or_process: 'Edge' })).toBe(false);
    expect(requiresUserConfirmation('tiered', 'keyboard_hotkey', { keys: ['Alt', 'F4'] })).toBe(false);
    expect(requiresUserConfirmation('tiered', 'open_url', { url: 'chess.com', browser: 'edge' })).toBe(false);
    expect(requiresUserConfirmation('auto', 'run_command', { command: 'dir' })).toBe(false);
    expect(requiresUserConfirmation('confirm_all', 'get_cursor_info', {})).toBe(false);
  });
});
