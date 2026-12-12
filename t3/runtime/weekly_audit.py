#!/usr/bin/env python3
"""Недельная сводка о работе мастеров Точи и моста.

Анализирует ход работы T3, квитанции доставки, состояние служб и, если подключён,
Linear. Отчёт содержит фрагменты переписки и сохраняется только на этом сервере
в .private/weekly с правами 0600. Для запуска по таймеру используйте --quiet --no-tests.
"""
import argparse
import json
import re
import sqlite3
import statistics
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import actions
import handoff_digest
import linear_api
from flow_cards import atomic
import linear_journal
from rotation_common import (delivery_rows, master_route, projection, reached, result_fate, result_runs,
                             tg_send_stamps, told_by_command)

ROOT = Path(__file__).resolve().parent
OUT = ROOT / '.private/weekly'
RETIRED = ROOT / '.private/rotation-archives.json'
SERVICES = ('tochi-t3.service', 'tochi-notify.service', 'tochi-bridge.service')
TIMERS = ('tochi-rotate', 'tochi-health', 'tochi-linear-journal', 'tochi-weekly-audit', 'tochi-queue',
          'tochi-model-failover', 'tochi-routines-rotate', 'tochi-mail-watch')
OWNER = ('[Telegram · личка', '[Приложение · ')
APP = '[Приложение · '      # ответ забирает сервер приложения, квитанции Telegram у такого хода нет
GROUP = '[Telegram · '      # всё остальное из Telegram: группы и гостевые чаты
MAIL = re.compile(r'^\[Служебное: письмо[^\]]*?от ([^\s,\]]+)[^\]]*?категория ([AB])', re.S)
SLOW = 120            # порог медленных ответов в секундах
LONG_COMMAND = 30     # правило мастера: команда дольше этого в своём ходе запрещена
BUSY_STEPS = 6
QUIET_STEPS = 3      # «почти без команд»: столько правила разрешают мастеру сделать самому
AFTER_ANSWER = 60    # секунд между ответом владельцу и последним сообщением того же хода
SHORT = 90            # исполнитель короче этого, скорее всего, был не нужен
TOPIC_HOURS = 6       # в этом окне после итога исполнителя ищем сообщение владельцу по той же теме
STOP = set('через чтобы после перед сервер проверить прочитать создать собрать '
           'задачи задача владелец владельца повтор повторный повторная фикс'.split())


def clip(text, limit=110):
    return linear_journal.clean(' '.join((text or '').split()), limit)


def seconds(start, end):
    return linear_journal.seconds(start, end)


def words(text):
    return {word[:6] for word in re.findall(r'[a-zа-яё0-9#.]{4,}', (text or '').lower()) if word not in STOP}


def sh(*command, timeout=60, cwd=None):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout, cwd=cwd).stdout
    except (OSError, subprocess.SubprocessError) as error:
        return f'(команда не выполнена: {type(error).__name__})'


def delivered_runs(path=None):
    """Ход -> время (unix), когда текст его финала дошёл до Telegram: мостом, запасным способом или ручной досылкой.
    Отметка 👍 и пустой план отправки текстом не считаются."""
    done = {}
    for run, payload, status, updated in delivery_rows(
            "SELECT run_id, payload, status, updated FROM deliveries WHERE status IN ('sent', 'fallback_sent')", path=path):
        if not run.startswith('progress:') and reached(json.loads(payload), status):
            done[run] = float(updated or 0)
    return done


def interim_times(path=None):
    """Ход -> время (unix) первого промежуточного сообщения мастера, которое мост показал владельцу до финала.
    Запись с пустым планом отправки значит, что мост ничего не показал (финал уже был на подходе): её не считаем."""
    first = {}
    for run, payload, status, updated in delivery_rows(
            "SELECT run_id, payload, status, updated FROM deliveries WHERE run_id LIKE 'progress:%' "
            "AND status IN ('sent', 'fallback_sent')", path=path):
        run, moment = run[len('progress:'):], float(updated or 0)
        if not reached(json.loads(payload), status):
            continue
        if moment and moment < first.get(run, float('inf')):
            first[run] = moment
    return first


MEDIA = re.compile(r'--(?:photo|file)\b')


def master_threads(db, since):
    """Все треды, куда за окно приходили сообщения владельца из Telegram или приложения, плюс известные мастера."""
    known = {master_route(), *linear_journal.read_json(RETIRED, {})}
    rows = db.execute("SELECT DISTINCT thread_id FROM orchestration_v2_projection_runs WHERE requested_at >= ?", (since,))
    found = {row['thread_id'] for row in rows if row['thread_id'] in known or row['thread_id'].startswith('rotation:')}
    asked = db.execute(
        "SELECT thread_id, payload_json FROM orchestration_v2_projection_turn_items WHERE type = 'user_message' "
        "AND updated_at >= ? AND (payload_json LIKE '%[Telegram · личка%' OR payload_json LIKE '%[Приложение · %')", (since,))
    found |= {row['thread_id'] for row in asked if (json.loads(row['payload_json']).get('text') or '').startswith(OWNER)}
    return sorted(found)


def study(db, threads, since, sent, stamps=None, interim=None):
    """Разбор ходов мастеров за окно. sent: ход -> время доставки финала (или просто множество ходов);
    interim: ход -> время первого промежуточного сообщения. Возвращает словарь измерений."""
    interim = interim or {}
    facts = {'masters': [], 'owner': 0, 'slow': [], 'unanswered': [], 'service': 0, 'service_acks': 0, 'service_text': 0,
             'service_lost': [], 'mail': {'A': 0, 'B': 0}, 'mail_silent': [], 'executors': [], 'told': [],
             'groups': 0, 'twice': [], 'double_wake': 0, 'first': [], 'queued': [], 'interim_only': 0,
             'long_commands': [], 'busy_turns': 0, 'busy_owner': 0, 'quiet_slow': 0, 'after_answer': []}
    for thread in threads:
        runs = {row['run_id']: row for row in db.execute(
            "SELECT run_id, status, requested_at, completed_at FROM orchestration_v2_projection_runs "
            "WHERE thread_id = ? AND requested_at >= ?", (thread, since))}
        if not runs:
            continue
        spans = [seconds(row['requested_at'], row['completed_at']) for row in runs.values() if row['completed_at']]
        facts['masters'].append({
            'thread': thread, 'runs': len(runs), 'first': min(row['requested_at'] for row in runs.values()),
            'median': round(statistics.median(spans)) if spans else 0, 'worst': round(max(spans)) if spans else 0,
            'slow': sum(1 for span in spans if span > SLOW),
            'slow_share': round(100 * sum(span for span in spans if span > SLOW) / sum(spans)) if spans and sum(spans) else 0,
            'bad': sum(1 for row in runs.values() if row['status'] in ('failed', 'interrupted'))})
        ask, final, told, told_text, mine, steps, replies, heavy = {}, {}, set(), set(), [], {}, {}, []
        ends = sorted((row['requested_at'], row['completed_at']) for row in runs.values() if row['completed_at'])
        items = handoff_digest.thread_items(db, thread, ('user_message', 'assistant_message', 'command_execution', 'subagent',
                                                         'notification'))
        accepted = result_runs((run, kind, item) for run, kind, _status, item in items)
        for run, kind, status, item in items:
            if run not in runs:
                continue
            if kind == 'user_message':
                ask.setdefault(run, item.get('text') or '')
            elif kind == 'assistant_message':
                final[run] = (item.get('text') or '').strip()
                replies.setdefault(run, []).append((item.get('completedAt') or item.get('updatedAt') or '', final[run]))
            elif kind == 'command_execution':
                steps[run] = steps.get(run, 0) + 1
                took = seconds(item.get('startedAt'), item.get('completedAt'))
                if took > LONG_COMMAND:
                    heavy.append((run, round(took), item.get('startedAt') or '', clip(item.get('input'), 70)))
                if not told_by_command(item, stamps):
                    continue
                told.add(run)
                if not MEDIA.search(item.get('input') or ''):
                    told_text.add(run)
                facts['told'].append((item.get('completedAt') or runs[run]['completed_at'] or '', item.get('input') or ''))
            elif kind == 'subagent' and (item.get('startedAt') or '') >= since:
                mine.append((status, item))
        # Чьё сообщение мастер обрабатывал сам: владельца или служебное (письмо, итог исполнителя). Правило о пороге
        # делегирования написано про сообщения владельца, поэтому считаем их отдельно.
        from_owner = {run for run, text in ask.items() if text.startswith(OWNER)}
        facts['long_commands'] += [(took, moment, text, run in from_owner) for run, took, moment, text in heavy]
        facts['busy_turns'] += sum(1 for count in steps.values() if count > BUSY_STEPS)
        facts['busy_owner'] += sum(1 for run, count in steps.items() if count > BUSY_STEPS and run in from_owner)
        for run in from_owner:
            row = runs[run]
            if not row['completed_at']:
                continue
            before = max((end for start, end in ends if start < row['requested_at']), default='')
            worked = seconds(max(row['requested_at'], before), row['completed_at'])
            if worked > SLOW and steps.get(run, 0) <= QUIET_STEPS:
                facts['quiet_slow'] += 1      # долго и почти без команд: время ушло на шаги модели или ожидание внутри хода
            said = [(moment, text) for moment, text in sorted(replies.get(run, [])) if moment]
            worded_at = next((moment for moment, text in said if text not in ('', '[[ack]]')), None)
            if worded_at and seconds(worded_at, said[-1][0]) > AFTER_ANSWER:
                facts['after_answer'].append((round(seconds(worded_at, row['completed_at'])), row['requested_at'],
                                              clip(handoff_digest.owner_text(ask[run]), 70)))
        for status, item in mine:
            got = accepted.get(item.get('childThreadId'), []) if item.get('childThreadId') else []
            facts['double_wake'] += len(got) > 1
            facts['executors'].append((status, item, result_fate(got, told, sent, final)))
        for run, row in runs.items():
            text, answer = ask.get(run, ''), final.get(run, '')
            worded = answer not in ('', '[[ack]]')
            reached = run in told or (run in sent and worded) or (text.startswith(APP) and worded and row['status'] == 'completed')
            if run in sent and worded:
                facts['told'].append((row['completed_at'] or '', answer))
            if text.startswith(OWNER):
                facts['owner'] += 1
                # Ждал владелец до доставки ответа в Telegram, а не до конца хода: берём квитанцию, когда она есть.
                arrived = sent.get(run) if isinstance(sent, dict) else None
                asked = handoff_digest.parse(row['requested_at'])
                span = (arrived - asked.timestamp() if arrived and asked else
                        seconds(row['requested_at'], row['completed_at']) if row['completed_at'] else 0)
                if span > SLOW:
                    facts['slow'].append((round(span), row['requested_at'], clip(handoff_digest.owner_text(text), 70)))
                    # Сколько из этого времени сообщение стояло за предыдущим ходом мастера.
                    before = max((end for start, end in ends if start < row['requested_at']), default='')
                    facts['queued'].append(max(0, min(seconds(row['requested_at'], before), span)) if before else 0)
                if asked and row['status'] != 'running':
                    seen = [moment for moment in (interim.get(run), arrived) if moment]
                    if seen:
                        facts['first'].append(max(0, min(seen) - asked.timestamp()))
                if not reached and answer == '[[ack]]' and run in interim:
                    facts['interim_only'] += 1          # текст владелец получил промежуточным сообщением, финал был отметкой
                elif not reached and row['status'] != 'running':
                    kind = 'только 👍' if answer == '[[ack]]' and row['status'] == 'completed' else f"текст не доставлен ({row['status']})"
                    facts['unanswered'].append((row['requested_at'], kind, clip(handoff_digest.owner_text(text), 90)))
                continue
            if text.startswith(GROUP):   # группы и гостевые чаты: у них свой маршрут ответа, в служебные не считаем
                facts['groups'] += 1
                continue
            if row['status'] != 'completed' or text.startswith('[Служебное: ротация'):
                continue
            facts['service'] += 1
            if run in told_text and run in sent and worded:   # текст ушёл дважды: через tg-send и финалом; файл с подписью не в счёт
                facts['twice'].append((row['completed_at'] or '', clip(answer, 90)))
            letter = MAIL.match(text)
            if letter:
                facts['mail'][letter.group(2)] += 1
            if answer in ('', '[[ack]]') and run not in told:
                facts['service_acks'] += 1
                if letter and letter.group(2) == 'A':
                    facts['mail_silent'].append((row['requested_at'], letter.group(1).split('@')[-1]))
            elif reached:
                facts['service_text'] += 1
            else:
                facts['service_lost'].append((row['completed_at'], clip(answer, 90)))
    return facts


def executors(facts, now=None):
    """Сводка по исполнителям. Итог считается дошедшим, если мастер написал владельцу в ходе, где получил этот итог,
    либо тема итога прозвучала в сообщении владельцу за TOPIC_HOURS. Пока окно не истекло, итог «ожидает проверки»."""
    now = now or datetime.now(timezone.utc)
    told = sorted(facts['told'])
    summary = {'count': len(facts['executors']), 'short': 0, 'bad': [], 'with_issue': 0, 'drivers': {}, 'silent': [],
               'pending': 0}
    for status, item, fate in facts['executors']:
        title = ' '.join((item.get('title') or '').split())
        driver = item.get('driver') or '?'
        summary['drivers'][driver] = summary['drivers'].get(driver, 0) + 1
        if linear_journal.ISSUE.search(f"{title} {item.get('prompt') or ''}"):
            summary['with_issue'] += 1
        if status not in handoff_digest.TERMINAL:
            continue
        done = item.get('completedAt') or ''
        if status != 'completed':
            summary['bad'].append((item.get('startedAt') or '', status, clip(title, 80)))
        if 0 < seconds(item.get('startedAt'), done) < SHORT:
            summary['short'] += 1
        topic = words(title)
        need = min(3, max(2, len(topic) // 3))
        heard = fate == 'sent' or any(
            done[:19] <= moment[:19] and seconds(done, moment) <= TOPIC_HOURS * 3600 and len(topic & words(text)) >= need
            for moment, text in told)
        if heard:
            continue
        if seconds(done, now.isoformat()) < TOPIC_HOURS * 3600:
            summary['pending'] += 1
        else:
            summary['silent'].append((item.get('startedAt') or '', status, clip(title, 80)))
    return summary


def journal_state(since=''):
    state = linear_journal.read_json(linear_journal.STATE, {})
    try:
        cfg = linear_api.settings()
    except linear_api.LinearError:
        cfg = None
    if not cfg or cfg['mode'] != 'manage' or state.get('scope') != [cfg['workspace'], cfg['team']]:
        state = {}
    tasks = state.get('tasks', {}).values()
    fresh = [record for record in tasks if (record.get('at') or '') >= since]   # итоги только за окно отчёта
    return {'enabled': bool(state.get('enabled')), 'tracked': len(tasks),
            'auto_issues': len({record.get('issue') for record in tasks if record.get('auto')}),
            'explicit': sum(1 for record in tasks if record.get('issue') and not record.get('auto')),
            'skipped_short': sum(1 for record in tasks if record.get('skipped') == 'короткая справка'),
            'failing': sum(1 for record in tasks if record.get('error_since')),
            'results': sum(1 for record in fresh if record.get('result')),
            'with_status': sum(1 for record in fresh if record.get('result') and record.get('outcome'))}


def open_auto_issues():
    try:
        return linear_api.open_issues(label=linear_journal.LABEL)[:30]
    except Exception as error:
        return [{'identifier': '?', 'title': f'Linear не ответил ({type(error).__name__})', 'updatedAt': ''}]


def mail_checks(days):
    lines = sh('journalctl', '-u', 'tochi-mail-watch.service', '--since', f'-{days}d', '--no-pager', '-o', 'cat')
    boxes = {}
    for line in lines.splitlines():
        match = re.search(r'\bmail-watch: ([a-zA-Z0-9_-]+) — (проверено|проверьте)', line)
        if match:
            box = boxes.setdefault(match[1], {'ok': 0, 'fail': 0})
            box['ok' if match[2] == 'проверено' else 'fail'] += 1
    return boxes


def health(days):
    # The health timer records its most recent check locally. Its journal has
    # one FAIL line per failed probe, not one line per timer invocation.
    state = linear_journal.read_json(ROOT / '.private/health-watchdog-state.json', {})
    last = state.get('ran')
    checked = handoff_digest.local(datetime.fromtimestamp(last, timezone.utc)) if last else 'нет данных'
    lines = sh('journalctl', '-u', 'tochi-health.service', '--since', f'-{days}d', '--no-pager', '-o', 'cat')
    failures = sum(line.startswith('FAIL ') for line in lines.splitlines())
    return {'last': checked, 'active': len(state.get('checks', {})), 'failures': failures}


def units():
    rows = []
    for name in (*SERVICES, *(f'{timer}.timer' for timer in TIMERS)):
        shown = dict(line.split('=', 1) for line in sh('systemctl', 'show', name, '-p', 'ActiveState', '-p', 'NRestarts',
                                                        '-p', 'ActiveEnterTimestamp').splitlines() if '=' in line)
        rows.append((name, shown.get('ActiveState', '?'), shown.get('NRestarts', ''), shown.get('ActiveEnterTimestamp', '')))
    failed = [name for name, state, _, _ in rows if state == 'failed']
    return rows, failed


def tests():
    try:
        proc = subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-p', 'test_*.py'], capture_output=True, text=True,
                              timeout=300, cwd=str(ROOT))
    except subprocess.TimeoutExpired:
        return 'тесты не уложились в 5 минут', []
    tail = (proc.stderr or '').strip().splitlines()
    ran = next((line for line in reversed(tail) if line.startswith('Ran ')), 'число тестов неизвестно')
    return f"{ran}; {tail[-1] if tail else 'нет вывода'}", [line for line in tail if line.startswith(('FAIL:', 'ERROR:'))][:15]


def buttons(db, threads, since):
    """Кнопки под ответами в личку: сколько финалов на сообщения владельца несут маркер
    [[choices]] / [[confirm]] и сколько предлагают выбор без него (грубая эвристика actions.offers_choice_without_buttons)."""
    counts = {'answers': 0, 'with_marker': 0, 'missing': []}
    for thread in threads:
        ask, final, moment = {}, {}, {}
        for run, kind, _status, item in handoff_digest.thread_items(db, thread, ('user_message', 'assistant_message')):
            stamp = item.get('updatedAt') or item.get('createdAt') or ''
            if stamp < since:
                continue
            if kind == 'user_message':
                ask.setdefault(run, item.get('text') or '')
            else:
                final[run], moment[run] = (item.get('text') or '').strip(), stamp
        for run, text in final.items():
            if not ask.get(run, '').startswith(OWNER) or not text or text == '[[ack]]':
                continue
            counts['answers'] += 1
            if actions.parse_marker(text)[1]:
                counts['with_marker'] += 1
            elif actions.offers_choice_without_buttons(text):
                counts['missing'].append((moment[run], clip(text.rstrip()[-160:].replace('\n', ' '), 110)))
    return counts


def render(days, now, facts, workers, run_tests=True):
    zone = handoff_digest.local
    out = [f'# Недельная сводка по мастерам Точи: {days} дн. до {zone(now.isoformat())}', '']
    out += ['## Мастера и скорость ответа', '']
    for master in facts['masters']:
        out.append(f"- `{master['thread'][-12:]}` с {zone(master['first'])}: ходов {master['runs']}, медиана {master['median']} с, "
                   f"худший {master['worst']} с, дольше {SLOW} с: {master['slow']} ({master['slow_share']}% времени), "
                   f"сбоев и прерываний {master['bad']}")
    out += ['', f"Сообщений владельца в личке и приложении: {facts['owner']} (из групп и гостевых чатов ещё {facts['groups']}, "
                f"они в подсчёты ниже не входят). Ответ шёл дольше {SLOW} с: {len(facts['slow'])}.",
            'Время считается до доставки финального ответа в Telegram; для приложения и ходов без квитанции - до конца хода.']
    if facts['first']:
        late = sum(1 for span in facts['first'] if span > SLOW)
        out.append(f"Первый видимый текст (промежуточное сообщение или финал): медиана {round(statistics.median(facts['first']))} с, "
                   f"дольше {SLOW} с: {late} из {len(facts['first'])} (посчитаны сообщения, по которым в очереди доставки есть отметка времени; "
                   f"ответы только через tg-send и ещё идущие ходы сюда не входят). "
                   f"Статус «⏳ работаю» мост показывает сам через минуту, он здесь не считается.")
    if facts['queued']:
        stuck = [wait for wait in facts['queued'] if wait > 60]
        out.append(f"Из долгих ответов {len(stuck)} сначала больше минуты стояли в очереди за предыдущим ходом мастера"
                   + (f" (медиана ожидания {round(statistics.median(stuck))} с)." if stuck else '.'))
    out += [f"- {span} с · {zone(moment)} · {text}" for span, moment, text in sorted(facts['slow'], reverse=True)[:8]]
    long_owner = sum(1 for entry in facts['long_commands'] if entry[3])
    out += ['', f"Соблюдение порога делегирования. Команд мастера дольше {LONG_COMMAND} с: {len(facts['long_commands'])} "
                f"(на сообщения владельца {long_owner}, в служебных ходах {len(facts['long_commands']) - long_owner}). "
                f"Ходов, где мастер сам выполнил больше {BUSY_STEPS} команд: {facts['busy_turns']} "
                f"(на сообщения владельца {facts['busy_owner']}, служебных {facts['busy_turns'] - facts['busy_owner']})."]
    out += [f"- {span} с · {zone(moment)} · {'владелец' if owner else 'служебный'} · `{text.replace('`', chr(39))}`"
            for span, moment, text, owner in sorted(facts['long_commands'], reverse=True)[:5]]
    out += [f"Ходов на сообщения владельца дольше {SLOW} с, где команд не больше {QUIET_STEPS}: {facts['quiet_slow']}. "
            "Возможные причины включают работу модели и ожидание внутри хода.",
            f"Ходов, где мастер ответил владельцу и не закрыл ход (ждал или перепроверял исполнителя): {len(facts['after_answer'])}. "
            f"Пока такой ход открыт, следующие сообщения стоят в очереди."]
    out += [f"- ещё {span} с после ответа · {zone(moment)} · {text}" for span, moment, text in sorted(facts['after_answer'], reverse=True)[:5]]
    marks = facts.get('buttons')
    if marks:
        out += ['', f"Кнопки в личке: ответов на сообщения владельца {marks['answers']}, с кнопками {marks['with_marker']}, "
                    f"похожи на выбор без кнопок {len(marks['missing'])} (эвристика: вопрос и варианты в конце без маркера [[choices]])."]
        out += [f"- {zone(moment)} · {text}" for moment, text in sorted(marks['missing'])[-8:]]
    thumbs = sum(1 for _moment, kind, _text in facts['unanswered'] if kind == 'только 👍')
    out += ['', f"## Сообщения владельца без доставленного текста ответа: {len(facts['unanswered'])} (из них только 👍: {thumbs})", '',
            'Отметка 👍 уместна на «запомни», на вопрос или поручение это потеря. '
            f"Ещё {facts['interim_only']} раз текст ушёл промежуточным сообщением, а финал был отметкой: это не потеря.", '']
    out += [f"- {zone(moment)} · {status} · {text}" for moment, status, text in sorted(facts['unanswered'])[:20]]
    out += ['', '## Служебные ходы (письма, итоги исполнителей, расписание)', '',
            f"Всего {facts['service']}: с сообщением владельцу {facts['service_text']}, принято молча {facts['service_acks']}, "
            f"текст написан, но не доставлен: {len(facts['service_lost'])}."]
    out += [f"- НЕ ДОСТАВЛЕНО · {zone(moment)} · {text}" for moment, text in sorted(facts['service_lost'])[:20]]
    out += ['', f"Возможные дубли (мастер отправил текст через tg-send, и текст финала тоже ушёл; файл или фото с подписью не в счёт): {len(facts['twice'])}."]
    out += [f"- {zone(moment)} · {text}" for moment, text in sorted(facts['twice'])[:10]]
    out += ['', f"Писем от сторожа почты: категория A {facts['mail']['A']}, категория B {facts['mail']['B']}. "
                f"Писем A, принятых молча: {len(facts['mail_silent'])}."]
    out += [f"- {zone(moment)} · домен {domain}" for moment, domain in sorted(facts['mail_silent'])[:15]]
    share = round(100 * workers['with_issue'] / workers['count']) if workers['count'] else 0
    out += ['', '## Исполнители', '',
            f"Запущено {workers['count']} ({', '.join(f'{name}: {count}' for name, count in sorted(workers['drivers'].items()))}). "
            f"С номером задачи в брифе: {workers['with_issue']} ({share}%). Короче {SHORT} с: {workers['short']}. "
            f"Сбоев и прерываний: {len(workers['bad'])}."]
    out += [f"- {status} · {zone(moment)} · {title}" for moment, status, title in sorted(workers['bad'])[:15]]
    out += ['', f"Мастера будили дважды одним итогом (отчёт исполнителя и уведомление о завершении): {facts['double_wake']} раз."]
    out += ['', f"Итоги, о которых владелец не услышал за {TOPIC_HOURS} ч: {len(workers['silent'])}; ещё ожидают проверки: {workers['pending']}. "
                'Итог считается дошедшим, если мастер написал владельцу в ходе приёма итога или тема прозвучала позже '
                '(сверка по словам названия грубая: промежуточные шаги цепочек тоже попадают сюда).']
    out += [f"- {zone(moment)} · {status} · {title}" for moment, status, title in sorted(workers['silent'])[:40]]
    state = journal_state((now - timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%S'))
    out += ['', '## Журнал Linear', '',
            f"Включён: {'да' if state['enabled'] else 'НЕТ'}. В учёте {state['tracked']} исполнителей: по задаче из брифа {state['explicit']}, "
            f"автозадач {state['auto_issues']}, коротких справок пропущено {state['skipped_short']}, записей со сбоем Linear {state['failing']}.",
            f"Итогов исполнителей со строкой «Статус:» {state['with_status']} из {state['results']} "
            '(без неё журнал оставляет задачу открытой).']
    out += ['Открытые автозадачи (исполнитель упал или итог не закрыт):']
    out += [f"- {issue['identifier']} · {issue['updatedAt'][:10]} · {clip(issue['title'], 80)}" for issue in open_auto_issues()] or ['- нет']
    out += ['', f'## Почтовые ящики за {days} дн.', '']
    out += [f"- {box}: успешных проверок {count['ok']}, сбоев {count['fail']}"
            for box, count in sorted(mail_checks(days).items())] or ['- в журнале нет записей о проверках']
    watch = health(days)
    out += ['', f"Сторож служб. Последняя проверка — {watch['last']}. "
                f"Открытых предупреждений — {watch['active']}. Записей FAIL в доступном журнале — {watch['failures']}."]
    rows, failed = units()
    out += ['', '## Службы и таймеры', '']
    out += [f"- {name}: {state_}" + (f", перезапусков {restarts}" if restarts not in ('', '0') else '') + (f", с {since}" if since else '')
            for name, state_, restarts, since in rows]
    out += [f"Службы в состоянии failed: {', '.join(failed) if failed else 'нет'}."]
    out += ['', '## Ресурсы и лимиты', '', '```', sh('df', '-h', '/').strip(), sh('free', '-m').strip(),
            '```']
    budget = Path.home() / '.local/bin/model-budget'
    if budget.is_file():
        out.extend(['', '## Расход моделей', '', '~~~', clip(sh(str(budget), timeout=40), 900), '~~~'])
    if run_tests:
        verdict, broken = tests()
        out += ['', '## Тесты моста', '', verdict, *[f'- {line}' for line in broken]]
    today = f'{now.astimezone(handoff_digest.LOCAL_ZONE):%Y-%m-%d}.md'   # сводка за сегодня при повторном запуске не «прошлая»
    previous = [path for path in sorted(OUT.glob('*.md')) if path.name != today][-1:] if OUT.exists() else []
    out += ['', f"Прошлая сводка для сравнения: {previous[0] if previous else 'нет, это первая'}"]
    return '\n'.join(out) + '\n'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--days', type=int, default=7)
    parser.add_argument('--no-tests', action='store_true')
    parser.add_argument('--quiet', action='store_true', help='не печатать содержимое в журнал службы')
    args = parser.parse_args()
    if not 1 <= args.days <= 365:
        parser.error('--days должно быть от 1 до 365')
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=args.days)).strftime('%Y-%m-%dT%H:%M:%S.000Z')
    with projection() as db:
        threads = master_threads(db, since)   # те же треды считаем мастерскими и для квитанций tg-send
        facts = study(db, threads, since, delivered_runs(),
                      tg_send_stamps((now - timedelta(days=args.days + 1)).timestamp(), extra=threads), interim_times())
        facts['buttons'] = buttons(db, threads, since)
    text = render(args.days, now, facts, executors(facts, now), run_tests=not args.no_tests)
    OUT.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = OUT / f"{now.astimezone(handoff_digest.LOCAL_ZONE).strftime('%Y-%m-%d')}.md"
    atomic(path, text.encode())
    if not args.quiet:
        print(text)
    print(f'Файл: {path}')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:
        sys.exit(f'weekly-audit: {type(error).__name__}. Проверьте состояние T3 и очередь доставки.')
