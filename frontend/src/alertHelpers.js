function localDay(date) {
  return `${date.getFullYear()}-${date.getMonth() + 1}-${date.getDate()}`;
}

// History arrives newest first. Bucket it by the viewer's local calendar day.
export function groupAlertHistory(items, now = new Date()) {
  const today = localDay(now);
  const previousDay = new Date(now);
  previousDay.setDate(previousDay.getDate() - 1);
  const yesterday = localDay(previousDay);
  const groups = new Map();
  for (const item of items) {
    const date = new Date(item.created_at);
    if (!Number.isFinite(date.getTime())) continue;
    const day = localDay(date);
    if (!groups.has(day)) {
      const relative = day === today ? 'today' : day === yesterday ? 'yesterday' : null;
      groups.set(day, { day, date, relative, items: [] });
    }
    groups.get(day).items.push(item);
  }
  return [...groups.values()];
}

export function alertInputValue(key, value) {
  return key === 'cooldown_seconds' ? Number((value / 60).toFixed(4)) : value;
}

export function alertSettingValue(key, value) {
  return key === 'cooldown_seconds' ? Math.round(value * 60) : value;
}
