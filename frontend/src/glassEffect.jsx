import { createContext, useContext, useEffect, useId, useMemo, useState, useSyncExternalStore } from 'react';
import { t } from './i18n/messages.js';
import { Segmented } from './ui.jsx';

const GlassEffectContext = createContext(null);
const reducedEffects = '(prefers-reduced-motion: reduce), (prefers-reduced-transparency: reduce)';
const options = [
  { value: 'classic', get label() { return t('原来的玻璃'); } },
  { value: 'refractive', get label() { return t('折射玻璃'); } },
];

export function GlassEffectProvider({ effect, update, children }) {
  const value = useMemo(() => ({ effect, update }), [effect, update]);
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
    <p className="muted" id={id}>{t('折射玻璃会折射背后的内容，目前用于全屏播放器和 Deck 底部控制条。在 Safari（iPad、iPhone、Mac）上只对专辑封面等图片产生折射，可能更耗电。')}</p>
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

let glassModule;

export function useRefractiveGlass(visible = true) {
  const preference = useContext(GlassEffectContext);
  const allowed = useSyncExternalStore(subscribe, canShowGlass, () => false);
  const enabled = visible && allowed && preference?.effect === 'refractive';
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
