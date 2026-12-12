#!/usr/bin/env python3
"""Свежая сводка для преемника мастера: собирается скриптом, без участия уходящей модели.

Источники — журнал ходов T3 и, если настроен, Linear. Сбой одного раздела не ломает остальные.

Проверка вручную: python3 handoff_digest.py [THREAD]   (по умолчанию текущий мастер)
"""
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import linear_api
from flow_cards import atomic
from rotation_common import (DELIVERY_DB, delivered_runs, local_zone, master_route, projection, result_fate, result_runs,
                             tg_send_stamps, told_by_command)

AUTO_MARK = '# Сводка для нового мастера (собрана автоматически'
ACTIVE_CONTEXT = Path.home() / 'kb/active-context.md'
ACTIVE_CONTEXT_LIMIT = 1200
RETIRED = Path(__file__).resolve().parent / '.private/rotation-archives.json'
INHERIT_HOURS = 48
RETIRED_DAYS = 7
LOCAL_ZONE = local_zone()
LIMIT = 6000
LIMIT_BYTES = 6000
TERMINAL = ('completed', 'failed', 'interrupted', 'cancelled')
WRAPPER = re.compile(r'\n?\((?:Правила ответа в Telegram|Формат ответа)[^\n]*', re.S)
QUOTE = re.compile(r'\n?\[(?:это ответ на твоё сообщение|нажата кнопка|Полный исходный)[^\n]*', re.S)
HEADER = re.compile(r'^\[(?:Telegram|Приложение) · [^\]]*\][^\n]*\n?')
ISSUE = re.compile(r'\b(?=[A-Z0-9]*[A-Z])[A-Z0-9]{1,32}-[1-9]\d*\b')
VOICE = re.compile(r'\[файл: [^\]]*\]\s*')


def parse(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')) if value else None


def local(value, zone=None):
    moment = value if isinstance(value, datetime) else parse(value)
    if moment is None:
        return '?'
    zone = zone or LOCAL_ZONE
    return f"{moment.astimezone(zone):%d.%m %H:%M} {zone}"


def squeeze(text, limit):
    text = ' '.join((text or '').split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def owner_text(text):
    """Суть сообщения владельца без обёртки моста и длинной цитаты."""
    body = HEADER.sub('', text or '', count=1)
    body = WRAPPER.split(body)[0]
    body = QUOTE.split(body)[0]
    body = VOICE.sub('', body).replace('[распознанная речь владельца: ', '[голосом] ')
    return squeeze(body, 200)


def thread_items(db, thread, kinds):
    marks = ','.join('?' * len(kinds))
    rows = db.execute(
        f"SELECT run_id, type, status, payload_json FROM orchestration_v2_projection_turn_items "
        f"WHERE thread_id=? AND type IN ({marks}) ORDER BY ordinal", (thread, *kinds)).fetchall()
    return [(row['run_id'], row['type'], row['status'], json.loads(row['payload_json'])) for row in rows]


def worker_fates(items, stamps=None):
    """(работающие, законченные) исполнители одного треда мастера; у законченных указана судьба итога."""
    subs = [(run, status, item) for run, kind, status, item in items if kind == 'subagent']
    notified = result_runs((run, kind, item) for run, kind, _status, item in items)  # дочерний тред -> ходы приёма итога
    told = {run for run, kind, _status, item in items   # ходы, где мастер сам отправил сообщение через tg-send
            if kind == 'command_execution' and told_by_command(item, stamps)}
    finals, closed = {}, {}
    for run, kind, _status, item in items:
        if kind == 'assistant_message':
            finals[run] = (item.get('text') or '').strip()
            closed[run] = item.get('completedAt') or item.get('updatedAt') or ''
    running, done, accepted_by = [], [], {}
    for run, status, item in subs:
        accepted = notified.get(item.get('childThreadId'), []) if item.get('childThreadId') else []
        if not accepted and status in TERMINAL and closed.get(run, '') >= (item.get('completedAt') or '~'):
            accepted = [run]  # исполнитель отработал внутри того же хода, итог мастер получил сразу
        accepted_by[item.get('id')] = accepted
    sent = delivered_runs(sorted({run for runs in accepted_by.values() for run in runs}), DELIVERY_DB)
    for _run, status, item in subs:
        tasks = ', '.join(sorted(set(ISSUE.findall((item.get('prompt') or '') + ' ' + (item.get('title') or '')))))
        label = f"«{squeeze(item.get('title'), 90)}» ({item.get('driver') or '?'})" + (f", {tasks}" if tasks else ', без задачи Linear')
        if status not in TERMINAL:
            running.append(f"- {label}; запущен {local(item.get('startedAt'))}; тред `{item.get('childThreadId')}`")
            continue
        fate = {'none': 'итог мастером ещё не принят', 'sent': 'итог отправлен владельцу',
                'silent': 'итог принят молча, владельцу не отправлен',
                'text': 'мастер ответил текстом, доставка не подтверждена'}[
                    result_fate(accepted_by.get(item.get('id'), []), told, sent, finals)]
        done.append((item.get('completedAt') or '', f"- {label}; {status}, {local(item.get('completedAt'))}; {fate}"))
    return running, done


def unsettled(done):
    return [line for _moment, line in done if 'молча' in line or 'не подтверждена' in line or 'не принят' in line]


def newest(lines, limit):
    """Последние limit строк; о срезанных говорим прямо, чтобы обязательство не исчезло молча."""
    return ([f'- (ещё {len(lines) - limit} более ранних не показаны: смотри журнал ходов прежнего мастера)'] if len(lines) > limit else []) \
        + lines[-limit:]


def utf8_len(text):
    return len((text or '').encode('utf-8'))


def trim_limits(text, max_chars=LIMIT, max_bytes=LIMIT_BYTES, suffix='\n…(сводка обрезана)'):
    """Жёстко ограничивает текст и по знакам, и по байтам UTF-8."""
    text = (text or '').strip()
    if len(text) <= max_chars and utf8_len(text) <= max_bytes:
        return text
    cap_chars = max(0, max_chars - len(suffix))
    cap_bytes = max(0, max_bytes - utf8_len(suffix))
    cut = text[:cap_chars]
    while utf8_len(cut) > cap_bytes and cut:
        cut = cut[:-1]
    nl = cut.rfind('\n')
    if nl > len(cut) // 2:
        cut = cut[:nl]
    return cut.rstrip() + suffix


def section_active_context(path=None):
    """Карта активных проектов и рабочих активов владельца — всегда первым разделом сводки."""
    target = Path(path) if path is not None else ACTIVE_CONTEXT
    try:
        raw = target.read_text(encoding='utf-8').strip()
    except OSError:
        return []
    if not raw:
        return []
    if len(raw) > ACTIVE_CONTEXT_LIMIT:
        raw = raw[:ACTIVE_CONTEXT_LIMIT - 1].rstrip() + '…'
    lines = []
    for line in raw.splitlines():
        if line.startswith('#'):
            hashes = len(line) - len(line.lstrip('#'))
            lines.append('#' * min(hashes + 1, 4) + line[hashes:])
        else:
            lines.append(line)
    return lines


def with_probe_token(text, token):
    """Добавляет маркер проверки чтения [handoff:<token>] в конец первой строки сводки."""
    if not token:
        return text
    tag = f'[handoff:{token}]'
    first, sep, rest = (text or '').partition('\n')
    if tag in first:
        return text
    updated = f'{first} {tag}' if first else tag
    return f'{updated}{sep}{rest}'


def section_workers(items, stamps=None, max_unsettled=10, max_settled=5):
    """Работающие исполнители и итоги за смену (новейшие сверху); отмечает итоги, которые не дошли до владельца."""
    running, done = worker_fates(items, stamps)
    running = list(reversed(running))
    done_newest = sorted(done, key=lambda pair: pair[0], reverse=True)
    lines = ['## Исполнители, которые ещё работают']
    lines += running or ['- нет']
    if running:
        lines.append('Их итог придёт в тред прежнего мастера. Если владелец спросит, прочитай дочерний тред по id.')
    lines.append('')
    lines.append(f'## Итоги исполнителей за смену ({len(done)})')
    silent = unsettled(done_newest)
    if silent:
        lines.append('Проверь в первую очередь, не ждёт ли владелец этих итогов:')
        lines += silent[:max_unsettled]
        if len(silent) > max_unsettled:
            lines.append(f'- (ещё {len(silent) - max_unsettled} более ранних не показаны)')
    rest = [line for _moment, line in done_newest if line not in silent]
    lines += rest[:max_settled] or ([] if silent else ['- нет'])
    return lines


def section_inherited(older, now, stamps=None, limit=8):
    """Итоги из тредов прежних мастеров за INHERIT_HOURS, о которых владелец мог не узнать.
    Без этого раздела обязательство жило одну смену: следующая сводка строилась уже по другому треду."""
    edge = (now.astimezone(timezone.utc) - timedelta(hours=INHERIT_HOURS)).strftime('%Y-%m-%dT%H:%M:%S')
    found = []
    for items in older:
        _running, done = worker_fates(items, stamps)
        # Молчаливую приёмку ([[ack]]) прежний мастер выбрал сам; дальше переносим только то, что явно повисло.
        found += [(moment, line) for moment, line in done
                  if moment >= edge and ('не подтверждена' in line or 'не принят' in line)]
    if not found:
        return []
    found.sort(key=lambda pair: pair[0], reverse=True)
    lines = [line for _moment, line in found]
    shown = lines[:limit]
    if len(lines) > limit:
        shown.append(f'- (ещё {len(lines) - limit} более ранних не показаны)')
    return [f'## Итоги прежних мастеров за {INHERIT_HOURS} ч, о которых владелец мог не узнать ({len(lines)})',
            'Если следующий мастер уже рассказал о них владельцу, пропусти:', *shown]


def section_dialog(items, budget=1400):
    """Последние обмены с владельцем: строго от новых к старым, пока хватает байтового бюджета."""
    asks, finals = {}, {}
    for run, kind, _status, item in items:
        if kind == 'user_message':
            text = item.get('text') or ''
            if text.startswith(('[Telegram · ', '[Приложение · ')):
                asks[run] = (item.get('startedAt') or item.get('updatedAt'), squeeze(owner_text(text), 130))
        elif kind == 'assistant_message':
            finals[run] = squeeze(item.get('text'), 120)
    lines = ['## Последние сообщения владельца и ответы мастера']
    used = utf8_len(lines[0]) + 1
    pairs = []
    for run, (moment, ask) in reversed(list(asks.items())):  # строго от новых к старым
        pair = [f"- {local(moment)} владелец: {ask or '(вложение без текста)'}",
                f"  Мастер: {finals.get(run) or '(ход не завершён)'}"]
        cost = utf8_len(pair[0]) + utf8_len(pair[1]) + 2
        if used + cost > budget and pairs:
            break
        used += cost
        pairs.append(pair)
    for pair in pairs:
        lines += pair
    if not pairs:
        lines.append('- за смену сообщений не было')
    return lines


def section_linear(now, limit=12, budget=1200):
    if not linear_api.enabled():
        return []
    since = (now.astimezone(timezone.utc) - timedelta(days=3)).isoformat()
    lines = ['## Linear: открытые задачи, которые меняли за 3 дня']
    order = {'Needs Owner': 0, 'In Progress': 1, 'In Review': 2}

    def sort_key(node):
        moment = parse(node.get('updatedAt'))
        ts = moment.timestamp() if moment else 0
        return (order.get(node['state']['name'], 3), -ts)

    nodes = sorted(linear_api.open_issues(since=since), key=sort_key)
    used = utf8_len(lines[0]) + 1
    for node in nodes[:limit]:
        line = f"- {node['identifier']} [{node['state']['name']}] {squeeze(node['title'], 80)}"
        cost = utf8_len(line) + 1
        if used + cost > budget and len(lines) > 1:
            break
        used += cost
        lines.append(line)
    if len(lines) == 1:
        lines.append('- нет')
    return lines


def section_projects(db):
    """Мастеру нужен target.projectId для делегирования задач."""
    try:
        rows = db.execute('SELECT title, project_id, workspace_root FROM projection_projects '
                          'WHERE deleted_at IS NULL AND archived_at IS NULL ORDER BY title').fetchall()
    except sqlite3.Error:
        return []
    if not rows:
        return []
    return ['## Проекты T3 (для `target.projectId` в delegate_task)',
            *[f'- {row[0]}: `{row[1]}`' + (f' ({row[2]})' if row[2] else '') for row in rows[:30]]]


def build(thread, now=None, probe_token=None, active_context=None):
    """Компактная Markdown-сводка (≤6000 знаков и ≤6000 байт). Бросает исключение, только если недоступен журнал ходов."""
    now = now or datetime.now(timezone.utc)
    with projection() as db:
        info = db.execute('SELECT title, created_at FROM orchestration_v2_projection_threads WHERE thread_id=?',
                          (thread,)).fetchone()
        if info is None:
            raise RuntimeError('old thread is not in projection')
        kinds = ('user_message', 'assistant_message', 'subagent', 'notification', 'command_execution')
        items = thread_items(db, thread, kinds)
        try:
            retired = json.loads(RETIRED.read_text())
        except (OSError, ValueError):
            retired = {}
        # Мастер мог смениться раньше, чем закончил его исполнитель: берём прежних мастеров за неделю,
        # а окно в 48 часов section_inherited применяет ко времени самого итога.
        edge = (now - timedelta(days=RETIRED_DAYS)).isoformat()
        older = [thread_items(db, other, kinds) for other, left in retired.items()
                 if other != thread and isinstance(left, str) and left.replace('Z', '+00:00') >= edge]
        projects = section_projects(db)
    try:
        stamps = tg_send_stamps((now - timedelta(days=4)).timestamp(), DELIVERY_DB)
    except Exception:   # без квитанций остаётся код выхода команд
        stamps = None

    first_line = f"{AUTO_MARK} {local(now)})" + (f" [handoff:{probe_token}]" if probe_token else '')
    header = [first_line, f"Источник: `{thread}` («{squeeze(info['title'], 50)}», {local(info['created_at'])})."]
    ctx = section_active_context(active_context)
    try:
        workers = section_workers(items, stamps, max_unsettled=8, max_settled=3)
    except Exception as error:
        workers = [f"## Раздел «workers» не собран: {type(error).__name__}"]
    try:
        inherited = section_inherited(older, now, stamps)
    except Exception as error:
        inherited = [f"## Раздел «inherited» не собран: {type(error).__name__}"]

    def block_bytes(lines):
        return utf8_len('\n'.join(lines)) + 2 if lines else 0

    fixed = sum(block_bytes(b) for b in (header, ctx, workers, inherited, projects))
    if fixed > LIMIT_BYTES - 1100:
        # При большом числе активных воркеров убираем уже доставленные итоги смены, чтобы сохранить диалог, Linear и проекты.
        try:
            workers = section_workers(items, stamps, max_unsettled=6, max_settled=0)
        except Exception:
            pass
        fixed = sum(block_bytes(b) for b in (header, ctx, workers, inherited, projects))

    rem = max(0, LIMIT_BYTES - fixed - 20)
    dialog_budget = int(rem * 0.55)
    try:
        dialog = section_dialog(items, budget=dialog_budget) if dialog_budget >= 220 else []
    except Exception as error:
        dialog = [f"## Раздел «dialog» не собран: {type(error).__name__}"]
    rem_linear = max(0, LIMIT_BYTES - fixed - block_bytes(dialog) - 20)
    try:
        linear_sec = section_linear(now, budget=rem_linear) if rem_linear >= 150 else []
    except Exception as error:
        linear_sec = [f"## Раздел «linear» не собран: {type(error).__name__}"]

    parts = []
    for block in (header, ctx, workers, inherited, dialog, linear_sec, projects):
        if block:
            parts += block + ['']
    text = '\n'.join(parts).strip()
    return trim_limits(text, LIMIT, LIMIT_BYTES)


CARRIED = re.compile(r'\n## (?:Унаследованная старая сводка[^\n\[]*|Сводка, написанная прежним мастером) ?(\[[^\n]*\])?\n')
STAMP = re.compile(r'\[[^\]\n]+ · [^\]\n]+\]\n')
STAMP_TIME = re.compile(r'·\s*([^\]\n]+)\]')


def stamp_time(stamp):
    """Извлекает datetime из штампа `[thread · ISO]`, иначе None."""
    match = STAMP_TIME.search(stamp or '')
    if not match:
        return None
    try:
        moment = parse(match.group(1).strip())
    except ValueError:
        return None
    if moment is None:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=LOCAL_ZONE)


def combine(digest, previous, now=None):
    """Свежая сводка плюс последняя ручная сводка мастера, но НЕ старше INHERIT_HOURS (48 ч).

    Ручные сводки старше 48 часов (или без валидной даты) не переносятся, чтобы исключить зомби-хвосты.
    """
    now = now or datetime.now(timezone.utc)
    text, stamps = (previous or '').strip(), []
    while (head := STAMP.match(text)):
        stamps.append(head.group(0).strip())
        text = text[head.end():].strip()
    if not text or text.startswith('('):
        return digest
    title = '## Сводка, написанная прежним мастером'
    stamp = stamps[-1] if stamps else ''
    inherited = len(stamps) > 1
    if text.startswith(AUTO_MARK):
        carried = CARRIED.search(text)
        if not carried:
            return digest
        text, stamp, inherited = text[carried.end():].strip(), carried.group(1) or '', True
    written_at = stamp_time(stamp)
    if written_at is None or (now - written_at) > timedelta(hours=INHERIT_HOURS):
        return digest
    if inherited:
        title = '## Унаследованная старая сводка (могла устареть)'
    return trim_limits(f"{digest}\n\n{title} {stamp}\n{squeeze_block(text, 1200)}", LIMIT, LIMIT_BYTES)


def squeeze_block(text, limit):
    return text if len(text) <= limit else text[:limit].rstrip() + '\n…'


def write_markdown(path, text, probe_token=None):
    """Записывает компактную Markdown-сводку на диск (≤6000 знаков и ≤6000 байт, 0600)."""
    target = Path(path)
    body = trim_limits(with_probe_token(text, probe_token), LIMIT - 1, LIMIT_BYTES - 1) + '\n'
    atomic(target, body.encode('utf-8'))
    return target


if __name__ == '__main__':
    print(build(sys.argv[1] if len(sys.argv) > 1 else master_route()))
