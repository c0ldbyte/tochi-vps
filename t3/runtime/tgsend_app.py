"""Best-effort local handoff to Tochi; Telegram delivery has already succeeded."""
import json
import os
import subprocess
import sys
from pathlib import Path


def mirror(text, request_id, token=None, attachment=None):
    server = Path(os.environ.get('TOCHI_APP_SERVER', Path.home() / 'projects/tochi-app/server'))
    try:
        result = subprocess.run(
            [sys.executable, '-m', 'tochi_app.telegram_messages'], cwd=server,
            input=json.dumps({'text': text, 'request_id': request_id, 'token': token, 'attachment': attachment}),
            text=True, capture_output=True, timeout=5)
        if result.returncode:
            raise RuntimeError('application ingress failed')
    except Exception as error:
        print(f'warn: tg-send app mirror: {type(error).__name__}', file=sys.stderr, flush=True)


def mirror_final(event, route=None):
    """Only successfully delivered master finals in the owner's private chat."""
    try:
        import actions
        import tglib
        if event.get('threadId') != tglib.CONFIG.get('master_thread'):
            return
        if event.get('status', 'completed') != 'completed' or not event.get('text', '').strip():
            return
        if route and (route.get('guest_query_id') or route.get('chat', {}).get('id') != tglib.OWNER_ID):
            return
        parts = event.get('deliveries') or []
        if not parts or any(p.get('data', {}).get('chat_id') != tglib.OWNER_ID for p in parts):
            return
        text, spec = actions.parse_marker(event['text'])
        if text.strip() == tglib.ACK_MARKER:
            return
        token = next((token for p in parts if (token := actions.confirm_token(p.get('data', {}).get('reply_markup')))), None)
        mirror(actions.visible_text(text, spec, True), 'final:' + event['runId'], token)
    except Exception as error:
        print(f'warn: final app mirror: {type(error).__name__}', file=sys.stderr, flush=True)
