import { useState } from 'react';
import { t } from './i18n/messages.js';
import { time } from './format.js';
import { randomId } from './randomId.js';
import { Button, Modal, Segmented } from './ui.jsx';
import { SettingsError, SettingsField, SettingsForm, SettingsLoad, useSettingsDraft, useSettingsResource } from './SettingsForm.jsx';

const importLabels = { imported: '已导入', skipped: '已跳过', failed: '导入失败' };
const importReasons = { too_large: '文件过大', changed: '文件仍在写入', empty: '没有支持的健康数据',
  unreadable: '无法读取文件', invalid: '文件格式无效', database: '无法写入健康数据库', redirected: '导出目录已被重定向' };

export function HealthImportSettings({ config, saveConfig, reload, tokenPending }) {
  const imports = useSettingsResource(config.health.has_ingest_token === undefined ? null : '/api/setup/health/imports');
  const form = useSettingsDraft({ export_dir: config.health.export_dir ?? '', ingest_token_action: null }, async (changes, _, revision) => {
    const health = { ...changes };
    if ('export_dir' in health) health.export_dir = health.export_dir.trim() || null;
    await saveConfig({ health, revision });
  }, { revision: config.revision, reload, replacement: ['export_dir', 'ingest_token_action'],
    matchField: (detail) => detail.startsWith('health.export_dir') ? 'export_dir' : undefined });
  const action = form.values.ingest_token_action;

  if (config.health.has_ingest_token === undefined) return null;
  return <SettingsForm title={t('健康数据')} form={{ ...form, busy: form.busy || tokenPending }}>
      <SettingsField label={t('健康导出目录')} value={form.values.export_dir} maxLength={1024} error={form.errors.export_dir}
        onChange={(event) => form.change({ export_dir: event.target.value })} />
      <div className="host-setup-actions">
        <Button disabled={!form.values.export_dir} onClick={() => form.change({ export_dir: '' })}>{t('清除目录')}</Button>
      </div>
      <div className="settings-row"><span>{t('健康数据接收令牌')}</span>
        <span className="muted">{config.health.has_ingest_token ? t('已设置') : t('未设置')}</span></div>
      <div className="host-setup-actions">
        <Button disabled={action === 'generate'} onClick={() => form.change({ ingest_token_action: 'generate' })}>{t('生成新令牌')}</Button>
        <Button disabled={!config.health.has_ingest_token || action === 'clear'}
          onClick={() => form.change({ ingest_token_action: 'clear' })}>{t('清除')}</Button>
        {action && <Button onClick={() => form.change({ ingest_token_action: null })}>{t('取消')}</Button>}
      </div>
      {action && <p className="muted">{action === 'generate' ? t('保存后将生成新令牌。') : t('保存后将清除令牌。')}</p>}
      <p className="muted">{t('重启 Vitals 后生效。')}</p>
      <fieldset className="config-settings-group">
        <legend>{t('近期文件导入')}</legend>
        <SettingsLoad resource={imports}>
          <p className="muted">{t('上次成功导入：{p1}', { p1: imports.data?.last_success_at
            ? time(imports.data.last_success_at, true) : t('暂无记录') })}</p>
          {!!imports.data?.items?.length && <ul className="health-import-list">{imports.data.items.map((item, index) =>
            <li key={`${item.at}-${index}`}>
              <strong>{item.file}</strong><br /><small className="muted">{time(item.at, true)} · {t(importLabels[item.status])}
                {item.reason && ` · ${t(importReasons[item.reason])}`}</small>
            </li>)}</ul>}
          <div className="host-setup-actions"><Button onClick={() => imports.reload(true)}>{t('刷新')}</Button></div>
        </SettingsLoad>
      </fieldset>
    </SettingsForm>;
}

export function HealthIngestToken({ token, onClose }) {
  const [copyStatus, setCopyStatus] = useState('');
  return <Modal id="health-ingest-token" title={t('新的健康数据接收令牌')} onClose={onClose}>
      <p className="muted">{t('请立即复制令牌。关闭后将无法再次查看。')}</p>
      <SettingsField label={t('令牌')} value={token} readOnly onFocus={(event) => event.target.select()} />
      <div className="host-setup-actions"><Button onClick={async () => {
        try { await navigator.clipboard.writeText(token); setCopyStatus(t('已复制')); }
        catch { setCopyStatus(t('请手动复制令牌。')); }
      }}>{t('复制令牌')}</Button><Button onClick={onClose}>{t('关闭令牌窗口')}</Button></div>
      {copyStatus && <p role="status">{copyStatus}</p>}
    </Modal>;
}

const deckLists = ['folders', 'webhooks'];

export function DeckConfigSettings({ config, saveConfig, reload }) {
  const form = useSettingsDraft(config.deck ?? { folders: [], webhooks: [] }, async (changes, _, revision) => {
    const deck = {};
    if (changes.folders) deck.folders = changes.folders.map(({ id, name, path }) => ({ id, name: name.trim(), path: path.trim() }));
    if (changes.webhooks) deck.webhooks = changes.webhooks.map(({ id, name, method, url, allow_local }) => ({
      id, name: name.trim(), method, ...(allow_local !== undefined && { allow_local }),
      ...(url !== undefined && { url: url === null ? null : url.trim() }),
    }));
    await saveConfig({ deck, revision });
  }, { revision: config.revision, reload, replacement: deckLists, discardOnConflict: deckLists,
    matchField: (detail) => detail.startsWith('deck.folders') ? 'folders' : undefined,
    validate: (_, changes) => {
      const errors = {};
      for (const row of [...(changes.folders ?? []), ...(changes.webhooks ?? [])]) {
        if (!row.name.trim()) errors[`${row.id}.name`] = t('请输入名称。');
        if ('path' in row && !row.path.trim()) errors[`${row.id}.path`] = t('请输入文件夹路径。');
        if (typeof row.url === 'string' && !row.url.trim()) errors[`${row.id}.url`] = t('请输入 Webhook URL。');
      }
      return errors;
    } });
  if (!config.deck) return null;

  function edit(key, id, changes) {
    form.change({ [key]: form.values[key].map((row) => row.id === id ? { ...row, ...changes } : row) });
  }

  return <SettingsForm title={t('Deck')} form={form}>
    {deckLists.map((key) => {
      const folders = key === 'folders';
      const rows = form.values[key];
      const max = folders ? 64 : 32;
      return <fieldset className="config-settings-group" key={key}>
        <legend>{folders ? t('Deck 自定义文件夹') : t('Deck Webhook')}</legend>
        {rows.map((row) => <div className="config-settings-mode" key={row.id}>
          <SettingsField label={t('名称')} value={row.name} maxLength={64} error={form.errors[`${row.id}.name`]}
            onChange={(event) => edit(key, row.id, { name: event.target.value })} />
          {folders ? <><SettingsField label={t('文件夹路径')} value={row.path} maxLength={1024}
            hint={t('文件夹 ID：{p1}', { p1: row.id })} error={form.errors[`${row.id}.path`]}
            onChange={(event) => edit(key, row.id, { path: event.target.value })} />
            {row.available === false && config.deck.folders.some(({ id, path }) => id === row.id && path === row.path) &&
              <p className="feedback error">{t('文件夹不可用')}</p>}
          </> : <>
            <div className="settings-row"><span>{t('请求方法')}</span>
              <Segmented label={t('请求方法')} value={row.method} options={[{ value: 'GET', label: 'GET' }, { value: 'POST', label: 'POST' }]}
                onChange={(method) => edit(key, row.id, { method })} />
            </div>
            <label className="settings-row"><span>{t('允许访问本机或局域网地址')}</span>
              <input className="toggle-switch" type="checkbox" role="switch" checked={row.allow_local ?? false}
                onChange={(event) => edit(key, row.id, { allow_local: event.target.checked })} />
            </label>
            {row.url === undefined && row.destination_warning && <p className="feedback error">{t(row.destination_warning)}</p>}
            {row.url === undefined || row.url === null ? <div className="settings-row">
              <span>{t('Webhook URL')}</span><span className="muted">{row.url === null ? t('保存后清除')
                : row.url_configured ? t('已设置') : t('未设置')}</span>
            </div> : <SettingsField label={t('Webhook URL')} type="password" autoComplete="new-password" maxLength={2083}
              value={row.url} error={form.errors[`${row.id}.url`]} onChange={(event) => edit(key, row.id, { url: event.target.value })} />}
            <div className="host-setup-actions">
              {typeof row.url !== 'string' && <Button onClick={() => edit(key, row.id, { url: '' })}>{t('更换')}</Button>}
              {row.url_configured && row.url === undefined && <Button onClick={() => edit(key, row.id, { url: null })}>{t('清除')}</Button>}
              {row.url !== undefined && <Button onClick={() => edit(key, row.id, { url: undefined })}>{t('取消')}</Button>}
            </div>
          </>}
          <div className="host-setup-actions"><Button onClick={() => form.change({ [key]: rows.filter(({ id }) => id !== row.id) })}>
            {t('删除')}
          </Button></div>
        </div>)}
        <SettingsError>{form.errors[key]}</SettingsError>
        <div className="host-setup-actions"><Button disabled={rows.length >= max} onClick={() => form.change({ [key]: [...rows,
          { id: randomId(), name: '', ...(folders ? { path: '' } : { method: 'POST', url: '' }) }] })}>{t('添加')}</Button>
        <small className="muted">{t('最多允许 {p1} 项。', { p1: max })}</small></div>
      </fieldset>;
    })}
  </SettingsForm>;
}

export function PeripheralSettings({ config, saveConfig, reload }) {
  const vendor = 'peripherals_vendor_hid';
  const phones = 'peripherals_include_phones';
  const form = useSettingsDraft({ [vendor]: config[vendor], [phones]: config[phones] },
    (changes, _, revision) => saveConfig({ ...changes, revision }), { revision: config.revision, reload });
  if (config[vendor] === undefined) return null;
  return <SettingsForm title={t('外设')} form={form}>
    {[[vendor, t('读取接收器电量（罗技、雷蛇、ROG）')], [phones, t('显示手机')]].map(([key, label]) =>
      <label className="settings-row" key={key}><span>{label}</span>
        <input className="toggle-switch" type="checkbox" role="switch" checked={form.values[key]}
          onChange={(event) => form.change({ [key]: event.target.checked })} />
      </label>)}
    <p className="muted">{t('下次外设扫描时生效。')}</p>
  </SettingsForm>;
}
