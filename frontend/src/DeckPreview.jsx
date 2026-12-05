import { useEffect, useState } from 'react';
import { request, sendJson } from './api.js';
import { pluginLabel } from './deckTiles.jsx';
import { time } from './format.js';
import { t } from './i18n/messages.js';
import { Button, Modal } from './ui.jsx';

export function DeckPreview({ selection, draftTile, eligibilityKey, canRun, onRun, onClose }) {
  const [result, setResult] = useState(null);
  const current = result?.selection === selection && result.draftTile === draftTile && result.eligibilityKey === eligibilityKey;
  const plan = current && result.plan;
  const error = current && result.error;
  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    const path = '/api/deck/preview?' + new URLSearchParams(selection);
    const read = draftTile ? sendJson('POST', path, draftTile, options) : request(path, options);
    function finish(value) {
      if (!controller.signal.aborted) setResult({ selection, draftTile, eligibilityKey, ...value });
    }
    read.then(plan => finish({ plan })).catch(failure => finish({ error: failure.message }));
    return () => controller.abort();
  }, [selection, draftTile, eligibilityKey]);
  return <Modal id="deck-preview" title={t('预览')} onClose={onClose}>
    {error ? <p className="feedback error" role="alert">{error}</p> : !plan ? <p>{t('正在读取…')}</p> : <>
      <strong>{plan.device}</strong>
      <ol className="widget-detail-stack">{plan.steps.map((step, i) => <li key={i} className="widget-list-row">
        <strong>{i + 1}. {t(step.name)}</strong> {step.detail && (step.action === 'plugin' ? pluginLabel(step.detail, '插件') : step.action === 'open_folder' || step.action === 'preset' ? t(step.detail) : step.detail)}
        <p className="muted">{step.destination && <>{step.destination === 'browser' ? t('当前浏览器')
          : step.destination === 'hub' ? t('Vitals 主中心') : plan.device} · </>}{t('延迟 {ms} 毫秒', { ms: step.delay_ms })} · {t({
          available: '可用', unconfigured: '未配置', unknown: '状态未知',
        }[step.status] ?? '此设备不可用')}</p>
      </li>)}</ol>
      <p className="muted">{t('能力检查时间')} · {plan.checked_at ? time(plan.checked_at, true) : '—'}</p>
      {draftTile && <p className="muted">{t('保存按键后可运行')}</p>}
    </>}
    <div className="quick-confirm-actions"><Button onClick={onClose}>{t('关闭预览')}</Button>
      <Button disabled={!plan || !canRun || Boolean(draftTile) || plan.steps.some(step =>
        step.status === 'unavailable' || step.status === 'unconfigured')} onClick={onRun}>{t('运行')}</Button></div>
  </Modal>;
}
