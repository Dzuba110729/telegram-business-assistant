"""Узкий Bot API транспорт. Нет webhook-мутаций, загрузки файлов или SDK polling."""

import logging

import httpx


class TelegramError(RuntimeError):
    """Только безопасные коды: URL, description и тело ответа не сохраняются."""

    def __init__(self, code: int = 0, retry_after: int | None = None, *, rejected: bool = False):
        self.rejected = rejected
        self.code = code
        self.retry_after = retry_after
        super().__init__(f"Telegram API недоступен (код {code}).")


class TelegramAPI:
    METHODS = frozenset({
        "getMe", "getWebhookInfo", "getChat", "getChatMember", "getBusinessConnection",
        "getUpdates", "sendMessage", "answerCallbackQuery", "sendPhoto", "sendDocument",
    })

    def __init__(self, token: str, *, transport=None):
        # HTTPX INFO содержит URL с токеном. Даже внешняя настройка logging
        # не должна включить его в журнал этого процесса.
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).disabled = True
        self._client = httpx.Client(
            base_url=f"https://api.telegram.org/bot{token}/",
            timeout=httpx.Timeout(35, connect=10), follow_redirects=False,
            trust_env=False, transport=transport,
        )

    def close(self):
        self._client.close()

    def call(self, method: str, **params):
        if method not in self.METHODS:
            raise ValueError("Метод не разрешён тестовым транспортом.")
        try:
            response = self._client.post(method, json=params)
            body = response.json()
        except (httpx.HTTPError, ValueError):
            raise TelegramError() from None
        if not isinstance(body, dict):
            raise TelegramError() from None
        if body.get("ok") is False and type(body.get("error_code")) is int:
            code = body.get("error_code", response.status_code)
            delay = body.get("parameters", {}).get("retry_after") if isinstance(body.get("parameters", {}), dict) else None
            raise TelegramError(code if type(code) is int else 0,
                                delay if type(delay) is int and delay > 0 else None, rejected=True)
        if not response.is_success or body.get("ok") is not True or "result" not in body:
            raise TelegramError()
        return body["result"]
