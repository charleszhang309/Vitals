import { createContext, useContext, useEffect, useId, useMemo, useState, useSyncExternalStore } from 'react';
import { t } from './i18n/messages.js';
import { Segmented } from './ui.jsx';

const GlassEffectContext = createContext(null);
const reducedEffects = '(prefers-reduced-motion: reduce), (prefers-reduced-transparency: reduce)';
const options = [
  { value: 'classic', get label() { return t('经典'); } },
  { value: 'refractive', get label() { return t('折射'); } },
];

export function GlassEffectProvider({ effect, update, cardBackdrop, children }) {
  const value = useMemo(() => ({ effect, update, cardBackdrop }), [effect, update, cardBackdrop]);
  return <GlassEffectContext.Provider value={value}>{children}</GlassEffectContext.Provider>;
}

export function GlassEffectSetting() {
  const preference = useContext(GlassEffectContext);
  const id = useId();
  if (!preference) return null;
  return <div className="glass-effect-setting">
    <div className="settings-row">
      <span>{t('玻璃效果')}</span>
      <Segmented label={t('玻璃效果')} describedBy={id} options={options} value={preference.effect ?? 'classic'}
        onChange={(value) => preference.update('glassEffect', value)} />
    </div>
    <p className="muted" id={id}>{t('折射玻璃会折射背后的内容，用于 Deck 底部控制条；设置壁纸后，今日概览、控制和中转站的卡片也会折射壁纸。在 Safari（iPad、iPhone、Mac）上只对图片产生折射，可能更耗电。')}</p>
  </div>;
}

function subscribe(callback) {
  const media = window.matchMedia(reducedEffects);
  if (media.addEventListener) media.addEventListener('change', callback);
  else media.addListener(callback);
  document.addEventListener('visibilitychange', callback);
  return () => {
    if (media.removeEventListener) media.removeEventListener('change', callback);
    else media.removeListener(callback);
    document.removeEventListener('visibilitychange', callback);
  };
}

function canShowGlass() {
  return !document.hidden && !window.matchMedia(reducedEffects).matches;
}

const inactive = () => false;
const noSubscription = () => () => {};
let glassModule;

export function useRefractiveGlass(visible = true) {
  const preference = useContext(GlassEffectContext);
  const eligible = visible && preference?.effect === 'refractive';
  const enabled = useSyncExternalStore(eligible ? subscribe : noSubscription, eligible ? canShowGlass : inactive, inactive);
  const [Glass, setGlass] = useState(null);

  useEffect(() => {
    if (!enabled || Glass) return;
    let current = true;
    glassModule ??= import('./GlisseGlass.jsx').then((module) => module.default).catch(() => null);
    glassModule.then((component) => { if (current && component) setGlass(() => component); });
    return () => { current = false; };
  }, [enabled, Glass]);

  return enabled ? Glass : null;
}

export function useCardRefractiveGlass(visible) {
  const backdrop = useContext(GlassEffectContext)?.cardBackdrop;
  return [useRefractiveGlass(visible && Boolean(backdrop)), backdrop];
}
