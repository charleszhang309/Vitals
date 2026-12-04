import { fireEvent, render, screen, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import ScreenshotControl from '../src/ScreenshotControl.jsx';
import { readFileSync } from 'node:fs';
import { t } from '../src/i18n/messages.js';

vi.mock('../src/api.js', () => ({ request: () => new Promise(() => {}) }));

it('keeps preview toolbar buttons at icon width inside the full-width quick-control grid', () => {
  const style = document.createElement('style');
  // jsdom does not lay out the top layer. Exercise the actual competing width
  // declarations against the mounted component rather than mocking coordinates.
  const selector = /(?:^|\n)([^{}\n]*(?:\.modal-header \.icon-button|\.quick-control-row[^{}\n]*\.button))\s*\{([^{}]*)\}/g;
  const styles = ['src/styles.css', 'src/views.css'].map((file) => readFileSync(file, 'utf8'));
  style.textContent = styles.flatMap((text) => Array.from(text.matchAll(selector),
    ([, rule, body]) => rule + ' {' + body + '}')).join('\n');
  document.head.append(style);
  try {
    render(<div className="quick-control-row remote-quick-row with-screenshot">
      <ScreenshotControl deviceId="mac" deviceName={'W'.repeat(96)} />
    </div>);
    const opener = screen.getByRole('button', { name: t('截图') });
    expect(getComputedStyle(opener).width).toBe('100%');
    fireEvent.click(opener);
    const dialog = within(screen.getByRole('dialog'));
    const close = dialog.getByRole('button', { name: t('关闭窗口') });
    close.focus();
    expect(document.activeElement).toBe(close);
    for (const button of dialog.getAllByRole('button')) expect(getComputedStyle(button).width).toBe('38px');
  } finally {
    style.remove();
  }
});
