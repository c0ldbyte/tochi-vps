#!/usr/bin/env python3
"""Локальная статистика T3. Число токенов и квоты подписки считаются отдельно."""
import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3

from rotation_common import T3_DB, projection

HOME = Path.home()
CODEX_SESSIONS = HOME / '.t3/provider-state/codex/sessions'
CLAUDE_EVENT_LOGS = HOME / '.t3/userdata/logs/provider'
LIMIT_SCAN_DAYS = 3
LIMIT_TAIL_BYTES = 3_000_000
LIMIT_LABELS = {'five_hour': 'за 5 часов', 'seven_day': 'за неделю',
                'seven_day_overage_included': 'за неделю с перерасходом'}


def timestamp(value):
    try:
        moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return moment if moment.tzinfo else None
    except (ValueError, TypeError, AttributeError):
        return None


def local_time(stamp):
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).astimezone().isoformat(timespec='seconds')
    except (ValueError, OSError, OverflowError, TypeError):
        return None


def log_records(directory, pattern, now, warnings):
    """Ограничиваем чтение хвостом свежих логов. Сам текст в отчёт не попадает."""
    for path in directory.glob(pattern):
        try:
            if not path.is_file() or path.stat().st_mtime < now.timestamp() - LIMIT_SCAN_DAYS * 86400:
                continue
            with path.open('rb') as stream:
                stream.seek(0, 2)
                stream.seek(max(0, stream.tell() - LIMIT_TAIL_BYTES))
                for line in stream.read(LIMIT_TAIL_BYTES).decode('utf-8', 'replace').splitlines():
                    if 'rate_limit' not in line:
                        continue
                    try:
                        obj = json.loads(line[line.index('{'):])
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    at = timestamp(line[1:line.index(']')] if line.startswith('[') and ']' in line else obj.get('timestamp'))
                    if at and at <= now:
                        yield at, obj
        except OSError:
            warnings.add('Не удалось прочитать часть логов T3')


def limit_info(now, label, at, percent, reset):
    reset_at = local_time(reset)
    return {'label': label, 'used_percent': round(percent, 1), 'observed_at': local_time(at.timestamp()),
            'resets_at': reset if reset_at else None, 'resets_at_local': reset_at,
            'stale': bool((reset_at and reset <= now.timestamp()) or now - at > timedelta(days=1))}


def codex_usage(now, warnings, directory=None):
    latest = None
    for at, row in log_records(directory or CODEX_SESSIONS, '*/*/*/*.jsonl', now, warnings):
        payload = row.get('payload')
        limits = payload.get('rate_limits') if isinstance(payload, dict) else None
        if not isinstance(limits, dict) or (latest and at <= latest[0]):
            continue
        for name in ('primary', 'secondary'):
            window = limits.get(name)
            if not isinstance(window, dict) or window.get('window_minutes') != 10080:
                continue
            used = window.get('used_percent')
            if type(used) in (int, float) and math.isfinite(used):
                latest = (at, used, window.get('resets_at'))
    return {'seven_day': limit_info(now, 'за неделю', *latest)} if latest else {}


def claude_limits(now, warnings, directory=None):
    found = {}
    for at, obj in log_records(directory or CLAUDE_EVENT_LOGS, 'events.*', now, warnings):
        try:
            payload = obj['event']['payload']
            windows = payload['rate_limit_info']['unifiedWindows']
        except (TypeError, KeyError):
            continue
        if not isinstance(windows, dict):
            continue
        for name in LIMIT_LABELS:
            window = windows.get(name)
            util = window.get('utilization') if isinstance(window, dict) else None
            if type(util) in (int, float) and math.isfinite(util) and (name not in found or at > found[name][0]):
                found[name] = (at, util * 100, window.get('resetsAt'))
    return {name: limit_info(now, LIMIT_LABELS[name], *sample) for name, sample in found.items()}


def limits_text(limits):
    parts = []
    for info in limits.values():
        at = datetime.fromisoformat(info['observed_at']).astimezone().strftime('%d.%m %H:%M %Z')
        parts.append(f"{info['label']} {info['used_percent']:g}% (замер {at}{', устарело' if info['stale'] else ''})")
    return ', '.join(parts)


def tokens_24h(now, warnings, db_path=T3_DB):
    totals = defaultdict(lambda: dict(turns=0, input=0, cached=0, output=0))
    if not db_path.is_file():
        warnings.add('Нет локальной базы T3')
        return {}
    try:
        with projection(db_path) as db:
            rows = db.execute('SELECT payload_json FROM orchestration_v2_projection_provider_turns '
                              'WHERE julianday(COALESCE(completed_at, started_at)) BETWEEN julianday(?) AND julianday(?)',
                              ((now - timedelta(days=1)).isoformat(), now.isoformat()))
            for row in rows:
                try:
                    data = json.loads(row[0])
                    usage = data.get('turnTokenUsage')
                    if not isinstance(usage, dict):
                        continue
                    model = data.get('model') or (data.get('modelSelection') or {}).get('model')
                    counts = [max(0, int(usage.get(field) or 0))
                              for field in ('inputTokens', 'cachedInputTokens', 'outputTokens')]
                except (ValueError, TypeError, AttributeError, OverflowError):
                    warnings.add('Пропущены некорректные записи расхода')
                    continue
                total = totals[model if isinstance(model, str) and model else 'без модели']
                total['turns'] += 1
                for key, count in zip(('input', 'cached', 'output'), counts):
                    total[key] += count
    except (sqlite3.Error, OSError):
        warnings.add('Не удалось прочитать статистику токенов T3')
    return dict(totals)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    now, warnings = datetime.now(timezone.utc), set()
    usage = tokens_24h(now, warnings)
    limits = {'Claude': claude_limits(now, warnings), 'Codex': codex_usage(now, warnings)}
    if args.json:
        print(json.dumps({'at': local_time(now.timestamp()), 'tokens_24h': usage, 'limits': limits,
                          'warnings': sorted(warnings)}, ensure_ascii=False, indent=2))
        return
    print('T3 за 24 часа. Кэш входит во входные токены.')
    if not usage:
        print('Нет данных о токенах.')
    for name, info in sorted(usage.items()):
        print(f"{name} · ходов {info['turns']} · вход {info['input']} · кэш {info['cached']} · выход {info['output']}")
    for provider, values in limits.items():
        print(provider, limits_text(values) or 'нет данных о квоте')
    for warning in sorted(warnings):
        print(warning)


if __name__ == '__main__':
    main()
