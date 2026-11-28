export const HUB_DEVICE_ID = 'hub';

export function reportedDevices(report, aliasData, queryError) {
  return (report?.devices ?? []).map((item) => ({
    ...item,
    name: aliasData?.aliases?.[item.device_id] ?? (aliasData ? item.snapshot.name : item.name),
    online: item.online && !queryError,
    statusUnknown: Boolean(queryError) || typeof item.online !== 'boolean',
  }));
}

export function controlDevice(id, devices, aliases = {}) {
  if (id === HUB_DEVICE_ID) return null;
  return devices.find((item) => item.device_id === id)
    ?? { device_id: id, name: aliases[id] ?? id, online: false, statusUnknown: true };
}

export function deckTarget(id, hub, devices) {
  const selected = controlDevice(id, devices);
  return selected && (selected.online || selected.statusUnknown) ? selected : hub;
}

/** Deck actions that post keyboard events on the target and need macOS input permission. */
export const KEYBOARD_ACTIONS = new Set(['hotkey', 'preset', 'text']);

export function usesKeyboard(tile) {
  return Boolean(tile?.steps?.some((step) => KEYBOARD_ACTIONS.has(step?.action?.id)));
}

/** True only when a macOS agent reports post_event === false; a missing field means unknown and never blocks. */
export function keyboardBlocked(target) {
  return target?.os === 'macos' && target.snapshot?.permissions?.post_event === false;
}

/** Reported macOS privacy permissions as [key, granted] pairs, skipping unknown values. */
export function reportedPermissions(device) {
  const permissions = device?.os === 'macos' ? device.snapshot?.permissions : null;
  return ['post_event', 'screen_recording'].filter((key) => typeof permissions?.[key] === 'boolean')
    .map((key) => [key, permissions[key]]);
}
