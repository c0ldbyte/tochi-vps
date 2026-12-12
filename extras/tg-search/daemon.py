"""Read-only Telegram account service. The MCP process never receives the session."""
import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telethon import TelegramClient, utils
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl import functions, types

CREDENTIALS = Path('/var/lib/tochi-tg/login.json')
SOCK = Path('/run/tochi-tg/search.sock')
MAX_TEXT = 1500
DIALOG_CACHE_SECONDS = 600
SERVICE_CHAT = 777000

ALLOWED_REQUESTS = (
    functions.help.GetConfigRequest,
    functions.updates.GetStateRequest,       # connect() syncs update state on login,
    functions.updates.GetDifferenceRequest,  # read-only, nothing is marked read
    functions.users.GetUsersRequest,
    functions.contacts.ResolveUsernameRequest,
    functions.messages.GetDialogsRequest,
    functions.messages.GetPeerDialogsRequest,
    functions.messages.GetHistoryRequest,
    functions.messages.SearchRequest,
    functions.messages.SearchGlobalRequest,
    functions.messages.GetMessagesRequest,
    functions.messages.GetChatsRequest,
    functions.channels.GetMessagesRequest,
    functions.channels.GetChannelsRequest,
)


class ReadOnlyClient(TelegramClient):
    async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
        for item in request if isinstance(request, (list, tuple)) else [request]:
            if not isinstance(item, ALLOWED_REQUESTS):
                raise PermissionError('Request outside the read allowlist')
        return await super()._call(sender, request, ordered, flood_sleep_threshold)


class Account:
    def __init__(self, config):
        self.owner = config['owner']
        self.client = ReadOnlyClient(
            StringSession(config['session']), config['api_id'], config['api_hash'],
            device_model='Tochi Search', receive_updates=False,
            connection_retries=3, timeout=15, flood_sleep_threshold=0)
        self.dialogs = []
        self.dialogs_at = 0.0
        self.mutex = asyncio.Lock()

    async def ensure_login(self, verify=False):
        connected = self.client.is_connected()
        if connected and not verify:
            return
        try:
            if not connected:
                await self.client.connect()
            me = await self.client.get_me()
            if not me or me.bot or me.id != self.owner:
                raise PermissionError('Check the Telegram session and the bot owner')
        except BaseException:
            await self.client.disconnect()
            raise

    async def load_dialogs(self, client):
        if not self.dialogs or time.monotonic() - self.dialogs_at > DIALOG_CACHE_SECONDS:
            rows = await client.get_dialogs(limit=None)
            self.dialogs = [row for row in rows if row.id != SERVICE_CHAT]
            self.dialogs_at = time.monotonic()
        return self.dialogs

    async def resolve(self, client, chat):
        needle = str(chat).strip().casefold()
        if not needle:
            raise ValueError('Choose a dialog')
        rows = await self.load_dialogs(client)
        # Stay within existing dialogs, even for a username or link.
        if needle.lstrip('-').isdigit():
            matches = [row for row in rows if row.id == int(needle)]
        elif needle.startswith(('@', 't.me/', 'https://t.me/')):
            username = needle.split('t.me/')[-1].lstrip('@').split('/')[0]
            matches = [row for row in rows if username and
                       (getattr(row.entity, 'username', None) or '').casefold() == username]
        else:
            matches = [row for row in rows if needle in (row.name or '').casefold()]
            exact = [row for row in matches if (row.name or '').casefold() == needle]
            matches = exact or matches
        if len(matches) != 1:
            raise ValueError('No unique dialog. Use tg_list_dialogs and pass the signed id.')
        return matches[0].entity


def chat_kind(entity):
    if isinstance(entity, types.User):
        return 'bot' if entity.bot else 'private'
    if isinstance(entity, types.Channel):
        return 'group' if entity.megagroup else 'channel'
    return 'group'


def chat_title(entity):
    if entity is None:
        return None
    return utils.get_display_name(entity) or getattr(entity, 'username', None)


def message_link(entity, msg_id):
    if not isinstance(entity, types.Channel):
        return None
    if entity.username:
        return f'https://t.me/{entity.username}/{msg_id}'
    return f'https://t.me/c/{entity.id}/{msg_id}'


def links_of(m):
    links = []
    for ent, text in (m.get_entities_text() if m.entities else []):
        if isinstance(ent, types.MessageEntityTextUrl):
            links.append(ent.url)
        elif isinstance(ent, types.MessageEntityUrl):
            links.append(text)
    return links


def message_dict(m, chat=None):
    chat = chat or m.chat
    sender = m.sender
    text = m.message or ''
    media = None
    if m.media:
        media = type(m.media).__name__.removeprefix('MessageMedia')
        if m.file:
            media += f' {m.file.mime_type or ""} {m.file.size or 0}B'.rstrip()
    return {
        'id': m.id,
        'date': m.date.isoformat() if m.date else None,
        'chat': {'id': m.chat_id, 'title': chat_title(chat), 'type': chat_kind(chat) if chat else None},
        'sender': {'id': m.sender_id, 'name': chat_title(sender),
                   'username': getattr(sender, 'username', None)} if m.sender_id else None,
        'text': text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + '…',
        'links': links_of(m),
        'media': media,
        'link': message_link(chat, m.id),
    }


def since(days):
    if not 0 <= days <= 36500:
        raise ValueError('days must be between 0 and 36500')
    return datetime.now(timezone.utc) - timedelta(days=days) if days else None


def visible(message):
    return message.chat_id != SERVICE_CHAT and message.sender_id != SERVICE_CHAT


async def op_search_global(acc, client, a):
    query, kind, days = a['query'], a.get('kind', 'all'), int(a.get('days', 0))
    if kind not in ('all', 'private', 'group', 'channel'):
        raise ValueError('kind must be all, private, group or channel')
    limit = max(1, min(int(a.get('limit', 20)), 100))

    result = await client(functions.messages.SearchGlobalRequest(
        q=query, filter=types.InputMessagesFilterEmpty(), min_date=since(days), max_date=None,
        offset_rate=0, offset_peer=types.InputPeerEmpty(), offset_id=0, limit=limit,
        users_only=kind == 'private' or None, groups_only=kind == 'group' or None,
        broadcasts_only=kind == 'channel' or None))
    entities = {utils.get_peer_id(e): e for e in [*result.users, *result.chats]}
    out = []
    for m in result.messages:
        if isinstance(m, types.MessageEmpty):
            continue
        m._finish_init(client, entities, None)
        if visible(m):
            out.append(message_dict(m, entities.get(m.chat_id)))
    return out


async def op_search_chat(acc, client, a):
    chat, query, days = a['chat'], a['query'], int(a.get('days', 0))
    limit = max(1, min(int(a.get('limit', 20)), 100))

    entity = await acc.resolve(client, chat)
    border = since(days)
    rows = await client.get_messages(entity, limit=limit, search=query)
    return [message_dict(m, entity) for m in rows if visible(m) and (not border or m.date >= border)]


async def op_recent(acc, client, a):
    chat, before_id = a['chat'], int(a.get('before_id', 0))
    limit = max(1, min(int(a.get('limit', 30)), 100))

    entity = await acc.resolve(client, chat)
    rows = await client.get_messages(entity, limit=limit, offset_id=before_id)
    return [message_dict(m, entity) for m in rows if visible(m)]


async def op_list_dialogs(acc, client, a):
    query, kind = a.get('query', ''), a.get('kind', 'all')
    limit = max(1, min(int(a.get('limit', 50)), 500))

    out = []
    for d in await acc.load_dialogs(client):
        k = chat_kind(d.entity)
        if (kind != 'all' and k != kind) or (query and query.lower() not in (d.name or '').lower()):
            continue
        out.append({'id': d.id, 'name': d.name, 'type': k,
                    'username': getattr(d.entity, 'username', None), 'unread': d.unread_count})
        if len(out) >= limit:
            break
    return out


OPS = {'search_global': op_search_global, 'search_chat': op_search_chat,
       'recent': op_recent, 'list_dialogs': op_list_dialogs}


async def dispatch(account, request):
    name = request['op']
    args = request.get('args', {})
    if (name != 'accounts' and name not in OPS) or not isinstance(args, dict):
        raise ValueError('Unsupported request')
    async with account.mutex:
        await account.ensure_login(verify=name == 'accounts')
        if name == 'accounts':
            return {'authorized': ['owner'], 'default': 'owner'}
        result = await OPS[name](account, account.client, args)
        return {'count': len(result), 'items': result}


async def handle(account, reader, writer):
    try:
        line = await asyncio.wait_for(reader.readline(), 10)
        result = await asyncio.wait_for(dispatch(account, json.loads(line)), 100)
        reply = {'ok': True, 'result': result}
    except FloodWaitError as error:
        reply = {'ok': False, 'error': f'Telegram rate limit. Wait {error.seconds} seconds.'}
    except Exception as error:
        # Telegram errors can include request data. Never reflect them to MCP or journald.
        hint = 'Check the dialog id and query.' if isinstance(error, ValueError) else 'Check tochi-tg.service.'
        reply = {'ok': False, 'error': f'{type(error).__name__}. {hint}'}
    try:
        writer.write((json.dumps(reply, ensure_ascii=False) + '\n').encode())
        await writer.drain()
    except ConnectionError:
        pass
    finally:
        writer.close()


async def main():
    logging.getLogger('telethon').setLevel(logging.CRITICAL)
    account = Account(json.loads(CREDENTIALS.read_text()))
    await account.ensure_login()
    SOCK.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(
        lambda r, w: handle(account, r, w), path=str(SOCK), limit=16384)
    os.chmod(SOCK, 0o660)
    try:
        async with server:
            await server.serve_forever()
    finally:
        await account.client.disconnect()


if __name__ == '__main__':
    asyncio.run(main())
