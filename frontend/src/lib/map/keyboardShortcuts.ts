const TEXT_CONTROLS =
  'input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="combobox"], [role="textbox"], [role="listbox"], [role="slider"], [role="spinbutton"]';
const ACTIVATABLE = 'button, a, [role="button"], [role="tab"], [role="radio"]';

/**
 * Window shortcuts must leave native controls and handled events alone. Buttons and links only
 * consume Enter, Space, and (inside tabs/radio groups) arrows, so single-character shortcuts such
 * as `F` or `1`–`4` still work after clicking one.
 */
export function ignoresWindowShortcut(event: KeyboardEvent): boolean {
  if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return true;
  if (!(event.target instanceof Element)) return false;
  if (event.target.closest(TEXT_CONTROLS)) return true;
  const character = event.key.length === 1 && event.key !== ' ';
  return !character && Boolean(event.target.closest(ACTIVATABLE));
}
