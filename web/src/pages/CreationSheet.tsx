import { useLayoutEffect, useRef, useSyncExternalStore, type ReactNode } from 'react';
import { ChevronLeft } from 'lucide-react';
import ui from './CreatePage.module.css';

const phoneQuery = '(max-width: 767.98px)';
function watchPhone(change: () => void) {
  const query = window.matchMedia(phoneQuery);
  query.addEventListener('change', change);
  return () => query.removeEventListener('change', change);
}

export function usePhoneLayout() {
  return useSyncExternalStore(watchPhone, () => window.matchMedia(phoneQuery).matches, () => false);
}

/** 原生对话框负责焦点范围、返回键和遮罩，输入时按可见视口避开软键盘。 */
export function CreationSheet({ title, onDone, onBack, editor, children }: {
  title: string;
  onDone: () => void;
  onBack?: () => void;
  editor?: boolean;
  children: ReactNode;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const node = dialog.current!;
    const viewport = window.visualViewport;
    function resize() {
      if (!viewport) return;
      node.style.setProperty('--view-height', viewport.height + 'px');
      node.style.setProperty('--view-top', viewport.offsetTop + 'px');
    }
    resize();
    node.showModal();
    if (editor) node.querySelector('textarea')?.focus();
    viewport?.addEventListener('resize', resize);
    viewport?.addEventListener('scroll', resize);
    return () => {
      viewport?.removeEventListener('resize', resize);
      viewport?.removeEventListener('scroll', resize);
      node.close();
    };
  }, [editor]);

  return (
    <dialog ref={dialog} className={ui.dialog} data-editor={editor || undefined} aria-label={title}
      onCancel={event => { event.preventDefault(); (onBack ?? onDone)(); }}
      onClick={event => { if (event.target === event.currentTarget) onDone(); }}>
      <section className={ui.sheet}>
        <header className={ui.sheetHeader}>
          {onBack && <button type="button" onClick={onBack} aria-label="返回生成参数"><ChevronLeft size={20} /></button>}
          <h2>{title}</h2>
          <button type="button" onClick={onDone}>完成</button>
        </header>
        <div className={ui.sheetContent} key={title}>{children}</div>
      </section>
    </dialog>
  );
}
