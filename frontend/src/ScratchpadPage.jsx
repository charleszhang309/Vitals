import { t } from './i18n/messages.js';
import { memo, Suspense, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { AnimatePresence, motion } from 'framer-motion';
import { Archive, ClipboardPaste, Copy, Download, Eye, File, FileText, Image, LoaderCircle, Paperclip, Pin, RotateCw, Search, Send, Sparkles, Trash2 } from 'lucide-react';
import { httpUrl, postJson, request, sendJson } from './api.js';
import { bytes, time } from './format.js';
import { useI18n } from './i18n/index.jsx';
import { documentType, PREVIEW_LIMIT } from './previewFormat.js';
import { filterScratchpadItems, scratchpadTitle } from './scratchpadSearch.js';
import { useFileDownload } from './saveFile.js';
import { Button, IconButton, Modal, Segmented } from './ui.jsx';
import AiConfirmation, { useAiConfirmations } from './AiConfirmation.jsx';
import { SectionBoundary } from './ErrorBoundary.jsx';
import { lazyWithRetry } from './lazyWithRetry.js';
import { reports, targetOs } from './controlDevice.js';
import { CardGlassPage } from './cardGlass.jsx';

const categories = [
  { value: 'all', get label() { return t('全部'); } },
  { value: 'pinned', get label() { return t('已固定'); } },
  { value: 'text', get label() { return t('文本'); } },
  { value: 'file', get label() { return t('文件'); } },
];
const SCRATCHPAD = '/api/scratchpad';
const DocumentPreview = lazyWithRetry(() => import('./DocumentPreview.jsx'), 'DocumentPreview');
const PREVIEW = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/avif', 'image/bmp', 'image/x-icon']);
const CLIPBOARD_EXTENSIONS = { 'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp', 'image/gif': 'gif' };
const clipboardImageExtension = /\.(png|jpe?g|gif|webp|hei[cf])$/i;
const windowsHeifHint = 'Windows 无法读取 HEIC 图片，请复制到 Mac';
const noDevices = [];
const clipboardErrors = {
  409: '无法写入目标电脑的剪贴板，请确认设备在线后重试。',
  413: '这项内容太大，无法复制到电脑。',
  415: '这种图片格式无法复制到电脑。',
};

function clipboardError(detail, status, fallback) {
  return typeof detail === 'string' && /\p{Script=Han}/u.test(detail) ? t(detail)
    : clipboardErrors[status] ? t(clipboardErrors[status]) : fallback;
}

function isHeifItem({ kind, image_type, mime_type, filename }) {
  const mime = (image_type ?? mime_type)?.split(';', 1)[0].trim().toLowerCase();
  if (image_type) return kind === 'file' && /^image\/hei[cf]$/.test(mime);
  return kind === 'file' && (/^image\/hei[cf](?:-sequence)?$/.test(mime) || /\.hei[cf]$/i.test(filename ?? ''));
}

function canCopyImage({ image_type, mime_type, filename }) {
  if (image_type) return true;
  const mime = mime_type?.split(';', 1)[0].trim().toLowerCase();
  if (!mime || mime === 'application/octet-stream' || mime === 'binary/octet-stream') {
    return clipboardImageExtension.test(filename ?? '');
  }
  return mime.startsWith('image/');
}

function fileUrl(id, download = false) {
  return httpUrl(`${SCRATCHPAD}/files/${id}${download ? '?download=true' : ''}`).href;
}

function DownloadFeedback({ action, filename }) {
  const { t } = useI18n();
  return <>
    {action.failed && <p className="feedback error" role="alert">{t('下载失败：{p1}', { p1: filename })}</p>}
    {action.save && <>
      <Button className="quiet-button" aria-label={t('保存 {p1}', { p1: filename })} onClick={action.save}>{t('保存')}</Button>
      <Button className="quiet-button" onClick={action.dismiss}>{t('取消')}</Button>
    </>}
    {action.fallback && <a className="button quiet-button" href={action.fallback} download={filename}
      target="_blank" rel="noopener noreferrer" aria-label={t('下载 {p1}', { p1: filename })}>{t('下载文件')}</a>}
  </>;
}

function ScratchDownloadButton({ item, label, onOpen }) {
  const { t } = useI18n();
  const url = fileUrl(item.id, true);
  const action = useFileDownload(url, item);
  if (action.mode === 'anchor') {
    return <IconButton label={label} onClick={onOpen} href={url} download={item.filename}><Download size={18} /></IconButton>;
  }
  return <>
    <IconButton label={action.preparing ? t('正在准备文件…') : label}
      disabled={action.preparing} aria-busy={action.preparing || undefined}
      onClick={() => { onOpen?.(); action.start(); }}>
      {action.preparing ? <LoaderCircle size={18} className="animate-spin motion-reduce:animate-none" /> : <Download size={18} />}
    </IconButton>
    <DownloadFeedback action={action} filename={item.filename} />
  </>;
}

function ScratchDocumentPreview({ item, onClose }) {
  const { t } = useI18n();
  const url = fileUrl(item.id, true);
  const action = useFileDownload(url, item);
  const [link, setLink] = useState(null);
  useLayoutEffect(() => {
    if (!link || !action.preparing) return;
    link.setAttribute('aria-busy', 'true');
    link.setAttribute('aria-disabled', 'true');
    return () => {
      link.removeAttribute('aria-busy');
      link.removeAttribute('aria-disabled');
    };
  }, [link, action.preparing]);

  const preview = <DocumentPreview item={item} inline={httpUrl(`${SCRATCHPAD}/files/${item.id}?preview=true`).href}
    download={url} onClose={onClose} />;
  if (action.mode === 'anchor') return preview;

  // Keep the preview's attachment URL for its reader and intercept only the download control.
  return <div onClickCapture={(event) => {
    const target = event.target.closest('a[download]:not([target])');
    if (target?.href !== url) return;
    event.preventDefault();
    setLink(target);
    action.start();
  }}>
    {preview}
    {link?.parentElement && createPortal(<>
      {action.preparing && <span className="muted me-2 self-center" role="status">{t('正在准备文件…')}</span>}
      <DownloadFeedback action={action} filename={item.filename} />
    </>, link.parentElement)}
  </div>;
}

function sortRecent(items) {
  return [...items].sort((a, b) => Number(b.pinned) - Number(a.pinned) || Date.parse(b.created_at) - Date.parse(a.created_at) || b.id - a.id);
}

function mergeItems(previous, incoming) {
  if (!previous) return incoming;
  const byId = new Map(previous.map((item) => [item.id, item]));
  // Older hosts have no updated_at. Compare the visible fields so metadata and restored text stay fresh.
  const merged = incoming.map((item) => {
    const old = byId.get(item.id);
    return old && old.updated_at === item.updated_at && old.pinned === item.pinned &&
      old.created_at === item.created_at && old.kind === item.kind && old.text === item.text &&
      old.filename === item.filename && old.size_bytes === item.size_bytes && old.mime_type === item.mime_type &&
      old.image_type === item.image_type && JSON.stringify(old.incoming) === JSON.stringify(item.incoming) &&
      JSON.stringify(old.sent) === JSON.stringify(item.sent)
      ? old : item;
  });
  return previous.length === merged.length && merged.every((item, i) => item === previous[i]) ? previous : merged;
}

function TextCard({ text, tools, onOpen, incoming }) {
  const [expanded, setExpanded] = useState(false);
  const [selecting, setSelecting] = useState(false);
  const [copyStatus, setCopyStatus] = useState('');
  const field = useRef(null);
  const { preview, truncated, rows } = useMemo(() => {
    const points = Array.from(text.slice(0, 400));
    const lines = points.slice(0, 175).join('').split('\n');
    const truncated = points.length > 175 || lines.length > 4;
    return {
      preview: lines.slice(0, 4).join('\n') + (truncated ? '…' : ''),
      truncated, rows: Math.max(4, text.split('\n', 10).length),
    };
  }, [text]);

  useLayoutEffect(() => {
    if (!selecting || !field.current) return;
    field.current.focus();
    field.current.select();
    setSelecting(false);
  }, [expanded, selecting]);

  async function copy() {
    onOpen();
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        setCopyStatus(t('已复制'));
        return;
      } catch {
        // 普通 HTTP 或浏览器拒绝写剪贴板时，交给系统复制操作。
      }
    }
    setExpanded(true);
    setSelecting(true);
    setCopyStatus(t('已选中文字，请使用系统菜单或 Ctrl+C / ⌘C 复制。'));
  }

  return (
    <>
      <div className="scratch-card-content">
        {expanded ? <textarea className="text-expand" rows={rows} readOnly ref={field}
          aria-label={t('中转站文本内容')} value={text} /> : <p className="text-excerpt">{preview}</p>}
        {(expanded || truncated || incoming) && <Button className="quiet-button" onClick={() => { if (!expanded) onOpen(); setExpanded(!expanded); }} aria-expanded={expanded}>{expanded ? t('收起') : t('展开')}</Button>}
        {copyStatus && <p className="feedback" role="status">{copyStatus}</p>}
      </div>
      <div className="card-tools">
        <IconButton label={t('复制文本')} onClick={copy}><Copy size={18} /></IconButton>
        {tools}
      </div>
    </>
  );
}

const ItemCard = memo(function ItemCard({ item, title, openImage, openDocument, remove, pin, busy, aiEnabled, clipboard, clipboardBusy, delivery, ref }) {
  const { t } = useI18n();
  const text = item.kind === 'text';
  const document = !text && Boolean(documentType(item.filename));
  const image = !text && !document && PREVIEW.has(item.mime_type);
  const oversized = item.size_bytes > PREVIEW_LIMIT;
  const picture = image && !oversized;
  const Icon = text ? FileText : picture ? Image : File;
  const [aiResult, setAiResult] = useState('');
  const [aiError, setAiError] = useState('');
  const [aiBusy, setAiBusy] = useState(false);
  const [aiOpen, setAiOpen] = useState(false);

  async function analyze() {
    if (aiResult) { setAiOpen((open) => !open); return; }
    setAiBusy(true);
    setAiError('');
    setAiOpen(true);
    try {
      const reply = await postJson('/api/ai/analyze', { id: item.id });
      setAiResult(reply.result);
    } catch (error) {
      setAiError(error.message);
    } finally {
      setAiBusy(false);
    }
  }

  const incoming = delivery.self ? item.incoming ?? [] : [];
  const opened = () => { if (incoming.length) delivery.open(item.id, incoming); };
  const tools = <>
    <IconButton label={t('发送到设备…')} onClick={() => delivery.choose(item)}><Send size={17} /></IconButton>
    {text && aiEnabled && <Button className="quiet-button ai-button" title={t('将此卡片文本发送给已配置的 AI')}
      disabled={aiBusy} onClick={analyze} aria-expanded={aiOpen}><Sparkles size={15} />{aiBusy ? t('正在整理…') : t('AI 整理')}</Button>}
    {clipboard && (text || isHeifItem(item) || canCopyImage(item)) && <IconButton label={t('复制到电脑')}
      aria-haspopup="dialog" disabled={clipboardBusy} onClick={() => clipboard(item)}><ClipboardPaste size={18} /></IconButton>}
    <IconButton label={item.pinned ? t('取消固定') : t('固定卡片')} aria-pressed={item.pinned} className={item.pinned ? 'pinned-button' : ''}
      disabled={busy} onClick={() => pin(item)}><Pin size={18} /></IconButton>
    {document && item.size_bytes <= PREVIEW_LIMIT && <IconButton label={t('预览 {p1}', { p1: item.filename })} aria-haspopup="dialog"
      onClick={() => { opened(); openDocument(item); }}><Eye size={18} /></IconButton>}
    {!text && <ScratchDownloadButton item={item} label={t('下载 {p1}', { p1: item.filename })} onOpen={opened} />}
    <IconButton label={text ? t('删除文本') : t('删除 {p1}', { p1: item.filename })} className="delete-button" disabled={busy} onClick={() => remove(item.id)}><Trash2 size={18} /></IconButton>
  </>;

  return (
    <motion.li ref={ref} className="surface scratch-card" data-incoming={Boolean(incoming.length) || undefined}
      initial={{ opacity: 0, scale: 0.92 }}
      animate={{ opacity: 1, scale: 1 }}
      exit={{ opacity: 0, scale: 0.88, transition: { duration: 0.16, ease: [0.32, 0, 0.67, 0] } }}
      transition={{ duration: 0.2 }}>
      <div className="scratch-card-header">
        <span className={`scratch-type ${picture ? 'picture-type' : ''}`}><Icon size={20} aria-hidden="true" /></span>
        <div className="scratch-card-title"><h2 title={title}>{title}</h2><time dateTime={item.created_at} className="muted numeric">{time(item.created_at, true)}</time></div>
        {item.pinned && <span className="pin-mark"><Pin size={14} aria-hidden="true" />{t('已固定')}</span>}
      </div>
      {incoming.map((row) => <strong className="scratch-origin" key={row.id}>{t('来自 {device}', { device: delivery.name(row.sender) })}</strong>)}
      {delivery.self && item.sent?.map((row) => <div className="settings-row" key={row.id}><span>{delivery.name(row.target)} · {
        row.expired ? t('已过期') : row.opened_at ? t('已打开 {time}', { time: time(row.opened_at, true) }) :
          row.delivered_at ? t('已送达') : t('已发送')}</span>
        {!row.expired && !row.opened_at && <Button onClick={() => delivery.cancel(row.id)}>{t('取消投递')}</Button>}</div>)}
      {text ? <TextCard text={item.text ?? ''} tools={tools} incoming={incoming.length > 0} onOpen={opened} /> : <>
        <div className="scratch-card-content">{picture ? (
          <>
            <motion.button type="button" className="thumbnail" aria-label={t('预览 {p1}', { p1: item.filename })} onClick={() => { opened(); openImage(item); }} whileTap={{ scale: 0.97 }}>
              <img src={fileUrl(item.id)} alt={item.filename} loading="lazy" />
            </motion.button>
            <p className="file-meta muted">{bytes(item.size_bytes)} · {item.mime_type}</p>
          </>
        ) : <>
          <p className="file-meta muted">{bytes(item.size_bytes)} · {item.mime_type}</p>
          {(document || image) && oversized && <p className="file-meta muted">{t('超过 15 MB，请下载查看。')}</p>}
        </>}</div>
        <div className="card-tools">{tools}</div>
      </>}
      <AnimatePresence initial={false}>
        {aiOpen && aiEnabled && <motion.div className="ai-expand" initial={{ height: 0, opacity: 0 }} animate={{ height: 'auto', opacity: 1 }}
          exit={{ height: 0, opacity: 0 }} transition={{ duration: 0.2 }}>
          <div className="ai-output">{aiError ? <p role="alert" className="error">{aiError}</p> : <p>{aiResult || t('正在整理这条文本…')}</p>}</div>
        </motion.div>}
      </AnimatePresence>
    </motion.li>
  );
});

export default memo(function ScratchpadPage({ draft, onDraftChange, sending = false, onSendingChange,
  aiEnabled = false, directHost = false, hub, devices = noDevices, refreshClipboardDevices, onClipboardPendingChange }) {
  const { t } = useI18n();
  const [items, setItems] = useState(null);
  const [category, setCategory] = useState('all');
  const [query, setQuery] = useState('');
  const [localText, setLocalText] = useState('');
  const text = onDraftChange ? draft : localText;
  const setText = onDraftChange ?? setLocalText;
  const [activeImage, setActiveImage] = useState(null);
  const [activeDocument, setActiveDocument] = useState(null);
  const [notice, setNotice] = useState(null);
  const [clipboardItem, setClipboardItem] = useState(null);
  const [clipboardToast, setClipboardToast] = useState(null);
  const [clipboardPending, setClipboardPending] = useState(null);
  const [clipboardBusy, setClipboardBusy] = useState(false);
  const clipboardRequest = useRef(null);
  const offlineHint = useId();
  const heifHint = useId();
  const pairedMacs = devices.filter((device) => targetOs(device) === 'macos');
  const hubCanCopy = reports(hub, 'clipboard');
  const windowsHub = targetOs(hub) === 'windows';
  const hubHeifDisabled = windowsHub && clipboardItem && isHeifItem(clipboardItem);
  const clipboardTargets = pairedMacs.filter((device) => !device.online || reports(device, 'clipboard'));
  if (hubCanCopy || hubHeifDisabled) clipboardTargets.unshift(hub);
  const hasOfflineMac = pairedMacs.some((device) => !device.online);
  const clipboardStatus = devices.find((device) => device.device_id === clipboardPending?.target)
    ?.commands?.find((command) => command.id === clipboardPending?.commandId);
  const [clearDialog, setClearDialog] = useState(null);
  const [loadingClearPreview, setLoadingClearPreview] = useState(false);
  const [busy, setBusy] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [reload, setReload] = useState(0);
  const [nativeId, setNativeId] = useState(null);
  const [identifiedId, setIdentifiedId] = useState(null);
  const [sendItem, setSendItem] = useState(null);
  const [recipient, setRecipient] = useState(null);
  const [deliveryBusy, setDeliveryBusy] = useState(false);
  const [deliveryError, setDeliveryError] = useState('');
  const openedReceipts = useRef(new Set());
  useEffect(() => {
    const invoke = window.__TAURI__?.core?.invoke;
    if (!invoke) return;
    let active = true;
    invoke('get_desktop_mode').then((mode) => {
      if (active && mode?.mode === 'remote') setNativeId(mode.device_id);
    }).catch(() => {});
    return () => { active = false; };
  }, []);
  // directHost already includes the hub's direct-loopback check from /api/system/info.
  const claimed = nativeId ?? (directHost ? 'hub' : null);
  const self = claimed === 'hub' && directHost ? 'hub' : identifiedId === claimed ? identifiedId : null;
  const deliveryHeaders = useMemo(() => claimed ? { 'X-Vitals-Device-Id': claimed } : undefined, [claimed]);
  const rejectSession = useCallback(() => {
    if (!nativeId) return;
    setIdentifiedId(null);
    window.dispatchEvent(new Event('vitals-receipt-rejected'));
  }, [nativeId]);
  const [recipients, setRecipients] = useState(null);
  useEffect(() => {
    if (!sendItem) return;
    const controller = new AbortController();
    request(`${SCRATCHPAD}/recipients`, { signal: controller.signal })
      .then((rows) => {
        if (!controller.signal.aborted && Array.isArray(rows) && rows.every((row) => row?.device_id && row.name)) {
          setRecipients(rows);
        }
      })
      .catch((error) => { if (!controller.signal.aborted) setDeliveryError(error.message); });
    return () => controller.abort();
  }, [sendItem]);
  const targets = useMemo(() => [hub, ...(recipients ?? [])].filter(Boolean), [hub, recipients]);
  // Telemetry snapshots change much more often than device names.
  const labels = JSON.stringify([...targets, ...devices].map(({ device_id, name }) => [device_id, name]));
  const names = useMemo(() => new Map(JSON.parse(labels)), [labels]);
  const deliveryName = useCallback((id) => id ? names.get(id) ?? id : t('网页客户端'), [names, t]);
  const delivery = useMemo(() => ({
    self, name: deliveryName,
    choose(item) { setRecipients(null); setSendItem(item); setRecipient(null); setDeliveryError(''); },
    async open(itemId, rows) {
      const ids = rows.map((r) => r.id).filter((id) => !openedReceipts.current.has(id));
      if (!ids.length) return;
      ids.forEach((id) => openedReceipts.current.add(id));
      try {
        await request(`${SCRATCHPAD}/${itemId}/deliveries/open`, { method: 'POST', headers: { ...deliveryHeaders, 'Content-Type': 'application/json' }, body: JSON.stringify({ ids }) });
        setReload((n) => n + 1);
      } catch (error) {
        ids.forEach((id) => openedReceipts.current.delete(id));
        if (error.status === 403 && nativeId) rejectSession();
        else setNotice({ error: true, text: error.message });
      }
    },
    async cancel(id) {
      try {
        await request(`${SCRATCHPAD}/deliveries/${id}`, { method: 'DELETE', headers: deliveryHeaders });
        setReload((n) => n + 1);
      } catch (error) {
        if (error.status === 403 && nativeId) rejectSession();
        else setNotice({ error: true, text: error.message });
      }
    },
  }), [self, deliveryName, deliveryHeaders, nativeId, rejectSession]);
  async function deliver() {
    if (!recipient || deliveryBusy) return;
    setDeliveryBusy(true);
    try {
      await request(`${SCRATCHPAD}/${sendItem.id}/deliveries`, { method: 'POST',
        headers: { ...(self && deliveryHeaders), 'Content-Type': 'application/json' }, body: JSON.stringify({ target: recipient }) });
      setReload((n) => n + 1);
      setSendItem(null);
    } catch (error) {
      if (error.status === 403 && nativeId) rejectSession();
      setDeliveryError(error.message);
    }
    finally { setDeliveryBusy(false); }
  }
  const [commands, setCommands] = useState([]);
  const confirmations = useAiConfirmations();
  const input = useRef(null);
  const dragDepth = useRef(0);
  const changing = useRef(false);
  const revision = useRef(0);

  useEffect(() => () => clipboardRequest.current?.abort(), []);

  const openClipboardPicker = useCallback((item) => {
    refreshClipboardDevices?.();
    setClipboardItem(item);
  }, [refreshClipboardDevices]);

  useEffect(() => {
    if (!clipboardPending || !onClipboardPendingChange) return undefined;
    onClipboardPendingChange(true);
    return () => onClipboardPendingChange(false);
  }, [clipboardPending, onClipboardPendingChange]);

  useEffect(() => {
    if (!clipboardToast || clipboardPending) return undefined;
    const timer = setTimeout(() => setClipboardToast(null), 6000);
    return () => clearTimeout(timer);
  }, [clipboardToast, clipboardPending]);

  useEffect(() => {
    if (!clipboardPending) return undefined;
    const { name, deadline } = clipboardPending;
    function finish(text, error = false) {
      setClipboardPending(null);
      setClipboardBusy(false);
      setClipboardToast({ text, error });
    }
    const unconfirmed = () => finish(t('未能确认 {p1} 的剪贴板写入结果。', { p1: name }));
    if (clipboardStatus?.status === 'succeeded') finish(t('已复制到 {p1}', { p1: name }));
    else if (clipboardStatus?.status === 'failed') finish(clipboardError(clipboardStatus.message, 409), true);
    else if (clipboardStatus?.status === 'expired') unconfirmed();
    else {
      const timer = setTimeout(unconfirmed, Math.max(0, deadline - Date.now()));
      return () => clearTimeout(timer);
    }
    return undefined;
  }, [clipboardPending, clipboardStatus, t]);

  async function copyToComputer(device) {
    if (clipboardBusy || clipboardRequest.current || !clipboardItem) return;
    const controller = new AbortController();
    clipboardRequest.current = controller;
    setClipboardBusy(true);
    setClipboardItem(null);
    setClipboardToast(null);
    let pending = false;
    try {
      const result = await sendJson('POST', `${SCRATCHPAD}/${clipboardItem.id}/clipboard`,
        { target: device.device_id }, { signal: controller.signal });
      if (controller.signal.aborted) return;
      pending = result.status === 'pending' && Boolean(result.command_id);
      if (pending) setClipboardPending({
        target: device.device_id, name: device.name, commandId: result.command_id, deadline: Date.now() + 15_000,
      });
      setClipboardToast({ text: t(pending ? '已发送到 {p1}' : '已复制到 {p1}', { p1: device.name }) });
    } catch (error) {
      if (!controller.signal.aborted) setClipboardToast({ error: true, text: clipboardError(error.detail, error.status, error.message) });
    } finally {
      clipboardRequest.current = null;
      if (!pending && !controller.signal.aborted) setClipboardBusy(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    let reading = false;
    let queued = false;
    async function refresh(reportError = false, initial = false) {
      // Background tabs skip refreshes, but the first load always runs so a tab opened
      // in the background doesn't sit on "Loading…" until it becomes visible.
      if (changing.current || (document.hidden && !initial)) return;
      if (reading) { queued = true; return; }
      reading = true;
      const sequence = revision.current;
      try {
        const all = await request(SCRATCHPAD, { signal: controller.signal, headers: deliveryHeaders }, (response) => {
          const id = response.headers.get('X-Vitals-Device-Id');
          if (!controller.signal.aborted && sequence === revision.current) {
            if (nativeId && id !== nativeId) rejectSession();
            else setIdentifiedId(id);
          }
          return response.json();
        });
        if (!controller.signal.aborted && sequence === revision.current) setItems((previous) => mergeItems(previous, all));
      } catch (error) {
        if (reportError && !controller.signal.aborted && sequence === revision.current) setNotice({ error: true, text: error.message });
      } finally {
        reading = false;
        if (queued && !controller.signal.aborted) {
          queued = false;
          void refresh();
        }
      }
    }
    refresh(true, true);
    const refreshOnFocus = () => { refresh(); };
    const timer = window.setInterval(refreshOnFocus, 10_000);
    window.addEventListener('vitals-scratchpad-change', refreshOnFocus);
    window.addEventListener('focus', refreshOnFocus);
    document.addEventListener('visibilitychange', refreshOnFocus);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      window.removeEventListener('vitals-scratchpad-change', refreshOnFocus);
      window.removeEventListener('focus', refreshOnFocus);
      document.removeEventListener('visibilitychange', refreshOnFocus);
    };
  }, [reload, deliveryHeaders, nativeId, rejectSession]);

  useEffect(() => {
    if (!notice?.transient) return undefined;
    const timer = window.setTimeout(() => setNotice((current) => current === notice ? null : current), 6000);
    return () => window.clearTimeout(timer);
  }, [notice]);

  const change = useCallback(async (action, pendingText, onError) => {
    if (changing.current) return;
    changing.current = true;
    revision.current += 1;
    setBusy(true);
    setNotice(pendingText ? { text: pendingText } : null);
    try {
      setNotice(await action() ?? null);
    } catch (error) {
      if (onError) onError(error);
      else setNotice({ error: true, text: error.message });
    } finally {
      changing.current = false;
      setBusy(false);
      setReload((value) => value + 1);
    }
  }, []);

  async function previewClear() {
    setLoadingClearPreview(true);
    try {
      const preview = await request(`${SCRATCHPAD}/clear/preview`);
      if (!preview.generation || !Array.isArray(preview.ids) || preview.ids.length !== preview.count) throw new Error(t('请更新主机后再清理中转站。'));
      setClearDialog({ preview });
    } catch (error) {
      setClearDialog({ error: error.message });
    } finally {
      setLoadingClearPreview(false);
    }
  }

  function clearUnpinned() {
    setClearDialog((current) => ({ ...current, error: null }));
    change(async () => {
      const { deleted } = await request(`${SCRATCHPAD}/clear`, { method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Scratchpad-Generation': clearDialog.preview.generation }, body: JSON.stringify(clearDialog.preview.ids) });
      setClearDialog(null);
      return { text: t('已清理 {p1} 张卡片', { p1: deleted }), transient: true };
    }, null, (error) => setClearDialog((current) => ({
      preview: error.status === 409 && error.detail === '中转站已重新载入，请重新预览清理内容。' ? null : current.preview,
      error: error.message,
    })));
  }

  function saveText(event) {
    event.preventDefault();
    if (!text.trim() || sending || changing.current) return;
    const command = aiEnabled ? text.trim().match(/^\/(?:ai|cmd)\s+([\s\S]+)$/i) : null;
    const instruction = command?.[1].trim();
    onSendingChange?.(true);
    change(async () => {
      if (command) {
        const result = await postJson('/api/ai/command', { command: instruction });
        setCommands((previous) => [{ ...result, command: instruction, id: Date.now() }, ...previous]);
      } else {
        const item = await postJson(`${SCRATCHPAD}/text`, { text });
        setItems((previous) => sortRecent([item, ...(previous ?? [])]));
      }
      setText((previous) => previous === text ? '' : previous);
    }, command ? t('正在执行快捷控制…') : t('正在保存文字…')).finally(() => onSendingChange?.(false));
  }

  function uploadFiles(files, clipboard = false) {
    if (!files.length) return;
    change(async () => {
      const failures = [];
      for (const [index, file] of files.entries()) {
        const form = new FormData();
        const ext = CLIPBOARD_EXTENSIONS[file.type] ?? (file.type.slice(6).replace(/[^a-z0-9]/gi, '') || 'img');
        const filename = clipboard ? t('截图-{p1}-{p2}.{p3}', { p1: new Date().toISOString().replace(/[:.]/g, '-'), p2: index + 1, p3: ext }) : file.name;
        form.append('file', file, filename);
        try {
          const item = await request(`${SCRATCHPAD}/file`, { method: 'POST', body: form });
          setItems((previous) => sortRecent([item, ...(previous ?? [])]));
        } catch (error) {
          failures.push(t('{p1}：{p2}', { p1: filename, p2: error.message }));
        }
      }
      if (failures.length) throw new Error(failures.join('\n'));
    }, t('正在上传 {p1} 个文件…', { p1: files.length }));
  }

  function paste(event) {
    const clip = event.clipboardData;
    if (!clip) return;
    const files = Array.from(clip.files).filter((file) => file.type.startsWith('image/'));
    const images = files.length ? files : Array.from(clip.items ?? []).filter((item) => item.kind === 'file' && item.type.startsWith('image/'))
      .map((item) => item.getAsFile()).filter(Boolean);
    if (images.length) {
      event.preventDefault();
      uploadFiles(images, true);
    }
  }

  function drop(event) {
    if (!Array.from(event.dataTransfer.types).includes('Files')) return;
    event.preventDefault();
    dragDepth.current = 0;
    setDragging(false);
    uploadFiles(Array.from(event.dataTransfer.files));
  }

  const remove = useCallback((id) => {
    change(async () => {
      await request(`${SCRATCHPAD}/${id}`, { method: 'DELETE' });
      setItems((previous) => previous?.filter((item) => item.id !== id));
      setActiveImage((previous) => previous?.id === id ? null : previous);
    }, t('正在删除…'));
  }, [change, t]);

  const pin = useCallback((item) => {
    change(async () => {
      const updated = await sendJson('PATCH', `${SCRATCHPAD}/${item.id}/pin`, { pinned: !item.pinned });
      setItems((previous) => sortRecent((previous ?? []).map((record) => record.id === item.id ? updated : record)));
    }, item.pinned ? t('正在取消固定…') : t('正在固定…'));
  }, [change, t]);

  const textTitle = t('文本');
  const visibleItems = useMemo(() => filterScratchpadItems(items ?? [], query, textTitle, category), [items, query, textTitle, category]);
  const clearPreview = clearDialog?.preview;
  const closeClear = () => { if (!changing.current) setClearDialog(null); };

  return (
    <CardGlassPage>
      <h1 className="sr-only">{t('中转站')}</h1>
      <div className="workspace-heading">
        <span className="workspace-title">{t('中转站')}</span>
        <div className="page-actions">
          <Button className="quiet-button" aria-haspopup="dialog" onClick={previewClear}
            disabled={busy || loadingClearPreview || !items?.some((item) => !item.pinned)}>
            <Trash2 size={16} aria-hidden="true" />{t('清理')}
          </Button>
        </div>
      </div>
      <form onSubmit={saveText} className={`surface composer${dragging ? ' drop-active' : ''}`}
        onDragEnter={(event) => {
          if (!Array.from(event.dataTransfer.types).includes('Files')) return;
          event.preventDefault();
          dragDepth.current += 1;
          setDragging(true);
        }}
        onDragOver={(event) => {
          if (!Array.from(event.dataTransfer.types).includes('Files')) return;
          event.preventDefault();
          event.dataTransfer.dropEffect = busy ? 'none' : 'copy';
        }}
        onDragLeave={() => {
          dragDepth.current = Math.max(0, dragDepth.current - 1);
          if (!dragDepth.current) setDragging(false);
        }} onDrop={drop}>
        <textarea aria-label={t('中转文字')} placeholder={aiEnabled ? t('输入文字，或用 /ai 或 /cmd 执行快捷控制…') : t('在此输入要中转的文字…')} rows={5} maxLength={20000} value={text}
          onChange={(event) => setText(event.target.value)} onPaste={paste} />
        <p className="composer-hint muted"><Paperclip size={16} aria-hidden="true" />{dragging ? t('松开以上传文件') : t('拖入文件或粘贴截图（Ctrl+V）')}</p>
        <div className="composer-actions flex items-center justify-between gap-3">
          <input ref={input} type="file" multiple hidden onChange={(event) => {
            const files = Array.from(event.target.files);
            event.target.value = '';
            uploadFiles(files);
          }} />
          <Button disabled={busy} onClick={() => input.current.click()}><Paperclip size={17} />{t('上传文件')}</Button>
          <Button className="primary-button" disabled={busy || sending || !text.trim()} type="submit">{aiEnabled && /^\/(?:ai|cmd)\s+\S/i.test(text.trim()) ? t('执行指令') : t('保存文字')}</Button>
        </div>
        {notice && <p className={`feedback${notice.error ? ' error' : ''}`} role={notice.error ? 'alert' : 'status'}>{notice.text}</p>}
      </form>
      {commands.length > 0 && <ul className="command-results" aria-label={t('快捷控制结果')}>{commands.map((result) => <li key={result.id} className="surface panel">
        <strong>{t(result.message)}</strong><p className="muted">{t(result.command)}{result.scheduled_at && ` · ${time(result.scheduled_at, true)}`}</p>
        {result.confirmation && <AiConfirmation confirmation={result.confirmation}
          state={confirmations.states[result.confirmation.id]} onResolve={confirmations.resolve} />}
      </li>)}</ul>}
      {items === null ? <div className="surface empty-scratch">
        {notice?.error ? <Button onClick={() => { setNotice(null); setReload((value) => value + 1); }}><RotateCw size={16} />{t('重试读取')}</Button> : <p>{t('正在读取中转站…')}</p>}
      </div> : (
        <>
          <div className="scratch-filters">
            <div className="page-actions">
              <Segmented id="scratch-category" label={t('筛选中转记录')} options={categories} value={category} onChange={setCategory} />
            </div>
            <div className="widget-form scratch-query">
              <Search size={16} aria-hidden="true" />
              <input className="scratch-search" type="search" aria-label={t('搜索中转记录')} placeholder={t('搜索标题、文本或文件名')}
                value={query} onChange={(event) => setQuery(event.target.value)} />
            </div>
          </div>
          {visibleItems.length === 0 && <div className="surface empty-scratch" role="status"><Archive size={28} aria-hidden="true" />
            <p>{items.length || query.trim() ? t('没有匹配的中转记录') : t('中转站暂无内容')}</p>
            {(query.trim() || category !== 'all') && <Button className="quiet-button" onClick={() => {
              setQuery('');
              setCategory('all');
            }}>{t('清除筛选')}</Button>}</div>}
          <ul className="scratch-grid" aria-label={t('中转记录')}><AnimatePresence initial={false} mode="popLayout">
            {visibleItems.map((item) => <ItemCard key={item.id} item={item} delivery={delivery} title={scratchpadTitle(item, textTitle)}
              clipboard={hubCanCopy || pairedMacs.length || (windowsHub && isHeifItem(item)) ? openClipboardPicker : null}
              clipboardBusy={clipboardBusy}
              openImage={setActiveImage} openDocument={setActiveDocument} remove={remove} pin={pin} busy={busy} aiEnabled={aiEnabled} />)}
          </AnimatePresence></ul>
        </>
      )}
      {clipboardToast && <div className={`surface feedback scratch-clipboard-toast${clipboardToast.error ? ' error' : ''}`}
        role={clipboardToast.error ? 'alert' : 'status'}>{clipboardToast.text}</div>}
      <AnimatePresence>
        {sendItem && <Modal id="scratch-deliver" title={t('发送到设备…')} onClose={() => !deliveryBusy && setSendItem(null)}>
          <p>{scratchpadTitle(sendItem, textTitle)}</p>
          {recipient ? <p>{t('确认发送到 {device}？', { device: deliveryName(recipient) })}</p>
            : <div className="widget-detail-stack">{targets.filter((d) => d.device_id !== self).map((d) =>
              <Button key={d.device_id} onClick={() => setRecipient(d.device_id)}>{d.name}</Button>)}
              {!targets.some((d) => d.device_id !== self) && <p className="section-empty">{t('没有其他已知设备')}</p>}</div>}
          {deliveryError && <p className="feedback error" role="alert">{deliveryError}</p>}
          <div className="quick-confirm-actions"><Button disabled={deliveryBusy} onClick={() => setSendItem(null)}>{t('取消')}</Button>
            {recipient && <Button disabled={deliveryBusy} onClick={deliver}>{t('发送')}</Button>}</div>
        </Modal>}
        {clipboardItem && <Modal key="clipboard" id="scratch-clipboard" title={t('复制到电脑')} onClose={() => setClipboardItem(null)}>
          {clipboardTargets.length ? <ul className="scratch-clipboard-targets">
            {clipboardTargets.map((device) => {
              const hint = device === hub ? (hubHeifDisabled ? heifHint : undefined) : (!device.online ? offlineHint : undefined);
              return <li key={device.device_id}>
                <Button disabled={Boolean(hint)} aria-describedby={hint}
                  onClick={() => copyToComputer(device)}>{device.name}</Button>
              </li>;
            })}
          </ul> : <p className="muted">{t('没有可写入剪贴板的在线电脑。')}</p>}
          {hubHeifDisabled && <p id={heifHint} className="muted">{t(windowsHeifHint)}</p>}
          {hasOfflineMac && <p id={offlineHint} className="muted">{t('设备离线。唤醒 Mac 后重新打开选择器。')}</p>}
        </Modal>}
        {clearDialog && <SectionBoundary key="clear" overlay onBack={closeClear}>
          <Modal id="clear-scratchpad" title={t('清理中转站')} className="scratch-clear-dialog" onClose={closeClear}>
            {clearPreview && <p>{clearPreview.bytes > 0
              ? t('将删除 {p1} 张未固定的卡片，释放约 {p2}。固定的卡片会保留，此操作无法撤销。',
                { p1: clearPreview.count, p2: bytes(clearPreview.bytes) })
              : t('将删除 {p1} 张未固定的卡片。固定的卡片会保留，此操作无法撤销。', { p1: clearPreview.count })}</p>}
            {clearDialog.error && <p className="feedback error" role="alert">{clearDialog.error}</p>}
            <div className="quick-confirm-actions">
              <Button className="quiet-button" onClick={closeClear} disabled={busy}>{t('取消')}</Button>
              <Button className="primary-button danger-button" onClick={clearUnpinned} disabled={busy || !clearPreview?.count}>
                {busy ? t('正在清理…') : t('清理')}
              </Button>
            </div>
          </Modal>
        </SectionBoundary>}
        {activeImage && <SectionBoundary key="image" overlay resetKeys={[activeImage.id]} onBack={() => setActiveImage(null)}>
          <Modal id="image-preview" title={activeImage.filename} className="preview-dialog" onClose={() => setActiveImage(null)}>
            <img className="preview-image" src={fileUrl(activeImage.id)} alt={activeImage.filename} />
            <div className="card-tools"><ScratchDownloadButton key={activeImage.id} item={activeImage} label={t('下载图片')} /></div>
          </Modal>
        </SectionBoundary>}
        {activeDocument && <SectionBoundary key="document" overlay resetKeys={[activeDocument.id]} onBack={() => setActiveDocument(null)}>
          <Suspense fallback={null}>
            <ScratchDocumentPreview key={activeDocument.id} item={activeDocument} onClose={() => setActiveDocument(null)} />
          </Suspense>
        </SectionBoundary>}
      </AnimatePresence>
    </CardGlassPage>
  );
});
