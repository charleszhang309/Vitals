import { useId, useState } from 'react';
import { Trash2 } from 'lucide-react';
import { t } from './i18n/messages.js';
import { randomId } from './randomId.js';
import { Button, IconButton, Modal, Segmented } from './ui.jsx';
import { numberError, SettingsError, SettingsField, SettingsForm, SettingsNumber, useSettingsDraft } from './SettingsForm.jsx';
import { powerSlots } from './PowerModeSettings.jsx';

const restartNote = () => t('重启 Vitals 后生效。');
const findField = (detail, fields) => fields.find((field) => detail === field || detail.startsWith(`${field} `));
const localOnly = (host) => host === '127.0.0.1' || host === '::1';
const profileExample = () => t('例如 C:\\Program Files\\FanControl\\Profiles\\Silent.json');

export function NetworkSettings({ config, saveConfig }) {
  const [confirming, setConfirming] = useState(false);
  const warning = useId();
  const form = useSettingsDraft({ host: config.host, local_only: config.local_only ?? localOnly(config.host), port: String(config.port) }, async (changes) => {
    await saveConfig('port' in changes ? { ...changes, port: Number(changes.port) } : changes);
  }, {
    toPatch: (changes, values) => config.config_error ? { ...changes, port: values.port } : changes,
    validate: (_, changes) => {
      const port = 'port' in changes && numberError(changes.port, 1024, 65535, true);
      return port ? { port } : {};
    },
    matchField: (detail, failure) => {
      if (failure.code === 'tailscale_serve_enabled') return detail.includes('仅本机模式') ? 'host' : 'port';
      return detail.startsWith('浏览器禁止访问端口') ? 'port' : findField(detail, ['host', 'port']);
    },
  });
  const host = form.values.host;
  const scope = form.values.local_only ? 'local' : ['0.0.0.0', '::'].includes(host) ? 'all' : 'custom';
  const ipv6 = host.includes(':');
  const effectivePort = config.effective_port;
  const pendingPort = form.values.port || config.port;

  return <>
    <SettingsForm title={t('网络')} form={form}>
      <div className="settings-row host-listen-scope"><span>{t('监听范围')}</span>
        <Segmented label={t('监听范围')} value={scope} options={[
          ...(scope === 'custom' ? [{ value: 'custom', label: t('自定义：{p1}', { p1: host }), disabled: true }] : []),
          { value: 'all', label: t('本机与 Tailscale（推荐）') }, { value: 'local', label: t('仅限本机') },
        ]} onChange={(value) => {
          if (value === 'local') setConfirming(true);
          else form.change({ host: ipv6 ? '::' : '0.0.0.0', local_only: false });
        }} />
      </div>
      <SettingsError>{form.errors.host}</SettingsError>
      <SettingsNumber label={t('端口')} form={form} name="port" min={1024} max={65535} step={1} />
      {config.config_error && <SettingsError>{t(config.config_error)}</SettingsError>}
      <p className="muted">{t('当前运行端口：{p1}', { p1: effectivePort })}</p>
      {Number(pendingPort) !== effectivePort && <p className="muted">{t('重启后改用 {p1}', { p1: pendingPort })}</p>}
      <p className="muted">{t('如果用 Tailscale Serve，修改端口后需要更新 Serve 的目标端口。')}</p>
    </SettingsForm>
    {confirming && <Modal id="listen-local-only" title={t('仅允许本机访问？')} describedBy={warning} onClose={() => setConfirming(false)}>
      <p id={warning}>{t('重启后，iPad、手机、其他电脑和 Mac agent 将无法连接这台主机，Tailscale Serve 也会停止转发到 Vitals。')}</p>
      <div className="host-setup-actions">
        <Button onClick={() => setConfirming(false)}>{t('取消')}</Button>
        <Button onClick={() => {
          form.change({ host: ipv6 ? '::1' : '127.0.0.1', local_only: true });
          setConfirming(false);
        }}>{t('确定')}</Button>
      </div>
    </Modal>}
  </>;
}

export function UploadLimitSettings({ config, saveConfig }) {
  const name = 'upload_limit_mib';
  const form = useSettingsDraft({ [name]: String(config[name]) }, (changes) => saveConfig({ [name]: Number(changes[name]) }), {
    validate: (values) => {
      const error = numberError(values[name], 1, 2048, true);
      return error ? { [name]: error } : {};
    },
    matchField: (detail) => findField(detail, [name]),
  });

  return <SettingsForm title={t('上传限制')} form={form}>
    <SettingsNumber label={t('单个文件上限')} form={form} name={name} min={1} max={2048} step={1} unit={t('MiB')} />
    <p className="muted">{restartNote()}</p>
  </SettingsForm>;
}

export function HardwareSettings({ config, saveConfig, reload }) {
  const { url, timeout_seconds, fan_mapping } = config.lhm;
  const sensors = config.lhm_fan_sensor_ids;
  const savedRows = Object.entries(fan_mapping).map(([sensor, role]) => ({ id: sensor, sensor, role }));
  const form = useSettingsDraft({ url, timeout_seconds: String(timeout_seconds), fan_mapping: savedRows }, async (changes, _, revision) => {
    const lhm = { ...changes };
    if ('timeout_seconds' in lhm) lhm.timeout_seconds = Number(lhm.timeout_seconds);
    if ('fan_mapping' in lhm) lhm.fan_mapping = Object.fromEntries(lhm.fan_mapping.map(({ sensor, role }) => [sensor.trim(), role]));
    await saveConfig('fan_mapping' in lhm ? { lhm, revision } : { lhm });
  }, {
    replacement: ['fan_mapping'], revision: config.revision, reload,
    validate: (values, changes) => {
      const errors = {};
      if ('timeout_seconds' in changes) {
        const error = numberError(values.timeout_seconds, 0.1, 1.5);
        if (error) errors.timeout_seconds = error;
      }
      if ('fan_mapping' in changes) {
        const ids = values.fan_mapping.map(({ sensor }) => sensor.trim());
        if (ids.some((id) => !id) || new Set(ids).size !== ids.length) {
          errors.fan_mapping = t('请选择不同的风扇传感器，并填写所有传感器 ID。');
        }
      }
      return errors;
    },
    matchField: (detail) => findField(detail, ['lhm.url', 'lhm.timeout_seconds', 'lhm.fan_mapping'])?.slice(4),
  });
  const rows = form.values.fan_mapping;
  const roles = { cpu: t('CPU'), gpu: t('GPU'), chassis: t('机箱'), pump: t('水泵') };
  const changeRows = (fan_mapping) => form.change({ fan_mapping });
  const update = (id, changes) => changeRows(rows.map((row) => row.id === id ? { ...row, ...changes } : row));

  return <SettingsForm title={t('硬件监控')} form={form}>
    <SettingsField label={t('LHM 地址')} type="url" value={form.values.url} error={form.errors.url}
      onChange={(event) => form.change({ url: event.target.value })} />
    <SettingsNumber label={t('超时')} form={form} name="timeout_seconds" min={0.1} max={1.5} unit={t('秒')} />
    <fieldset className="config-settings-group">
      <legend>{t('风扇对应')}</legend>
      {rows.map(({ id, sensor, role }) => <div className="config-settings-list-row" key={id}>
        {sensors.length ? <SettingsField as="select" label={t('风扇传感器')} value={sensor}
          onChange={(event) => update(id, { sensor: event.target.value })}>
          <option value="" disabled>{t('选择传感器')}</option>
          {sensor && !sensors.includes(sensor) && <option value={sensor}>{sensor}</option>}
          {sensors.map((choice) => <option key={choice} value={choice}>{choice}</option>)}
        </SettingsField> : <SettingsField label={t('传感器 ID')} value={sensor}
          onChange={(event) => update(id, { sensor: event.target.value })} />}
        <SettingsField as="select" label={t('风扇角色')} value={role}
          onChange={(event) => update(id, { role: event.target.value })}>
          {Object.entries(roles).map(([value, label]) => <option value={value} key={value}>{label}</option>)}
        </SettingsField>
        <IconButton label={sensor ? t('删除 {p1}', { p1: sensor }) : t('删除风扇对应')}
          onClick={() => changeRows(rows.filter((row) => row.id !== id))}><Trash2 size={16} aria-hidden="true" /></IconButton>
      </div>)}
      <SettingsError>{form.errors.fan_mapping}</SettingsError>
      <div className="host-setup-actions"><Button disabled={rows.length >= 64} onClick={() => {
        const sensor = sensors.find((choice) => !rows.some((row) => row.sensor === choice)) ?? '';
        changeRows([...rows, { id: randomId(), sensor, role: 'chassis' }]);
      }}>{t('添加')}</Button><small className="muted">{t('最多允许 {p1} 项。', { p1: 64 })}</small></div>
    </fieldset>
  </SettingsForm>;
}

const modePattern = /^[a-z][a-z0-9_-]{0,31}$/;
const standardModes = powerSlots.map(({ key }) => key);

export function PowerFanSettings({ config, saveConfig, saveModes, reload, plans = [], onSaved }) {
  const modes = config.power_modes;
  const saved = {
    fancontrol_exe: config.fancontrol_exe ?? '', fancontrol_mode_sensor: config.fancontrol_mode_sensor,
    ...Object.fromEntries(standardModes.map((key) => [key, modes[key]?.fan_profile ?? ''])),
    custom_modes: Object.entries(modes).filter(([key]) => !standardModes.includes(key)).map(([key, mode]) => ({
      id: key, key, guid: mode.guid ?? '', fan_profile: mode.fan_profile ?? '',
    })),
  };
  const form = useSettingsDraft(saved, async (changes, accept, revision) => {
    const { fancontrol_exe, fancontrol_mode_sensor, custom_modes, ...profiles } = changes;
    const hostPatch = {};
    if (fancontrol_exe !== undefined) hostPatch.fancontrol_exe = fancontrol_exe.trim() || null;
    if (fancontrol_mode_sensor !== undefined) hostPatch.fancontrol_mode_sensor = fancontrol_mode_sensor;
    if (Object.keys(hostPatch).length) {
      const result = await saveConfig(custom_modes ? { ...hostPatch, revision } : hostPatch);
      revision = result.revision ?? revision;
      accept(Object.keys(hostPatch), revision);
    }
    const modePatch = {};
    if (custom_modes) modePatch.custom_modes = Object.fromEntries(custom_modes.map(({ key, guid, fan_profile }) => [key, {
      guid: guid || null, fan_profile: fan_profile.trim() || null,
    }]));
    if (Object.keys(profiles).length) modePatch.fan_profiles = Object.fromEntries(Object.entries(profiles)
      .map(([key, path]) => [key, path.trim() || null]));
    if (Object.keys(modePatch).length) {
      await saveModes({ ...modePatch, revision });
      onSaved?.();
    }
  }, {
    replacement: ['custom_modes'], discardOnConflict: ['custom_modes'], revision: config.revision, reload,
    validate: (_, changes) => {
      const rows = changes.custom_modes;
      if (!rows) return {};
      const keys = rows.map((row) => row.key);
      const errors = {};
      if (keys.length > 8) errors.custom_modes = t('最多允许 {p1} 项。', { p1: 8 });
      for (const { id, key } of rows) {
        if (!modePattern.test(key) || standardModes.includes(key) || keys.indexOf(key) !== keys.lastIndexOf(key)) {
          errors[`${id}.key`] = t('请输入唯一的模式 ID，且不能使用内置档位名。');
        }
      }
      return errors;
    },
    matchField: (detail) => {
      const field = findField(detail, ['fancontrol_exe', 'fancontrol_mode_sensor']);
      if (field) return field;
      const slot = standardModes.find((key) => findField(detail, [`fan_profiles.${key}`]));
      if (slot) return slot;
      for (const { id, key } of form.values.custom_modes) {
        const modeField = findField(detail, [`custom_modes.${key}.guid`, `custom_modes.${key}.fan_profile`]);
        if (modeField) return `${id}.${modeField.split('.').at(-1)}`;
      }
      if (detail.startsWith('custom_modes') || detail.startsWith('自定义模式名')) return 'custom_modes';
      return undefined;
    },
  });
  const rows = form.values.custom_modes;
  const changeRows = (custom_modes) => form.change({ custom_modes });
  const update = (id, changes) => changeRows(rows.map((row) => row.id === id ? { ...row, ...changes } : row));

  return <SettingsForm title={t('电源与风扇')} form={form}>
    <SettingsField label={t('FanControl 程序路径')} placeholder={t('例如 C:\\Program Files\\FanControl\\FanControl.exe')}
      value={form.values.fancontrol_exe} error={form.errors.fancontrol_exe}
      onChange={(event) => form.change({ fancontrol_exe: event.target.value })} />
    <label className="settings-row"><span>{t('按传感器模式控制')}</span>
      <input className="toggle-switch" type="checkbox" role="switch" checked={form.values.fancontrol_mode_sensor}
        onChange={(event) => form.change({ fancontrol_mode_sensor: event.target.checked })} />
    </label>
    <SettingsError>{form.errors.fancontrol_mode_sensor}</SettingsError>
    <p className="muted">{restartNote()}</p>
    {powerSlots.map(({ key, label }) => <SettingsField key={key} label={t('{p1}风扇配置文件', { p1: label })}
      placeholder={profileExample()} value={form.values[key]} error={form.errors[key]}
      onChange={(event) => form.change({ [key]: event.target.value })} />)}
    <fieldset className="config-settings-group">
      <legend>{t('自定义模式')}</legend>
      {rows.map(({ id, key, guid, fan_profile }) => <div className="config-settings-mode" key={id}>
        <div className="config-settings-list-row">
          <SettingsField label={t('模式 ID')} maxLength={32} value={key} hint={t('格式：[a-z][a-z0-9_-]{0,31}')}
            error={form.errors[`${id}.key`]} onChange={(event) => update(id, { key: event.target.value })} />
          <SettingsField as="select" label={t('电源计划')} value={guid} error={form.errors[`${id}.guid`]}
            onChange={(event) => update(id, { guid: event.target.value })}>
            <option value="">{t('不切换')}</option>
            {guid && !plans.some((plan) => plan.guid === guid) && <option value={guid} disabled>{t('计划不可用')}</option>}
            {plans.map((plan) => <option key={plan.guid} value={plan.guid}>{plan.name}</option>)}
          </SettingsField>
          <IconButton label={key ? t('删除 {p1}', { p1: key }) : t('删除模式')}
            onClick={() => changeRows(rows.filter((row) => row.id !== id))}><Trash2 size={16} aria-hidden="true" /></IconButton>
        </div>
        <SettingsField label={t('风扇配置文件')} placeholder={profileExample()} value={fan_profile}
          error={form.errors[`${id}.fan_profile`]} onChange={(event) => update(id, { fan_profile: event.target.value })} />
      </div>)}
      <SettingsError>{form.errors.custom_modes}</SettingsError>
      <div className="host-setup-actions"><Button disabled={rows.length >= 8} onClick={() =>
        changeRows([...rows, { id: randomId(), key: '', guid: '', fan_profile: '' }])}>{t('添加')}</Button>
        <small className="muted">{t('最多允许 {p1} 项。', { p1: 8 })}</small></div>
    </fieldset>
  </SettingsForm>;
}
