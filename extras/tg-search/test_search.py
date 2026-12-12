"""Offline tests, no Telegram credentials or network required."""
import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import daemon
import login
import server
from telethon.tl import functions, types


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_write_operations(self):
        self.assertEqual(set(daemon.OPS), {'list_dialogs', 'recent', 'search_chat', 'search_global'})
        with self.assertRaises(ValueError):
            await daemon.dispatch(None, {'op': 'send'})
        for request in [functions.messages.SendMessageRequest(types.InputPeerSelf(), 'test'),
                        functions.messages.ReadHistoryRequest(types.InputPeerSelf(), 1)]:
            with self.assertRaises(PermissionError):
                await daemon.ReadOnlyClient._call(None, None, [functions.updates.GetStateRequest(), request])

    async def test_assert_owner(self):
        account = object.__new__(daemon.Account)
        account.owner = 12
        account.client = MagicMock()
        account.client.is_connected.return_value = False
        account.client.connect = AsyncMock()
        account.client.disconnect = AsyncMock()
        account.client.get_me = AsyncMock(return_value=SimpleNamespace(id=13, bot=False))
        with self.assertRaises(PermissionError):
            await account.ensure_login()
        account.client.disconnect.assert_awaited_once()

    async def test_local_socket_and_private_dialogs(self):
        def dialog(uid, name):
            return SimpleNamespace(id=uid, name=name, entity=types.User(id=uid), unread_count=1)
        rows = [dialog(daemon.SERVICE_CHAT, 'Telegram'), dialog(12, 'Studio'), dialog(13, 'Studio 2')]
        account = object.__new__(daemon.Account)
        account.client = MagicMock()
        account.owner = 12
        account.client.get_me = AsyncMock(return_value=SimpleNamespace(id=12, bot=False))
        account.client.get_dialogs = AsyncMock(return_value=rows)
        account.mutex = asyncio.Lock()
        account.dialogs = []
        with tempfile.TemporaryDirectory(dir='/tmp') as root, patch.object(server, 'SOCK', root + '/search.sock'):
            sock = await asyncio.start_unix_server(lambda r, w: daemon.handle(account, r, w), path=server.SOCK)
            async with sock:
                self.assertEqual((await server.tg_accounts())['default'], 'owner')
                result = await server.tg_list_dialogs()
                self.assertEqual([item['id'] for item in result['items']], [12, 13])
                with self.assertRaises(RuntimeError):
                    await server.tg_recent_messages(str(daemon.SERVICE_CHAT))
                with self.assertRaises(RuntimeError) as info:
                    await server.acall('send token-private')
                self.assertNotIn('token-private', str(info.exception))
                with self.assertRaises(RuntimeError):
                    await server.tg_recent_messages('stud')
                self.assertEqual(await account.resolve(account.client, 'Studio'), rows[1].entity)
                self.assertEqual(await account.resolve(account.client, '13'), rows[2].entity)

    async def test_suppress_service_messages(self):
        self.assertFalse(daemon.visible(SimpleNamespace(chat_id=12, sender_id=daemon.SERVICE_CHAT)))
        self.assertFalse(daemon.visible(SimpleNamespace(chat_id=daemon.SERVICE_CHAT, sender_id=12)))

    async def test_mcp_read_only_tools(self):
        tools = await server.mcp.list_tools()
        self.assertEqual({t.name for t in tools}, {
            'tg_accounts', 'tg_list_dialogs', 'tg_search_chat', 'tg_search_global', 'tg_recent_messages'})
        self.assertTrue(all(t.annotations.readOnlyHint for t in tools))

    async def test_reuse_session_for_same_owner_only(self):
        with tempfile.TemporaryDirectory() as root, patch.object(login, 'CREDENTIALS', login.Path(root) / 'login.json'):
            login.save({'owner': 12})
            with self.assertRaises(SystemExit) as error:
                await login.login(13)
            self.assertIn('изменился', str(error.exception))

    def test_session_file_private(self):
        with tempfile.TemporaryDirectory() as root, patch.object(login, 'CREDENTIALS', login.Path(root) / 'login.json'):
            login.save({'owner': 12})
            self.assertEqual(os.stat(login.CREDENTIALS).st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(login.CREDENTIALS.read_text()), {'owner': 12})


if __name__ == '__main__':
    unittest.main()
