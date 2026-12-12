#!/usr/bin/env python3
"""Журнал поручений мастера. Включается только в режиме Linear manage.

Если у поручения есть номер задачи в выбранной команде, журнал оставляет
комментарии о начале и результате. Остальные поручения длительностью от двух
минут получают отдельные задачи с меткой «авто-журнал». Только эти задачи
закрываются автоматически, после явного done_local или done_live.
Промпты и ответы не копируются. Заголовок, время и идентификатор треда видны
участникам команды. Используйте отдельную команду для личных дел.

Для локального предпросмотра без обращений к Linear укажите --dry-run --since ISO.
"""
import argparse
import fcntl
import json
import re
import linear_api
import sys
from flow_cards import atomic
from datetime import datetime, timedelta, timezone
from pathlib import Path

import handoff_digest
from rotation_common import (delivered_runs, master_route, projection, result_fate, result_runs, tg_send_stamps,
                             told_by_command)

ROOT = Path(__file__).resolve().parent
STATE = ROOT / '.private/linear-journal.json'
RETIRED = ROOT / '.private/rotation-archives.json'
LABEL = 'авто-журнал'
MIN_SECONDS = 120        # короче этого исполнитель без номера считается справкой
MAX_NEW_PER_RUN = 6
SETTLE_SECONDS = 600     # сколько ждём хода мастера, который принимает итог
KEEP_DAYS = 14
GIVE_UP_SECONDS = 86400  # запись бросаем, только если Linear не принимал её сутки подряд
MAX_NEW_PER_DAY = 80
ISSUE = re.compile(r'\b(?=[A-Z0-9]*[A-Z])[A-Z0-9]{1,32}-[1-9][0-9]*\b')
CLOSED_STATE_TYPES = frozenset({'completed', 'canceled'})
CLOSED_STATE_NAMES = frozenset({'done', 'canceled', 'cancelled', 'duplicate'})
CLOSED_ISSUE = '__CLOSED_ISSUE__'
TERMINAL = ('completed', 'failed', 'interrupted', 'cancelled')
OUTCOME = re.compile(r'(?:Статус|Status)[\s:*`_—–-]*(done_live|done_local|staged|waiting_approval|blocked)', re.I)
OUTCOME_LINE = re.compile(r'^[`*_]*\s*(?:Статус|Status)\s*[:—–-]\s*[`*_]*(done_live|done_local|staged|waiting_approval|blocked)[`*_]*(?:\b.*)?$', re.I)
DONE_OUTCOMES = ('done_live', 'done_local')
UNFINISHED = ('staged', 'waiting_approval', 'blocked')   # ход исполнителя закончен, а дело нет


def parse_outcome(text):
    """Разбирает явный финальный статус строго в последней непустой строке ответа исполнителя.
    Цитаты (> ...), упоминания статуса в середине текста или отсутствие статуса возвращают None."""
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    if not lines:
        return None
    last = lines[-1]
    if last.startswith('>'):
        return None
    match = OUTCOME_LINE.fullmatch(last)
    return match.group(1).lower() if match else None


REF_HEAD = 300           # номер задачи ищем в названии и в начале брифа: дальше он может быть примером
MASKS = ((re.compile(r'(?i)\b((?:password|passwd|pwd|пароль|secret|token|api[_-]?key|access[_-]?key|authorization|cookie)\w*["\']?\s*[:=]\s*)'
                     r'(?:bearer\s+|basic\s+)?(?:"[^"]*"|\'[^\']*\'|[^\s"\',;]+)'), r'\1<ключ>'),
         (re.compile(r'(?i)\b(bearer|basic)\s+[\w.~+/=-]{12,}'), r'\1 <ключ>'),
         (re.compile(r'(://[^\s/:@]+:)[^\s/@]+@'), r'\1<ключ>@'),
         (re.compile(r'\b(?:sk-|ghp_|gho_|ghs_|ghu_|github_pat_|glpat-|xox[abprs]-|AKIA|lin_api_|lin_oauth_|ya29\.|AIza)[\w.-]{8,}'
                     r'|\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{6,}|\b\d{5,16}:[\w-]{25,}'), '<ключ>'),
         (re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+'), '<почта>'),
         (re.compile(r'(?<![\w/.-])\+?\d[\d ()-]{8,}\d(?![\w/-])'), '<номер>'))
BOILERPLATE = re.compile(r'^Act as the [^\n]*sub-agent[^\n]*\n+', re.I)


def log(*parts):
    print(datetime.now().strftime('%m-%d %H:%M:%S'), 'linear-journal:', *parts, flush=True)


def clean(text, limit):
    """Текст для Linear: без личных данных и ключей, не длиннее limit."""
    text = BOILERPLATE.sub('', (text or '').strip())
    for pattern, mark in MASKS:
        text = pattern.sub(mark, text)
    return text if len(text) <= limit else text[:limit].rstrip() + '…'


class Linear:
    """Журнал отказывается использовать задачи из другой команды."""

    def __init__(self, api):
        api.writable()
        self.api, self.team = api, api.cfg['team']
        self._issue_cache = {}

    def issue(self, identifier):
        if identifier not in self._issue_cache:
            try:
                found = self.api.issue(identifier)
            except LookupError:
                found = None
            result = None
            if found:
                state = found.get('state') or {}
                closed = ((state.get('type') or '').lower() in CLOSED_STATE_TYPES
                          or (state.get('name') or '').lower() in CLOSED_STATE_NAMES)
                result = CLOSED_ISSUE if closed else found['id']
            self._issue_cache[identifier] = result
        return self._issue_cache[identifier]

    def label(self):
        return self.api.label(LABEL)

    def create(self, title, description, label):
        made = self.api.create(title, description, self.api.state_id(kind='started'), label)
        return made['id'], made['identifier']

    def find(self, marker):
        """Восстановить запись, если ответ на создание задачи потерялся."""
        nodes = self.api.issues(marker=marker, label=LABEL)
        if len(nodes) > 1:
            raise linear_api.LinearError('Неоднозначный результат поиска в журнале.')
        return (nodes[0]['id'], nodes[0]['identifier']) if nodes else None

    def comment(self, issue_id, body):
        self.api.comment(issue_id, body)

    def done(self, issue_id):
        self.api.update(issue_id, {'stateId': self.api.state_id(kind='completed')})

    def reopen(self, issue_id):
        self.api.update(issue_id, {'stateId': self.api.state_id(kind='started')})


class Preview:
    """Замена Linear для --dry-run и тестов: только записывает намерения."""

    def __init__(self, closed=(), team='DEMO'):
        self.team = team
        self.calls, self.number, self.closed = [], 0, set(closed)

    def issue(self, identifier):
        if identifier in self.closed:
            return CLOSED_ISSUE
        return 'id-' + identifier

    def label(self):
        return 'label-id'

    def find(self, marker):
        return None

    def create(self, title, description, label):
        self.number += 1
        self.calls.append(('create', title, description))
        return f'new-{self.number}', f'{self.team}-{self.number}'

    def comment(self, issue_id, body):
        self.calls.append(('comment', issue_id, body))

    def done(self, issue_id):
        self.calls.append(('done', issue_id))

    def reopen(self, issue_id):
        self.calls.append(('reopen', issue_id))


def seconds(start, end):
    try:
        return (handoff_digest.parse(end) - handoff_digest.parse(start)).total_seconds()
    except (TypeError, ValueError, AttributeError):
        return 0


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def save(state):
    atomic(STATE, json.dumps(state, ensure_ascii=False, indent=1).encode())


def load_items(since):
    """Ходы мастеров (текущего и прежних) с момента включения журнала."""
    threads = [master_route(), *read_json(RETIRED, {})]
    marks = ','.join('?' * len(threads))
    with projection() as db:
        rows = db.execute(
            f"SELECT thread_id, run_id, type, status, payload_json FROM orchestration_v2_projection_turn_items "
            f"WHERE thread_id IN ({marks}) AND updated_at >= ? "
            f"AND type IN ('subagent', 'notification', 'user_message', 'assistant_message', 'command_execution') "
            f"ORDER BY ordinal", (*threads, since)).fetchall()
    return [(row['thread_id'], row['run_id'], row['type'], row['status'], json.loads(row['payload_json'])) for row in rows]


def window(state, now):
    """Начало окна чтения: момент включения журнала, но не раньше KEEP_DAYS назад."""
    return max(state['since'], (now - timedelta(days=KEEP_DAYS)).strftime('%Y-%m-%dT%H:%M:%S.000Z'))


def step(state, items, api, now, delivered=delivered_runs, stamps=None):
    """Один проход: решает по каждому исполнителю, что записать в Linear. Меняет state, возвращает число записей."""
    tasks, today = state.setdefault('tasks', {}), now.astimezone(handoff_digest.LOCAL_ZONE).date().isoformat()
    since = window(state, now)
    if state.get('day') != today:
        state['day'], state['created_today'] = today, 0
    told, finals, child_issue, noted = set(), {}, {}, set()
    accepted = result_runs((run, kind, item) for _thread, run, kind, _status, item in items)   # тред исполнителя -> ходы приёма
    for _thread, run, kind, _status, item in items:
        if kind == 'notification' and (item.get('source') or {}).get('childThreadId'):
            noted.add(item['source']['childThreadId'])
        elif kind == 'command_execution' and told_by_command(item, stamps):
            told.add(run)
        elif kind == 'assistant_message':
            finals[run] = (item.get('text') or '').strip()
    for record in tasks.values():
        if record.get('child') and record.get('issue_id') and record.get('issue', '').startswith(api.team + '-'):
            child_issue[record['child']] = record
    run_children = {}   # ход мастера -> дочерние треды, итог которых он принимал
    for child, runs in accepted.items():
        for run in runs:
            run_children.setdefault(run, []).append(child)
    count = {'written': 0, 'created': 0}

    def handle(run, status, item):
        key, record = item['id'], tasks.setdefault(item['id'], {})
        if record.get('closed'):
            return
        record['child'], record['at'] = item.get('childThreadId'), item.get('startedAt')
        title = ' '.join((item.get('title') or 'Исполнитель без названия').split())
        finished = status in TERMINAL
        age = seconds(item.get('startedAt'), item.get('completedAt') if finished else now.isoformat())
        who = clean(item.get('driver') or 'исполнитель', 50)
        if not record.get('issue_id'):
            raw_refs = ISSUE.findall(f"{title} {BOILERPLATE.sub('', (item.get('prompt') or '').strip())[:REF_HEAD]}")
            # A foreign reference must never cause a new task in the personal team.
            if any(not ref.startswith(api.team + '-') for ref in raw_refs):
                record.update(closed=True, skipped='задача другой команды')
                return
            candidates = list(dict.fromkeys(raw_refs))
            chosen_ref, chosen_id, refused = None, None, False
            for ref in candidates:
                found = api.issue(ref)
                if found == CLOSED_ISSUE:
                    continue
                if not found:
                    refused = True
                    break
                chosen_ref, chosen_id = ref, found
                break
            # Продолжением считаем только исполнителя, запущенного при приёме чужого итога. Соседи по одному ходу -
            # это разные поручения из одного сообщения владельца, каждому своя запись.
            # Если в ходе приняты итоги по разным задачам, родителя не угадываем: новая запись честнее чужой.
            known = [child_issue[child] for child in run_children.get(run, []) if child in child_issue]
            parent = known[0] if len({one['issue_id'] for one in known}) == 1 else None
            if refused:
                record.update(closed=True, skipped='задача недоступна журналу')
                return
            if chosen_id:
                record.update(issue=chosen_ref, issue_id=chosen_id)
            elif parent:
                source = parent
                if source.get('auto') and source.get('issue_closed'):   # продолжение по уже закрытой автозадаче: возвращаем в работу
                    api.reopen(source['issue_id'])
                    count['written'] += 1
                    for other in tasks.values():
                        if other.get('issue_id') == source['issue_id']:
                            other['issue_closed'] = False
                record.update(issue=source['issue'], issue_id=source['issue_id'], auto=source.get('auto', False))
            elif age < MIN_SECONDS:
                if finished:
                    record.update(closed=True, skipped='короткая справка')
                return
            else:
                if count['created'] >= MAX_NEW_PER_RUN or state['created_today'] >= MAX_NEW_PER_DAY:
                    return
                if not state.get('label'):
                    state['label'] = api.label()
                description = '\n\n'.join(part for part in (
                    'Запись создана автоматически: мастер запустил исполнителя без задачи Linear.',
                    f"**Исполнитель:** {who}, запущен {handoff_digest.local(item.get('startedAt'))}",
                    f"Тред исполнителя: `{record['child']}`" if record['child'] else '',
                    'Текст поручения и итога сюда не копируется: он остаётся в треде исполнителя.') if part)
                # Прошлая попытка оборвалась: задача могла создаться без нашего ведома, ищем её по треду исполнителя.
                lost = api.find(record['child']) if record.get('error_since') and record['child'] else None
                issue_id, identifier = lost or api.create(clean(title, 140), description, state['label'])
                record.update(issue=identifier, issue_id=issue_id, auto=True, started=True)
                state['created_today'] += 1
                count['created'] += 1
                count['written'] += 1
                log('created', identifier, 'child', (record.get('child') or '')[-12:])
            if record.get('child'):
                child_issue[record['child']] = record
        if not record.get('started'):
            api.comment(record['issue_id'], f"▶ Мастер запустил исполнителя «{clean(title, 140)}» ({who}), "
                                            f"{handoff_digest.local(item.get('startedAt'))}."
                                            + (f"\nТред: `{record['child']}`" if record['child'] else ''))
            record['started'] = True
            count['written'] += 1
        if finished and not record.get('result'):
            # Итог принимает отдельный ход мастера; ждём его финала (до SETTLE_SECONDS), чтобы знать судьбу итога.
            runs = accepted.get(record['child'], []) if record['child'] else [run]
            settled = (record['child'] in noted if record['child'] else True) and all(r in finals or r in told for r in runs)
            if not settled and seconds(item.get('completedAt'), now.isoformat()) < SETTLE_SECONDS:
                return
            fate = {'none': 'Мастер этот итог не принял.', 'sent': 'Итог отправлен владельцу.',
                    'silent': 'Мастер принял итог без сообщения владельцу.',
                    'text': 'Мастер ответил текстом.'}[result_fate(runs, told, delivered(runs), finals)]
            outcome = parse_outcome(item.get('result'))
            mark = '✖' if status != 'completed' else '✔' if outcome in DONE_OUTCOMES else '◐'
            minutes = max(1, round(age / 60))
            keep_open_note = ''
            if record.get('auto') and status == 'completed':
                if outcome in UNFINISHED:
                    keep_open_note = 'Задача остаётся в работе: дело не доведено до конца.'
                elif outcome not in DONE_OUTCOMES:
                    keep_open_note = 'Задача остаётся в работе: финальный статус не подтверждён.'
            api.comment(record['issue_id'], ' '.join(part for part in (
                f"{mark} Исполнитель «{clean(title, 140)}» закончил: {status}, {minutes} мин. {fate}",
                f"Статус в отчёте исполнителя: {outcome}." if outcome else 'Статус в отчёте исполнитель не указал.',
                keep_open_note,
                f"Полный итог в треде `{record['child']}`." if record['child'] else '') if part))
            record.update(result=True, status=status, outcome=outcome)
            count['written'] += 1
        if record.get('result'):
            record['closed'] = True

    for _thread, run, kind, status, item in items:
        if kind != 'subagent' or ((item.get('startedAt') or '') < since and item.get('id') not in tasks):
            continue
        try:
            handle(run, status, item)
            tasks[item['id']].pop('error_since', None)
        except Exception as error:   # сбой Linear на одной записи не должен останавливать остальные; повторяем сутки
            record = tasks.setdefault(item['id'], {})
            if seconds(record.setdefault('error_since', now.isoformat()), now.isoformat()) >= GIVE_UP_SECONDS:
                record.update(closed=True, skipped='Linear не принимал запись сутки')
            log('WARN', type(error).__name__, 'child', (item.get('childThreadId') or '')[-12:])

    for issue_id in {record['issue_id'] for record in tasks.values()
                     if record.get('auto') and not record.get('issue_closed') and not record.get('issue_settled')}:
        group = [record for record in tasks.values() if record.get('issue_id') == issue_id]
        if all(record.get('closed') for record in group):
            if all(record.get('status') == 'completed' and record.get('outcome') in DONE_OUTCOMES for record in group):
                try:
                    api.done(issue_id)
                except Exception as error:   # повторим на следующем проходе
                    log('WARN done', type(error).__name__)
                    continue
                count['written'] += 1
                for record in group:
                    record['issue_closed'] = True
                    record['issue_settled'] = True
            else:
                for record in group:
                    record['issue_settled'] = True
    # Закрытое забываем, когда сам исполнитель ушёл за окно чтения (window): иначе он был бы обработан заново.
    for key in [key for key, record in tasks.items() if record.get('closed')
                and (record.get('issue_closed') or record.get('issue_settled') or not record.get('auto'))
                and (record.get('at') or since) < since]:
        del tasks[key]
    return count['written']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--since')
    args = parser.parse_args()
    cfg = linear_api.settings()
    if not args.dry_run and (not cfg or cfg['mode'] != 'manage'):
        return 0
    now = datetime.now(timezone.utc)
    if args.dry_run:
        state = {'since': args.since or read_json(STATE, {}).get('since') or now.isoformat(), 'tasks': {}}
        api = Preview(team=cfg['team'] if cfg else 'DEMO')
        step(state, load_items(state['since']), api, now)
        for call in api.calls:
            print(call[0].upper(), '|', ' '.join(str(call[1]).split())[:110])
            if len(call) > 2:
                print('    ' + ' '.join(call[2].split())[:260])
        kinds = [call[0] for call in api.calls]
        print(f"итого: задач {kinds.count('create')}, комментариев {kinds.count('comment')}, закрытий {kinds.count('done')}; "
              f"пропущено справок {sum(1 for r in state['tasks'].values() if r.get('skipped'))}")
        return 0
    STATE.parent.mkdir(mode=0o700, exist_ok=True)
    with STATE.with_suffix('.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        state = read_json(STATE, {})
        # Never send historical tasks from another workspace or a previous setup.
        scope = [cfg['workspace'], cfg['team']]
        # Reconnecting after a read-only period must not publish its backlog.
        generation = linear_api.CONFIG.stat().st_mtime_ns
        if (state.get('scope') != scope or not state.get('since')
                or state.get('generation') != generation):
            save({'enabled': True, 'scope': scope, 'generation': generation,
                  'since': now.isoformat(timespec='milliseconds').replace('+00:00', 'Z'), 'tasks': {}})
            return 0
        if not state.get('enabled'):
            return 0
        try:
            stamps = tg_send_stamps(handoff_digest.parse(window(state, now)).timestamp())
        except Exception as error:   # без квитанций журнал работает по коду выхода команд
            stamps = None
            log('WARN receipts', type(error).__name__)
        try:
            written = step(state, load_items(window(state, now)), Linear(linear_api.Client(cfg)), now, stamps=stamps)
        finally:
            save(state)   # уже сделанные записи запоминаем даже при сбое на середине прохода
        if written:
            log('written', written)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:
        sys.exit(f'linear-journal: {type(error).__name__}. Проверьте состояние T3 и Linear.')
