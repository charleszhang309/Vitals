import { useEffect, useId, useState } from 'react';
import { request } from './api.js';
import { t } from './i18n/messages.js';
import { Button } from './ui.jsx';

export function useSettingsResource(path) {
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!path) return undefined;
    const controller = new AbortController();
    request(path, { signal: controller.signal }).then((result) => {
      if (!controller.signal.aborted) setData(result);
    }).catch((failure) => {
      if (!controller.signal.aborted) setError(failure.message);
    });
    return () => controller.abort();
  }, [path, attempt]);
  return { data, setData, error, retry: () => { setError(''); setAttempt((count) => count + 1); } };
}

export function SettingsLoad({ resource, children }) {
  return resource.data ? children : resource.error ? <div className="host-setup-actions">
    <SettingsError>{resource.error}</SettingsError>
    <Button onClick={resource.retry}>{t('重试')}</Button>
  </div> : <p className="muted" role="status">{t('正在读取…')}</p>;
}

function issueMessage({ msg, type, ctx = {} }) {
  if (type === 'greater_than' || type === 'greater_than_equal') {
    return t(type === 'greater_than' ? '数值须大于 {p1}。' : '数值须至少为 {p1}。', { p1: ctx.gt ?? ctx.ge });
  }
  if (type === 'less_than' || type === 'less_than_equal') {
    return t(type === 'less_than' ? '数值须小于 {p1}。' : '数值最多为 {p1}。', { p1: ctx.lt ?? ctx.le });
  }
  if (type === 'too_short' || type === 'too_long') {
    return t(type === 'too_short' ? '至少需要 {p1} 项。' : '最多允许 {p1} 项。', { p1: ctx.min_length ?? ctx.max_length });
  }
  return type === 'value_error' ? t(msg.replace(/^Value error, /, '')) : t('请检查此字段的格式。');
}

function saveErrors(failure, matchField) {
  if (Array.isArray(failure.detail)) {
    return Object.fromEntries(failure.detail.map((issue) => {
      const path = issue.loc.filter((part) => part !== 'body').join('.');
      return [matchField(path, failure) || path || 'form', issueMessage(issue)];
    }));
  }
  const detail = typeof failure.detail === 'string' ? failure.detail : failure.message;
  return { [matchField(detail, failure) || 'form']: failure.message };
}

export function useSettingsDraft(saved, submit, { validate = () => ({}), matchField = () => undefined } = {}) {
  const [edits, setEdits] = useState({});
  const [errors, setErrors] = useState({});
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState(false);
  const values = { ...saved, ...edits };
  const changes = Object.fromEntries(Object.entries(edits).filter(([key, value]) =>
    JSON.stringify(value) !== JSON.stringify(saved[key])));

  function change(patch) {
    setEdits((previous) => ({ ...previous, ...patch }));
    setNotice(false);
    setErrors({});
  }

  function accept(keys) {
    setEdits((previous) => Object.fromEntries(Object.entries(previous).filter(([key]) => !keys.includes(key))));
  }

  async function save(event) {
    event.preventDefault();
    if (busy || !Object.keys(changes).length) return;
    const problems = validate(values, changes);
    setErrors(problems);
    if (Object.keys(problems).length) return;
    setBusy(true);
    try {
      await submit(changes, accept);
      setEdits({});
      setNotice(true);
    } catch (failure) {
      setErrors(saveErrors(failure, matchField));
    } finally {
      setBusy(false);
    }
  }

  return { values, change, errors, notice, busy, dirty: Object.keys(changes).length > 0, save };
}

export function SettingsError({ children, id }) {
  return children && <p className="feedback error" role="alert" id={id}>{children}</p>;
}

export function SettingsForm({ title, form, children, actions }) {
  const titleId = useId();
  return <form className="settings-subsection host-setup-section config-settings" aria-labelledby={titleId}
    onSubmit={form.save} noValidate>
    <h3 id={titleId}>{title}</h3>
    <fieldset className="config-settings-fields" disabled={form.busy}>
      {children}
      <div className="host-setup-actions">
        <Button type="submit" disabled={!form.dirty || form.busy}>{form.busy ? t('正在保存…') : t('保存')}</Button>
        {actions}
        {form.notice && <p className="feedback" role="status">{t('已保存')}</p>}
      </div>
      <SettingsError>{form.errors.form}</SettingsError>
    </fieldset>
  </form>;
}

export function SettingsField({ label, hint, error, as: Control = 'input', children, ...props }) {
  const id = useId();
  return <div className="config-settings-field">
    <label className="host-setup-field">
      <span>{label}</span>
      <Control {...props} aria-invalid={error ? true : undefined}
        aria-describedby={[hint && `${id}-hint`, error && `${id}-error`].filter(Boolean).join(' ') || undefined}>
        {children}
      </Control>
    </label>
    {hint && <small className="muted" id={`${id}-hint`}>{hint}</small>}
    <SettingsError id={`${id}-error`}>{error}</SettingsError>
  </div>;
}

export function SettingsNumber({ form, name, min, max, step = 'any', unit = '', bounds, ...props }) {
  return <SettingsField {...props} type="number" min={min} max={max} step={step}
    value={form.values[name]} error={form.errors[name]}
    hint={bounds || t('{p1}–{p2} {p3}', { p1: min, p2: max, p3: unit }).trim()}
    onChange={(event) => form.change({ [name]: event.target.value })} />;
}

export function numberError(value, min, max, integer = false) {
  const number = Number(value);
  if (value === '' || !Number.isFinite(number) || number < min || number > max || (integer && !Number.isInteger(number))) {
    return t(integer ? '请输入 {p1} 到 {p2} 之间的整数。' : '请输入 {p1} 到 {p2} 之间的数值。', { p1: min, p2: max });
  }
  return '';
}
