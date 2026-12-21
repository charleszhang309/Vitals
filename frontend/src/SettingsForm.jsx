import { createContext, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { request } from './api.js';
import { t } from './i18n/messages.js';
import { Button } from './ui.jsx';

export const SettingsSessionContext = createContext(null);

function HostOnlyToast() {
  const [dialog, setDialog] = useState(null);
  useLayoutEffect(() => {
    const sync = () => setDialog([...document.querySelectorAll('dialog[open]:not([data-closing])')].at(-1) ?? null);
    sync();
    const observer = new MutationObserver(sync);
    observer.observe(document.body, { subtree: true, childList: true, attributes: true, attributeFilter: ['open', 'data-closing'] });
    return () => observer.disconnect();
  }, []);
  return createPortal(<div role="alert" className="surface settings-host-toast">{t('只能在主机上更改')}</div>, dialog ?? document.body);
}

export function SettingsSession({ resource, children }) {
  const [denied, setDenied] = useState(false);
  const replace = resource?.replace;
  const needsRefresh = useRef(true);
  useLayoutEffect(() => {
    if (resource?.data) needsRefresh.current = resource.data.host_session === true;
  }, [resource?.data]);
  useEffect(() => {
    let timeout;
    function handleDenied(event) {
      if (needsRefresh.current) {
        needsRefresh.current = false;
        replace?.(null);
      }
      if (!event.detail?.write) return;
      setDenied(true);
      clearTimeout(timeout);
      timeout = setTimeout(() => setDenied(false), 6000);
    }
    window.addEventListener('vitals:host-only', handleDenied);
    return () => {
      window.removeEventListener('vitals:host-only', handleDenied);
      clearTimeout(timeout);
    };
  }, [replace]);
  return <SettingsSessionContext.Provider value={resource?.data ?? null}>
    {children}
    {denied && <HostOnlyToast />}
  </SettingsSessionContext.Provider>;
}

export function useSettingsResource(path) {
  const [snapshot, setSnapshot] = useState(null);
  const pending = useRef(null);
  const scope = useMemo(() => ({ path }), [path]);
  const active = useRef(null);
  useLayoutEffect(() => {
    active.current = scope;
    setSnapshot(null);
    return () => { active.current = null; };
  }, [scope]);

  const reload = useCallback((reusePending = false) => {
    if (!path || active.current !== scope) return Promise.resolve(null);
    if (reusePending && pending.current?.path === path) return pending.current.result;
    pending.current?.controller.abort();
    const controller = new AbortController();
    const result = request(path, { signal: controller.signal }).then((data) => {
      if (controller.signal.aborted || active.current !== scope) return null;
      setSnapshot({ scope, data, error: '' });
      return data;
    }).catch((failure) => {
      if (!controller.signal.aborted && active.current === scope) setSnapshot((previous) => ({
        scope, data: previous?.scope === scope && failure.code !== 'host_only' ? previous.data : null, error: failure.message,
      }));
      return null;
    }).finally(() => {
      if (pending.current?.controller === controller) pending.current = null;
    });
    pending.current = { path, controller, result };
    return result;
  }, [path, scope]);

  useEffect(() => {
    if (!path) return undefined;
    const refresh = () => { if (document.visibilityState !== 'hidden') reload(true); };
    reload();
    window.addEventListener('focus', refresh);
    document.addEventListener('visibilitychange', refresh);
    return () => {
      window.removeEventListener('focus', refresh);
      document.removeEventListener('visibilitychange', refresh);
      pending.current?.controller.abort();
      pending.current = null;
    };
  }, [path, reload]);

  const setData = useCallback((update) => {
    if (active.current !== scope) return;
    pending.current?.controller.abort();
    pending.current = null;
    setSnapshot((previous) => ({
      scope, data: typeof update === 'function' ? update(previous?.data) : update, error: '',
    }));
  }, [scope]);

  const current = snapshot?.scope === scope ? snapshot : null;
  function retry() {
    setSnapshot(null);
    return reload();
  }
  return { data: current?.data ?? null, error: current?.error ?? '', setData, reload, retry };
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

const sameValue = (value, saved) => JSON.stringify(value) === JSON.stringify(saved);
const identity = (changes) => changes;

export function useSettingsDraft(saved, submit, {
  validate = () => ({}), matchField = () => undefined, toPatch = identity, replacement = [],
  discardOnConflict = [], revision, reload,
} = {}) {
  const [draft, setDraft] = useState({ edits: {}, revision: undefined });
  const [errors, setErrors] = useState({});
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [conflict, setConflict] = useState(null);
  const rawChanges = Object.fromEntries(Object.entries(draft.edits).filter(([key, value]) => !sameValue(value, saved[key])));
  const values = { ...saved, ...rawChanges };
  const changes = toPatch(rawChanges, values);
  const dirty = Object.keys(changes).length > 0;

  useEffect(() => {
    if (Object.keys(rawChanges).length === Object.keys(draft.edits).length) return;
    setDraft({ edits: rawChanges, revision: replacement.some((key) => key in rawChanges) ? draft.revision : undefined });
  }, [draft, rawChanges, replacement]);

  function change(patch) {
    setDraft((previous) => {
      const edits = Object.fromEntries(Object.entries({ ...previous.edits, ...patch })
        .filter(([key, value]) => !sameValue(value, saved[key])));
      return { edits, revision: replacement.some((key) => key in edits) ? previous.revision ?? revision : undefined };
    });
    setNotice('');
    setErrors({});
  }

  function accept(keys, savedRevision) {
    setDraft((previous) => {
      const edits = Object.fromEntries(Object.entries(previous.edits).filter(([key]) => !keys.includes(key)));
      return { edits, revision: replacement.some((key) => key in edits) ? savedRevision ?? previous.revision : undefined };
    });
  }

  async function save(event) {
    event.preventDefault();
    if (busy || !dirty || conflict) return;
    const problems = validate(values, changes);
    setErrors(problems);
    if (Object.keys(problems).length) return;
    setBusy(true);
    try {
      await submit(changes, accept, draft.revision ?? revision);
      setDraft({ edits: {}, revision: undefined });
      setNotice('已保存');
    } catch (failure) {
      const configChanged = failure.code === 'config_changed';
      const conflicted = failure.status === 409 && configChanged && discardOnConflict.some((key) => key in changes);
      if (conflicted) accept(discardOnConflict);
      const fresh = configChanged && reload ? await reload() : null;
      if (fresh) {
        const fields = replacement.filter(key => key in changes && ['fan_mapping', 'target_currencies'].includes(key));
        if (fields.length) setConflict({ fields, revision: fresh.revision });
        setDraft((previous) => ({
          ...previous,
          revision: replacement.some((key) => key in previous.edits) ? fresh.revision : undefined,
        }));
        setNotice(conflicted ? '其他设备已修改，已重新载入' : '设置已在其他设备上更改，已重新载入。');
      } else {
        setErrors(saveErrors(failure, matchField));
      }
    } finally {
      setBusy(false);
    }
  }

  function resolveConflict(keepDraft) {
    if (!keepDraft) accept(conflict.fields, conflict.revision);
    setConflict(null);
  }
  return { values, saved, change, errors, setErrors, notice, busy, dirty, save, conflict, resolveConflict };
}

export function SettingsError({ children, id }) {
  return children && <p className="feedback error" role="alert" id={id}>{children}</p>;
}

export function SettingsForm({ title, form, children, actions, className = '' }) {
  const titleId = useId();
  return <form className={`settings-subsection host-setup-section config-settings ${className}`} aria-labelledby={titleId}
    onSubmit={form.save} noValidate>
    <h3 id={titleId}>{title}</h3>
    <fieldset className="config-settings-fields" disabled={form.busy}>
      {children}
      {form.conflict && <div className="widget-detail-stack">
        <p>{t('请比较两个版本，选择要保留的列表。')}</p>
        {form.conflict.fields.map(key => {
          const describe = list => list.map(item => typeof item === 'string' ? item : [item.sensor, item.role].join(' · ')).join(', ') || '—';
          return <dl key={key}><dt>{t('其他设备的列表')}</dt><dd>{describe(form.saved[key])}</dd>
            <dt>{t('我的列表')}</dt><dd>{describe(form.values[key])}</dd></dl>;
        })}
        <div className="host-setup-actions">
          <Button onClick={() => form.resolveConflict(false)}>{t('采用其他设备的列表')}</Button>
          <Button onClick={() => form.resolveConflict(true)}>{t('保留我的列表')}</Button>
        </div>
      </div>}
      <div className="host-setup-actions">
        <Button type="submit" disabled={!form.dirty || form.busy || Boolean(form.conflict)}>{form.busy ? t('正在保存…') : t('保存')}</Button>
        {actions}
        {form.notice && <p className="feedback" role="status">{t(form.notice)}</p>}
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
