"""«📊 Статус» виджетом (Bot API 10.4).

HTML статичен и читает состояние (chat_data + public_data, по 1024 байта).
Повторное нажатие обновляет то же сообщение через editMessageWidgetData.
Любая ошибка наружу: вызывающий откатывается на текстовый ответ.
"""
import json
import re
import zlib
from pathlib import Path

import tglib

STATE_FILE = Path(__file__).parent / '.private/status-widget.json'
LIMIT = 1000  # байт на поле, запас до лимита API 1024
LINE_CHARS = 100
LINK_RE = re.compile(r'\[([^\]]+)\]\([^)]+\)')

HTML = '''<style>.h{font-weight:600;margin:8px 0 2px}.l{margin:2px 0}</style>
<div id="r"></div>
<script>
var W=TelegramWidget,r=document.getElementById('r');
function render(){r.replaceChildren();
var t=((W.chatData||'')+'\\n'+(W.publicData||'')).split('\\n');
for(var i=0;i<t.length;i++){var s=t[i];if(!s)continue;
var d=document.createElement('div');d.className='l';
if(s.charAt(0)==='#'){d.className='h';s=s.slice(1)}
d.textContent=s;r.append(d)}
W.ready()}
W.onEvent('chatDataChanged',render);W.onEvent('publicDataChanged',render);render();
</script>'''


def pack(text):
    """Текст статуса -> (chat_data, public_data, caption). Заголовки помечены '#'."""
    lines = []
    for raw in text.split('\n'):
        raw = raw.strip()
        if not raw:
            continue
        heading = raw.startswith('**') and raw.endswith('**') and raw.count('**') == 2
        line = LINK_RE.sub(r'\1', raw).replace('**', '')
        if len(line) > LINE_CHARS:
            line = line[:LINE_CHARS - 1] + '…'
        lines.append('#' + line if heading else line)
    caption = (lines[0].lstrip('#') if lines else 'Статус')[:200]
    fields, current, size, dropped = [], [], 0, 0
    for index, line in enumerate(lines):
        extra = len(line.encode()) + 1
        if size + extra > LIMIT:
            if len(fields) == 0:
                fields.append(current)
                current, size = [], 0
            if size + extra > LIMIT:
                dropped = len(lines) - index
                break
        current.append(line)
        size += extra
    fields.append(current)
    if dropped:
        note = f'…ещё {dropped} строк, полный список в Linear'
        while len(note.encode()) + 1 + sum(len(l.encode()) + 1 for l in fields[-1]) > LIMIT and fields[-1]:
            fields[-1].pop()
            dropped += 1
            note = f'…ещё {dropped} строк, полный список в Linear'
        fields[-1].append(note)
    fields += [[]] * (2 - len(fields))
    return '\n'.join(fields[0]), '\n'.join(fields[1]), caption


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(chat_id, message_id, thread=None):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps({'chat_id': chat_id, 'message_id': message_id, 'thread': thread}))


def publish(chat_id, text, thread=None):
    """Обновляет существующий виджет или шлёт новый. Возвращает 'edited' | 'sent'.
    Виджет один: если «Статус» нажали в другой теме личного чата, он отправляется заново в этой теме."""
    chat_data, public_data, caption = pack(text)
    state = load_state()
    thread = tglib.thread_id(thread)
    if state.get('chat_id') == chat_id and state.get('message_id') and state.get('thread') == thread:
        try:
            tglib.call('editMessageWidgetData', {'chat_id': chat_id, 'message_id': state['message_id'],
                                                 'chat_data': chat_data, 'public_data': public_data})
            return 'edited'
        except tglib.TelegramError as error:
            if 'not modified' in str(error).lower():
                return 'edited'
            print(f'warn: status widget edit failed, sending new: {error}', flush=True)
    if len(zlib.compress(HTML.encode(), 9)) > 4096:
        raise ValueError('status widget html too large')
    body = {'chat_id': chat_id, 'html': HTML, 'chat_data': chat_data,
            'public_data': public_data, 'caption': caption, 'protect_content': True}
    if thread:
        body['message_thread_id'] = thread
    resp = tglib._raw_request('sendWidget', body)
    if not resp.get('ok'):
        raise tglib.TelegramError(f"sendWidget: {resp.get('error_code')} {resp.get('description')}")
    save_state(chat_id, resp['result']['message_id'], thread)
    return 'sent'
