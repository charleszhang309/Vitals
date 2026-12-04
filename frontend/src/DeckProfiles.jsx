import { useId, useState } from 'react';
import { Copy, Download, RotateCcw, Upload } from 'lucide-react';
import { Button, Modal, Segmented } from './ui.jsx';
import { t } from './i18n/messages.js';
import { GlassEffectSetting } from './glassEffect.jsx';

/**
 * Per-device Deck profile management: export / import the current device's layout,
 * clone another device's layout into the editor, or drop back to the shared layout.
 * Everything that changes the layout lands in the editor as a draft; nothing is
 * saved until the user presses Save.
 */
export default function DeckProfiles({ close, device, sources, status, supported, busy, autoSwitch, onAutoSwitch,
  onExport, onImport, onClone, onReset, ambientMinutes, onAmbientMinutes }) {
  const id = useId();
  const [source, setSource] = useState(sources[0]?.device_id ?? '');
  const [confirmReset, setConfirmReset] = useState(false);
  const inheritedFrom = status.inherited ? sources.find((item) => item.device_id === status.source)?.name ?? status.source : null;

  return <Modal id={id} title={t('{p1} 的 Deck 布局', { p1: device.name })} onClose={close} className="deck-profiles">
    <p className="deck-profile-status" data-kind={!supported ? 'shared' : inheritedFrom ? 'inherited' : 'own'}>
      <span aria-hidden="true" />
      {!supported ? t('当前服务版本中所有设备共享同一布局。更新服务后可为每台设备单独布局。')
        : inheritedFrom ? t('正在使用 {p1} 的布局。编辑并保存后，此设备将拥有独立布局。', { p1: inheritedFrom })
        : t('此设备拥有独立布局，切换目标主机时会自动切换。')}
    </p>

    <label className="deck-field deck-folder-field"><input type="checkbox" checked={autoSwitch} disabled={busy}
      onChange={(event) => onAutoSwitch(event.target.checked)} /><span>{t('根据前台应用自动切换场景')}</span></label>
    {onAmbientMinutes && <section className="deck-profile-section" aria-labelledby={`${id}-display`}>
      <h3 id={`${id}-display`}>{t('本设备显示')}</h3>
      <div className="settings-row">
        <span>{t('闲置后进入常亮页')}</span>
        <Segmented label={t('闲置后进入常亮页')} value={ambientMinutes} onChange={onAmbientMinutes} options={[
          { value: 0, label: t('关闭') },
          ...[2, 5, 10].map((value) => ({ value, label: t('{p1} 分钟', { p1: value }) })),
        ]} />
      </div>
      <GlassEffectSetting />
    </section>}
    <section className="deck-profile-section" aria-labelledby={`${id}-file`}>
      <h3 id={`${id}-file`}>{t('导入 / 导出')}</h3>
      <p>{t('导出为 JSON 备份，或导入 JSON 后在编辑器中检查再保存。')}</p>
      <div className="deck-profile-actions">
        <Button onClick={onExport}><Download size={15} />{t('导出 JSON')}</Button>
        <Button disabled={busy} onClick={onImport}><Upload size={15} />{t('导入 JSON')}</Button>
      </div>
    </section>

    <section className="deck-profile-section" aria-labelledby={`${id}-clone`}>
      <h3 id={`${id}-clone`}>{t('从其他设备复制')}</h3>
      <p>{t('复制的布局会在编辑器中打开，保存后才会生效。')}</p>
      <div className="deck-profile-actions">
        <label className="deck-field deck-profile-source">
          <select aria-label={t('来源设备')} value={source} disabled={!supported || !sources.length} onChange={(event) => setSource(event.target.value)}>
            {sources.map((item) => <option key={item.device_id} value={item.device_id}>{item.name}</option>)}
          </select>
        </label>
        <Button disabled={!supported || !source || busy} onClick={() => onClone(source)}><Copy size={15} />{t('复制到编辑器')}</Button>
      </div>
    </section>

    {supported && !inheritedFrom && device.device_id !== 'hub' && <section className="deck-profile-section" aria-labelledby={`${id}-reset`}>
      <h3 id={`${id}-reset`}>{t('恢复共享布局')}</h3>
      <p>{t('删除此设备的独立布局，改用主中心的布局。此操作无法撤销。')}</p>
      <div className="deck-profile-actions">
        <Button className={confirmReset ? 'danger-button' : ''} disabled={busy}
          onClick={() => { if (confirmReset) onReset(); else setConfirmReset(true); }}>
          <RotateCcw size={15} />{confirmReset ? t('确认删除独立布局') : t('恢复共享布局')}
        </Button>
        {confirmReset && <Button onClick={() => setConfirmReset(false)}>{t('取消')}</Button>}
      </div>
    </section>}
  </Modal>;
}
