import { Component, useId } from 'react';
import { AlertTriangle, ArrowLeft, RefreshCw } from 'lucide-react';
import { t } from './i18n/messages.js';
import { isChunkLoadError } from './lazyWithRetry.js';
import { Button, Modal } from './ui.jsx';
import './recovery.css';

export default class ErrorBoundary extends Component {
  state = { failed: false, error: null };

  static getDerivedStateFromError(error) {
    return { failed: true, error };
  }

  componentDidCatch(error, info) {
    console.error('[Vitals] Component error', error, info.componentStack);
  }

  componentDidUpdate(previousProps, previousState) {
    if (!this.state.failed || !previousState.failed) return;
    const previous = previousProps.resetKeys ?? [];
    const current = this.props.resetKeys ?? [];
    if (current.length !== previous.length || current.some((key, i) => !Object.is(key, previous[i]))) {
      this.reset();
    }
  }

  reset = () => {
    this.props.onReset?.();
    this.setState({ failed: false, error: null });
  };

  render() {
    if (!this.state.failed) return this.props.children;
    const { error } = this.state;
    const props = { error, reset: this.reset, chunk: isChunkLoadError(error) };
    return this.props.fallback ? this.props.fallback(props) : <CrashNotice {...props} />;
  }
}

export function CrashNotice({ chunk, reset, onBack, fullViewport, reloadOnly, overlay }) {
  const id = useId();
  const title = t('此部分出现问题');
  const actions = <div className="recovery-actions">
    {!chunk && !reloadOnly && <Button className="primary-button" onClick={reset}>
      <RefreshCw size={16} aria-hidden="true" />{t('重试')}
    </Button>}
    <Button className={chunk || reloadOnly ? 'primary-button' : ''} onClick={() => window.location.reload()}>
      <RefreshCw size={16} aria-hidden="true" />{t('重新加载')}
    </Button>
    {onBack && <Button onClick={onBack}><ArrowLeft size={16} aria-hidden="true" />{t('返回')}</Button>}
  </div>;

  const content = <>
    <AlertTriangle className="recovery-icon" size={24} aria-hidden="true" />
    {!overlay && <h2>{title}</h2>}
    {(chunk || !reloadOnly) && <p role="alert">{chunk
      ? t('Vitals 已更新，需要重新加载以获取最新界面。')
      : t('界面的这一部分暂时无法显示，其余功能不受影响。')}</p>}
    {actions}
  </>;

  if (overlay) return <Modal id={id} title={title} onClose={onBack} className="recovery-dialog">
    <div className="recovery-content">{content}</div>
  </Modal>;
  return <div className={fullViewport ? 'recovery-container recovery-viewport' : 'recovery-container'}>
    <section className="surface panel recovery-content">{content}</section>
  </div>;
}

export function SectionBoundary({ children, resetKeys, onReset, ...noticeProps }) {
  return <ErrorBoundary resetKeys={resetKeys} onReset={onReset}
    fallback={(state) => <CrashNotice {...state} {...noticeProps} />}>{children}</ErrorBoundary>;
}

export function ChartBoundary({ children, resetKeys }) {
  return <ErrorBoundary resetKeys={resetKeys} fallback={({ chunk }) => <div className="chart-recovery" role="alert">
    <span>{t('图表暂时无法显示')}</span>
    {chunk && <Button onClick={() => window.location.reload()}>{t('重新加载')}</Button>}
  </div>}>{children}</ErrorBoundary>;
}
