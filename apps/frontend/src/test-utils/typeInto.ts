import { fireEvent } from '@testing-library/react';

/**
 * Replace a field's text as a browser reports it: a `type="number"` field whose
 * text is not a number has the value `''`, the same as an empty one. happy-dom
 * keeps the text.
 */
export function typeInto(field: HTMLElement, text: string): void {
  const reported =
    (field as HTMLInputElement).type === 'number' && !Number.isFinite(Number(text)) ? '' : text;
  fireEvent.change(field, { target: { value: reported } });
}
