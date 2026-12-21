import { useState } from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it } from 'vitest';
import { DetailLink, Modal } from '../src/ui.jsx';

function DetailCard() {
  const [open, setOpen] = useState(false);
  return <>
    <DetailLink title="Tasks" onClick={() => setOpen(true)} />
    {open && <Modal id="tasks" title="Tasks" focusBodyOnOpen onClose={() => setOpen(false)} />}
  </>;
}

it('returns focus after Escape when the browser did not focus the clicked detail button', () => {
  render(<DetailCard />);
  const button = screen.getByRole('button');
  expect(document.activeElement).toBe(document.body);
  fireEvent.click(button);
  expect(screen.getByRole('dialog').contains(document.activeElement)).toBe(true);

  fireEvent.keyDown(document.activeElement, { key: 'Escape' });
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(document.activeElement).toBe(button);
});
