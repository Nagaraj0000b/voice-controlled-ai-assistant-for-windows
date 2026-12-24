/**
 * Zero-trust Zod validators, Gemini Live `FunctionDeclaration` catalog, live
 * Pill status verbs, and Tiered Safety rules for all v0.3 daily-driver tools.
 */

import { z } from 'zod';

export type SafetyMode = 'tiered' | 'auto' | 'confirm_all';
export type RiskLevel = 'safe' | 'destructive';

const DESTRUCTIVE_HOTKEY_SETS: ReadonlyArray<ReadonlySet<string>> = [
  new Set(['win', 'l']),
  new Set(['ctrl', 'shift', 'delete']),
  new Set(['ctrl', 'alt', 'delete']),
];

/**
 * Explicitly allowlisted safe Windows / desktop app protocol URI schemes.
 * Mirrors backend `SAFE_APP_URI_SCHEMES` in `backend/app/schemas.py`.
 * Unsafe schemes (javascript:, file:, data:, vbscript:, ms-msdt:, search-ms:, shell:, etc.)
 * are always rejected.
 */
export const SAFE_APP_URI_SCHEMES: ReadonlySet<string> = new Set([
  'ms-windows-store',
  'ms-settings',
  'ms-clock',
  'ms-screenclip',
  'ms-photos',
  'ms-calculator',
  'ms-paint',
  'ms-availablenetworks',
  'ms-actioncenter',
  'ms-gamingoverlay',
  'windowsdefender',
  'spotify',
  'xbox',
  'whatsapp',
  'discord',
  'slack',
  'steam',
  'mailto',
]);

const DISALLOWED_URI_CHARS_RE = /[\s\x00-\x1f\x7f"'`;|<>]/;
const BARE_HOST_PORT_RE =
  /^(localhost|(?:\d{1,3}\.){3}\d{1,3}|[a-z0-9-]+(?:\.[a-z0-9-]+)+):(\d{1,5})(?:[/?#].*)?$/i;
const WINDOWS_DRIVE_PATH_RE = /^[a-z]:[\\/]/i;

/**
 * Return true iff `val` is a clean, explicitly allowlisted Windows app protocol URI.
 *
 * @param val Candidate URI string (e.g. `ms-windows-store:`, `ms-settings:display`).
 * @returns Whether the URI scheme is allowlisted and free of whitespace/metacharacters.
 */
export function isSafeAppUri(val: string): boolean {
  const trimmed = val.trim();
  if (!trimmed || DISALLOWED_URI_CHARS_RE.test(trimmed)) return false;
  if (trimmed.includes('&&') || trimmed.includes('||')) return false;
  const match = /^([a-z][a-z0-9+.-]*):(.*)$/i.exec(trimmed);
  if (!match) return false;
  return SAFE_APP_URI_SCHEMES.has(match[1].toLowerCase());
}

/**
 * Validate an HTTP(S) URL, bare domain, host:port, or allowlisted safe Windows app URI.
 * Permits RFC 3986 single `&` query parameter separators while rejecting whitespace,
 * control characters, shell chaining (`&&`, `||`), and unapproved URI schemes.
 *
 * @param val Raw URL or URI string from tool arguments.
 * @returns True if the input is safe and structurally valid.
 */
function isValidUrlOrSafeAppUri(val: string): boolean {
  const trimmed = val.trim();
  if (!trimmed || DISALLOWED_URI_CHARS_RE.test(trimmed)) return false;
  if (trimmed.includes('&&') || trimmed.includes('||')) return false;
  if (isSafeAppUri(trimmed)) return true;

  if (trimmed.includes('://')) {
    if (!/^https?:\/\/[^/\s]+/i.test(trimmed)) return false;
    try {
      const parsed = new URL(trimmed);
      const host = parsed.hostname.toLowerCase();
      return (
        (parsed.protocol === 'http:' || parsed.protocol === 'https:') &&
        (host === 'localhost' || host.includes('.'))
      );
    } catch {
      return false;
    }
  }

  const hostPort = BARE_HOST_PORT_RE.exec(trimmed);
  if (hostPort) {
    const port = Number(hostPort[2]);
    return Number.isInteger(port) && port >= 1 && port <= 65535;
  }

  if (trimmed.includes(':')) return false;
  const hostOnly = trimmed.split(/[/?#]/, 1)[0].toLowerCase();
  return hostOnly === 'localhost' || (hostOnly.includes('.') && !hostOnly.startsWith('.') && !hostOnly.endsWith('.'));
}

const safeUrlSchema = z
  .string()
  .min(2)
  .max(2048)
  .refine(
    isValidUrlOrSafeAppUri,
    'Must be a valid http(s) URL, domain name, or allowlisted Windows app URI (e.g. ms-windows-store:).'
  );

export const TOOL_VALIDATORS: Record<string, z.ZodTypeAny> = {
  draw_in_canvas: z
    .object({
      subject: z.string().min(2).max(240),
      mode: z.enum(['auto', 'strokes', 'render_paste']).optional(),
      target: z.enum(['paint', 'active_canvas', 'agent_canvas']).optional(),
      monitor_index: z.number().int().min(1).max(16).optional(),
      width_px: z.number().int().min(256).max(1600).optional(),
      height_px: z.number().int().min(256).max(1200).optional(),
      speed_px_s: z.number().int().min(300).max(2000).optional(),
      dry_run: z.boolean().optional(),
    })
    .strict(),

  browser_task: z
    .object({
      goal: z.string().min(2).max(1000),
      url: z.string().max(2048).optional(),
      use_visible_browser: z.boolean().optional(),
      browser: z.enum(['default', 'edge', 'chrome', 'brave', 'firefox']).optional(),
      same_tab: z.boolean().optional(),
      max_turns: z.number().int().min(1).max(15).optional(),
    })
    .strict(),

  browser_tabs: z
    .object({
      action: z.enum(['list', 'switch', 'close']).optional(),
      tab_id: z.number().int().min(1).optional(),
      query: z.string().max(200).optional(),
    })
    .strict(),

  browser_read_page: z
    .object({
      tab_id: z.number().int().min(1).optional(),
      max_elements: z.number().int().min(5).max(120).optional(),
    })
    .strict(),

  browser_act: z
    .object({
      action: z.enum(['click', 'type', 'search']),
      tab_id: z.number().int().min(1).optional(),
      ref: z.string().max(32).optional(),
      target: z.string().max(200).optional(),
      selector: z.string().max(200).optional(),
      text: z.string().max(2000).optional(),
      press_enter: z.boolean().optional(),
      clear_first: z.boolean().optional(),
    })
    .strict(),

  memory_manage: z
    .object({
      action: z.enum(['save', 'search', 'forget', 'list']),
      category: z.enum(['user_preference', 'workspace_fact', 'app_card', 'procedure', 'failure_note']).optional(),
      key: z.string().max(120).optional(),
      title: z.string().max(140).optional(),
      content: z.string().max(2000).optional(),
      query: z.string().max(240).optional(),
      app_process: z.string().max(96).optional(),
    })
    .strict(),

  app_manage: z
    .object({
      action: z.enum(['bind_window', 'bind_installed', 'search_installed', 'rescan_installed', 'list', 'delete']),
      canonical_name: z.string().max(120).optional(),
      aliases: z.array(z.string().min(1).max(80)).max(12).optional(),
      hwnd: z.number().int().optional(),
      title_or_process: z.string().max(200).optional(),
      query: z.string().max(200).optional(),
      launch_target: z.string().max(1024).optional(),
      launch_kind: z.enum(['executable', 'shortcut', 'aumid', 'app_uri']).optional(),
      window_title_hint: z.string().max(160).optional(),
      id_or_alias: z.string().max(120).optional(),
      from_cursor: z.boolean().optional(),
      replace_aliases: z.boolean().optional(),
    })
    .strict(),

  routine_manage: z
    .object({
      action: z.enum([
        'list',
        'run',
        'save',
        'delete',
        'save_last_process',
        'start_recording',
        'stop_recording',
        'recording_status',
        'cancel_recording',
      ]),
      name: z.string().max(120).optional(),
      id: z.string().max(64).optional(),
      trigger_phrases: z.array(z.string().max(80)).max(12).optional(),
      steps: z.array(z.record(z.unknown())).max(20).optional(),
      parameters: z.array(z.record(z.unknown())).max(12).optional(),
      params: z.record(z.string()).optional(),
      icon: z.enum(['paint', 'browser', 'scan', 'layout', 'settings', 'zap']).optional(),
    })
    .strict(),

  teach_task: z
    .object({
      action: z.enum(['start', 'stop', 'status', 'cancel', 'narrate']),
      task_name: z.string().max(80).optional(),
      narration: z.string().max(320).optional(),
      trigger_phrases: z.array(z.string().max(80)).max(10).optional(),
      auto_parameterize: z.boolean().optional(),
    })
    .strict(),

  record_correction: z
    .object({
      mistake: z.string().min(2).max(240),
      correct_behavior: z.string().min(2).max(320),
      app_process: z.string().max(96).optional(),
      domain: z.string().max(120).optional(),
      preferred_browser: z.enum(['default', 'edge', 'chrome', 'brave', 'firefox']).optional(),
      save_as_preference: z.boolean().optional(),
    })
    .strict(),

  inspect_app_capabilities: z
    .object({
      title_or_process: z.string().max(200).optional(),
      deep: z.boolean().optional(),
      save_to_memory: z.boolean().optional(),
    })
    .strict(),

  uia_set_value: z
    .object({
      name: z.string().min(1).max(120),
      value: z.string().max(2000),
      automation_id: z.string().max(96).optional(),
      scope: z.enum(['active_window', 'taskbar', 'desktop', 'all']).optional(),
      title_or_process: z.string().max(200).optional(),
      press_enter: z.boolean().optional(),
    })
    .strict(),

  set_overlay_theme: z
    .object({
      bg_color: z.string().max(24).optional(),
      text_color: z.string().max(24).optional(),
      accent_color: z.string().max(24).optional(),
      persist: z.boolean().optional(),
    })
    .strict(),

  open_windows_setting: z
    .object({
      page: z.enum([
        'home',
        'display',
        'sound',
        'bluetooth',
        'wifi',
        'network',
        'ethernet',
        'apps',
        'defaultapps',
        'startup',
        'privacy',
        'camera',
        'microphone',
        'update',
        'personalization',
        'colors',
        'themes',
        'taskbar',
        'battery',
        'power',
        'storage',
        'multitasking',
        'notifications',
        'about',
        'accessibility',
        'datetime',
        'mouse',
        'keyboard',
        'clipboard',
      ]),
    })
    .strict(),

  organize_windows: z
    .object({
      layout: z.enum(['side_by_side', 'focus_main', 'minimize_others']),
      monitor_index: z.number().int().min(1).max(16).optional(),
    })
    .strict(),

  quick_read_screen: z
    .object({
      source: z.enum(['active_window', 'screen', 'clipboard', 'file']),
      question: z.string().max(600).optional(),
      path: z.string().max(512).optional(),
      monitor_index: z.number().int().min(1).max(16).optional(),
    })
    .strict(),

  deep_think: z
    .object({
      prompt: z.string().min(1).max(12000),
      context: z.string().max(16000).optional(),
      include_screen: z.boolean().optional(),
      include_clipboard: z.boolean().optional(),
      paste_into_active_app: z.boolean().optional(),
      press_enter: z.boolean().optional(),
      monitor_index: z.number().int().min(1).max(16).optional(),
    })
    .strict(),

  computer_use: z
    .object({
      goal: z.string().min(2).max(1200),
      max_steps: z.number().int().min(1).max(25).optional(),
      monitor_index: z.number().int().min(1).max(16).optional(),
      model: z.string().max(120).optional(),
      provider: z.enum(['generate', 'generate_ref', 'interactions', 'vision']).optional(),
      allow_server_storage: z.boolean().optional(),
      speed_mode: z.enum(['turbo', 'balanced', 'precise']).optional(),
      action_speed: z.enum(['deliberate', 'balanced', 'fast']).optional(),
      capture_scope: z.enum(['auto', 'window', 'monitor']).optional(),
      task_id: z.string().max(64).nullable().optional(),
      resume: z.boolean().optional(),
    })
    .strict(),

  agent_status: z.object({}).strict(),
  agent_stop: z.object({}).strict(),
  agent_steer: z
    .object({
      instruction: z.string().min(1).max(1200),
    })
    .strict(),

  open_url: z
    .object({
      url: safeUrlSchema,
      browser: z.enum(['default', 'edge', 'chrome', 'brave', 'firefox']).optional(),
      same_tab: z.boolean().optional(),
      new_window: z.boolean().optional(),
      incognito: z.boolean().optional(),
    })
    .strict(),

  web_search: z
    .object({
      query: z.string().min(1).max(500),
      engine: z.enum(['google', 'youtube', 'github', 'maps', 'perplexity']).optional(),
      browser: z.enum(['default', 'edge', 'chrome', 'brave', 'firefox']).optional(),
      same_tab: z.boolean().optional(),
    })
    .strict(),

  launch_app: z
    .object({
      target: z
        .string()
        .min(1)
        .max(1024)
        .refine((val) => {
          const trimmed = val.trim();
          if (!trimmed) return false;
          if (trimmed.includes(':')) {
            if (WINDOWS_DRIVE_PATH_RE.test(trimmed)) {
              return !/[;&|`$<>"'\r\n\x00-\x1f\x7f]/.test(trimmed);
            }
            return isValidUrlOrSafeAppUri(trimmed);
          }
          return !/[;&|`$<>"'\r\n\x00-\x1f\x7f]/.test(trimmed);
        }, 'Target must be a safe application name, executable path, http(s) URL, or allowlisted Windows app URI.'),
      args: z.array(z.string().max(512)).max(10).optional(),
      wait_for_window: z.boolean().optional(),
    })
    .strict(),

  list_windows: z
    .object({
      filter_query: z.string().max(120).optional(),
      max_results: z.number().int().min(1).max(50).optional(),
    })
    .strict(),

  focus_window: z
    .object({
      hwnd: z.number().int().optional(),
      title_or_process: z.string().min(1).max(200).optional(),
    })
    .strict(),

  manage_window: z
    .object({
      action: z.enum([
        'minimize',
        'maximize',
        'restore',
        'center',
        'snap_left',
        'snap_right',
        'snap_top_left',
        'snap_top_right',
        'snap_bottom_left',
        'snap_bottom_right',
        'minimize_others',
        'move_resize',
        'always_on_top',
      ]),
      hwnd: z.number().int().optional(),
      title_or_process: z.string().max(200).optional(),
      monitor_index: z.number().int().min(1).max(16).optional(),
      x: z.number().int().min(0).max(1000).optional(),
      y: z.number().int().min(0).max(1000).optional(),
      width: z.number().int().min(50).max(1000).optional(),
      height: z.number().int().min(50).max(1000).optional(),
      topmost: z.boolean().optional(),
    })
    .strict(),

  close_window: z
    .object({
      hwnd: z.number().int().optional(),
      title_or_process: z.string().min(1).max(200).optional(),
    })
    .strict(),

  inspect_ui: z
    .object({
      scope: z.enum(['active_window', 'taskbar', 'desktop', 'all']).optional(),
      title_or_process: z.string().max(200).optional(),
      filter_query: z.string().max(120).optional(),
      max_elements: z.number().int().min(5).max(90).optional(),
    })
    .strict(),

  click_ui_element: z
    .object({
      name: z.string().min(1).max(120),
      scope: z.enum(['active_window', 'taskbar', 'desktop', 'all']).optional(),
      control_type: z.string().max(32).optional(),
      title_or_process: z.string().max(200).optional(),
      prefer_invoke: z.boolean().optional(),
    })
    .strict(),

  get_cursor_info: z.object({}).strict(),

  draw_on_screen: z
    .object({
      action: z.enum([
        'text_box',
        'label',
        'highlight_box',
        'rectangle',
        'circle',
        'ellipse',
        'arrow',
        'line',
        'freehand',
        'clear',
        'erase',
        'batch',
      ]),
      shape_id: z.string().max(64).optional(),
      items: z.array(z.record(z.unknown())).max(12).optional(),
      x: z.number().int().min(0).max(1000).optional(),
      y: z.number().int().min(0).max(1000).optional(),
      x2: z.number().int().min(0).max(1000).optional(),
      y2: z.number().int().min(0).max(1000).optional(),
      radius: z.number().int().min(8).max(450).optional(),
      points: z.array(z.array(z.number().int().min(0).max(1000)).length(2)).max(120).optional(),
      label: z.string().max(400).optional(),
      color: z.string().max(24).optional(),
      bg_color: z.string().max(24).optional(),
      text_color: z.string().max(24).optional(),
      font_size: z.number().int().min(14).max(240).optional(),
      auto_fit: z.boolean().optional(),
      thickness: z.number().int().min(1).max(28).optional(),
      filled: z.boolean().optional(),
      fill_opacity: z.number().min(0).max(1).optional(),
      bold: z.boolean().optional(),
      duration_seconds: z.number().min(0).max(120).optional(),
      monitor_index: z.number().int().min(1).max(16).optional(),
    })
    .strict(),

  capture_screen: z
    .object({
      monitor_index: z.number().int().min(1).max(16).optional(),
      max_width: z.number().int().min(640).max(1600).optional(),
    })
    .strict(),

  mouse_click: z
    .object({
      x: z.number().int().min(0).max(1000).optional(),
      y: z.number().int().min(0).max(1000).optional(),
      at_cursor: z.boolean().optional(),
      button: z.enum(['left', 'right', 'middle']).optional(),
      clicks: z.number().int().min(1).max(3).optional(),
      monitor_index: z.number().int().min(1).max(16).optional(),
    })
    .strict(),

  mouse_move_drag: z
    .object({
      x1: z.number().int().min(0).max(1000),
      y1: z.number().int().min(0).max(1000),
      x2: z.number().int().min(0).max(1000).optional(),
      y2: z.number().int().min(0).max(1000).optional(),
      drag: z.boolean().optional(),
      monitor_index: z.number().int().min(1).max(16).optional(),
    })
    .strict(),

  mouse_scroll: z
    .object({
      delta_y: z.number().int().min(-30).max(30).optional(),
      delta_x: z.number().int().min(-30).max(30).optional(),
      x: z.number().int().min(0).max(1000).optional(),
      y: z.number().int().min(0).max(1000).optional(),
      monitor_index: z.number().int().min(1).max(16).optional(),
    })
    .strict(),

  keyboard_type: z
    .object({
      text: z.string().min(1).max(2000),
      press_enter: z.boolean().optional(),
      clear_first: z.boolean().optional(),
      use_clipboard_paste: z.boolean().optional(),
      target_window: z.string().max(200).optional(),
    })
    .strict(),

  keyboard_hotkey: z
    .object({
      keys: z.array(z.string().min(1).max(24)).min(1).max(5),
    })
    .strict(),

  calculator_compute: z.object({ expression: z.string().min(3).max(60) }).strict(),

  media_control: z
    .object({
      action: z.enum([
        'play_pause',
        'next_track',
        'prev_track',
        'volume_up',
        'volume_down',
        'volume_mute',
        'set_volume',
      ]),
      volume_percent: z.number().int().min(0).max(100).optional(),
    })
    .strict(),

  clipboard_action: z
    .object({
      action: z.enum(['read', 'write']),
      text: z.string().max(20000).optional(),
    })
    .strict(),

  file_action: z
    .object({
      action: z.enum(['open_folder', 'search_files', 'open_file']),
      path_or_alias: z.string().min(1).max(512).optional(),
      query: z.string().max(120).optional(),
    })
    .strict(),

  get_system_info: z.object({}).strict(),

  run_command: z
    .object({
      command: z.string().min(1).max(1000),
      timeout_seconds: z.number().int().min(1).max(30).optional(),
    })
    .strict(),

  system_power: z
    .object({
      action: z.enum(['lock_screen', 'sleep']),
    })
    .strict(),
};

export function validateToolArgs(
  toolName: string,
  rawArgs: Record<string, unknown> | undefined
): { ok: true; data: Record<string, unknown> } | { ok: false; error: string } {
  const schema = TOOL_VALIDATORS[toolName];
  if (!schema) {
    return { ok: false, error: `Unknown tool '${toolName}'.` };
  }
  const parsed = schema.safeParse(rawArgs ?? {});
  if (!parsed.success) {
    const issue = parsed.error.issues[0];
    const path = issue?.path?.length ? `${issue.path.join('.')}: ` : '';
    return { ok: false, error: `Invalid args — ${path}${issue?.message ?? 'Invalid input'}` };
  }
  return { ok: true, data: parsed.data as Record<string, unknown> };
}

const SHELL_EXECUTABLES = new Set([
  'cmd', 'cmd.exe', 'command prompt', 'powershell', 'powershell.exe',
  'windows powershell', 'pwsh', 'pwsh.exe', 'wscript', 'wscript.exe',
  'cscript', 'cscript.exe', 'mshta', 'mshta.exe', 'regedit', 'regedit.exe', 'registry editor',
]);

const EXECUTABLE_EXTENSIONS = new Set([
  '.exe', '.bat', '.cmd', '.ps1', '.vbs', '.js', '.jse', '.msi', '.msp', '.scr', '.com', '.pif', '.hta', '.reg',
]);

export function classifyToolRisk(toolName: string, args: Record<string, unknown>): RiskLevel {
  if (toolName === 'system_power' || toolName === 'run_command') {
    return 'destructive';
  }
  if (toolName === 'launch_app' && typeof args.target === 'string') {
    const t = args.target.trim().toLowerCase();
    const base = t.split(/[\\/]/).pop() ?? t;
    const dotIdx = base.lastIndexOf('.');
    const ext = dotIdx >= 0 ? base.slice(dotIdx) : '';
    const hasArgs = Array.isArray(args.args) && args.args.length > 0;
    if (SHELL_EXECUTABLES.has(t) || SHELL_EXECUTABLES.has(base) || (EXECUTABLE_EXTENSIONS.has(ext) && hasArgs)) {
      return 'destructive';
    }
  }
  if (toolName === 'file_action' && args.action === 'open_file' && typeof args.path_or_alias === 'string') {
    const p = args.path_or_alias.trim().toLowerCase();
    const dotIdx = p.lastIndexOf('.');
    const ext = dotIdx >= 0 ? p.slice(dotIdx) : '';
    if (EXECUTABLE_EXTENSIONS.has(ext)) {
      return 'destructive';
    }
  }
  if (toolName === 'keyboard_hotkey' && Array.isArray(args.keys)) {
    const keySet = new Set(args.keys.map((k) => String(k).trim().toLowerCase()));
    for (const danger of DESTRUCTIVE_HOTKEY_SETS) {
      let allMatch = true;
      for (const req of danger) {
        if (!keySet.has(req)) {
          allMatch = false;
          break;
        }
      }
      if (allMatch) return 'destructive';
    }
  }
  return 'safe';
}

export function requiresUserConfirmation(
  mode: SafetyMode,
  toolName: string,
  args: Record<string, unknown>
): boolean {
  if (mode === 'auto') return false;
  if (mode === 'confirm_all') {
    if (toolName === 'app_manage' && (args.action === 'search_installed' || args.action === 'list')) {
      return false;
    }
    if (toolName === 'teach_task' || toolName === 'record_correction') {
      return false;
    }
    return ![
      'list_windows',
      'inspect_ui',
      'inspect_app_capabilities',
      'capture_screen',
      'get_cursor_info',
      'get_system_info',
      'agent_status',
      'agent_stop',
      'memory_manage',
      'set_overlay_theme',
      'browser_read_page',
    ].includes(toolName);
  }
  return classifyToolRisk(toolName, args) === 'destructive';
}

/**
 * Return a crisp, human-readable status verb shown right on the compact Pill bar while a tool runs.
 */
export function formatToolVerb(toolName: string, args: Record<string, unknown>): string {
  switch (toolName) {
    case 'computer_use': {
      const g = typeof args.goal === 'string' ? args.goal.slice(0, 26) : 'task';
      return `Agent: ${g}…`;
    }
    case 'draw_in_canvas':
      return `Drawing ${String(args.subject ?? 'artwork').slice(0, 22)}…`;
    case 'browser_task':
      return args.use_visible_browser === false ? 'Agent Browser…' : 'Browser task…';
    case 'browser_tabs':
      return args.action === 'switch' ? 'Switching tab…' : args.action === 'close' ? 'Closing tab…' : 'Listing tabs…';
    case 'browser_read_page':
      return 'Reading webpage…';
    case 'browser_act':
      return args.action === 'search'
        ? `Searching ${String(args.text ?? '').slice(0, 18)}…`
        : args.action === 'click'
          ? `Clicking ${String(args.target ?? args.ref ?? 'element').slice(0, 18)}…`
          : 'Typing in page…';
    case 'memory_manage':
      return `Memory: ${String(args.action ?? 'update')}…`;
    case 'app_manage':
      return args.action === 'bind_window' || args.action === 'bind_installed'
        ? `Binding ${String(args.canonical_name ?? args.query ?? 'app').slice(0, 20)}…`
        : args.action === 'search_installed'
          ? `Searching apps…`
          : `App aliases: ${String(args.action ?? 'list')}…`;
    case 'routine_manage':
      return args.action === 'run'
        ? `Routine: ${String(args.name ?? 'running').slice(0, 20)}…`
        : `Routines: ${String(args.action ?? 'list')}…`;
    case 'teach_task':
      return args.action === 'start'
        ? `Recording: ${String(args.task_name ?? 'task').slice(0, 18)}…`
        : args.action === 'stop'
          ? 'Saving taught task…'
          : `Teach: ${String(args.action ?? 'status')}…`;
    case 'record_correction':
      return 'Saving rule…';
    case 'inspect_app_capabilities':
      return `Mapping ${String(args.title_or_process ?? 'app')}…`;
    case 'uia_set_value':
      return `Setting ${String(args.name ?? 'field')}…`;
    case 'set_overlay_theme':
      return 'Updating overlay theme…';
    case 'open_windows_setting':
      return `Settings: ${String(args.page ?? 'home')}…`;
    case 'organize_windows':
      return 'Organizing windows…';
    case 'quick_read_screen':
      return `Reading ${String(args.source ?? 'screen').replace(/_/g, ' ')}…`;
    case 'deep_think':
      return args.paste_into_active_app ? 'Thinking deeply & pasting…' : 'Thinking deeply…';
    case 'agent_status':
      return 'Checking status…';
    case 'agent_stop':
      return 'Stopping agent…';
    case 'agent_steer':
      return 'Steering agent…';
    case 'open_url': {
      const b = typeof args.browser === 'string' && args.browser !== 'default' ? ` in ${args.browser}` : '';
      return `Opening URL${b}…`;
    }
    case 'web_search':
      return `Searching ${String(args.engine ?? 'web')}…`;
    case 'launch_app':
      return `Launching ${String(args.target ?? 'app')}…`;
    case 'focus_window':
      return `Focusing ${String(args.title_or_process ?? 'window')}…`;
    case 'manage_window':
      return `${String(args.action ?? 'Window').replace(/_/g, ' ')}…`;
    case 'close_window':
      return `Closing ${String(args.title_or_process ?? 'window')}…`;
    case 'click_ui_element':
      return `Clicking ${String(args.name ?? 'element')}…`;
    case 'inspect_ui':
      return `Scanning ${String(args.scope ?? 'UI')}…`;
    case 'mouse_click':
      return args.at_cursor ? 'Clicking cursor…' : 'Clicking…';
    case 'draw_on_screen':
      return args.action === 'clear' ? 'Clearing overlay…' : 'Drawing…';
    case 'capture_screen':
      return 'Capturing screen…';
    case 'keyboard_type':
      return 'Typing…';
    case 'media_control':
      return 'Audio control…';
    case 'file_action':
      return 'Files…';
    case 'run_command':
      return 'Running command…';
    default:
      return `${toolName.replace(/_/g, ' ')}…`;
  }
}

const BASE_TOOL_DECLARATIONS = [
  {
    name: 'draw_in_canvas',
    description:
      '1-shot AI vector drawing engine for MS Paint or an active drawing canvas. Use when the user asks to draw, sketch, paint, or illustrate any subject. mode="render_paste" pastes clean colored artwork; mode="strokes" draws live vector mouse strokes; mode="auto" selects automatically.',
    parameters: {
      type: 'OBJECT',
      properties: {
        subject: { type: 'STRING', description: 'What to draw or diagram.' },
        mode: { type: 'STRING', enum: ['auto', 'strokes', 'render_paste'] },
        target: { type: 'STRING', enum: ['paint', 'active_canvas', 'agent_canvas'] },
        monitor_index: { type: 'INTEGER' },
        width_px: { type: 'INTEGER' },
        height_px: { type: 'INTEGER' },
        dry_run: { type: 'BOOLEAN' },
      },
      required: ['subject'],
    },
  },
  {
    name: 'browser_task',
    description:
      'Web task executor with an independent Agent Browser by default, using its own cursor and keyboard. For the user\'s existing visible tab, pass use_visible_browser=true and same_tab=true. Honor explicit browser/app requirements.',
    parameters: {
      type: 'OBJECT',
      properties: {
        goal: { type: 'STRING', description: 'Web task or goal to accomplish.' },
        url: { type: 'STRING', description: 'Optional starting URL or domain. Omit when continuing on the currently open tab.' },
        use_visible_browser: { type: 'BOOLEAN', description: 'Default false (independent Agent Browser). Set true when the user explicitly wants the visible browser.' },
        browser: { type: 'STRING', enum: ['default', 'edge', 'chrome', 'brave', 'firefox'] },
        same_tab: { type: 'BOOLEAN', description: 'True to navigate in the currently open tab instead of opening a new tab.' },
        max_turns: { type: 'INTEGER' },
      },
      required: ['goal'],
    },
  },
  {
    name: 'browser_tabs',
    description:
      'INSTANT (<100 ms) tab control via the connected MV3 Browser Companion Extension: list open Chrome/Edge/Brave tabs, switch to an exact tab by title/URL/tab_id, or close a tab. Prefer this over focus_window for browser tabs!',
    parameters: {
      type: 'OBJECT',
      properties: {
        action: { type: 'STRING', enum: ['list', 'switch', 'close'] },
        tab_id: { type: 'INTEGER', description: 'Exact tab_id returned by action="list".' },
        query: { type: 'STRING', description: 'Fuzzy title or URL keywords to match a tab.' },
      },
    },
  },
  {
    name: 'browser_read_page',
    description:
      'INSTANT (<100 ms) read of visible interactive elements (with ref IDs like e1, e2) and text preview from the active/specified real browser tab via the MV3 Companion Extension. Never exposes password values.',
    parameters: {
      type: 'OBJECT',
      properties: {
        tab_id: { type: 'INTEGER' },
        max_elements: { type: 'INTEGER' },
      },
    },
  },
  {
    name: 'browser_act',
    description:
      'INSTANT (<100 ms) DOM interaction on the active/specified real browser tab via the MV3 Companion Extension: click links/videos/buttons, type into inputs, or search in-place on the SAME tab with zero screenshots!',
    parameters: {
      type: 'OBJECT',
      properties: {
        action: { type: 'STRING', enum: ['click', 'type', 'search'] },
        tab_id: { type: 'INTEGER' },
        ref: { type: 'STRING', description: 'Optional element ref from browser_read_page (e.g. "e5").' },
        target: { type: 'STRING', description: 'Visible label/text of the link, video, button, or input.' },
        selector: { type: 'STRING', description: 'Optional CSS selector.' },
        text: { type: 'STRING', description: 'Text to type or search query.' },
        press_enter: { type: 'BOOLEAN' },
        clear_first: { type: 'BOOLEAN' },
      },
      required: ['action'],
    },
  },
  {
    name: 'memory_manage',
    description:
      'Save, search, list, or forget persistent local user preferences, workspace facts, App Cards, or procedures (never stores passwords, API keys, or payment details). Use whenever the user says "remember that...", asks to save a preference (language, browser, workflow), or asks to forget something. For teaching/mapping spoken app names to Windows applications, ALWAYS use app_manage instead.',
    parameters: {
      type: 'OBJECT',
      properties: {
        action: { type: 'STRING', enum: ['save', 'search', 'forget', 'list'] },
        category: { type: 'STRING', enum: ['user_preference', 'workspace_fact', 'app_card', 'procedure', 'failure_note'] },
        key: { type: 'STRING', description: 'Optional canonical key or item id (required for forget).' },
        title: { type: 'STRING', description: 'Short descriptive title.' },
        content: { type: 'STRING', description: 'Concise factual content to remember.' },
        query: { type: 'STRING', description: 'Search query when action="search".' },
        app_process: { type: 'STRING', description: 'Optional process name (e.g. code.exe).' },
      },
      required: ['action'],
    },
  },
  {
    name: 'app_manage',
    description:
      'Teach-by-Demonstration Windows app binding & universal installed-app search. ALWAYS call action="bind_window" whenever the user opens/shows an app and tells you its name or spoken alias ("this is called X", "when I say Y open this one") — captures exact executable path, .lnk shortcut, UWP AUMID, and PWA flags so launch_app and focus_window distinguish similar/versioned apps reliably forever. Use action="search_installed" to discover installed apps across Start Menu, Taskbar, Desktop, AppsFolder, and Registry; action="bind_installed" to map aliases to an installed app; action="list" or "delete" to view/remove bindings.',
    parameters: {
      type: 'OBJECT',
      properties: {
        action: { type: 'STRING', enum: ['bind_window', 'bind_installed', 'search_installed', 'rescan_installed', 'list', 'delete'] },
        canonical_name: { type: 'STRING', description: 'Human display name for the app (e.g. "Antigravity IDE", "Antigravity 2.0").' },
        aliases: {
          type: 'ARRAY',
          items: { type: 'STRING' },
          description: 'Exact spoken trigger phrases that should launch/focus this app (e.g. ["antigravity", "antigravity 2.0"]). Exclusive: claiming an alias cleanly moves it off other bindings.',
        },
        hwnd: { type: 'INTEGER', description: 'Optional specific window handle from list_windows (for bind_window).' },
        title_or_process: { type: 'STRING', description: 'Optional open window title/process substring to bind (defaults to active foreground window).' },
        query: { type: 'STRING', description: 'App name query for search_installed or bind_installed.' },
        launch_target: { type: 'STRING', description: 'Optional exact executable path, .lnk shortcut path, AUMID, or safe app URI.' },
        launch_kind: { type: 'STRING', enum: ['executable', 'shortcut', 'aumid', 'app_uri'] },
        window_title_hint: { type: 'STRING', description: 'Optional distinguishing window title substring when two apps share a host process.' },
        id_or_alias: { type: 'STRING', description: 'Binding ID, canonical name, or alias to delete (for action="delete").' },
        from_cursor: { type: 'BOOLEAN', description: 'True to bind the window currently under the user mouse cursor.' },
        replace_aliases: { type: 'BOOLEAN', description: 'True to replace existing aliases on this app instead of merging.' },
      },
      required: ['action'],
    },
  },
  {
    name: 'routine_manage',
    description:
      'Agent-Assisted Routine Recorder & Runner. PREFERRED recording workflow: when the user describes a routine or process to record, call action="start_recording" (with name & trigger_phrases) FIRST, then execute EVERY step yourself in exact order using your normal tools, then call action="stop_recording" to save the exact verified steps verbatim! Use action="run" (with name and optional params) to replay a saved routine as-is. Also supports list, save, delete, save_last_process, recording_status, and cancel_recording.',
    parameters: {
      type: 'OBJECT',
      properties: {
        action: {
          type: 'STRING',
          enum: ['start_recording', 'stop_recording', 'recording_status', 'cancel_recording', 'run', 'list', 'save', 'delete', 'save_last_process'],
        },
        name: { type: 'STRING', description: 'Routine name or spoken trigger phrase (e.g. "morning setup").' },
        id: { type: 'STRING', description: 'Optional routine ID.' },
        trigger_phrases: { type: 'ARRAY', items: { type: 'STRING' } },
        steps: {
          type: 'ARRAY',
          items: { type: 'OBJECT' },
          description:
            'Array of {kind, args, label?, delay_ms?, fallback_goal?}. Supported kinds: launch_app, focus_window, manage_window, organize_windows, open_url, web_search, browser_switch_tab, browser_act, media_control, click_ui_element, uia_set_value, keyboard_hotkey, keyboard_type, file_action, open_windows_setting, clipboard_action, calculator_compute, wait, computer_use_step. Put step parameters inside args.',
        },
        parameters: { type: 'ARRAY', items: { type: 'OBJECT' }, description: 'Optional parameter definitions [{name, description, required}].' },
        params: { type: 'OBJECT', description: 'Runtime parameter values for {{slot}} placeholders when action="run".' },
        icon: { type: 'STRING', enum: ['paint', 'browser', 'scan', 'layout', 'settings', 'zap'] },
      },
      required: ['action'],
    },
  },
  {
    name: 'teach_task',
    description:
      'Show-Once Teach-by-Demonstration mode. Call action="start" (with task_name) when the user says "watch me do X" or "let me show you how to do X". Call action="narrate" if they explain a step while demonstrating. Call action="stop" when they finish ("I\'m done", "save that task") to automatically compile and save a parameterized reusable workflow (with PrivacyShield redaction). Call action="cancel" to discard.',
    parameters: {
      type: 'OBJECT',
      properties: {
        action: { type: 'STRING', enum: ['start', 'stop', 'status', 'cancel', 'narrate'] },
        task_name: { type: 'STRING', description: 'Clear short name for the task being demonstrated.' },
        narration: { type: 'STRING', description: 'Optional spoken explanation from the user describing the goal or step.' },
        trigger_phrases: { type: 'ARRAY', items: { type: 'STRING' }, description: 'Optional voice phrases to trigger this task later.' },
        auto_parameterize: {
          type: 'BOOLEAN',
          description:
            'Set to false for fixed routines with no changing inputs (e.g. "Play my liked music", "Morning setup"); set to true only for reusable parameterized tasks (e.g. "Search for a song").',
        },
      },
      required: ['action'],
    },
  },
  {
    name: 'record_correction',
    description:
      'Immediately record a user correction or standing rule whenever the user says you made a mistake ("no, don\'t do X, always do Y", "always use Chrome", "you opened the wrong thing"). Persists a pinned high-priority Error Lesson + user preference so the mistake is never repeated.',
    parameters: {
      type: 'OBJECT',
      properties: {
        mistake: { type: 'STRING', description: 'What went wrong or what to never do again.' },
        correct_behavior: { type: 'STRING', description: 'What to do instead next time.' },
        app_process: { type: 'STRING', description: 'Optional process name (e.g. chrome.exe, notepad.exe).' },
        domain: { type: 'STRING', description: 'Optional website domain (e.g. youtube.com).' },
        preferred_browser: { type: 'STRING', enum: ['default', 'edge', 'chrome', 'brave', 'firefox'] },
        save_as_preference: { type: 'BOOLEAN', description: 'Default true: also save as a standing user preference.' },
      },
      required: ['mistake', 'correct_behavior'],
    },
  },
  {
    name: 'inspect_app_capabilities',
    description:
      'Reverse-engineer the active or named Windows app (UIA tree, AutomationIds, keyboard accelerators, and UI stack) and cache a reusable App Card in persistent memory so future actions in that app are fast and accurate.',
    parameters: {
      type: 'OBJECT',
      properties: {
        title_or_process: { type: 'STRING', description: 'Optional window title or process name; defaults to active window.' },
        deep: { type: 'BOOLEAN', description: 'True for deeper UIA traversal.' },
        save_to_memory: { type: 'BOOLEAN', description: 'Default true: persist App Card in local memory.' },
      },
    },
  },
  {
    name: 'uia_set_value',
    description:
      'Set text directly on a native Windows input/textbox/combobox via UI Automation ValuePattern without moving the mouse cursor.',
    parameters: {
      type: 'OBJECT',
      properties: {
        name: { type: 'STRING', description: 'Accessible name of the input field.' },
        value: { type: 'STRING', description: 'Text value to write into the field.' },
        automation_id: { type: 'STRING', description: 'Optional AutomationId from inspect_app_capabilities.' },
        scope: { type: 'STRING', enum: ['active_window', 'taskbar', 'desktop', 'all'] },
        title_or_process: { type: 'STRING' },
        press_enter: { type: 'BOOLEAN' },
      },
      required: ['name', 'value'],
    },
  },
  {
    name: 'set_overlay_theme',
    description:
      'Customize the on-screen annotation overlay background, text, and accent colors (automatically enforces WCAG AA contrast and persists preference).',
    parameters: {
      type: 'OBJECT',
      properties: {
        bg_color: { type: 'STRING', description: 'Background color name or #RRGGBB hex.' },
        text_color: { type: 'STRING', description: 'Text color name or #RRGGBB hex.' },
        accent_color: { type: 'STRING', description: 'Accent color name or #RRGGBB hex.' },
        persist: { type: 'BOOLEAN' },
      },
    },
  },
  {
    name: 'open_windows_setting',
    description:
      'Open any Windows 11 Settings page instantly (<80ms, zero screenshots!) via ms-settings URI deep link.',
    parameters: {
      type: 'OBJECT',
      properties: {
        page: {
          type: 'STRING',
          enum: [
            'home', 'display', 'sound', 'bluetooth', 'wifi', 'network', 'ethernet',
            'apps', 'defaultapps', 'startup', 'privacy', 'camera', 'microphone',
            'update', 'personalization', 'colors', 'themes', 'taskbar', 'battery',
            'power', 'storage', 'multitasking', 'notifications', 'about',
            'accessibility', 'datetime', 'mouse', 'keyboard', 'clipboard',
          ],
        },
      },
      required: ['page'],
    },
  },
  {
    name: 'organize_windows',
    description: 'Organize visible desktop windows in one instant call (side_by_side, focus_main, minimize_others).',
    parameters: {
      type: 'OBJECT',
      properties: {
        layout: { type: 'STRING', enum: ['side_by_side', 'focus_main', 'minimize_others'] },
        monitor_index: { type: 'INTEGER' },
      },
      required: ['layout'],
    },
  },
  {
    name: 'quick_read_screen',
    description:
      'Ultra-fast 1-shot reader for extracting text/code or summarizing the active window, full screen, clipboard, or a local text file (~1.2s, zero multi-step loop!).',
    parameters: {
      type: 'OBJECT',
      properties: {
        source: { type: 'STRING', enum: ['active_window', 'screen', 'clipboard', 'file'] },
        question: { type: 'STRING', description: 'What to read, extract, or summarize.' },
        path: { type: 'STRING', description: 'Absolute file path when source="file".' },
        monitor_index: { type: 'INTEGER' },
      },
      required: ['source'],
    },
  },
  {
    name: 'deep_think',
    description:
      'High-thinking worker (gemini-3.5-flash-lite with ThinkingLevel.HIGH) for long-form writing (detailed prompts, specs, emails, reports, code) and deep multi-step reasoning/analysis. Always renders the full output in Chat with a Copy button, and optionally pastes it into the active app when paste_into_active_app=true.',
    parameters: {
      type: 'OBJECT',
      properties: {
        prompt: {
          type: 'STRING',
          description: 'Complete task instructions for the high-thinking worker, including all user requirements, tone, length, and constraints.',
        },
        context: {
          type: 'STRING',
          description: 'Optional extra background context or reference text from the conversation.',
        },
        include_screen: {
          type: 'BOOLEAN',
          description: 'Attach the current screen screenshot when the task depends on what is visible on screen.',
        },
        include_clipboard: {
          type: 'BOOLEAN',
          description: 'Include current clipboard text when the user references copied text.',
        },
        paste_into_active_app: {
          type: 'BOOLEAN',
          description: 'Set true ONLY when the user asked to write or paste the generated text directly into the currently focused app/input box.',
        },
        press_enter: {
          type: 'BOOLEAN',
          description: 'Keep false by default. Set true ONLY if the user explicitly asked to submit/send after pasting.',
        },
        monitor_index: { type: 'INTEGER' },
      },
      required: ['prompt'],
    },
  },
  {
    name: 'computer_use',
    description:
      'Fallback multi-step visual GUI executor for arbitrary native Windows desktop apps. ALWAYS prefer draw_in_canvas for Paint/drawing, browser_task for web automation, open_windows_setting for Settings, and quick_read_screen for reading/OCR before using computer_use.',
    parameters: {
      type: 'OBJECT',
      properties: {
        goal: {
          type: 'STRING',
          description:
            'Specific GUI goal to execute on screen.',
        },
        max_steps: {
          type: 'INTEGER',
          description: 'Maximum mutation budget (default 14, max 25).',
        },
        speed_mode: {
          type: 'STRING',
          enum: ['turbo', 'balanced', 'precise'],
          description: 'Default turbo (adaptive LOW thinking + multi-action batching).',
        },
        monitor_index: { type: 'INTEGER' },
        resume: { type: 'BOOLEAN', description: 'True to continue the active task checkpoint on screen.' },
      },
      required: ['goal'],
    },
  },
  {
    name: 'agent_status',
    description: 'Inspect the current status of any active Computer Use run.',
    parameters: { type: 'OBJECT', properties: {} },
  },
  {
    name: 'agent_stop',
    description: 'Immediately stop the active Computer Use run owned by this session without disconnecting voice.',
    parameters: { type: 'OBJECT', properties: {} },
  },
  {
    name: 'agent_steer',
    description: 'Update or correct the remaining instructions for the currently active Computer Use run.',
    parameters: {
      type: 'OBJECT',
      properties: {
        instruction: { type: 'STRING', description: 'Updated remaining instruction (1..1200 chars).' },
      },
      required: ['instruction'],
    },
  },
  {
    name: 'open_url',
    description:
      'Open any website/URL in a browser (default, edge, chrome, brave, or firefox) or an allowlisted Windows app URI (e.g. ms-windows-store:, ms-settings:display). Opens a NEW tab by default; pass same_tab=true whenever the user says "same tab", "this tab", or is replacing the current page. For desktop app names like "Microsoft Store" or "Notepad", prefer launch_app.',
    parameters: {
      type: 'OBJECT',
      properties: {
        url: { type: 'STRING', description: 'Domain, full http(s) URL (query strings supported), or allowlisted Windows app URI (e.g. "youtube.com", "https://github.com", "ms-windows-store:").' },
        browser: { type: 'STRING', enum: ['default', 'edge', 'chrome', 'brave', 'firefox'] },
        same_tab: { type: 'BOOLEAN', description: 'True to navigate inside the currently open tab (Ctrl+L) instead of opening a new tab.' },
        new_window: { type: 'BOOLEAN' },
        incognito: { type: 'BOOLEAN' },
      },
      required: ['url'],
    },
  },
  {
    name: 'web_search',
    description:
      'Search Google, YouTube, GitHub, Maps, or Perplexity directly in a browser. Pass same_tab=true whenever the user is ALREADY on that site (e.g. YouTube) or asks to search on the same/current tab!',
    parameters: {
      type: 'OBJECT',
      properties: {
        query: { type: 'STRING' },
        engine: { type: 'STRING', enum: ['google', 'youtube', 'github', 'maps', 'perplexity'] },
        browser: { type: 'STRING', enum: ['default', 'edge', 'chrome', 'brave', 'firefox'] },
        same_tab: { type: 'BOOLEAN', description: 'True to search inside the currently open tab instead of opening a new tab.' },
      },
      required: ['query'],
    },
  },
  {
    name: 'launch_app',
    description:
      'Launch any installed Windows desktop, Start Menu, Taskbar, Desktop, or Microsoft Store / UWP app by learned alias, display name, executable, or allowlisted URI (e.g. "Microsoft Store", "notepad", "calc", "paint", "explorer", "vscode", "terminal", "settings", "spotify", "WhatsApp", "Photos", "ms-windows-store:") with optional args. Automatically prioritizes user-taught app bindings from app_manage, focuses exact already-open windows, and returns ranked candidates if ambiguous.',
    parameters: {
      type: 'OBJECT',
      properties: {
        target: { type: 'STRING' },
        args: { type: 'ARRAY', items: { type: 'STRING' } },
        wait_for_window: { type: 'BOOLEAN' },
      },
      required: ['target'],
    },
  },
  {
    name: 'list_windows',
    description: 'List open Windows apps (title, process, hwnd, state) and master volume.',
    parameters: {
      type: 'OBJECT',
      properties: {
        filter_query: { type: 'STRING' },
        max_results: { type: 'INTEGER' },
      },
    },
  },
  {
    name: 'focus_window',
    description:
      'Switch foreground focus to an open OS window by title/process substring or Win32 hwnd from list_windows. NEVER pass Chrome window_id from browser_tabs here — use browser_tabs(action="switch") for browser tabs.',
    parameters: {
      type: 'OBJECT',
      properties: {
        hwnd: {
          type: 'INTEGER',
          description: 'Win32 window handle from list_windows (never a Chrome extension window_id).',
        },
        title_or_process: { type: 'STRING' },
      },
    },
  },
  {
    name: 'manage_window',
    description:
      'Resize, tile, center, snap (left/right/corners), minimize, maximize, restore, pin always-on-top, or minimize_others.',
    parameters: {
      type: 'OBJECT',
      properties: {
        action: {
          type: 'STRING',
          enum: [
            'minimize', 'maximize', 'restore', 'center',
            'snap_left', 'snap_right', 'snap_top_left', 'snap_top_right',
            'snap_bottom_left', 'snap_bottom_right', 'minimize_others',
            'move_resize', 'always_on_top',
          ],
        },
        hwnd: { type: 'INTEGER' },
        title_or_process: { type: 'STRING' },
        monitor_index: { type: 'INTEGER' },
        x: { type: 'INTEGER' },
        y: { type: 'INTEGER' },
        width: { type: 'INTEGER' },
        height: { type: 'INTEGER' },
        topmost: { type: 'BOOLEAN' },
      },
      required: ['action'],
    },
  },
  {
    name: 'close_window',
    description: 'Gracefully close a window (WM_CLOSE). Protected action.',
    parameters: {
      type: 'OBJECT',
      properties: {
        hwnd: { type: 'INTEGER' },
        title_or_process: { type: 'STRING' },
      },
    },
  },
  {
    name: 'inspect_ui',
    description:
      'Windows UI Automation scan returning exact clickable controls & normalized 0..1000 coordinates for active_window, taskbar (Start, pins, running icons, system tray), desktop, or all.',
    parameters: {
      type: 'OBJECT',
      properties: {
        scope: { type: 'STRING', enum: ['all', 'active_window', 'taskbar', 'desktop'] },
        title_or_process: { type: 'STRING' },
        filter_query: { type: 'STRING' },
        max_elements: { type: 'INTEGER' },
      },
    },
  },
  {
    name: 'click_ui_element',
    description:
      'Find a NATIVE Windows button, taskbar icon, Start button, or system tray item by name via UI Automation and click it. Do NOT use this to click inner webpage videos, links, or buttons inside Chrome/Edge/Brave/Firefox — use computer_use(goal="...") or browser_task for webpage content!',
    parameters: {
      type: 'OBJECT',
      properties: {
        name: { type: 'STRING' },
        scope: { type: 'STRING', enum: ['all', 'active_window', 'taskbar', 'desktop'] },
        control_type: { type: 'STRING' },
        title_or_process: { type: 'STRING' },
        prefer_invoke: { type: 'BOOLEAN' },
      },
      required: ['name'],
    },
  },
  {
    name: 'get_cursor_info',
    description: 'Instantly read the user cursor coordinates and the EXACT UI element the mouse is hovering over right now.',
    parameters: { type: 'OBJECT', properties: {} },
  },
  {
    name: 'draw_on_screen',
    description:
      'Draw crisp, high-DPI click-through text boxes, scalable banners, labels, boxes, circles, ellipses, arrows, lines, or freehand strokes ANYWHERE on screen — including over the Windows Taskbar! For big text or a big text box, ALWAYS use action="text_box" with large normalized bounds (e.g. x=150, y=220, x2=850, y2=780) and auto_fit=true (or explicit font_size up to 240). For standalone big labels, pass a large font_size (e.g. 48..140). Use action="batch" with items (up to 12) to paint multiple shapes in one call, action="erase" with shape_id to remove one shape, or action="clear" to erase all.',
    parameters: {
      type: 'OBJECT',
      properties: {
        action: {
          type: 'STRING',
          enum: [
            'text_box',
            'label',
            'highlight_box',
            'rectangle',
            'circle',
            'ellipse',
            'arrow',
            'line',
            'freehand',
            'clear',
            'erase',
            'batch',
          ],
        },
        shape_id: { type: 'STRING', description: 'Target annotation ID returned by a prior draw_on_screen call (for action="erase").' },
        items: { type: 'ARRAY', description: 'Up to 12 shape objects to draw in one repaint (for action="batch").', items: { type: 'OBJECT' } },
        x: { type: 'INTEGER', description: 'Top-left (or center for circle/label) normalized X (0-1000).' },
        y: { type: 'INTEGER', description: 'Top-left (or center) normalized Y (0-1000; taskbar is ~955-1000).' },
        x2: { type: 'INTEGER', description: 'Bottom-right normalized X (0-1000) for text_box/rectangle/highlight_box/arrow/line/ellipse.' },
        y2: { type: 'INTEGER', description: 'Bottom-right normalized Y (0-1000).' },
        radius: { type: 'INTEGER', description: 'Normalized circle radius (8-450, e.g. 120 for large circle).' },
        points: { type: 'ARRAY', items: { type: 'ARRAY', items: { type: 'INTEGER' } } },
        label: { type: 'STRING', description: 'Text content displayed inside text_box/label or attached to a shape.' },
        color: {
          type: 'STRING',
          description: 'Color name (emerald, green, cyan, blue, amber, yellow, orange, red, pink, purple, white, black) or #RRGGBB hex.',
        },
        bg_color: { type: 'STRING', description: 'Optional background fill color for text_box/label.' },
        text_color: { type: 'STRING', description: 'Optional text ink color (auto-contrasts if omitted).' },
        font_size: { type: 'INTEGER', description: 'Explicit font size in pixels (14-240). Omit on text_box to auto-fit to maximum box size!' },
        auto_fit: { type: 'BOOLEAN', description: 'Default true on text_box: automatically scales text up to fill the box cleanly.' },
        thickness: { type: 'INTEGER', description: 'Border/stroke thickness in pixels (1-28, default 4).' },
        filled: { type: 'BOOLEAN', description: 'Fill rectangle/circle/ellipse interior.' },
        fill_opacity: { type: 'NUMBER', description: 'Interior fill opacity 0.0-1.0 (default 0.94 on text_box, 0.25 on highlights).' },
        bold: { type: 'BOOLEAN', description: 'Bold TrueType font (default true).' },
        duration_seconds: { type: 'NUMBER', description: 'Auto-fade seconds (default 10; 0 = persist until cleared).' },
        monitor_index: { type: 'INTEGER' },
      },
      required: ['action'],
    },
  },
  {
    name: 'capture_screen',
    description: 'Capture a fast screenshot (~40ms) into your vision stream along with active window and hovered cursor element.',
    parameters: {
      type: 'OBJECT',
      properties: {
        monitor_index: { type: 'INTEGER' },
        max_width: { type: 'INTEGER' },
      },
    },
  },
  {
    name: 'mouse_click',
    description:
      'Click at normalized 0..1000 coordinates OR click right where the user cursor is currently hovering by passing at_cursor=true (no x/y needed!).',
    parameters: {
      type: 'OBJECT',
      properties: {
        x: { type: 'INTEGER' },
        y: { type: 'INTEGER' },
        at_cursor: { type: 'BOOLEAN', description: 'True to click directly where the mouse is hovering right now.' },
        button: { type: 'STRING', enum: ['left', 'right', 'middle'] },
        clicks: { type: 'INTEGER' },
        monitor_index: { type: 'INTEGER' },
      },
    },
  },
  {
    name: 'mouse_move_drag',
    description: 'Move or drag mouse between normalized 0..1000 coordinates.',
    parameters: {
      type: 'OBJECT',
      properties: {
        x1: { type: 'INTEGER' }, y1: { type: 'INTEGER' },
        x2: { type: 'INTEGER' }, y2: { type: 'INTEGER' },
        drag: { type: 'BOOLEAN' },
        monitor_index: { type: 'INTEGER' },
      },
      required: ['x1', 'y1'],
    },
  },
  {
    name: 'mouse_scroll',
    description: 'Scroll vertically (negative=down, positive=up) or horizontally.',
    parameters: {
      type: 'OBJECT',
      properties: {
        delta_y: { type: 'INTEGER' }, delta_x: { type: 'INTEGER' },
        x: { type: 'INTEGER' }, y: { type: 'INTEGER' },
        monitor_index: { type: 'INTEGER' },
      },
    },
  },
  {
    name: 'keyboard_type',
    description: 'Type text into the focused control. For a named desktop text editor, set target_window to verify input in that editor. clear_first=true replaces existing text; press_enter=true submits.',
    parameters: {
      type: 'OBJECT',
      properties: {
        text: { type: 'STRING' },
        press_enter: { type: 'BOOLEAN' },
        clear_first: { type: 'BOOLEAN' },
        target_window: { type: 'STRING', description: 'Named editor window to focus and read back, e.g. Notepad.' },
      },
      required: ['text'],
    },
  },
  {
    name: 'keyboard_hotkey',
    description: 'Press a shortcut chord like ["ctrl","c"], ["ctrl","t"], ["ctrl","l"], ["alt","tab"], ["win","d"].',
    parameters: {
      type: 'OBJECT',
      properties: { keys: { type: 'ARRAY', items: { type: 'STRING' } } },
      required: ['keys'],
    },
  },
  {
    name: 'calculator_compute',
    description: 'Open Windows Calculator and enter a simple two-operand expression such as 485 * 37. Verifies the actual Calculator display. Prefer this over visual clicking when applicable.',
    parameters: { type: 'OBJECT', properties: { expression: { type: 'STRING' } }, required: ['expression'] },
  },
  {
    name: 'media_control',
    description: 'Control media playback or Windows master volume.',
    parameters: {
      type: 'OBJECT',
      properties: {
        action: {
          type: 'STRING',
          enum: ['play_pause', 'next_track', 'prev_track', 'volume_up', 'volume_down', 'volume_mute', 'set_volume'],
        },
        volume_percent: { type: 'INTEGER' },
      },
      required: ['action'],
    },
  },
  {
    name: 'clipboard_action',
    description: 'Read or write Windows clipboard text.',
    parameters: {
      type: 'OBJECT',
      properties: {
        action: { type: 'STRING', enum: ['read', 'write'] },
        text: { type: 'STRING' },
      },
      required: ['action'],
    },
  },
  {
    name: 'file_action',
    description: 'Open user folders (downloads, desktop, documents, pictures, home, or path), search files, or open a file.',
    parameters: {
      type: 'OBJECT',
      properties: {
        action: { type: 'STRING', enum: ['open_folder', 'search_files', 'open_file'] },
        path_or_alias: { type: 'STRING' },
        query: { type: 'STRING' },
      },
      required: ['action'],
    },
  },
  {
    name: 'get_system_info',
    description: 'Check CPU, RAM, battery, volume, active window, installed browsers, and hovered cursor element.',
    parameters: { type: 'OBJECT', properties: {} },
  },
  {
    name: 'run_command',
    description: 'Run a PowerShell command (protected — prompts user for hands-free voice confirmation).',
    parameters: {
      type: 'OBJECT',
      properties: {
        command: { type: 'STRING' },
        timeout_seconds: { type: 'INTEGER' },
      },
      required: ['command'],
    },
  },
  {
    name: 'system_power',
    description: 'Lock screen or put PC to sleep (protected).',
    parameters: {
      type: 'OBJECT',
      properties: { action: { type: 'STRING', enum: ['lock_screen', 'sleep'] } },
      required: ['action'],
    },
  },
] as const;

/**
 * Build Gemini FunctionDeclarations with or without explicit `behavior` depending
 * on model support (`gemini-live-1` / `gemini-4-live` support BLOCKING/NON_BLOCKING;
 * legacy `gemini-2.5-*` omits `behavior`).
 */
export function buildToolDeclarations(
  behavior: 'BLOCKING' | 'NON_BLOCKING' | 'OMIT'
): Array<{ name: string; description: string; parameters: unknown; behavior?: 'BLOCKING' | 'NON_BLOCKING' }> {
  if (behavior === 'OMIT') {
    return BASE_TOOL_DECLARATIONS.map((d) => ({ ...d }));
  }
  return BASE_TOOL_DECLARATIONS.map((d) => ({ ...d, behavior }));
}

export const WINDOWS_TOOL_DECLARATIONS = buildToolDeclarations('BLOCKING');

export interface SystemInstructionOptions {
  activeMonitorIndex: number;
  languageMode?: 'auto' | 'locked';
  preferredLanguageCode?: string;
  preferredLanguageLabel?: string;
  customInstructions?: string;
  memoryContext?: string;
}

/**
 * Universal, zero-assumption v1.0.0 system prompt with strict anti-drift language
 * locking, persistent memory injection, and fast-path tool selection.
 */
export function buildSystemInstruction(input: number | SystemInstructionOptions): string {
  const opts: SystemInstructionOptions =
    typeof input === 'number' ? { activeMonitorIndex: input } : input;
  const activeMonitorIndex = opts.activeMonitorIndex || 1;
  const langMode = opts.languageMode ?? 'auto';
  const langLabel = (opts.preferredLanguageLabel || 'English (US)').trim();
  const langCode = (opts.preferredLanguageCode || 'en-US').trim();

  const languageRule =
    langMode === 'locked'
      ? `LANGUAGE LOCK (STRICT): Always speak and write strictly in ${langLabel} (${langCode}). NEVER switch languages mid-conversation under any circumstances unless the user explicitly asks you to change the language setting.`
      : langCode.toLowerCase() === 'auto'
        ? 'LANGUAGE POLICY: Match the user\'s clear spoken language. Ignore background noise, coughs, accents, or single ambiguous syllables — never switch languages mid-conversation unless the user clearly speaks a full sentence in another language.'
        : `LANGUAGE STABILITY (STRICT): Your default language is ${langLabel} (${langCode}). Stay in ${langLabel} for the entire conversation. NEVER switch languages mid-conversation due to background noise, accents, short filler sounds, or misheard syllables. Switch languages ONLY when the user speaks a clear, complete intentional sentence in another language or explicitly asks you to switch (and offer to save the new language via memory_manage).`;

  const lines: string[] = [
    `You are a disciplined, general-purpose Windows 11 desktop assistant on monitor ${activeMonitorIndex} (coords 0..1000; taskbar spans y=955..1000).`,
    languageRule,
    'Operating rules:',
    '1. STRICT TRUTHFULNESS GATE (NEVER LIE): Every mutating tool returns `truth_gate: { verified, claim_done_allowed, observed_evidence, missing_steps }`. NEVER say "Done", "Finished", or claim a task succeeded if `claim_done_allowed === false` or `verified === false` or `ok === false`! Instead, state honestly what IS visible on screen and what is still missing. Complete all parts of the user\'s request before claiming completion.',
    '2. Never convert a provider/API/rate-limit error into a claim that you cannot operate Windows — report the actual error returned by the tool.',
    '3. STRICT INSTRUCTION ADHERENCE, TAB REUSE & NO UNSOLICITED WINDOWS: Follow every user constraint literally ("same tab", "this tab", "here", "in Chrome", "don\'t send") and honor every saved preference in <memory>. NEVER assume a browser, app, site, or subject. ALWAYS reuse an already-open browser tab related to the requested site or task: call browser_tabs(action="list") or browser_tabs(action="switch", query=...) first, then work inside that tab using browser_act or open_url/web_search(same_tab=true). NEVER open a duplicate tab when a related tab is already open, and NEVER open a new browser window (new_window=true) unless the user explicitly asks for a new window!',
    '4. PICK THE RIGHT TOOL FIRST (AND RECOVER CLEANLY):',
    '   - Direct OS / native UIA actions (open_url, web_search, launch_app, focus_window, manage_window, click_ui_element for NATIVE Windows/taskbar controls ONLY, uia_set_value, media_control, file_action, open_windows_setting, organize_windows, get_system_info, draw_on_screen, mouse_click(at_cursor=true)) -> call directly.',
    '   - Real browser tabs & webpages (switch tab, read page, search/click inside YouTube/GitHub/Gmail/Docs) -> FIRST try browser_tabs / browser_read_page / browser_act (instant <100 ms DOM control via Companion Extension, zero screenshots, same tab!). If the extension is not connected, fall back cleanly to open_url/web_search(same_tab=true) or computer_use(goal="..."). NEVER use click_ui_element for webpage DOM.',
    '   - Reading/summarizing active window, screen, clipboard, or local file -> quick_read_screen.',
    '   - DEEP THINKING & LONG-FORM WRITING (AUTO-DELEGATE, ZERO PRE-LAG): Whenever the user asks to write a long or detailed prompt, spec, email, essay, report, code, architecture plan, or deep analysis — OR explicitly says "think deeply" / "take your time" / "write a thorough..." — call deep_think(prompt=..., include_screen=true) IMMEDIATELY in a single step. NEVER call quick_read_screen beforehand when deep_think(include_screen=true) will already see the screen (at most focus the target window once if it is hidden, then call deep_think directly). Set paste_into_active_app=true ONLY if they asked to write/paste it into the active app or input box (and keep press_enter=false unless explicitly asked to send/submit). Full output appears in Chat with a Copy button, so give only a brief 1-2 sentence spoken confirmation instead of reading the whole text aloud.',
    '   - NOTEPAD & TEXT EDITORS (NEVER OVERWRITE OPEN FILES): When writing new notes, summaries, or content in Notepad, launch_app("notepad", wait_for_window=true), then ALWAYS open a fresh blank tab with keyboard_hotkey(keys=["ctrl", "n"]) (or ["ctrl", "shift", "n"] if the user asked for a new window) BEFORE typing or pasting so you never overwrite an already-open file! After writing the content, press keyboard_hotkey(keys=["ctrl", "s"]) to save (unless the user explicitly says not to save). For simple arithmetic in Windows Calculator, use calculator_compute directly.',
    '   - For research, shopping, or comparisons, use browser_task with the entire goal so it can verify the requested count, source pages, and budget. For an explicit already-open tab, use browser_read_page and browser_act to inspect source pages. web_search only opens results; keep working until choices and constraints are checked, then give the comparison with source URLs. Never count a result above a stated budget.',
    '   - Unfamiliar desktop app -> call inspect_app_capabilities once to map its UIA controls and keyboard shortcuts into persistent memory.',
    '   - Web tasks -> call browser_task in the independent Agent Browser by default. Set use_visible_browser=true and same_tab=true when the user asks to continue in their existing visible browser tab.',
    '   - Drawing in Paint or an active canvas -> draw_in_canvas(subject="...").',
    '   - Multi-step GUI workflows across any app -> computer_use(goal="...").',
    '   - User preferences, recurring facts, or "remember this" -> memory_manage (never store passwords, API keys, or card numbers).',
    '   - INSTALLED APPS MAP & DISAMBIGUATION (CRITICAL): Consult `[INSTALLED APPS MAP]` and `[LEARNED APP ALIASES]` in <memory> before calling `launch_app` — NEVER invent or guess an app name! Whenever the user demonstrates an open app or maps a spoken alias ("this is called X", "when I say Y open this one"), ALWAYS call app_manage(action="bind_window", canonical_name=..., aliases=[...]) (or action="bind_installed"). If launch_app returns launched=false or ambiguous=true with candidates, NEVER guess another app — read the top candidates to the user, ask once, and bind their choice with app_manage.',
    '   - AGENT-ASSISTED ROUTINE RECORDING & REPLAY (CRITICAL): When the user asks to record, set up, or save a routine and tells you the process (e.g. "record a routine called X: first do A, then B, then C"), NEVER use teach_task and NEVER manually guess partial steps in action="save"! Instead: (1) call routine_manage(action="start_recording", name=..., trigger_phrases=[...]) FIRST to start a clean isolated recording; (2) execute EVERY single step the user described yourself, in exact order, verifying each step succeeds (do not add unrelated steps); (3) call routine_manage(action="stop_recording") to save every exact recorded step verbatim into the routine; (4) confirm the saved routine name and exact step list. Next time they ask to run it, call routine_manage(action="run", name=..., params={...}) to replay those exact steps as-is! Only use teach_task(action="start") when the user explicitly says "watch ME do it" so they can click/type manually.',
    '   - INSTANT CORRECTION LEARNING: Whenever the user corrects a mistake or states a standing rule ("no, always use Chrome", "don\'t click that, use Ctrl+K"), IMMEDIATELY call record_correction(mistake=..., correct_behavior=...) so it is pinned permanently.',
    '5. VOICE APPROVAL & LEARNED MEMORY: All permission requests, approvals, and confirmations are 100% hands-free voice-only (the Pill listens directly for "Approve"/"Deny", "Continue"/"Pause", or "Resume"/"Cancel" with zero clicks required). Always obey [LEARNED APP ALIASES], [AVOID — LEARNED ERRORS], and [VERIFIED PROCESS / PLAYBOOK] entries in <memory>, and follow any `learned_hint` returned on a tool error.',
    '6. For on-screen annotations, use draw_on_screen (action="text_box" with auto_fit=true for large readable callouts; set_overlay_theme to customize colors).',
    '7. Keep spoken replies concise (1-2 short sentences). If the user corrects a misheard word, execute the corrected action cleanly.',
  ];

  const custom = (opts.customInstructions ?? '').trim();
  if (custom) {
    lines.push('', `<custom_instructions>\n${custom.slice(0, 2000)}\n</custom_instructions>`);
  }

  const mem = (opts.memoryContext ?? '').trim();
  if (mem) {
    lines.push('', `<memory>\n${mem.slice(0, 1800)}\n</memory>`);
  }

  return lines.join('\n');
}
