"""Recognize generated messages that carry no conversation context."""
import re

ROTATION_REQUEST = '[Служебное: ротация треда Точи, не сообщение владельца]'
ACK_RE = re.compile(r'^\[\[ack(?::[a-z0-9_-]+)?\]\]$', re.I)


def is_context_noise(role, text):
    body = text.strip()
    if not body:
        return True
    if role == 'assistant':
        return bool(ACK_RE.fullmatch(body)) or body in {'Точи на связи', 'Точи на связи.'}
    return role == 'user' and body.startswith(ROTATION_REQUEST + '\n')
