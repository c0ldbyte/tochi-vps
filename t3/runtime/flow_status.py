"""Статус из Linear и read-only Widget: фильтры локальные, не backend команды."""
import linear_api
import json
from pathlib import Path

from flow_cards import atomic
from flow_linear import Obligations


def rows(linear=None):
    result = []
    issues = (linear or Obligations()).open()
    issues.sort(key=lambda issue: {'started': 0, 'unstarted': 1, 'backlog': 2}.get(issue['state'].get('type'), 1))
    for issue in issues:
        record = Obligations.record(issue)
        result.append({'task': issue['identifier'], 'title': issue['title'], 'url': issue['url'],
                       'state': issue['state']['name'], 'remaining': (record or {}).get('remaining', 'Остаток не структурирован — требуется сверка мастера'),
                       'next_step': (record or {}).get('next_step', 'Прочитать критерии задачи в Linear'),
                       'waiting': (record or {}).get('waiting'), 'owner': (record or {}).get('owner_thread')})
    return result


def obligation_lines(linear=None):
    if linear is None and not linear_api.enabled():
        return []
    items = rows(linear)
    lines = [f'**Незавершённые обязательства Linear ({len(items)})**']
    for item in items[:20]:
        remaining = item['remaining']
        if not isinstance(remaining, str):
            remaining = '; '.join(remaining)
        lines.append(f"• [{item['task']}]({item['url']}) · {item['state']} · {remaining[:130]}")
        lines.append('  Далее: ' + str(item['next_step'])[:140])
        if item['waiting']:
            lines.append('  Ожидание: ' + str(item['waiting'])[:140])
    if len(items) > 20:
        lines.append('Первые 20; весь список доступен в Widget/Linear, не все задачи показаны здесь.')
    from flow_store import FlowStore
    with FlowStore().connect() as db:
        unknown_inputs = db.execute("SELECT count(*) FROM flow_inputs WHERE state='UNKNOWN'").fetchone()[0]
        unknown_sends = db.execute("SELECT count(*) FROM flow_outgoing WHERE state='UNKNOWN'").fetchone()[0]
    if unknown_inputs or unknown_sends:
        lines.append(f'**Нужна сверка квитанций:** входы {unknown_inputs}, отправки {unknown_sends}. Повторов нет.')
    return lines


STATUS_STATES = linear_api.NEEDS_OWNER


def status_lines(linear=None):
    """Блок Linear для «📊 Статус»: задачи, ожидающие решения или проверки, номер ссылкой и короткий заголовок."""
    if linear is None and not linear_api.enabled():
        return []
    items = [item for item in rows(linear) if item['state'].casefold() in STATUS_STATES or item.get('waiting')]
    lines = [f'**Linear: ждут решения или проверки ({len(items)})**']
    for item in items:
        title = item['title'].replace('[', '(').replace(']', ')')
        lines.append(f"• [{item['task']}]({item['url']}) {item['state']} · {title[:70]}")
    if not items:
        lines.append('Сейчас нет задач, ожидающих проверки или решения.')
    from flow_store import FlowStore
    with FlowStore().connect() as db:
        unknown_inputs = db.execute("SELECT count(*) FROM flow_inputs WHERE state='UNKNOWN'").fetchone()[0]
        unknown_sends = db.execute("SELECT count(*) FROM flow_outgoing WHERE state='UNKNOWN'").fetchone()[0]
    if unknown_inputs or unknown_sends:
        lines.append(f'**Нужна сверка квитанций:** входы {unknown_inputs}, отправки {unknown_sends}. Повторов нет.')
    return lines


def build_widget(path, items):
    # No remote scripts, network requests, native callbacks or action buttons.
    total = len(items)
    def text(value):
        return '; '.join(str(part) for part in value) if isinstance(value, list) else str(value)

    compact = [{**item, 'title': item['title'][:75], 'remaining': text(item['remaining'])[:120],
                'next_step': str(item['next_step'])[:120], 'waiting': str(item['waiting'])[:120] if item['waiting'] else None}
               for item in items[:20]]
    data = json.dumps(compact, ensure_ascii=False).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    import datetime
    stamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')
    source = '''<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{font:16px system-ui;margin:16px;color:#19271f;background:#f8faf7}h1{font-size:22px}button{padding:12px;border:1px solid #55655a;background:white;color:#19271f;border-radius:6px;margin:0 4px 8px 0}button:focus-visible{outline:3px solid #126145}article{border-top:1px solid #b2beb3;padding:14px 0}h2{font-size:17px;margin:0 0 8px}p{margin:6px 0}small{display:block;color:#3e5146}button[aria-pressed=true]{background:#154d35;color:white}</style>
<h1>Поручения Точи</h1><small>Снимок Linear STAMP: первые SHOWN из TOTAL поручений. Полный список — Linear. Переключатели только фильтруют этот виджет. Для действия ответь сообщением мастеру.</small>
<nav aria-label="Фильтр"><button data-filter="all" aria-pressed="true">Все</button><button data-filter="open" aria-pressed="false">Остатки</button><button data-filter="wait" aria-pressed="false">Ожидания</button></nav><main id="list" aria-live="polite"></main>
<script>const rows=DATA;const root=document.getElementById('list');function show(mode){root.replaceChildren();for(const r of rows){if(mode==='wait'&&!r.waiting)continue;if(mode==='open'&&r.waiting)continue;const a=document.createElement('article');const h=document.createElement('h2');h.textContent=r.task+' · '+r.title;a.append(h);for(const value of ['Linear: '+r.state,'Остаток: '+r.remaining,'Далее: '+r.next_step,r.waiting?'Ожидание: '+r.waiting:'']){if(!value)continue;const p=document.createElement('p');p.textContent=value;a.append(p)}root.append(a)}}for(const b of document.querySelectorAll('button'))b.onclick=()=>{for(const x of document.querySelectorAll('button'))x.setAttribute('aria-pressed',String(x===b));show(b.dataset.filter)}show('all');</script></html>'''.replace('DATA', data).replace('SHOWN', str(len(compact))).replace('TOTAL', str(total)).replace('STAMP', stamp)
    atomic(Path(path), source.encode())
    return {'path': str(path), 'items': len(compact), 'total': total, 'backend_actions': False, 'sent': False}
