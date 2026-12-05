# Vitals 3.5.0 hub data backlog

Base revision `abf11d6`. “Already fixed” records an earlier fix present in the working tree. Test counts for this round appear in the delivery summary. Beta findings retain their original severity where the source assigned one.

## Final verification

The numbered findings refer to `codex-vf-s-data.result.md`. The four partial verdicts and the three new findings come from `codex-vf2-s-data.result.md`. R1–R7 use the preceding verification report’s regression numbering. Backend filenames in this section are relative to `backend/` unless another directory is given.

| Item | Severity | Source | Status | Files |
|---|---|---|---|---|
| Reminders can delete the rightful owner's hub todo | Major | VF2 new 1 | Fixed. The hub accepts edits for the mapped external ID even when an acknowledgement names a different row. The Mac keeps the observed reminder through the next scan. | `backend/reminders.py`, `mac_agent/reminders.py`, `backend/tests/test_fix4_reminders.py` |
| An iCloud child denies a create and the next child permits it | Major | VF2 new 2 | Fixed. A definite denial releases the attempted target. An uncertain previous write retains its binding until the original child can resolve the event. | `backend/calendar_sources.py`, `backend/tests/test_stage7.py` |
| Deck revision ceiling blocks a second restore or a lower-revision backup | Major | VF2 new 3 | Fixed. Staging and destination merge renumber extreme revisions. The restored layout remains editable. | `backend/backup_database.py`, `backend/deck.py`, `backend/tests/test_backup_portability.py` |
| Interrupted restore loses revocations | Blocker | Verify #1 | Already fixed. | `backup.py`, `backup_database.py` |
| Old Scratchpad confirmation deletes a reused ID after restore | Blocker | Verify #2 | Already fixed. | `scratchpad.py`, `ScratchpadPage.jsx` |
| A quoted device qualifier authorizes a personal-health read | Blocker | Verify #3 | Already fixed. | `ai_tools.py` |
| Legacy backup preview hides exporter omissions | Major | Verify #4 | Already fixed. | `backup.py`, `appearance.jsx` |
| Restore loses the approved Health import directory | Major | Verify #5 | Already fixed. | `backup_database.py`, `health.py` |
| Reminders acknowledgement conflicts disrupt sync | Major | Verify #6 | Fixed. Conflicting acknowledgements preserve the existing mapping and independent incoming edits. | `backend/reminders.py`, `mac_agent/reminders.py` |
| Accepted sleep timestamps can crash Health after restore | Major | Verify #7 | Already fixed. | `backup_database.py` |
| Failed alert-history write suppresses notification | Major | Verify #8 | Already fixed. | `monitor.py` |
| Paused legacy focus timer cannot resume | Major | Verify #9 | Already fixed. | `focus_timer.py`, `useFocusTimer.js` |
| Older Health export files starve later imports | Major | Verify #10 | Already fixed. | `health.py` |
| Chat attributes an earlier sleep session to last night | Major | Verify #11 | Already fixed. | `ai.py`, `ai_tools.py` |
| Legacy alert detail exposes a host-only threshold | Major | Verify #12 | Already fixed. | `alerts.py`, `alert_context.py` |
| Partial iCloud refresh discards cached events | Major | Verify #13 | Already fixed. | `calendar_sources.py`, `calendar_service.py` |
| Retrying a CalDAV create writes to a second child calendar | Major | Verify #14 | Fixed. New ZIPs carry CalDAV child bindings. Matching destination bindings take precedence on restore. | `calendar_sources.py`, `calendar_service.py`, `backup_database.py`, `main.py` |
| Scratchpad offers recipients unable to acknowledge | Major | Verify #15 | Already fixed. | `agents.py`, `scratchpad.py`, `ScratchpadPage.jsx` |
| Failed window-focus reconciliation leaves controls disabled | Major | Verify #16 | Already fixed. | `useTelemetry.js`, `useFocusTimer.js` |
| An unchanged FX quote resets forecast pagination | Minor | Verify #17 | Already fixed. | `dated_rate_history.py`, `backup.py` |
| Cached AI briefing recomputes the Health summary | Minor | Verify #18 | Already fixed. | `ai.py`, `health.py` |
| Clock correction leaves a stale focus countdown | Minor | Verify #19 | Already fixed. | `useFocusTimer.js` |
| Abandoned backup previews occupy disk | Minor | Verify #20 | Already fixed. | `backup.py` |
| Oversized numeric IDs return 500 | Minor | Verify #21 | Already fixed. | `scratchpad.py`, `alerts.py`, `life.py`, `expenses.py` |
| Alert sampling decodes grouped rows twice | Minor | Verify #22 | Already fixed. | `alert_context.py` |
| Repeated clipboard fetch converts the same image again | Minor | Verify #23 | Already fixed. | `scratchpad_clipboard.py`, `agents.py` |
| Untitled calendar event displays Chinese in English | Minor | Verify #24 | Already fixed. | `calendar_sources.py`, `CalendarWidget.jsx`, `en-US.js` |
| Stale acknowledgement overwrites an unrelated Mac reminder | Major | R1 · #6 | Fixed. A reused ID with an unverified revision cannot claim a reminder. Pending Mac creates persist a fresh marker. | `backend/reminders.py`, `mac_agent/reminders.py` |
| Losing Mac list creates a duplicate hub todo | Major | R2 · #6 | Already fixed. | `backend/reminders.py`, `mac_agent/reminders.py` |
| Explicit sleep comparison loses tool access | Minor | R3 · #3 | Fixed. Both health gates accept the noun-form comparison and reject the laptop comparison. | `ai_tools.py` |
| Post-write refresh inherits an exhausted deadline | Minor | R4 · #14 | Already fixed. | `calendar_sources.py` |
| Briefing stays pending after a stored wake time | Minor | R5 · #18 | Already fixed. | `ai.py`, `health.py` |
| Invalid remote images lose their specific error | Minor | R6 · #23 | Already fixed. | `scratchpad_clipboard.py`, `agents.py` |
| Editing an untitled event requires naming it | Minor | R7 · #24 | Already fixed. | `calendar_service.py`, `CalendarWidget.jsx` |

## Earlier beta findings and stable extras

The source labels below follow `codex-s-data.result.md`. Rows that recur in the verification table above retain their original source here.

| Item | Severity | Source | Status | Files |
|---|---|---|---|---|
| Restore Scratchpad deliveries and receipts | Blocker | Extra 1 · b5 data | Already fixed. | `backend/backup_database.py` |
| Restore the hub focus timer | Blocker | Extra 2 · b6 focus | Already fixed. | `backend/backup_database.py` |
| Restore exchange-rate quote dates | Blocker | Extra 2 · b6 polish | Already fixed. | `backend/backup_database.py`, `backend/dated_rate_history.py` |
| Invalidate a stale forecast after edits | Minor | Extra 3 · b5 life | Already fixed. | `backend/expenses.py`, `backend/rates.py`, `backend/dated_rate_history.py`, `backend/backup.py`, `frontend/src/ExpensesWidget.jsx` |
| Avoid serializing every subscription on the existing ledger refresh | Blocker | b6 polish | Already fixed. | `backend/expenses.py`, `frontend/src/TodayPage.jsx`, `frontend/src/ExpensesWidget.jsx` |
| Scale the 30-day forecast | Unrated | Extra 4 | Already fixed. | `backend/expenses.py`, `backend/tests/test_stable_data.py` |
| Scope alert lookups by device, kind, and time | Blocker | Extra 5 · b6 polish | Already fixed. | `backend/scratchpad.py`, `backend/alert_context.py` |
| Pair overnight sleep minutes with the main session | Unrated | Extra 6 | Already fixed. | `backend/health.py`, `backend/tests/test_stage4.py` |
| Count backup preview health days in the configured timezone | Minor | b5 data | Already fixed. | `backend/backup.py`, `backend/main.py` |
| Prevent restored alerts from mixing machines’ readings | Minor | b5 life | Already fixed. | `backend/backup_database.py`, `backend/scratchpad.py`, `backend/alert_context.py`, `frontend/src/AlertContext.jsx` |
| Preserve comma-containing mountpoints in grouped alerts | Minor | b6 polish | Already fixed. | `backend/monitor.py`, `backend/scratchpad.py`, `backend/alert_context.py`, `frontend/src/AlertContext.jsx` |
| Retain a custom idle focus duration after reload | Minor | b6 focus | Already fixed. | `frontend/src/useFocusTimer.js` |
| Verify receipt ownership through Tailscale Serve | Blocker | b5 data | Already fixed. | `backend/main.py`, `backend/agents.py`, `backend/scratchpad.py` |
| Bound backup preview disk and thread use | Blocker | b5 data | Already fixed. | `backend/backup.py` |
| Avoid writer locks on unchanged Scratchpad refreshes | Blocker | b5 data | Already fixed. | `backend/scratchpad_receipts.py` |
| Recover from locked preview files during cancellation or startup | Blocker | b5 data | Already fixed. | `backend/backup.py` |
| Avoid re-rendering every Scratchpad card on a keystroke | Blocker | b5 data | Already fixed. | `frontend/src/ScratchpadPage.jsx` |
| Offer a standalone browser as a Scratchpad recipient | Minor | b5 data · D1 | Not fixed. A standalone browser has no enrolled C2 recipient identity. | `backend/agents.py`, `frontend/src/ScratchpadPage.jsx` |
| Keep Collapse available after acknowledging a short note | Minor | b5 data | Already fixed. | `frontend/src/ScratchpadPage.jsx` |
| Bound dense alert-history memory | Blocker | b5 life | Already fixed. | `backend/alert_context.py` |
| Include intersecting disks or sensors in grouped history | Minor | b5 life | Already fixed. | `backend/alert_context.py` |
| Connect consecutive peripheral battery readings | Minor | b5 life | Already fixed. | `backend/alert_context.py` |
| Bound forecast response size and skip spending aggregation without a budget | Blocker | b5 life | Already fixed. | `backend/expenses.py` |
| Show the provider’s FX date after restart | Minor | b5 life | Already fixed. | `backend/dated_rate_history.py`, `backend/expenses.py` |
| Keep partial-budget projections consistent with the summary | Minor | b5 life | Already fixed. | `backend/expenses.py` |
| Suppress focus suggestions when a contributing calendar is stale | Minor | b5 life | Already fixed. | `frontend/src/FocusControls.jsx` |
| Show timer status alongside its event label | Minor | b5 life | Already fixed. | `frontend/src/Clock.jsx` |
| Preserve and retry a beta 5 timer after migration failure or clock skew | Blocker | b6 focus · verify | Already fixed. | `backend/focus_timer.py`, `frontend/src/useFocusTimer.js` |
| Sequence Deck focus mutations against confirmed state | Blocker | b6 focus · verify | Already fixed. | `frontend/src/DeckPage.jsx`, `frontend/src/useFocusTimer.js` |
| Start a different preset from a paused timer | Blocker | b6 focus · verify | Already fixed. | `backend/focus_timer.py`, `frontend/src/useFocusTimer.js` |
| Guard Deck Preview when focus synchronization drops | Blocker | b6 focus | Already fixed. | `frontend/src/DeckPage.jsx` |
| Recover the deadline worker after a SQLite lock | Blocker | b6 focus · verify | Already fixed. | `backend/focus_timer.py` |
| Keep hub controls usable after a conflicting migration | Blocker | b6 verify · verify2 | Already fixed. | `frontend/src/useFocusTimer.js` |
| Retry pending migration when the hub becomes idle | Blocker | b6 verify2 | Already fixed. | `frontend/src/useFocusTimer.js` |
| Expose manual retry while hub controls are ready | Blocker | b6 verify2 | Already fixed. | `frontend/src/FocusControls.jsx`, `frontend/src/useFocusTimer.js` |
| Recover from a transient idle-import failure | Blocker | b6 verify2 | Already fixed. | `frontend/src/useFocusTimer.js` |
| Resolve conflicting migration regression assertions | Unrated | b6 verify2 | Already fixed. | `frontend/tests/beta6FixFocus.test.jsx`, `frontend/tests/beta6Fix3Focus.test.jsx` |

## Release limitations

- Beta 1–4 ZIPs omit alert history. Beta 5–6 ZIPs omit Scratchpad deliveries. Beta 6 ZIPs also omit timer-import history and restore the active timer as idle. Upgrading the original database in place preserves those records.
- Earlier ZIPs omit CalDAV operation bindings. A fresh hub cannot recover those bindings from those archives. New ZIPs include them.
- After an uncertain CalDAV write, a retry needs access to the original child to establish whether the event exists.
- When a queued acknowledgement cannot prove the identity of an unmapped, restored todo, the Mac keeps the original reminder and creates a separate reminder for the restored todo.
- Scratchpad delivery requires an enrolled recipient. Standalone browsers can continue to use the shared Scratchpad.

