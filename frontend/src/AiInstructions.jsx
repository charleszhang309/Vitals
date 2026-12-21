import { useEffect, useLayoutEffect, useState } from 'react';
import { RotateCcw, Save } from 'lucide-react';
import { request, sendJson } from './api.js';
import { t } from './i18n/messages.js';
import { Button } from './ui.jsx';

const encoder = new TextEncoder();

/** Edits the AI assistant's instructions (agent.md). The server keeps the bundled default for "restore". */
export default function AiInstructionsSetting({ onStateChange }) {
  const [saved, setSaved] = useState(null);
  const [draft, setDraft] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [confirmReset, setConfirmReset] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    request('/api/ai/instructions', { signal: controller.signal }).then((data) => {
      if (controller.signal.aborted) return;
      setSaved(data);
      setDraft(data.content);
    }).catch((failure) => {
      if (!controller.signal.aborted) setError(failure.message);
    });
    return () => controller.abort();
  }, []);

  const bytes = encoder.encode(draft).length;
  const limit = saved?.max_bytes ?? 32768;
  const dirty = saved !== null && draft !== saved.content;
  useLayoutEffect(() => { onStateChange?.({ dirty, busy }); }, [onStateChange, dirty, busy]);
  const invalid = !draft.trim() || bytes > limit;

  async function run(action, message) {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const data = await action();
      setSaved(data);
      setDraft(data.content);
      setNotice(message);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setBusy(false);
      setConfirmReset(false);
    }
  }

  const save = () => run(() => sendJson('PUT', '/api/ai/instructions', { content: draft }), t('已保存，下一条消息起生效。'));
  const reset = () => run(() => request('/api/ai/instructions', { method: 'DELETE' }), t('已恢复内置指令。'));

  return <section className="ai-instructions" aria-labelledby="ai-instructions-title">
    <div className="ai-instructions-head">
      <span id="ai-instructions-title">{t('AI 指令')}</span>
      {saved && <span className="ai-instructions-badge" data-custom={saved.customized}>
        {saved.customized ? t('已自定义') : t('内置')}</span>}
    </div>
    <p className="muted">{t('告诉助手它是谁、怎么回答。对聊天、中转站整理和每日简报都生效。')}</p>
    <textarea value={draft} spellCheck={false} rows={10} aria-labelledby="ai-instructions-title"
      aria-describedby="ai-instructions-count" disabled={saved === null || busy}
      placeholder={saved === null ? (error ? t('暂不可用') : t('正在读取…')) : ''}
      onChange={(event) => { setDraft(event.target.value); setNotice(''); setConfirmReset(false); }} />
    <div className="ai-instructions-foot">
      <span id="ai-instructions-count" className="ai-instructions-count" data-over={bytes > limit}>
        {t('{p1} / {p2} KB', { p1: (bytes / 1024).toFixed(1), p2: Math.round(limit / 1024) })}</span>
      <div className="ai-instructions-actions">
        {saved?.customized && !dirty && (confirmReset
          ? <Button className="quiet-button error" disabled={busy} onClick={reset}>{t('确认恢复？')}</Button>
          : <Button className="quiet-button" disabled={busy} onClick={() => setConfirmReset(true)}>
            <RotateCcw size={15} aria-hidden="true" />{t('恢复内置')}</Button>)}
        {dirty && <Button className="quiet-button" disabled={busy} onClick={() => { setDraft(saved.content); setError(''); }}>
          {t('撤销修改')}</Button>}
        <Button className="primary-button" disabled={!dirty || invalid || busy} onClick={save}>
          <Save size={15} aria-hidden="true" />{busy ? t('正在保存…') : t('保存指令')}</Button>
      </div>
    </div>
    {bytes > limit && <p className="feedback error" role="status">{t('内容超过 32 KB，请精简后再保存。')}</p>}
    {error && <p className="feedback error" role="alert">{error}</p>}
    {notice && <p className="feedback" role="status">{notice}</p>}
  </section>;
}
