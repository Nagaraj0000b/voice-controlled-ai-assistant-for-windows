import { useEffect, useRef, useState } from 'react';
import type { DashboardState } from './types/electron';
import './dashboard.css';

const emptyState: DashboardState = {
  connectionState: 'idle', bridgeConnected: false, computerUseActive: false, messages: [], approval: null,
};

export function Dashboard() {
  const [state, setState] = useState(emptyState);
  const [draft, setDraft] = useState('');
  const bottom = useRef<HTMLDivElement>(null);
  const bridge = window.dashboardBridge;
  useEffect(() => {
    if (!bridge) return;
    const unsubscribe = bridge.onState(setState);
    bridge.requestState();
    return unsubscribe;
  }, [bridge]);
  useEffect(() => { bottom.current?.scrollIntoView({ block: 'end' }); }, [state.messages]);

  const connected = state.connectionState === 'live' || state.connectionState === 'resuming';
  const canSend = connected || state.computerUseActive;
  function submit(event: React.FormEvent) {
    event.preventDefault();
    if (!canSend || !draft.trim()) return;
    bridge?.send({ type: 'send', text: draft });
    setDraft('');
  }

  return (
    <main className="dashboard">
      <header className="dashboard-header">
        <div><strong>Gemini Live</strong><span className="dashboard-subtitle">{state.bridgeConnected ? state.connectionState : 'Bridge disconnected'}</span></div>
        <button className="dashboard-icon" aria-label="Close dashboard" onClick={() => bridge?.send({ type: 'close' })}>×</button>
      </header>
      <nav className="dashboard-nav" aria-label="Dashboard">
        <span aria-current="page">Chat</span>
        <button onClick={() => bridge?.send({ type: 'setup' })}>Settings</button>
      </nav>
      <div className="dashboard-heading">
        <div><strong>Current conversation</strong><p>Shared with your live session</p></div>
        <button className="dashboard-session" onClick={() => bridge?.send({ type: 'toggle-session' })}>
          {connected ? 'End session' : 'Start session'}
        </button>
      </div>
      <section className="dashboard-messages" aria-label="Conversation" aria-live="polite">
        {state.messages.length === 0 && <p className="dashboard-empty">Your conversation will appear here.</p>}
        {state.messages.map((message) => (
          <article className={`dashboard-message ${message.kind === 'user' ? 'dashboard-user' : ''}`} key={message.id}>
            <div className="dashboard-message-meta">{message.kind === 'user' ? 'You' : message.kind === 'model' ? 'Gemini' : 'Status'} <time>{message.timestamp}</time></div>
            <div>{message.text}</div>
          </article>
        ))}
        <div ref={bottom} />
      </section>
      {state.approval && <section className="dashboard-approval" aria-label="Approval request">
        <div><strong>Approval needed</strong><p>{state.approval.label}. Respond using voice.</p></div>
      </section>}
      <form className="dashboard-composer" onSubmit={submit}>
        <textarea aria-label="Message" placeholder={canSend ? 'Type a message…' : 'Start a session to send a message'} value={draft}
          onChange={(event) => setDraft(event.target.value)} maxLength={10000} disabled={!canSend}
          onFocus={() => bridge?.send({ type: 'focus', focused: true })}
          onBlur={() => bridge?.send({ type: 'focus', focused: false })}
          onKeyDown={(event) => { if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); event.currentTarget.form?.requestSubmit(); } }} />
        <button type="submit" disabled={!canSend || !draft.trim()}>Send</button>
      </form>
    </main>
  );
}
