"""One fail-closed audience policy for routing, operator actions and delivery.

Business requires an explicit mode and Telegram's selected recipients.
No channel membership or user names grant authority.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Audience:
    settings: object

    def client(self, user):
        s = self.settings
        if (type(user) is not int or not 0 < user < 2**63
                or user in {s.anna_telegram_id, s.test_bot_id, s.test_excluded_client_id}):
            return False
        return (s.direct_audience == 'open'
                or s.direct_audience == 'pilot' and user == s.test_client_id
                or s.direct_audience == 'allowlist' and user in s.direct_client_ids)

    def direct(self, user):
        return (type(user) is int and user > 0 and user == self.settings.anna_telegram_id) or self.client(user)

    def business(self, scope, user):
        s = self.settings
        # selected is only an audience predicate. Router and sender must each
        # validate this exact scope live against Operator's owner ID and can_reply.
        return bool(isinstance(scope, str) and 0 < len(scope) <= 256 and self.client(user)
                    and (s.business_audience == 'selected' or scope == s.test_business_connection_id)
                    and (s.business_audience == 'pilot' and user == s.test_client_id
                         or s.business_audience == 'allowlist' and user in s.business_client_ids
                         or s.business_audience == 'selected'))

    def handoff(self, row, user):
        return bool(row and row['user_id'] == user and row['chat_id'] == user
                    and self.business(row['connection_id'], user))
