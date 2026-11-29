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

/**
 * Why a macOS target can't receive Deck keystrokes: 'disabled' (Mac-local switch off) or
 * 'permission' (macOS hasn't granted PostEvent). Missing fields mean unknown and never block.
 */
export function keyboardBlockReason(target) {
  if (targetOs(target) !== 'macos') return null;
  const permissions = target.snapshot?.permissions ?? target.permissions;
  if (permissions?.keyboard_control_enabled === false) return 'disabled';
  if (permissions?.post_event === false) return 'permission';
  return null;
}

export function keyboardBlocked(target) {
  return keyboardBlockReason(target) !== null;
}

/** The target's OS: agents report `os`, the hub reports `platform`. */
export function targetOs(target) {
  return target?.os ?? target?.platform ?? null;
}

/** Capabilities a target reports, or null when unknown (older hub/agent): unknown never hides a feature. */
export function targetCapabilities(target) {
  const capabilities = target?.device_id === HUB_DEVICE_ID ? target?.capabilities : target?.snapshot?.capabilities;
  return Array.isArray(capabilities) ? capabilities : null;
}

export function supports(target, capability) {
  const capabilities = targetCapabilities(target);
  return capabilities === null || capabilities.includes(capability);
}

/** Like supports(), but unknown counts as unsupported: for features that only exist on v3.3+ hosts. */
export function reports(target, capability) {
  return Boolean(targetCapabilities(target)?.includes(capability));
}

/** Live system state a target reports (appearance, dnd), from the agent snapshot or the hub's system info. */
export function targetState(target) {
  const source = target?.device_id === HUB_DEVICE_ID ? target : target?.snapshot;
  return { appearance: source?.appearance ?? null, dnd: typeof source?.dnd === 'boolean' ? source.dnd : null };
}

/** Reported macOS privacy permissions as [key, granted] pairs, skipping unknown values. Keyboard control lives in desktop settings. */
export function reportedPermissions(device) {
  const permissions = device?.os === 'macos' ? device.snapshot?.permissions : null;
  return ['screen_recording'].filter((key) => typeof permissions?.[key] === 'boolean')
    .map((key) => [key, permissions[key]]);
}
