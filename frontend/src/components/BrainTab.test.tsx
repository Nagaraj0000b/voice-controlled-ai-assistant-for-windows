import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { BrainTab, type BrainTabProps } from './BrainTab';

function makeBaseProps(overrides: Partial<BrainTabProps> = {}): BrainTabProps {
  return {
    teachStatus: {
      recording: false,
      session_id: '',
      task_name: '',
      step_count: 0,
      elapsed_s: 0,
    },
    onStartTeach: () => {},
    onStopTeach: () => {},
    onCancelTeach: () => {},
    routines: [
      {
        id: 'rtn_1',
        name: 'Play Song on Spotify',
        trigger_phrases: ['play song'],
        steps: [
          { kind: 'launch_app', args: { target: 'Spotify' }, label: 'Open Spotify' },
          { kind: 'keyboard_type', args: { text: '{{search_query}}', press_enter: true }, label: 'Enter {{search_query}}' },
        ],
        parameters: [{ name: 'search_query', description: 'Song title', required: true }],
        source: 'user_demo',
        icon: 'zap',
        run_count: 2,
        last_run_utc: null,
        created_utc: '2026-12-22T00:00:00Z',
        updated_utc: '2026-12-22T00:00:00Z',
      },
    ],
    onRunRoutine: () => {},
    onDeleteRoutine: () => {},
    playbooks: [],
    onRunPlaybook: () => {},
    onPromotePlaybook: () => {},
    onDeletePlaybook: () => {},
    installedApps: [
      {
        id: 'iapp_1',
        display_name: 'Visual Studio Code',
        norm_name: 'visual studio code',
        launch_kind: 'shortcut',
        launch_target: 'C:\\StartMenu\\VSCode.lnk',
        launch_args: [],
        working_dir: '',
        exe_path: 'C:\\Apps\\VSCode\\Code.exe',
        process_name: 'Code.exe',
        aumid: '',
        source: 'start_menu',
        description: '',
        pinned: true,
        launch_count: 4,
        last_seen_utc: '2026-12-22T00:00:00Z',
        updated_utc: '2026-12-22T00:00:00Z',
      },
    ],
    appBindings: [],
    onRescanInstalledApps: () => {},
    onPinInstalledApp: () => {},
    onBindInstalledAppAlias: () => {},
    onDeleteAppBinding: () => {},
    preferences: {
      language_mode: 'auto',
      preferred_language_code: 'en-US',
      preferred_language_label: 'English (US)',
      custom_instructions: '',
      action_speed: 'balanced',
      keep_focus_mode: 'automatic',
      preferred_browser: 'chrome',
      show_ghost_cursor: true,
      overlay_bg_color: '#111827',
      overlay_text_color: '#F9FAFB',
      overlay_accent_color: '#22D3EE',
      session_budget_usd: 0,
    },
    memoryItems: [],
    memoryStats: { total: 1, installed_app: 1 },
    onForgetMemory: () => {},
    onResetMemory: () => {},
    onRecordCorrection: () => {},
    errorLessons: [],
    logAnalysis: null,
    onAnalyzeLogs: () => {},
    onUpdateErrorLesson: () => {},
    onDeleteErrorLesson: () => {},
    ...overrides,
  };
}

describe('BrainTab component (v1.13.0)', () => {
  it('renders clean Routines view with Saved/Detected tabs and parameterized routine inputs', () => {
    const html = renderToStaticMarkup(<BrainTab {...makeBaseProps({ section: 'routines' })} />);
    expect(html).toContain('Routines');
    expect(html).toContain('New routine');
    expect(html).toContain('Saved');
    expect(html).toContain('Detected');
    expect(html).toContain('Play Song on Spotify');
    expect(html).toContain('{{search_query}}');
  });

  it('renders pulsing recording badge and Stop & Save controls while Teach Mode is active', () => {
    const html = renderToStaticMarkup(
      <BrainTab
        {...makeBaseProps({
          section: 'routines',
          teachStatus: {
            recording: true,
            session_id: 'demo_123',
            task_name: 'Export Weekly Report',
            step_count: 5,
            elapsed_s: 12.4,
          },
        })}
      />
    );
    expect(html).toContain('Recording · 5 steps');
    expect(html).toContain('Export Weekly Report');
    expect(html).toContain('Stop &amp; Save Task');
  });

  it('renders Memory view with Rules, Context, and Apps tabs', () => {
    const html = renderToStaticMarkup(<BrainTab {...makeBaseProps({ section: 'memory' })} />);
    expect(html).toContain('Memory');
    expect(html).toContain('Add rule');
    expect(html).toContain('Rules');
    expect(html).toContain('Context');
    expect(html).toContain('Apps');
  });
});
