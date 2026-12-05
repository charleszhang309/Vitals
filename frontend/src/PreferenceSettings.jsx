import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { ArrowDown, ArrowUp, Trash2 } from 'lucide-react';
import { sendJson } from './api.js';
import { t } from './i18n/messages.js';
import { Button, IconButton, Segmented } from './ui.jsx';
import { numberError, SettingsError, SettingsField, SettingsForm, SettingsLoad, SettingsNumber, useSettingsDraft,
  useSettingsResource } from './SettingsForm.jsx';

const TASK = '/api/alerts/task';
export const RATES = '/api/rates/settings';

function DeckDisplaySwitch({ storageKey, label }) {
  const [checked, setChecked] = useState(() => {
    try { return localStorage.getItem(storageKey) === '1'; } catch { return false; }
  });
  const [error, setError] = useState('');
  function change(value) {
    try {
      localStorage.setItem(storageKey, value ? '1' : '0');
      setChecked(value);
      setError('');
    } catch {
      setError(t('无法保存到本设备。'));
    }
  }
  return <>
    <label className="settings-row"><span>{label}</span>
      <input className="toggle-switch" type="checkbox" role="switch" checked={checked}
        onChange={(event) => change(event.target.checked)} />
    </label>
    <SettingsError>{error}</SettingsError>
  </>;
}

export function DeckDisplaySettings({ devices }) {
  return <section className="settings-subsection">
    <h3>{t('Deck 显示')}</h3>
    <DeckDisplaySwitch storageKey="vitals.deck.zen" label={t('沉浸模式')} />
    {devices.map(({ device_id, name }) => <DeckDisplaySwitch key={device_id}
      storageKey={`vitals.deck.pauseAutoSwitch.${device_id}`} label={t('暂停 {p1} 的自动场景切换', { p1: name })} />)}
  </section>;
}

export function TaskSettings() {
  const resource = useSettingsResource(TASK);
  return <SettingsLoad resource={resource}>
    {resource.data && <TaskForm settings={resource.data} onSaved={resource.setData} />}
  </SettingsLoad>;
}

function TaskForm({ settings, onSaved }) {
  const durations = ['high_seconds', 'low_seconds'];
  const thresholds = ['high_percent', 'low_percent'];
  const fields = [...thresholds, ...durations];
  const saved = { source: settings.source, ...Object.fromEntries(fields.map((name) => [name, String(settings[name])])) };
  const pairError = t('低负载阈值须小于高负载阈值。');
  const form = useSettingsDraft(saved, async (changes) => {
    const patch = Object.fromEntries(Object.entries(changes).map(([key, value]) => [key, key === 'source' ? value : Number(value)]));
    onSaved(await sendJson('PATCH', TASK, patch));
  }, {
    validate: (values, changes) => {
      const errors = {};
      for (const name of durations) {
        if (!(name in changes)) continue;
        const error = numberError(values[name], 10, 3600);
        if (error) errors[name] = error;
      }
      for (const name of thresholds) {
        const value = Number(values[name]);
        if (!(value > 0 && value < 100)) errors[name] = t('请输入大于 0 且小于 100 的百分比。');
      }
      if (Number(values.low_percent) >= Number(values.high_percent)) errors.pair = pairError;
      return errors;
    },
    matchField: (detail) => detail.startsWith('任务检测阈值') ? 'pair' : undefined,
  });

  return <SettingsForm title={t('任务检测')} form={form}>
    <div className="settings-row"><span>{t('来源')}</span>
      <Segmented label={t('来源')} value={form.values.source} onChange={(source) => form.change({ source })} options={[
        { value: 'auto', label: t('自动') }, { value: 'cpu', label: t('CPU') }, { value: 'gpu', label: t('GPU') },
      ]} />
    </div>
    <SettingsError>{form.errors.source}</SettingsError>
    {['high', 'low'].map((level) => <div className="host-setup-grid" key={level}>
      <SettingsNumber label={level === 'high' ? t('高负载') : t('低负载')} form={form}
        name={`${level}_percent`} min={0} max={100} bounds={t('大于 0%，小于 100%')} />
      <SettingsNumber label={level === 'high' ? t('高负载持续时间') : t('低负载持续时间')} form={form}
        name={`${level}_seconds`} min={10} max={3600} unit={t('秒')} />
    </div>)}
    <SettingsError>{form.errors.pair || (form.dirty && form.values.low_percent && form.values.high_percent
      && Number(form.values.low_percent) >= Number(form.values.high_percent) ? pairError : '')}</SettingsError>
  </SettingsForm>;
}

const maskedSecret = () => t('••••••••（已配置）');

export function NotificationSettings({ webhook, revision, saveConfig, cooldown, setCooldown }) {
  const [replaceJson, setReplaceJson] = useState(false);
  const [barkAdvanced, setBarkAdvanced] = useState(false);
  const [testResult, setTestResult] = useState(null);
  const [testing, setTesting] = useState(false);
  const testRequest = useRef(0);

  useEffect(() => {
    setTesting(false);
    setTestResult(null);
    return () => { testRequest.current += 1; };
  }, [revision]);

  useEffect(() => {
    if (!cooldown) return undefined;
    const timer = setTimeout(() => setCooldown(0), Math.max(0, cooldown - Date.now()));
    return () => clearTimeout(timer);
  }, [cooldown, setCooldown]);

  const form = useSettingsDraft({
    kind: webhook.kind, timeout_seconds: String(webhook.timeout_seconds),
    daily_briefing_time: webhook.daily_briefing_time ?? '', device_key: '', bark_url_template: '', json_url: '',
  }, async (patch) => {
    testRequest.current += 1;
    setTesting(false);
    setTestResult(null);
    await saveConfig({ webhook: patch });
    setReplaceJson(false);
  }, {
    toPatch: (changes, { kind }) => {
      const { device_key, bark_url_template, json_url, daily_briefing_time, ...patch } = changes;
      if ('timeout_seconds' in patch) patch.timeout_seconds = Number(patch.timeout_seconds);
      if (kind === 'bark') {
        if (device_key?.trim()) patch.device_key = device_key.trim();
        if (bark_url_template?.trim()) patch.bark_url_template = bark_url_template.trim();
        if (daily_briefing_time !== undefined) patch.daily_briefing_time = daily_briefing_time || null;
      }
      if (json_url === null) patch.json_url = null;
      if (kind === 'json' && json_url?.trim()) patch.json_url = json_url.trim();
      return patch;
    },
    validate: (values, changes) => {
      const errors = {};
      if ('timeout_seconds' in changes) {
        const error = numberError(values.timeout_seconds, 1, 30);
        if (error) errors.timeout_seconds = error;
      }
      if (values.kind === 'bark') {
        if (values.device_key.trim() && values.bark_url_template.trim()) {
          errors.bark_url_template = t('请只填写 Bark Device Key 或自定义模板中的一项');
        } else if (!webhook.has_key && !values.device_key.trim() && !values.bark_url_template.trim()) {
          errors.device_key = t('请输入 Bark 设备密钥或自定义模板。');
        }
      }
      if (values.kind === 'json' && !values.json_url?.trim() && (!webhook.json_url_configured || values.json_url === null)) {
        errors.json_url = t('请输入 JSON Webhook 地址。');
      }
      return errors;
    },
    matchField: (detail) => {
      if (detail.startsWith('webhook.timeout_seconds')) return 'timeout_seconds';
      if (detail.startsWith('Bark 模板') || detail.startsWith('请只填写 Bark')) return 'bark_url_template';
      if (detail.startsWith('Bark Device Key')) return 'device_key';
      if (detail.startsWith('通知配置无效') && form.values.kind === 'json' && form.values.json_url) return 'json_url';
      return undefined;
    },
  });
  useLayoutEffect(() => {
    if (form.errors.bark_url_template) setBarkAdvanced(true);
  }, [form.errors.bark_url_template]);
  const { kind, json_url } = form.values;
  const showJsonInput = replaceJson || !webhook.json_url_configured || json_url === null;
  const codes = {
    disabled: t('请先保存并启用通知推送。'),
    rate_limited: t('测试过于频繁，请稍后重试。'),
    timeout: t('测试通知超时，请检查连接或延长超时。'),
    delivery_failed: t('测试通知发送失败，请检查推送地址或凭据。'),
  };
  const testFailure = t('无法发送测试通知，请重试。');

  async function testNotification() {
    const id = ++testRequest.current;
    setTesting(true);
    setCooldown(Date.now() + 10_000);
    setTestResult(null);
    try {
      const { ok, code } = await sendJson('POST', '/api/setup/notifications/test', {}, { timeoutMs: 35_000 });
      if (id !== testRequest.current) return;
      setTestResult(ok ? { ok, message: t('测试推送已发送') } : { message: codes[code] ?? testFailure });
    } catch (failure) {
      if (id === testRequest.current) setTestResult({ message: codes[failure.code] ?? testFailure });
    } finally {
      if (id === testRequest.current) setTesting(false);
    }
  }

  return <SettingsForm title={t('通知推送')} form={form} actions={<Button onClick={testNotification}
    disabled={testing || cooldown > Date.now() || form.dirty || webhook.kind === 'disabled'}>{t('发送测试通知')}</Button>}>
    <div className="settings-row"><span>{t('推送方式')}</span>
      <Segmented label={t('推送方式')} value={kind} onChange={(value) => form.change({ kind: value })} options={[
        { value: 'disabled', label: t('关闭') }, { value: 'bark', label: t('Bark') }, { value: 'json', label: t('JSON Webhook') },
      ]} />
    </div>
    {kind === 'bark' && <>
      <SettingsField label={t('Bark 设备密钥')} type="password" autoComplete="off"
        placeholder={webhook.has_key ? maskedSecret() : undefined} value={form.values.device_key} error={form.errors.device_key}
        onChange={(event) => form.change({ device_key: event.target.value })} />
      <details className="config-settings-disclosure" open={barkAdvanced}
        onToggle={(event) => setBarkAdvanced(event.currentTarget.open)}>
        <summary>{t('高级：自定义模板')}</summary>
        <SettingsField label={t('Bark 模板')} type="password" autoComplete="off" value={form.values.bark_url_template}
          placeholder={webhook.has_key ? maskedSecret() : undefined} error={form.errors.bark_url_template}
          hint={t('模板包含 {title} 和 {body}。')}
          onChange={(event) => form.change({ bark_url_template: event.target.value })} />
      </details>
    </>}
    {kind === 'json' && (showJsonInput ? <>
      <SettingsField label={t('JSON Webhook 地址')} type="url" autoComplete="off" value={json_url ?? ''}
        error={form.errors.json_url} onChange={(event) => form.change({ json_url: event.target.value })} />
      {webhook.json_url_configured && <div className="host-setup-actions"><Button onClick={() => {
        form.change({ json_url: '' });
        setReplaceJson(false);
      }}>{t('取消')}</Button></div>}
    </> : <div className="settings-row config-settings-destination">
      <span>{t('已设置 · {p1}', { p1: webhook.json_url_host })}</span>
      <div className="host-setup-actions">
        <Button onClick={() => setReplaceJson(true)}>{t('更换')}</Button>
        <Button onClick={() => form.change({ kind: 'disabled', json_url: null })}>{t('清除')}</Button>
      </div>
      <SettingsError>{form.errors.json_url}</SettingsError>
    </div>)}
    {kind !== 'json' && json_url === null && <div className="host-setup-actions">
      <p className="muted">{t('保存时将清除 JSON Webhook 地址。')}</p>
      <Button onClick={() => form.change({ kind: 'json', json_url: '' })}>{t('撤销')}</Button>
    </div>}
    <SettingsField label={t('每日简报推送时间（仅 Bark）')} type="time" value={kind === 'bark' ? form.values.daily_briefing_time : webhook.daily_briefing_time ?? ''}
      disabled={kind !== 'bark'}
      error={form.errors.daily_briefing_time} onChange={(event) => form.change({ daily_briefing_time: event.target.value })} />
    <SettingsNumber label={t('超时')} form={form} name="timeout_seconds" min={1} max={30} unit={t('秒')} />
    <p className="muted">{t('重启 Vitals 后生效。测试使用已保存的推送设置。')}</p>
    {testResult?.ok ? <p className="feedback" role="status">{testResult.message}</p> : <SettingsError>{testResult?.message}</SettingsError>}
  </SettingsForm>;
}

function currenciesFrom(catalog) {
  if (Array.isArray(catalog)) return catalog.map((entry) => typeof entry === 'string' ? entry : entry?.code)
    .filter((code) => /^[A-Z]{3}$/.test(code));
  return Object.keys(catalog ?? {}).filter((code) => /^[A-Z]{3}$/.test(code));
}

export function RatesSettings({ resource }) {
  return <SettingsLoad resource={resource}>
    {resource.data && <RatesForm settings={resource.data} onSaved={resource.setData} reload={resource.reload} />}
  </SettingsLoad>;
}

const currencyCode = /^[A-Z]{3}$/;

function RatesForm({ settings, onSaved, reload }) {
  const [newCurrency, setNewCurrency] = useState('');
  const [addError, setAddError] = useState('');
  const catalog = currenciesFrom(settings.currencies ?? settings.currency_catalog);
  const normalizeCode = (code) => code.trim().toUpperCase();
  const form = useSettingsDraft({ base_currency: settings.base_currency, target_currencies: settings.target_currencies }, async (changes, _, revision) => {
    const patch = { ...changes };
    if ('base_currency' in patch) patch.base_currency = normalizeCode(patch.base_currency);
    if ('target_currencies' in patch) patch.revision = revision;
    const result = await sendJson('PATCH', RATES, patch);
    onSaved((previous) => ({ ...previous, ...result }));
  }, {
    replacement: ['target_currencies'], revision: settings.revision, reload,
    validate: ({ base_currency, target_currencies }) => {
      if (!currencyCode.test(normalizeCode(base_currency))) return { base_currency: t('请使用三位币种代码') };
      if (!target_currencies.length) return { target_currencies: t('至少需要 {p1} 项。', { p1: 1 }) };
      if (target_currencies.includes(normalizeCode(base_currency))) {
        return { target_currencies: t('目标币种不能与基准币种相同') };
      }
      return {};
    },
    matchField: (detail) => {
      if (detail.startsWith('汇率服务不支持所选基准币种')) return 'base_currency';
      if (detail.startsWith('target_currencies') || detail.startsWith('目标币种')) return 'target_currencies';
      return undefined;
    },
  });
  const { base_currency, target_currencies } = form.values;
  const changeTargets = (targets) => {
    form.change({ target_currencies: targets });
    setAddError('');
  };
  function add() {
    const code = normalizeCode(newCurrency);
    if (!currencyCode.test(code)) setAddError(t('请使用三位币种代码'));
    else if (code === normalizeCode(base_currency)) setAddError(t('目标币种不能与基准币种相同'));
    else if (target_currencies.includes(code)) setAddError(t('目标币种不可重复'));
    else {
      changeTargets([...target_currencies, code]);
      setNewCurrency('');
    }
  }
  function move(index, offset) {
    const targets = [...target_currencies];
    [targets[index], targets[index + offset]] = [targets[index + offset], targets[index]];
    changeTargets(targets);
  }

  return <SettingsForm title={t('汇率')} form={form}>
    {catalog.length ? <SettingsField as="select" label={t('基准货币')} value={base_currency} error={form.errors.base_currency}
      onChange={(event) => form.change({ base_currency: event.target.value })}>
      {[...new Set([settings.base_currency, ...catalog])].map((code) => <option key={code}>{code}</option>)}
    </SettingsField> : <SettingsField label={t('基准货币')} value={base_currency} error={form.errors.base_currency}
      maxLength={3} hint={t('三个英文字母，例如 CAD。')} onChange={(event) => form.change({ base_currency: event.target.value.toUpperCase() })} />}
    <fieldset className="config-settings-group">
      <legend>{t('目标货币')}</legend>
      <ol className="config-settings-currencies">
        {target_currencies.map((code, index) => <li className="settings-row" key={code}>
          <span>{code}</span>
          <div className="overview-settings-move">
            <IconButton label={t('上移 {p1}', { p1: code })} disabled={index === 0} onClick={() => move(index, -1)}><ArrowUp size={16} aria-hidden="true" /></IconButton>
            <IconButton label={t('下移 {p1}', { p1: code })} disabled={index === target_currencies.length - 1} onClick={() => move(index, 1)}><ArrowDown size={16} aria-hidden="true" /></IconButton>
            <IconButton label={t('删除 {p1}', { p1: code })} onClick={() => changeTargets(target_currencies.filter((item) => item !== code))}><Trash2 size={16} aria-hidden="true" /></IconButton>
          </div>
        </li>)}
      </ol>
      <div className="config-settings-add-currency">
        <SettingsField label={t('目标货币代码')} maxLength={3} value={newCurrency} disabled={target_currencies.length >= 12}
          onChange={(event) => { setNewCurrency(event.target.value.toUpperCase()); setAddError(''); }}
          onKeyDown={(event) => { if (event.key === 'Enter') { event.preventDefault(); add(); } }} />
        <Button disabled={!newCurrency.trim() || target_currencies.length >= 12} onClick={add}>{t('添加')}</Button>
      </div>
      <small className="muted">{t('最多允许 {p1} 项。', { p1: 12 })}</small>
      <SettingsError>{addError || form.errors.target_currencies}</SettingsError>
    </fieldset>
    <p className="muted">{t('重启 Vitals 后生效。')}</p>
  </SettingsForm>;
}
