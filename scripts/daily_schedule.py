#!/usr/bin/env python3
"""Read-only checks for today's Taiwan research and delivery state."""
import hashlib
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

TW = timezone(timedelta(hours=8))


def read(root, name):
    try:
        return json.loads((root / name).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def status(root, today):
    latest = read(root, 'data/latest.json')
    history = read(root, f'data/history/{today}.json')
    analysis = latest.get('date') == today and history.get('date') == today
    materials = read(root, 'data/materials.json')
    outlooks = read(root, 'data/material-outlooks.json')
    try:
        generated = datetime.fromisoformat(outlooks.get('generated_at', ''))
        current = (generated.tzinfo is not None and (outlooks.get('research_date') or generated.astimezone(TW).date().isoformat()) == today)
    except (TypeError, ValueError):
        current = False
    research = bool(current and outlooks.get('failed_batches') == 0
                    and outlooks.get('total_items') == len(materials.get('items', []))
                    and outlooks.get('total_items', 0) > 0 and outlooks.get('covered_items', 0) > 0)
    report = read(root, 'data/report.json')
    stem = f'reports/steel-daily-{today}'
    paths = (stem + '.pptx', stem + '.pdf')
    hashes = ((report.get('content') or {}).get('sha256'), report.get('pdf_sha256'))
    ready = report.get('date') == today and (report.get('file'), report.get('pdf_file')) == paths
    if ready:
        try:
            ready = all(h and hashlib.sha256((root / p).read_bytes()).hexdigest() == h for p, h in zip(paths, hashes))
        except OSError:
            ready = False
    sent = read(root, 'data/notify-state.json')
    notifications = all((sent.get(channel) or {}).get('date') == today for channel in ('push', 'email'))
    return {'analysis': analysis, 'research': research, 'report': bool(ready), 'notifications': notifications}


def target_date(now, scheduled=True):
    local = now.astimezone(TW)
    day = local.date()
    if scheduled and local.hour == 23 and local.minute >= 50:
        day += timedelta(days=1)
    return day


def allow_scheduled(now, state):
    local = now.astimezone(TW)
    target = target_date(local)
    in_window = local.hour < 8 or (local.hour == 23 and local.minute >= 50)
    return target.weekday() < 5 and in_window and not all(state.values())


# GitHub supplies the cron expression and run creation time, not the nominal
# fire time. Match the latest plausible slot for the triggering expression.
CRON_SLOTS = {
    '53 15 * * 0-4': ((15, 53),),
    '47 16-22 * * 0-4': tuple((hour, 47) for hour in range(16, 23)),
}


class NoPlausibleSlot(ValueError):
    """A known cron cannot be attributed to an edition within the delay window."""


def resolve_edition(created_at, event, expression='', backup_target=''):
    if event == 'schedule':
        slots = CRON_SLOTS[expression]  # Unknown triggers are configuration errors.
        if created_at.utcoffset() is None:
            raise ValueError('Scheduled run creation time must include a timezone')
        created = created_at.astimezone(timezone.utc)
        midnight = created.replace(hour=0, minute=0, second=0, microsecond=0)
        for day in (midnight, midnight - timedelta(days=1)):
            if day.weekday() not in (6, 0, 1, 2, 3):
                continue
            for hour, minute in reversed(slots):
                slot = day.replace(hour=hour, minute=minute)
                if slot <= created and created - slot <= timedelta(hours=12):
                    return target_date(slot)
        raise NoPlausibleSlot(f'No plausible cron slot for {expression!r} at {created.isoformat()}')
    if event == 'backup':
        # Older deployed Workers did not provide the date.
        return date.fromisoformat(backup_target) if backup_target else target_date(created_at)
    return target_date(created_at, scheduled=False)


def gate_reason(now, target, state):
    if target.weekday() >= 5:
        return 'not-a-workday'
    # Do not replace a newer edition, but catch up after 08:00 on the same day.
    if target != target_date(now):
        return 'outside-edition'
    if all(state.values()):
        return 'already-complete'
    return 'incomplete-edition'


if __name__ == '__main__':
    now = datetime.now(TW)
    command = sys.argv[1]
    if command == 'workflow':
        event = os.environ['EVENT_NAME']
        created = datetime.fromisoformat(os.environ['RUN_CREATED_AT'].replace('Z', '+00:00'))
        try:
            edition = resolve_edition(created, event, os.environ.get('SCHEDULE_CRON', ''),
                                      os.environ.get('BACKUP_TARGET', ''))
        except NoPlausibleSlot as error:
            print(f'::warning::SteelWeb: skipping scheduled run: {error}', file=sys.stderr)
            print('target=')
            print('allowed=false')
            sys.exit(0)
        reason = (gate_reason(now, edition, status(Path('.'), edition.isoformat()))
                  if event in ('schedule', 'backup') else 'manual')
        print(f'SteelWeb: edition={edition} event={event} decision={reason}', file=sys.stderr)
        print(f'target={edition}')
        print(f"allowed={'true' if reason in ('manual', 'incomplete-edition') else 'false'}")
        sys.exit(0)
    scheduled = os.environ.get('EVENT_NAME') == 'schedule'
    target = os.environ.get('RESEARCH_DATE') or target_date(now, scheduled).isoformat()
    if command == 'target':
        print(target)
    else:
        state = status(Path('.'), target)
        if command == 'gate':
            print('true' if allow_scheduled(now, state) else 'false')
        elif command == 'ready':
            print('true' if state['analysis'] and state['research'] and state['report'] else 'false')
        else:
            print('true' if state[command] else 'false')
