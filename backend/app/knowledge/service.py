"""Owner core commands, shared by HTTP and future adapters.

Every core mutation takes the same transaction advisory lock before reading.
This deliberately serializes this single-owner MVP's small graph; locking only
existing children cannot protect against concurrently inserted children.
"""
from datetime import datetime, timezone
import hashlib
import json

from fastapi import HTTPException
from pydantic import TypeAdapter
from sqlalchemy import inspect, select, text

from app.db.models import Category, Goal, Project, Task, TaskStatusHistory
from app.db.records import Records, InvalidReference
from app.knowledge import schemas

CORE_MODELS = (Category, Goal, Project, Task)
SCHEMAS = {
    Category: (schemas.CategoryInput, schemas.CategoryPatch),
    Goal: (schemas.GoalInput, schemas.GoalPatch),
    Project: (schemas.ProjectInput, schemas.ProjectPatch),
    Task: (schemas.TaskInput, schemas.TaskPatch),
}


def resource_etag(row):
    """Strong, resource-specific validator of all persisted representation fields."""
    values = {column.key: getattr(row, column.key) for column in inspect(type(row)).columns}
    payload = json.dumps([row.__tablename__, values], sort_keys=True, default=str).encode()
    return '"' + hashlib.sha256(payload).hexdigest() + '"'


class CoreService(Records):
    def _lock(self):
        self.session.execute(text("SELECT pg_advisory_xact_lock(1731186511, 1)"))

    def _confirm(self, row, if_match):
        if if_match is None:
            raise HTTPException(428, "Read the item and explicitly confirm with its ETag in If-Match")
        if if_match != resource_etag(row):
            raise HTTPException(412, "If-Match must be the exact current strong resource ETag")

    def _references(self, values):
        for name, model in (("category_id", Category), ("project_id", Project), ("goal_id", Goal)):
            record_id = values.get(name)
            if record_id is not None and self.session.get(model, record_id, populate_existing=True) is None:
                raise InvalidReference()

    def _validate_area(self, row):
        """Check only this row and descendants affected by its changed links."""
        # The lock orders database writes. Refresh ORM instances too, since an
        # adapter can retain objects loaded before another session committed.
        goals = {g.id: g for g in self.session.scalars(select(Goal).execution_options(populate_existing=True)).all()}
        projects = {p.id: p for p in self.session.scalars(select(Project).execution_options(populate_existing=True)).all()}

        def goal_areas(goal_id):
            goal = goals.get(goal_id)
            return {goal.category_id} if goal and goal.category_id is not None else set()

        def project_areas(project):
            return ({project.category_id} if project.category_id is not None else set()) | goal_areas(project.goal_id)

        def check(areas):
            if len(areas) > 1:
                raise HTTPException(422, "Linked records must have a consistent effective area")

        affected_projects = {row.id} if isinstance(row, Project) else set()
        if isinstance(row, Goal):
            affected_projects = {p.id for p in projects.values() if p.goal_id == row.id}
        for project_id in affected_projects:
            check(project_areas(projects[project_id]))
        for task in self.session.scalars(select(Task).execution_options(populate_existing=True)).all():
            affected = (isinstance(row, Task) and task.id == row.id
                        or task.project_id in affected_projects
                        or isinstance(row, Goal) and task.goal_id == row.id)
            if not affected:
                continue
            areas = ({task.category_id} if task.category_id is not None else set()) | goal_areas(task.goal_id)
            if task.project_id is not None:
                areas |= project_areas(projects[task.project_id])
            check(areas)

    def create(self, values):
        values = SCHEMAS[self.model][0].model_validate(values).model_dump()
        self._lock()
        try:
            self._references(values)
            row = self.model(**values)
            if isinstance(row, Task) and row.status == "done":
                row.completed_at = datetime.now(timezone.utc)
            self.session.add(row)
            self.session.flush()
            self._validate_area(row)
            self._commit()
            return row
        except Exception:
            self.session.rollback()
            raise

    def update(self, record_id, values, *, if_match=None):
        values = TypeAdapter(SCHEMAS[self.model][1]).validate_python(values)
        self._lock()
        try:
            row = self.get(record_id, lock=True)
            if isinstance(row, Goal) or isinstance(row, Category) and {"strategic_priority", "autonomy_level", "active"} & values.keys():
                self._confirm(row, if_match)
            changed = {key: value for key, value in values.items() if getattr(row, key) != value}
            self._references(changed)
            if isinstance(row, Task) and changed:
                now = datetime.now(timezone.utc)
                if "status" in changed:
                    self.session.add(TaskStatusHistory(task_id=row.id, from_status=row.status,
                                                       to_status=changed["status"], changed_at=now))
                    row.completed_at = now if changed["status"] == "done" else None
                row.version += 1
                row.updated_at = now
            for key, value in changed.items():
                setattr(row, key, value)
            self.session.flush()
            if {"category_id", "project_id", "goal_id"} & changed.keys():
                self._validate_area(row)
            self._commit()
            return row
        except Exception:
            self.session.rollback()
            raise

    def delete(self, record_id, *, if_match=None):
        self._lock()
        try:
            row = self.get(record_id, lock=True)
            self._confirm(row, if_match)
            # SET NULL is a real task edit too: keep its version and audit time
            # in the same transaction as the explicitly confirmed parent deletion.
            link = {Category: "category_id", Goal: "goal_id", Project: "project_id"}.get(self.model)
            if link:
                linked_tasks = (select(Task).where(getattr(Task, link) == record_id)
                                .with_for_update().execution_options(populate_existing=True))
                tasks = self.session.scalars(linked_tasks).all()
                now = datetime.now(timezone.utc)
                for task in tasks:
                    setattr(task, link, None)
                    task.version += 1
                    task.updated_at = now
            self.session.delete(row)
            self._commit()
        except Exception:
            self.session.rollback()
            raise
