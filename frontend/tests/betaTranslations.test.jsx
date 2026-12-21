import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import AiInstructions from '../src/AiInstructions.jsx';
import { setLocale, t } from '../src/i18n/messages.js';

beforeEach(() => setLocale('en-US'));

it('translates the Deck conflict action and the two language labels', () => {
  expect(t('重新载入')).toBe('Reload');
  expect(t('简体中文')).toBe('Simplified Chinese');
  expect(t('中 / EN')).toBe('ZH / EN');
});

it.each([
  ['GET', 409, '无法读取已保存的 AI 指令。', 'Couldn’t read the saved AI instructions.'],
  ['PUT', 422, 'AI 指令必须是有效的 UTF-8 文本，不能为空，且不能超过 32 KiB。',
    'AI instructions must be valid UTF-8 text, be nonempty, and be at most 32 KiB.'],
  ['PUT', 409, '无法保存 AI 指令，请检查数据目录后重试。',
    'Couldn’t save AI instructions. Check the data directory and try again.'],
  ['DELETE', 409, '无法恢复内置 AI 指令，请检查数据目录后重试。',
    'Couldn’t restore the built-in AI instructions. Check the data directory and try again.'],
])('shows the English AI Instructions error returned by %s (%i)', async (method, status, detail, translated) => {
  vi.stubGlobal('fetch', vi.fn(async (url, options) => (options.method ?? 'GET') === method
    ? Response.json({ detail }, { status })
    : Response.json({ content: 'Instructions', default_content: 'Defaults', customized: true, max_bytes: 32768 })));
  render(<AiInstructions />);
  if (method === 'PUT') {
    await screen.findByDisplayValue('Instructions');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Revised instructions' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save instructions' }));
  } else if (method === 'DELETE') {
    fireEvent.click(await screen.findByRole('button', { name: 'Restore built-in' }));
    fireEvent.click(screen.getByRole('button', { name: 'Restore now?' }));
  }
  expect((await screen.findByRole('alert')).textContent).toBe(translated);
});
