import { describe, expect, it } from 'vitest';
import { alertInputValue, alertSettingValue, groupAlertHistory } from '../src/alertHelpers.js';

function alert(id, month, day, hour, minute) {
  return { id, created_at: new Date(2026, month - 1, day, hour, minute).toISOString() };
}

describe('groupAlertHistory', () => {
  it('groups by local date across a month boundary and retains newest-first order', () => {
    const today = alert(4, 12, 1, 0, 1);
    const yesterday = [alert(3, 11, 30, 23, 59), alert(2, 11, 30, 5, 1)];
    const earlier = alert(1, 11, 29, 21, 12);
    const groups = groupAlertHistory([today, ...yesterday, earlier], new Date(2026, 11, 1, 0, 2));
    expect(groups.map(({ relative, items }) => [relative, items])).toEqual([
      ['today', [today]], ['yesterday', yesterday], [null, [earlier]],
    ]);
    expect(groups[2].date.getDate()).toBe(29);
  });

  it('returns an empty list when there are no dated rows', () => {
    expect(groupAlertHistory([])).toEqual([]);
    expect(groupAlertHistory([{ id: 1, created_at: 'invalid' }])).toEqual([]);
  });
});

describe('alert settings units', () => {
  it('converts cooldown seconds to minutes and saves minute edits as whole seconds', () => {
    expect(alertInputValue('cooldown_seconds', 1800)).toBe(30);
    expect(alertSettingValue('cooldown_seconds', 1.25)).toBe(75);
    expect(alertSettingValue('cooldown_seconds', alertInputValue('cooldown_seconds', 61))).toBe(61);
    expect(alertSettingValue('cooldown_seconds', 1440)).toBe(86400);
  });

  it('leaves other settings in their API units', () => {
    expect(alertInputValue('disk_free_gib', 1.5)).toBe(1.5);
    expect(alertSettingValue('temperature_seconds', 0)).toBe(0);
    expect(alertSettingValue('peripheral_battery_percent', 20)).toBe(20);
  });
});
