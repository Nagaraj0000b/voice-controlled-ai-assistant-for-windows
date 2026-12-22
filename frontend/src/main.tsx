import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import './index.css';
import { App } from './App';
import { PillWindow } from './PillWindow';

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    {window.pillBridge?.role === 'pill' ? <PillWindow /> : <App />}
  </StrictMode>
);
