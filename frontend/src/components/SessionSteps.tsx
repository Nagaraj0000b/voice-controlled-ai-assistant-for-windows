import { useState, useSyncExternalStore } from 'react';
import { ChevronRight, Copy, FileText } from 'lucide-react';
import { copyTextWithFallback, sessionDebugLog } from '../lib/sessionDebugLog';
import { isStep, stepLabel } from '../lib/liveReport';

interface SessionStepsProps {
  selectedRun: string | null;
  onSelectRun: (runId: string | null) => void;
  onPreview: () => Promise<string>;
}

export function SessionSteps({ selectedRun, onSelectRun, onPreview }: SessionStepsProps) {
  useSyncExternalStore(sessionDebugLog.subscribeLive, sessionDebugLog.getLiveRevision);
  const session = sessionDebugLog.getLiveSession();
  const steps = (session?.events ?? []).filter(isStep);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [preview, setPreview] = useState<string | null>(null);
  const [notice, setNotice] = useState('');
  const requestsForRun = new Set(steps.filter(event => event.run_id === selectedRun).map(event => event.request_id).filter(Boolean));
  const visible = selectedRun ? steps.filter(event => event.run_id === selectedRun || (event.request_id && requestsForRun.has(event.request_id))) : steps;
  const errors = steps.filter(event => event.level === 'error' || event.level === 'warn').length;

  return <section className="dash-steps">
    <h2 className="dash-heading">Session steps</h2>
    <p className="dash-muted">{steps.length} events · {errors} warnings or errors</p>
    {session?.omitted ? <p role="status" className="dash-alert">Some records were omitted. The report will be marked partial.</p> : null}
    {selectedRun && <button type="button" className="dash-text-link" onClick={() => onSelectRun(null)}>Show all session steps</button>}
    {!visible.length && <p className="dash-muted py-6">No task steps recorded yet.</p>}
    <div className="mt-3">
      {visible.map((event, index) => {
        const key = (event.run_id || event.request_id || 'session') + ':' + index + ':' + event.ts_utc;
        const data = event.data;
        const failure = event.level === 'error' || event.level === 'warn';
        const timing = typeof data.duration_ms === 'number' ? `${Math.round(data.duration_ms)} ms`
          : typeof data.execution_ms === 'number' ? `${Math.round(data.execution_ms)} ms`
          : typeof data.elapsed_ms === 'number' ? `+${Math.round(data.elapsed_ms)} ms` : '';
        return <div key={key}>
          <button className="dash-step-row" type="button" aria-expanded={expanded === key} onClick={() => setExpanded(expanded === key ? null : key)}>
            <span className={failure ? 'dash-step-index warning' : 'dash-step-index'}>{index + 1}</span>
            <span className="min-w-0 flex-1"><strong>{stepLabel(event)}</strong><small>{String(data.effect || data.status || data.phase || event.event).replaceAll('_', ' ')}</small></span>
            <span className="dash-muted shrink-0">{timing}</span><ChevronRight size={15}/>
          </button>
          {expanded === key && <div className={'dash-step-detail ' + (failure ? 'warning' : '')}>
            <div className="dash-muted">{new Date(event.ts_utc).toLocaleTimeString()} · {event.level}</div>
            <p>{String(data.summary || data.intent || data.error || data.detail || 'No additional result was recorded.')}</p>
            <pre>{JSON.stringify(data, null, 2)}</pre>
            {event.run_id && <small>Run {event.run_id}</small>}
            <button type="button" className="dash-text-link" onClick={async () => setNotice(await copyTextWithFallback(JSON.stringify(event, null, 2)) ? 'Step copied' : 'Clipboard unavailable')}><Copy size={14}/> Copy step</button>
          </div>}
        </div>;
      })}
    </div>
    <button type="button" className="dash-text-link mt-3" onClick={async () => {
      if (preview !== null) { setPreview(null); return; }
      setNotice('Preparing report…');
      try { setPreview(await onPreview()); setNotice(''); } catch { setNotice('Report unavailable'); }
    }}><FileText size={15}/> {preview !== null ? 'Hide session log' : 'Preview session log'}</button>
    {notice && <p role="status" className="dash-muted">{notice}</p>}
    {preview !== null && <pre className="dash-report">{preview}</pre>}
  </section>;
}
