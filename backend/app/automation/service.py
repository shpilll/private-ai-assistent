"""Transaction-neutral reads and serialized singleton replacement."""

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.automation.models import AutomationSettings
from app.automation.schemas import AutomationConfig, SettingsView
from app.knowledge.service import acquire_core_lock, resource_etag


def _settings_row(session: Session) -> AutomationSettings:
    row = session.get(AutomationSettings, 1, populate_existing=True)
    if row is None:
        return AutomationSettings(id=1, config=AutomationConfig().model_dump(), version=1)
    return row


def get_settings(session: Session) -> AutomationConfig:
    return AutomationConfig.model_validate(_settings_row(session).config)


def _view(row: AutomationSettings) -> tuple[SettingsView, str]:
    return SettingsView(**row.config, version=row.version), resource_etag(row)


def get_settings_view(session: Session) -> tuple[SettingsView, str]:
    return _view(_settings_row(session))


def replace_settings(session: Session, config: AutomationConfig, if_match: str | None) -> tuple[SettingsView, str]:
    if if_match is None:
        raise HTTPException(428, 'Supply the current strong ETag in If-Match')
    acquire_core_lock(session)
    row = _settings_row(session)
    if if_match != resource_etag(row):
        raise HTTPException(412, 'If-Match must be the exact current strong resource ETag')
    values = config.model_dump()
    if row.config != values:
        row.config = values
        row.version += 1
        session.add(row)
        session.flush()
    return _view(row)
