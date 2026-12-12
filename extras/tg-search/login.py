"""One-time interactive authorization under the isolated service account."""
import asyncio
import getpass
import json
import logging
import os
import re
import sys
import tempfile
import warnings
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

CREDENTIALS = Path('/var/lib/tochi-tg/login.json')


def save(config):
    with tempfile.NamedTemporaryFile(mode='w', dir=CREDENTIALS.parent, delete=False) as stream:
        json.dump(config, stream)
    os.replace(stream.name, CREDENTIALS)


async def login(owner):
    if CREDENTIALS.exists():
        if json.loads(CREDENTIALS.read_text())['owner'] != owner:
            raise SystemExit('Владелец бота изменился. Отключите старую сессию по инструкции в README.')
        print('Сохранённая сессия будет проверена при запуске сервиса.')
        return
    if not sys.stdin.isatty():
        raise SystemExit('Для входа нужен интерактивный терминал.')
    warnings.simplefilter('error', getpass.GetPassWarning)
    api_id = int(getpass.getpass('Telegram API ID: ').strip())
    api_hash = getpass.getpass('Telegram API hash: ').strip()
    phone = getpass.getpass('Номер владельца бота (с кодом страны): ').strip()
    if not (api_id > 0 and re.fullmatch('[0-9a-fA-F]{32}', api_hash)
            and re.fullmatch(r'\+[1-9][0-9]{5,14}', phone)):
        raise SystemExit('Проверьте API ID, API hash и номер телефона в формате +… без пробелов.')
    client = TelegramClient(StringSession(), api_id, api_hash, device_model='Tochi Search',
                            receive_updates=False, flood_sleep_threshold=0)
    await client.connect()
    try:
        await client.send_code_request(phone)
        code = getpass.getpass('Код из Telegram: ').strip()
        try:
            me = await client.sign_in(phone, code)
        except SessionPasswordNeededError:
            me = await client.sign_in(password=getpass.getpass('Пароль двухэтапной проверки: '))
        if not me or me.bot or me.id != owner:
            await client.log_out()
            raise SystemExit('Аккаунт не совпадает с владельцем бота. Сессия закрыта.')
        save({'api_id': api_id, 'api_hash': api_hash, 'session': client.session.save(), 'owner': owner})
    finally:
        await client.disconnect()


if __name__ == '__main__':
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(login(int(os.environ['BOT_OWNER_ID'])))
    except Exception as error:
        raise SystemExit(f'Вход не выполнен ({type(error).__name__}). Проверьте данные.') from None
