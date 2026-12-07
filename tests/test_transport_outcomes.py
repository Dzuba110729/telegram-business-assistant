"""Wire response certainty is preserved; no Telegram sockets."""
import unittest

import httpx

from tg_assistant.telegram_api import TelegramAPI, TelegramError
from tg_assistant.runtime import failure


class TransportOutcomesTests(unittest.TestCase):
    def test_confirmed_rejection_vs_http_or_network_unknown(self):
        self.assertEqual(failure(TelegramError(502)), 'uncertain')
        cases = [
            (httpx.Response(429, json={'ok': False, 'error_code': 429, 'parameters': {'retry_after': 17}}), 'rate_limit', True),
            (httpx.Response(403, json={'ok': False, 'error_code': 403}), 'permanent_rejection', True),
            (httpx.Response(500, json={'ok': False, 'error_code': 500}), 'temporary_rejection', True),
            (httpx.Response(400, json={'ok': False, 'error_code': 400}), 'permanent_rejection', True),
            (httpx.Response(502, text='PRIVATE_GATEWAY'), 'uncertain', False),
            (httpx.Response(502, json={'error_code': 502}), 'uncertain', False),
            (httpx.Response(200, json={'ok': True}), 'uncertain', False),
            (httpx.Response(200, json=[]), 'uncertain', False),
            (httpx.Response(302), 'uncertain', False),
            (httpx.ReadTimeout('PRIVATE_TOKEN'), 'uncertain', False),
            (httpx.ConnectError('PRIVATE_TOKEN'), 'uncertain', False),
        ]
        for response, outcome, rejected in cases:
            with self.subTest(outcome=outcome):
                def handler(request):
                    if isinstance(response, Exception):
                        raise response
                    return response
                api = TelegramAPI('10:PRIVATE_TOKEN', transport=httpx.MockTransport(handler))
                try:
                    with self.assertRaises(TelegramError) as caught:
                        api.call('sendMessage', chat_id=30, text='PRIVATE_TEXT')
                    self.assertEqual(caught.exception.rejected, rejected)
                    self.assertEqual(failure(caught.exception), outcome)
                    self.assertNotIn('PRIVATE', str(caught.exception))
                    if outcome == 'rate_limit':
                        self.assertEqual(caught.exception.retry_after, 17)
                finally:
                    api.close()

    def test_retry_after_is_not_leaked_or_taken_from_invalid_parameters(self):
        def handler(request):
            return httpx.Response(429, json={'ok': False, 'error_code': 429, 'parameters': 'PRIVATE'})
        api = TelegramAPI('10:PRIVATE', transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(TelegramError) as caught:
                api.call('sendMessage', chat_id=30, text='test')
            self.assertTrue(caught.exception.rejected)
            self.assertIsNone(caught.exception.retry_after)
        finally:
            api.close()
