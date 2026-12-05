import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { CircleCheck, CircleX, X } from 'lucide-react';
import { t } from './i18n/messages.js';
import { Button, IconButton } from './ui.jsx';

const duration = 6000;

export default function DownloadToast() {
  const [notice, setNotice] = useState(null);
  const [dialog, setDialog] = useState(null);
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const [revealError, setRevealError] = useState(null);
  const remaining = useRef(duration);
  const toastRef = useRef(null);
  const invoke = window.__TAURI__?.core?.invoke;

  useEffect(() => {
    const listen = window.__TAURI__?.event?.listen;
    if (!listen) return undefined;
    let active = true;
    let unlisten;
    listen('vitals://download-finished', ({ payload }) => {
      if (active) setNotice(payload);
    }, { target: { kind: 'Webview', label: 'main' } }).then((unsubscribe) => {
      if (active) unlisten = unsubscribe;
      else unsubscribe();
    }).catch(() => {}); // Older desktop shells may not grant this event permission.
    return () => { active = false; unlisten?.(); };
  }, []);

  useLayoutEffect(() => {
    if (!notice) return undefined;
    // Native modal dialogs sit above the app and make the rest of it inert.
    const findDialog = () => setDialog([...document.querySelectorAll('dialog[open]:not([data-closing])')].at(-1) ?? null);
    const observer = new MutationObserver(findDialog);
    observer.observe(document.body, { subtree: true, attributes: true, attributeFilter: ['open', 'data-closing'] });
    findDialog();
    return () => observer.disconnect();
  }, [notice]);

  useEffect(() => {
    setHovered(false);
  }, [dialog]);

  useEffect(() => {
    remaining.current = duration;
  }, [notice]);

  useLayoutEffect(() => {
    setFocused(Boolean(toastRef.current?.contains(document.activeElement)));
  }, [dialog, notice]);

  useEffect(() => {
    if (!notice || hovered || focused) return undefined;
    const started = performance.now();
    const timer = window.setTimeout(() => setNotice(null), remaining.current);
    return () => {
      window.clearTimeout(timer);
      remaining.current = Math.max(0, remaining.current - (performance.now() - started));
    };
  }, [notice, hovered, focused]);

  if (!notice) return null;
  const { file_name: fileName, id, path, success } = notice;
  const Icon = success ? CircleCheck : CircleX;
  const fileMarker = '\u0000';
  const message = success ? t('已保存到“下载”：{p1}', { p1: fileMarker }) : t('下载失败：{p1}', { p1: fileMarker });
  const [beforeName, afterName] = message.split(fileMarker);
  const toast = <div ref={toastRef} className="surface download-toast"
    onPointerEnter={() => setHovered(true)} onPointerLeave={() => setHovered(false)}
    onFocus={() => setFocused(true)} onBlur={(event) => {
      if (!event.currentTarget.contains(event.relatedTarget)) setFocused(false);
    }}>
    <div className={`download-toast-message${success ? '' : ' error'}`} role={success ? 'status' : 'alert'}>
      <Icon size={18} aria-hidden="true" />
      <span className="download-toast-label">{beforeName}<span title={fileName}>{fileName}</span>{afterName}</span>
    </div>
    <div className="download-toast-actions">
      {success && (id || path) && invoke && <Button className="quiet-button" onClick={async () => {
        setRevealError(null);
        try { await invoke('reveal_download', id ? { id } : { path }); }
        catch { setRevealError(notice); }
      }}>{t('在文件夹中显示')}</Button>}
      <IconButton label={t('关闭下载通知')} onClick={() => {
        setHovered(false);
        setFocused(false);
        setNotice(null);
      }}><X size={16} aria-hidden="true" /></IconButton>
    </div>
    {revealError === notice && <p className="feedback error" role="alert">{t('无法在“下载”中显示此文件。')}</p>}
  </div>;
  return dialog?.isConnected && dialog.open ? createPortal(toast, dialog) : toast;
}
