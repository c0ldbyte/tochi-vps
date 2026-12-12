"""Общие функции для рутин T3: старт треда с полной модельной конфигурацией и исключением из автодоставки Telegram."""
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
T3_DB = Path.home() / '.t3/userdata/statev2.sqlite'
ROOT = HERE.parent
CONFIG = ROOT / 'config.json'
NOTIFY_CFG = ROOT / 'notifications.json'
CONFIG_LOCK = ROOT / '.private/rotation-config.lock'
LOG = HERE / 'routines.log'
BUSY = {'preparing', 'queued', 'starting', 'running', 'waiting'}

CAPACITY_MARKERS = (
    'no capacity available',
    'model_capacity_exhausted',
    'resource_exhausted',
    'usage limit reached',
    'quota',
    'overloaded',
    'service unavailable',
    'rate limit',
)
CAPACITY_CODES = {'RESOURCE_EXHAUSTED', 'MODEL_CAPACITY_EXHAUSTED', 'UNAVAILABLE', '429', '503'}
_CAPACITY_STATUS_RE = re.compile(r'\b(?:http|status|error|code)[\s:=]*(?:429|503)\b', re.I)


def read_config():
    return json.loads(CONFIG.read_text(encoding='utf-8'))


def model_parts(selection):
    if not isinstance(selection, dict) or not selection.get('instanceId') or not selection.get('model'):
        raise RuntimeError('Configure a T3 provider and model for routines')
    return selection['instanceId'], selection['model'], selection


def routine_model(now=None, *, config=None, current=None):
    cfg = read_config() if config is None else config
    return model_parts(cfg.get('routines_model_selection') or cfg.get('master_model_selection') or current)


def fallback_model():
    failover = read_config().get('model_failover') or {}
    if failover.get('enabled') and failover.get('fallback'):
        return model_parts(failover['fallback'])
    return None, None, None


def model_cli_args(selection):
    """CLI-аргументы `t3 thread start` из полного словаря modelSelection (с сохранением всех options)."""
    args = ['--provider', selection['instanceId'], '--model', selection['model']]
    for opt in selection.get('options') or []:
        opt_id = opt.get('id')
        opt_val = opt.get('value')
        if opt_id and opt_val is not None:
            args.extend(['--option', f'{opt_id}={opt_val}'])
    return args


def preamble(now=None):
    """Совместимость со старыми вызовами. Не просит модель вызывать t3_thread_configure (обрывает идущий ход)."""
    return ''


ACK = 'Финальный ответ в чате — ровно [[ack]] и больше ничего (его не пересылают в Telegram).'


def log(*parts):
    zone = ZoneInfo(os.environ.get('TZ') or read_config().get('timezone') or 'UTC')
    line = f"{datetime.now(zone).isoformat(timespec='seconds')} " + ' '.join(map(str, parts))
    print(line, flush=True)
    with LOG.open('a', encoding='utf-8') as f:
        f.write(line + '\n')


def t3(*args, stdin=None, timeout=120):
    proc = subprocess.run([read_config().get('t3_bin', 't3'), *args], input=stdin, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"t3 {' '.join(args[:2])}: {proc.stderr.strip()[:300]}")
    return json.loads(proc.stdout)


@contextmanager
def _config_lock(lock_path=None):
    target = Path(lock_path or CONFIG_LOCK)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def exclude_from_telegram(thread_id, *, restart=False, path=None, locked=False, lock_path=None):
    """Добавляет thread_id в notifications.json под CONFIG_LOCK (атомарная запись, без гонки)."""
    target = Path(path or NOTIFY_CFG)

    def _update():
        cfg = json.loads(target.read_text(encoding='utf-8'))
        excluded = cfg.setdefault('exclude_thread_ids', [])
        if thread_id not in excluded:
            excluded.append(thread_id)
            tmp = target.with_name(f'{target.name}.{os.getpid()}.tmp')
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            tmp.chmod(target.stat().st_mode & 0o777)
            tmp.replace(target)

    if locked:
        _update()
    else:
        with _config_lock(lock_path):
            _update()

    if restart:
        (ROOT / '.private/notify-restart').touch(mode=0o600)


def start_excluded_thread(title, message, *, selection=None, restart_notify=False):
    """Стартует тред с полной модельной конфигурацией (включая options) и исключает его из автодоставки Telegram."""
    cfg = read_config()
    project = cfg.get('master_project') or cfg.get('project_id')
    if not project:
        raise RuntimeError('Missing T3 project in config.json')
    sel = selection or routine_model(config=cfg)[2]
    started = t3(
        'thread', 'start', '--json', '--title', title,
        *model_cli_args(sel),
        project, '-', stdin=message,
    )
    thread_id = started['threadId']
    exclude_from_telegram(thread_id, restart=restart_notify)
    return thread_id


def wait_idle(thread_id, limit_sec=1500, step=15):
    end = time.time() + limit_sec
    while time.time() < end:
        status = t3('thread', 'show', '--json', '--messages', '0', thread_id)['thread']['status']
        if status not in BUSY:
            return status
        time.sleep(step)
    return 'timeout'


def db(db_path=None):
    target = Path(db_path or T3_DB)
    return sqlite3.connect(f'file:{target}?mode=ro', uri=True, timeout=10)


def is_capacity_error(failure):
    """True, если ошибка провайдера связана с отсутствием мощности/квоты (No capacity / RESOURCE_EXHAUSTED)."""
    if isinstance(failure, dict):
        message = str(failure.get('message') or '')
        code = str(failure.get('code') or '').upper()
        cls = str(failure.get('class') or '')
        if cls == 'usage_limit' or code in CAPACITY_CODES:
            return True
    else:
        message = str(failure or '')
    lowered = message.lower()
    return any(marker in lowered for marker in CAPACITY_MARKERS) or bool(_CAPACITY_STATUS_RE.search(message))


def run_failure_info(thread_id, *, db_path=None):
    """Возвращает сведения об ошибке последнего хода треда из statev2.sqlite."""
    failures = []
    run_id = None
    run_status = None
    try:
        conn = db(db_path)
        try:
            row = conn.execute(
                'SELECT run_id, status FROM orchestration_v2_projection_runs '
                'WHERE thread_id=? ORDER BY ordinal DESC LIMIT 1',
                (thread_id,),
            ).fetchone()
            if row:
                run_id, run_status = row
                for (payload_raw,) in conn.execute(
                    "SELECT payload_json FROM orchestration_v2_projection_turn_items "
                    "WHERE run_id=? AND type='error' ORDER BY ordinal",
                    (run_id,),
                ).fetchall():
                    try:
                        payload = json.loads(payload_raw)
                    except ValueError:
                        continue
                    failure = payload.get('failure') or payload
                    failures.append(failure)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        pass

    capacity = any(is_capacity_error(item) for item in failures)
    messages = []
    for item in failures:
        if isinstance(item, dict):
            msg = item.get('message') or item.get('code') or json.dumps(item, ensure_ascii=False)
        else:
            msg = str(item)
        if msg:
            messages.append(str(msg).strip())
    summary = '; '.join(messages)[:300]
    return {
        'run_id': run_id,
        'status': run_status,
        'failures': failures,
        'capacity': capacity,
        'summary': summary,
    }


def run_with_fallback(title, message, *, limit_sec=1500, step=15, primary=None, fallback=None, db_path=None):
    """Повторяет запуск при нехватке квоты, если настроена запасная модель."""
    primary_sel = primary or routine_model()[2]
    fallback_sel = fallback or fallback_model()[2]

    primary_thread = None
    primary_error = ''
    should_fallback = False

    try:
        primary_thread = start_excluded_thread(title, message, selection=primary_sel)
        status = wait_idle(primary_thread, limit_sec=limit_sec, step=step)
        if status == 'completed':
            return {
                'status': 'completed',
                'thread': primary_thread,
                'selection': primary_sel,
                'fallback_used': False,
                'error': '',
                'primary_thread': primary_thread,
            }
        info = run_failure_info(primary_thread, db_path=db_path)
        primary_error = info['summary'] or f'status={status}'
        if status != 'timeout' and info['capacity']:
            should_fallback = True
        else:
            return {
                'status': status,
                'thread': primary_thread,
                'selection': primary_sel,
                'fallback_used': False,
                'error': primary_error,
                'primary_thread': primary_thread,
            }
    except RuntimeError as exc:
        primary_error = str(exc)
        if is_capacity_error(primary_error):
            should_fallback = True
        else:
            return {
                'status': 'start_failed',
                'thread': primary_thread,
                'selection': primary_sel,
                'fallback_used': False,
                'error': primary_error,
                'primary_thread': primary_thread,
            }

    if not should_fallback or not fallback_sel or fallback_sel == primary_sel:
        return {
            'status': 'failed',
            'thread': primary_thread,
            'selection': primary_sel,
            'fallback_used': False,
            'error': primary_error,
            'primary_thread': primary_thread,
        }

    log('routine fallback', title, primary_sel['model'], '->', fallback_sel['model'], primary_error[:180])
    try:
        fb_thread = start_excluded_thread(f'{title} (fallback)', message, selection=fallback_sel)
    except RuntimeError as exc:
        return {
            'status': 'start_failed',
            'thread': primary_thread,
            'selection': fallback_sel,
            'fallback_used': True,
            'error': f'primary={primary_error}; fallback_start={exc}',
            'primary_thread': primary_thread,
        }
    fb_status = wait_idle(fb_thread, limit_sec=limit_sec, step=step)
    fb_info = run_failure_info(fb_thread, db_path=db_path) if fb_status != 'completed' else {'summary': ''}
    return {
        'status': fb_status,
        'thread': fb_thread,
        'selection': fallback_sel,
        'fallback_used': True,
        'error': fb_info['summary'] if fb_status != 'completed' else '',
        'primary_thread': primary_thread,
    }


def last_assistant_message(thread_id):
    """Извлекает последний непустой ответ ассистента из треда T3."""
    shown = t3('thread', 'show', '--json', '--messages', '20', thread_id)
    messages = shown.get('messages') or []
    for msg in reversed(messages):
        if msg.get('role') == 'assistant':
            text = (msg.get('text') or '').strip()
            if text:
                return text
    return ''


def send_telegram(text, *, origin='service', timeout=60):
    """Отправляет сообщение владельцу через tg-send и проверяет подтверждение доставки (код выхода 0 и message_id)."""
    env = dict(os.environ)
    env['TG_SEND_ORIGIN'] = origin
    proc = subprocess.run(
        [str(ROOT / 'tg-send'), '-'],
        input=text,
        text=True,
        capture_output=True,
        timeout=timeout,
        env=env,
    )
    out = (proc.stdout or '').strip()
    err = (proc.stderr or '').strip()
    if proc.returncode == 0 and 'message_id=' in out:
        return True, out
    detail = f'rc={proc.returncode} stdout={out[:200]!r} stderr={err[:200]!r}'
    return False, detail


def tg_error(text):
    """Отправляет уведомление об ошибке рутины через tg-send и возвращает True только при подтверждённой отправке."""
    ok, detail = send_telegram(text, origin='service')
    if not ok:
        log('tg_error failed', detail)
    return ok
