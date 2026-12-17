import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import './styles.css';

const root = createRoot(document.getElementById('root')!);
const share = window.location.pathname.match(/^\/s\/([A-Za-z0-9_-]+)\/?$/);
if (share || window.location.pathname.startsWith('/s/')) {
  void import('./pages/PublicSharePage').then(({ PublicSharePage }) => {
    root.render(<PublicSharePage token={share?.[1] ?? 'invalid'} />);
  });
} else {
  void import('./App').then(({ default: App }) => {
    root.render(<StrictMode><App /></StrictMode>);
  });
}
