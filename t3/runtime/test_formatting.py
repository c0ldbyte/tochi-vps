import test_support  # Install offline boundaries before application imports.
import unittest
from unittest.mock import patch

import formatting as fmt
import tglib


def selected(text, entity):
    raw = text.encode("utf-16-le")
    return raw[entity["offset"] * 2:(entity["offset"] + entity["length"]) * 2].decode("utf-16-le")


class FormattingTests(unittest.TestCase):
    def test_astral_offsets_and_nested_styles(self):
        text, entities = fmt.render('🟢 **Важно: _текст_** и [задача](https://linear.app/x)')
        self.assertEqual(text, '🟢 Важно: текст и задача')
        self.assertEqual({e['type']: selected(text, e) for e in entities},
                         {'bold': 'Важно: текст', 'italic': 'текст', 'text_link': 'задача'})
        self.assertEqual(next(e for e in entities if e['type'] == 'bold')['offset'], 3)

    def test_blocks_and_literal_html(self):
        text, entities = fmt.render('# Итог\n\n- Готово\n> Цитата\n> Продолжение\n<script>x</script>')
        self.assertEqual(text, 'Итог\n\n• Готово\nЦитата\nПродолжение\n<script>x</script>')
        self.assertEqual([selected(text, e) for e in entities], ['Итог', 'Цитата\nПродолжение'])

    def test_code_is_not_interpreted(self):
        text, entities = fmt.render('```python\nx = "**не жирный**"\n```\n`a_b` и foo_bar_baz')
        self.assertEqual(text, 'x = "**не жирный**"\na_b и foo_bar_baz')
        self.assertEqual({e['type'] for e in entities}, {'pre', 'code'})

    def test_unbalanced_markers_and_unsafe_links_stay_literal(self):
        source = '**незакрыто и [текст](javascript:alert) <b>HTML</b>'
        self.assertEqual(fmt.render(source), (source, []))

    def test_split_preserves_utf16_entities_and_every_character(self):
        expected = ('😀А\n' * 2100) + 'конец'
        source = '**' + expected + '**'
        parts = fmt.parts(source)
        self.assertTrue(''.join(p['text'] for p in parts) == expected)
        self.assertGreater(len(parts), 1)
        for part in parts:
            self.assertLessEqual(fmt.units(part['text']), 4000)
            self.assertTrue(part['entities'])
            for e in part['entities']:
                self.assertTrue(selected(part['text'], e))
                self.assertLessEqual(e['offset'] + e['length'], fmt.units(part['text']))

    def test_link_can_cross_parts(self):
        parts = fmt.parts('[' + '😀' * 70 + '](https://example.com)', limit=40)
        self.assertEqual(''.join(selected(p['text'], p['entities'][0]) for p in parts), '😀' * 70)

    def test_plain_opt_out(self):
        source = '**буквально**'
        self.assertEqual(tglib.message_parts(source, formatted=False), [{'text': source, 'entities': []}])
        with patch.dict('os.environ', {'TG_FORMATTED_MESSAGES': '0'}):
            self.assertEqual(tglib.message_parts(source)[0]['text'], source)

    def test_balanced_link_and_escaped_delimiter(self):
        text, entities = fmt.render('[wiki](https://en.wikipedia.org/wiki/Function_(mathematics))')
        self.assertEqual(text, 'wiki')
        self.assertEqual(entities[0]['url'], 'https://en.wikipedia.org/wiki/Function_(mathematics)')
        text, entities = fmt.render(r'**a \** b**')
        self.assertEqual(text, 'a ** b')
        self.assertEqual(selected(text, entities[0]), 'a ** b')

    def test_rejected_entities_fall_back_but_not_network_errors(self):
        data = {'chat_id': 1, 'text': 'текст', 'entities': [{'type': 'bold', 'offset': 0, 'length': 5}]}
        with patch.object(tglib, 'call', side_effect=[tglib.TelegramError("sendMessage: 400 can't parse entities"), {'ok': True}]) as call:
            self.assertEqual(tglib.call_with_entities('sendMessage', data), {'ok': True})
            self.assertNotIn('entities', call.call_args.args[1])
        with patch.object(tglib, 'call', side_effect=tglib.TelegramError('sendMessage: 403 Forbidden')) as call:
            with self.assertRaises(tglib.TelegramError):
                tglib.call_with_entities('sendMessage', data)
            self.assertEqual(call.call_count, 1)

    def test_photo_caption_splits_and_uploads_once(self):
        with patch.object(tglib, 'call', return_value={'message_id': 1}) as call:
            tglib.send_photo(1, '/tmp/photo.png', '**' + '😀' * 700 + '**', reply_to=4)
            self.assertEqual(call.call_args_list[0].args[0], 'sendPhoto')
            self.assertEqual(call.call_args_list[0].kwargs['files'], {'photo': '/tmp/photo.png'})
            self.assertEqual(call.call_args_list[1].args[0], 'sendMessage')
            self.assertLessEqual(fmt.units(call.call_args_list[0].args[1]['caption']), 1000)


if __name__ == '__main__':
    unittest.main()
