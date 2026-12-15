import { useEffect, useRef, useState } from 'react';
import { Activity, Clock3, CornerDownLeft, Grid2X2, Image, PanelTop, Search, Settings, SlidersHorizontal, Sparkles } from 'lucide-react';
import { t } from './i18n/messages.js';
import { orderedCards } from './overviewCards.js';
import { isImeKey, Modal } from './ui.jsx';

export function useJumpShortcut(enabled, open) {
  useEffect(() => {
    if (!enabled) return;
    function handleKey(event) {
      if (event.defaultPrevented || isImeKey(event) || event.altKey || event.shiftKey ||
        !(event.metaKey || event.ctrlKey) || event.key?.toLowerCase() !== 'k' ||
        document.querySelector('dialog[open], [role="dialog"]:not([aria-hidden="true"])') ||
        event.target.isContentEditable || event.target.closest?.('input, textarea, select, [role="textbox"]')) return;
      event.preventDefault();
      if (!event.repeat) open();
    }
    window.addEventListener('keydown', handleKey);
    return () => window.removeEventListener('keydown', handleKey);
  }, [enabled, open]);
}

export default function QuickJump({ views, preferences, aiEnabled, onPick, onClose }) {
  const field = useRef(null);
  const [query, setQuery] = useState('');
  const [index, setIndex] = useState(0);
  const { widgets, cardOrder } = preferences;
  const choices = [
    ...views.map(({ value, label, Icon }) => ({ id: value, label, Icon })),
    { id: 'monitor', label: t('硬件监控'), Icon: Activity, keywords: 'CPU GPU ' + t('内存') + ' ' + t('网络') },
    { id: 'deck', label: t('打开 Vitals Deck'), Icon: Grid2X2 },
    { id: 'clock', label: t('全屏时钟'), Icon: Clock3 },
    ...(aiEnabled ? [{ id: 'chat', label: t('打开 Vitals AI'), Icon: Sparkles }] : []),
    ...orderedCards(cardOrder).filter(({ id }) => widgets[id] !== false)
      .map(({ id, title, Icon }) => ({ id, label: title, Icon, group: t('今日概览'), card: true })),
    { id: 'layout', label: t('编辑布局'), Icon: SlidersHorizontal },
    { id: 'appearance', label: t('个性化设置'), Icon: Settings },
    { id: 'wallpaper', label: t('壁纸'), Icon: Image },
    { id: 'system', label: t('系统状态'), Icon: PanelTop },
  ];
  const term = query.normalize('NFKC').trim().toLowerCase();
  const results = choices.filter(({ label, keywords = '' }) =>
    (label + ' ' + keywords).normalize('NFKC').toLowerCase().includes(term));
  const active = Math.min(index, results.length - 1);
  const activeId = results[active] && 'jump-' + results[active].id;
  useEffect(() => {
    if (activeId) document.getElementById(activeId)?.scrollIntoView?.({ block: 'nearest' });
  }, [activeId, query]);

  function handleKey(event) {
    if (isImeKey(event.nativeEvent) || !results.length) return;
    if (event.key === 'Enter') {
      event.preventDefault();
      if (!event.repeat) onPick(results[active]);
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      setIndex((active + (event.key === 'ArrowDown' ? 1 : -1) + results.length) % results.length);
    }
  }

  return <Modal id="quick-jump" title={t('快速跳转')} className="jump-dialog" initialFocusRef={field} onClose={onClose}>
    <div className="widget-form jump-field">
      <Search size={18} aria-hidden="true" />
      <input ref={field} role="combobox" aria-label={t('搜索页面、卡片或设置')} placeholder={t('搜索页面、卡片或设置')}
        aria-controls="jump-list" aria-expanded="true" aria-autocomplete="list" aria-activedescendant={activeId}
        autoComplete="off" value={query} onKeyDown={handleKey}
        onChange={event => { setQuery(event.target.value); setIndex(0); }} />
    </div>
    <ul id="jump-list" role="listbox" aria-label={t('快速跳转')}>
      {results.map((choice, i) => <li key={choice.id} id={'jump-' + choice.id} role="option"
        aria-selected={i === active} onMouseDown={event => event.preventDefault()} onClick={() => onPick(choice)}>
        <choice.Icon size={18} aria-hidden="true" />
        <span>{choice.label}</span>
        {choice.group && <small>{choice.group}</small>}
        <CornerDownLeft className="jump-return" size={15} aria-hidden="true" />
      </li>)}
    </ul>
    {!results.length && <p className="section-empty" role="status">{t('没有匹配的功能，请换个关键词。')}</p>}
  </Modal>;
}
