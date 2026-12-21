"""Send one owner notification through the API outbox without handling business actions."""

from collections.abc import Awaitable, Callable

from pydantic import ValidationError

from app.automation.schemas import NotificationClaim, NotificationFinish
from app.telegram.client import BackendClient, BackendUnavailable
from app.telegram.state import Store


_TEXT = {
    'morning': 'Утренний черновик плана готов. Открыть: /plan {id}',
    'adaptation': 'Предложение по плану #{id} ждёт решения. Открыть: /pending',
    'evening': 'Вечерний отчёт готов. Открыть: /report {id}',
    'weekly': 'Недельный отчёт готов. Открыть: /report {id}',
    'deadline_reminder': 'Приближается срок задачи. Открыть: /task {id}',
    'event_reminder': 'Приближается событие. Открыть: /event {id}',
    'review_reminder': 'Пора повторить учебную тему. Открыть: /topic {id}',
    'notice': 'Новое уведомление LifeOS.',
}


def notification_text(kind: str, entity_id: int | None) -> str:
    if kind not in _TEXT or type(entity_id) is not int or entity_id < 1:
        return _TEXT['notice']
    return _TEXT[kind].format(id=entity_id)


class DeliveryRejected(Exception):
    """Telegram definitively rejected a send."""


class NotificationTransport:
    def __init__(self, backend: BackendClient, preferences: Store, send: Callable[[str], Awaitable[None]]):
        self._backend = backend
        self._preferences = preferences
        self._send = send

    async def deliver_one(self) -> bool:
        if not self._preferences.enabled():
            return False
        claim_response = await self._backend.apply(
            method='POST', path='/api/notifications/claim', body={}, if_match=None,
        )
        if claim_response.status_code == 204:
            return False
        if claim_response.status_code != 200:
            raise BackendUnavailable()
        try:
            claim = NotificationClaim.model_validate_json(claim_response.content)
        except ValidationError:
            raise BackendUnavailable() from None
        if not self._preferences.enabled():
            return False

        try:
            await self._send(notification_text(claim.kind, claim.entity_id))
        except DeliveryRejected:
            delivered = False
        else:
            delivered = True
        finish = NotificationFinish(id=claim.id, attempt=claim.attempt, lease_until=claim.lease_until,
                                    delivered=delivered)
        response = await self._backend.apply(
            method='POST', path='/api/notifications/finish', body=finish.model_dump(mode='json'), if_match=None,
        )
        if response.status_code not in (204, 409):
            raise BackendUnavailable()
        return True
