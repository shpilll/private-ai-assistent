"""Read and mutate explicit owner memory with the existing Note repository."""

from collections.abc import Mapping
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Category, Note, OperationAudit, Project
from app.db.records import InvalidReference, RecordMissing, Records
from app.knowledge.service import acquire_core_lock, strong_etag
from app.memory.models import MemoryEntry
from app.memory.schemas import (
    MemoryData, MemoryKind, MemorySummary, MemoryView, NoteData, NoteMemoryView, NoteVersionView,
    ReferenceMemoryView, TextMemoryView,
)
from app.policy import ExecutionContext, Origin


def _owner(context: ExecutionContext) -> None:
    if not isinstance(context, ExecutionContext) or context.origin is not Origin.OWNER_HTTP:
        raise HTTPException(403, "Owner execution is required")


def _confirm(if_match: str | None, expected: str) -> None:
    if if_match != expected:
        raise HTTPException(412, "Supply the current exact strong ETag")


def _note_view(note: Note) -> NoteVersionView:
    return NoteVersionView.model_validate(note)


def _memory_view(memory: MemoryEntry, note: Note | None) -> MemoryView:
    source = note if note is not None else memory
    fields = {
        "id": memory.id,
        "kind": memory.kind,
        "source": memory.source,
        "title": source.title,
        "category_id": source.category_id,
        "project_id": source.project_id,
        "note_id": memory.note_id,
        "version": source.version,
        "created_at": memory.created_at,
        "updated_at": source.updated_at or memory.updated_at,
    }
    if note is not None:
        return NoteMemoryView(**fields, body=note.body)
    if memory.kind == "reference":
        return ReferenceMemoryView(**fields, url=memory.url)
    return TextMemoryView(**fields, content=memory.content)


def _memory_etag(view: MemoryView) -> str:
    return strong_etag("explicit_memory", view.model_dump())


class MemoryService:
    def __init__(self, session: Session):
        self.session = session
        self.notes = Records(session, Note)

    def list(self, *, context: ExecutionContext, offset: int = 0, limit: int = 50,
             kind: MemoryKind | None = None) -> list[MemorySummary]:
        _owner(context)
        if offset < 0 or not 1 <= limit <= 200:
            raise HTTPException(422, "Invalid memory page")
        query = select(
            MemoryEntry.id, MemoryEntry.kind, MemoryEntry.source, MemoryEntry.note_id, MemoryEntry.created_at,
            func.coalesce(Note.title, MemoryEntry.title).label("title"),
            func.coalesce(Note.category_id, MemoryEntry.category_id).label("category_id"),
            func.coalesce(Note.project_id, MemoryEntry.project_id).label("project_id"),
            func.coalesce(Note.version, MemoryEntry.version).label("version"),
            func.coalesce(Note.updated_at, MemoryEntry.updated_at).label("updated_at"),
        ).outerjoin(Note, Note.id == MemoryEntry.note_id)
        if kind is not None:
            query = query.where(MemoryEntry.kind == kind)
        rows = self.session.execute(query.order_by(MemoryEntry.id).offset(offset).limit(limit)).mappings()
        return [MemorySummary.model_validate(row) for row in rows]

    def get(self, target_id: int, *, context: ExecutionContext) -> tuple[MemoryView, str]:
        _owner(context)
        # One SQL snapshot includes both the metadata and the linked content.
        query = (select(MemoryEntry, Note).outerjoin(Note, Note.id == MemoryEntry.note_id)
                 .where(MemoryEntry.id == target_id).execution_options(populate_existing=True))
        row = self.session.execute(query).one_or_none()
        if row is None:
            raise RecordMissing()
        view = _memory_view(*row)
        return view, _memory_etag(view)

    def get_note(self, target_id: int, *, context: ExecutionContext) -> tuple[NoteVersionView, str]:
        _owner(context)
        note = self.session.get(Note, target_id, populate_existing=True)
        if note is None:
            raise RecordMissing()
        view = _note_view(note)
        return view, strong_etag("note", view.model_dump())

    def apply_save(self, data: MemoryData, *, context: ExecutionContext) -> MemoryView:
        """Join the caller's transaction for the effect, its audit and any receipt."""
        _owner(context)
        acquire_core_lock(self.session)
        values = data.model_dump(exclude={"kind"})
        self._check_links(values)
        note = None
        if data.kind == "note":
            note = self.notes.insert(values)
            self.session.flush()
            entry = MemoryEntry(kind="note", note_id=note.id)
        else:
            entry = MemoryEntry(kind=data.kind, **values)
        self.session.add(entry)
        self.session.flush()
        return _memory_view(entry, note)

    def apply_update(self, target_id: int, data: Mapping, *, context: ExecutionContext, if_match: str) -> MemoryView:
        _owner(context)
        acquire_core_lock(self.session)
        entry, note = self._target(target_id)
        _confirm(if_match, _memory_etag(_memory_view(entry, note)))
        if data["kind"] != entry.kind:
            raise HTTPException(422, "Memory kind cannot be changed")
        values = {key: value for key, value in data.items() if key != "kind"}
        self._check_links(values)
        if note is not None:
            self.notes.change(note, values)
        else:
            changed = {key: value for key, value in values.items() if getattr(entry, key) != value}
            if changed:
                for key, value in changed.items():
                    setattr(entry, key, value)
                entry.version += 1
                entry.updated_at = datetime.now(timezone.utc)
        self.session.flush()
        return _memory_view(entry, note)

    def review_delete(self, target_id: int, *, context: ExecutionContext, if_match: str) -> MemoryView:
        """Validate the deletion target and hold any linked Note lock until transaction end."""
        _, _, view = self._review_delete(target_id, context=context, if_match=if_match)
        return view

    def _review_delete(self, target_id: int, *, context: ExecutionContext,
                       if_match: str | None) -> tuple[MemoryEntry, Note | None, MemoryView]:
        _owner(context)
        acquire_core_lock(self.session)
        entry, note = self._target(target_id)
        view = _memory_view(entry, note)
        _confirm(if_match, _memory_etag(view))
        return entry, note, view

    def apply_delete(self, target_id: int, *, context: ExecutionContext, if_match: str | None) -> MemoryView:
        """Delete the reviewed target and audit within the caller's transaction."""
        entry, note, view = self._review_delete(target_id, context=context, if_match=if_match)
        # Deleting a Note cascades to its chunks and the owning memory metadata.
        self.session.delete(note if note is not None else entry)
        self.session.add(OperationAudit(
            request_id=context.request_id, origin=context.origin.value, actor_class="owner",
            operation="delete_memory", object_type="memory", object_id=target_id, result="applied",
        ))
        self.session.flush()
        return view

    def apply_note_save(self, data: NoteData, *, context: ExecutionContext) -> NoteVersionView:
        _owner(context)
        acquire_core_lock(self.session)
        values = data.model_dump()
        self._check_links(values)
        note = self.notes.insert(values)
        self.session.flush()
        return _note_view(note)

    def apply_note_update(self, target_id: int, data: Mapping, *, context: ExecutionContext,
                          if_match: str) -> NoteVersionView:
        _owner(context)
        acquire_core_lock(self.session)
        note = self.notes.get(target_id, lock=True)
        _confirm(if_match, strong_etag("note", _note_view(note).model_dump()))
        self._check_links(data)
        self.notes.change(note, data)
        self.session.flush()
        return _note_view(note)

    def _target(self, target_id: int) -> tuple[MemoryEntry, Note | None]:
        entry = self.session.get(MemoryEntry, target_id, populate_existing=True)
        if entry is None:
            raise RecordMissing()
        # The core lock orders memory writers. Direct Note writers and the
        # index worker acquire the Note lock. Never lock metadata before a Note:
        # deleting a Note can lock its metadata through the foreign key.
        note = self.notes.get(entry.note_id, lock=True) if entry.note_id is not None else None
        return entry, note

    def _check_links(self, data: Mapping) -> None:
        for field, model in (("category_id", Category), ("project_id", Project)):
            identifier = data.get(field)
            if identifier is not None and self.session.get(model, identifier, populate_existing=True) is None:
                raise InvalidReference()
