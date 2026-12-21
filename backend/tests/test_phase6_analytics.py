from datetime import UTC, date, datetime
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.activity.models import Activity
from app.automation.schemas import AutomationConfig
from app.automation.service import get_settings_view, replace_settings
from app.db.database import Base, make_engine
from app.db.models import Category, Goal, Project, Task, TaskStatusHistory
from app.learning.models import LearningRecord, LearningRoadmap, LearningTopic
from app.planning.models import DailyPlan
from app.scheduling.models import SchedulingSettings
from app.main import app


DAY = date(2026, 3, 8)
START = datetime(2026, 3, 8, 5, tzinfo=UTC)
END = datetime(2026, 3, 9, 4, tzinfo=UTC)
CREATED = datetime(2026, 3, 1, tzinfo=UTC)


class ReportTests(unittest.TestCase):
    def setUp(self):
        name = "report_test_" + uuid4().hex
        engine = make_engine().execution_options(schema_translate_map={None: name})
        self.engine = engine
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            conn.execute(CreateSchema(name))
            Base.metadata.create_all(conn)

        def drop():
            with engine.begin() as conn:
                conn.execute(DropSchema(name, cascade=True))

        self.addCleanup(drop)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.db.get(SchedulingSettings, 1).timezone = "America/New_York"
        self.db.commit()

    def service(self):
        try:
            from app.analytics import service
        except ModuleNotFoundError as error:
            if error.name != "app.analytics":
                raise
            self.fail("The Phase 6 report service is missing")
        return service

    def test_calendar_periods_and_range_validation(self):
        from fastapi import HTTPException

        period = self.service().report_period
        self.assertEqual(period("week", anchor=DAY), (date(2026, 3, 2), DAY))
        self.assertEqual(period("month", anchor=date(2024, 2, 10)), (date(2024, 2, 1), date(2024, 2, 29)))
        with self.assertRaises(HTTPException):
            period("custom", start_date=date(2026, 3, 1), end_date=date(2026, 4, 1))
        with self.assertRaises(HTTPException):
            period("day", anchor=DAY, start_date=DAY, end_date=DAY)

    def test_report_uses_latest_approved_plan_and_persisted_facts(self):
        self.db.add(Category(id=90, title="Analysis"))
        self.db.flush()
        self.db.add(Goal(id=901, title="Goal", category_id=90))
        self.db.flush()
        self.db.add(Project(id=902, title="Project", goal_id=901))
        self.db.add(LearningRoadmap(id=904, category_id=90, title="Roadmap", learning_goal="Practice",
                                    status="active", created_at=CREATED, updated_at=CREATED))
        self.db.flush()
        self.db.add(LearningTopic(id=905, roadmap_id=904, title="Topic", position=0, status="needs_review",
                                  linked_task_ids=[], linked_note_ids=[], linked_document_ids=[],
                                  created_at=CREATED, updated_at=CREATED))
        self.db.add_all([
            Task(id=911, title="Done then reopened", status="in_progress", created_at=CREATED,
                 project_id=902, due_date=DAY, estimated_minutes=30),
            Task(id=912, title="Missed", status="todo", created_at=CREATED, category_id=90,
                 due_at=datetime(2026, 3, 8, 16, tzinfo=UTC), estimated_minutes=90),
        ])
        self.db.flush()
        self.db.add(LearningRecord(topic_id=905, kind="review", local_date=DAY, previous_status="in_progress",
                                   status="needs_review", linked_task_ids=[], linked_note_ids=[],
                                   linked_document_ids=[], created_at=START))
        self.db.add_all([
            TaskStatusHistory(task_id=911, from_status="todo", to_status="done",
                              changed_at=datetime(2026, 3, 8, 18, tzinfo=UTC)),
            TaskStatusHistory(task_id=911, from_status="done", to_status="in_progress",
                              changed_at=datetime(2026, 3, 8, 19, tzinfo=UTC)),
            TaskStatusHistory(task_id=911, from_status="in_progress", to_status="done",
                              changed_at=datetime(2026, 3, 8, 20, tzinfo=UTC)),
            TaskStatusHistory(task_id=911, from_status="done", to_status="in_progress", changed_at=END),
            DailyPlan(id=921, local_date=DAY, revision=1, timezone="America/New_York", status="superseded",
                      approved_at=START, content={"items": [{"task_id": 912}]}, captured_context={}),
            DailyPlan(id=922, local_date=DAY, revision=2, timezone="America/New_York", status="active",
                      approved_at=datetime(2026, 3, 8, 7, tzinfo=UTC),
                      content={"items": [{"task_id": 911}]}, captured_context={}),
            DailyPlan(id=923, local_date=DAY, revision=3, timezone="America/New_York", status="draft",
                      content={"items": [{"task_id": 912}]}, captured_context={}),
            Activity(category_id=90, source="manual", state="recorded", started_at=START, ended_at=END,
                     duration_seconds=82800, created_at=START, updated_at=START),
            Activity(category_id=90, source="manual", state="recorded", outcome="Observation",
                     created_at=START, updated_at=START),
        ])
        self.db.commit()
        self.configure_formula({
            "version": 1, "weights": {"plan_completion": 60, "deadline_adherence": 40}, "minimum_sample": 1,
        })
        report = self.service().build_report(self.db, start_date=DAY, end_date=DAY, now=END)
        self.assertEqual(report["activity"]["elapsed_seconds"], 82800)
        self.assertEqual(report["activity"]["unknown_duration_count"], 1)
        self.assertEqual(report["tasks"]["completed_in_period"], 1)
        self.assertEqual(report["deadlines"]["met"], 1)
        self.assertEqual(report["deadlines"]["missed"], 1)
        self.assertEqual(report["plan"]["days"][0]["plan_id"], 922)
        self.assertEqual(report["plan"]["planned_tasks"], 1)
        self.assertEqual(report["plan"]["completed_tasks"], 1)
        self.assertEqual(report["productivity"]["score"], 80.0)
        self.assertEqual(report["goals"][0]["id"], 901)
        self.assertEqual(report["learning"]["records"], {"review": 1, "study": 0})
        self.assertEqual(report["learning"]["assessment_changes"], 1)
        self.assertEqual(report["attention"][0]["topics_needing_review"], 1)

    def test_missing_data_has_no_productivity_score(self):
        service = self.service()
        for config in (None, {"version": 1, "weights": {"plan_completion": 100, "deadline_adherence": 0}, "minimum_sample": 1}):
            self.configure_formula(config)
            report = service.build_report(self.db, start_date=DAY, end_date=DAY, now=END)
            self.assertIsNone(report["activity"]["elapsed_seconds"])
            self.assertIsNone(report["productivity"]["score"])
            self.assertEqual(report["plan"]["planned_tasks"], 0)

    def test_past_period_has_upcoming_deadlines_relative_to_report_time(self):
        now = datetime(2026, 3, 13, 16, tzinfo=UTC)
        self.db.add_all([
            Task(id=931, title='Already due', due_date=date(2026, 3, 10), created_at=CREATED),
            Task(id=932, title='Upcoming next week', due_date=date(2026, 3, 17), created_at=CREATED),
        ])
        self.db.commit()
        report = self.service().build_report(self.db, start_date=date(2026, 3, 2), end_date=DAY, now=now)
        self.assertEqual([task['id'] for task in report['upcoming_deadlines']], [932])
        self.assertEqual(report['start_date'], '2026-03-02')

    def configure_formula(self, formula):
        _, etag = get_settings_view(self.db)
        replace_settings(self.db, AutomationConfig(productivity_formula=formula), etag)
        self.db.commit()

    def test_owner_only_report_route_and_query_validation(self):
        token = "synthetic-analytics-owner-for-http-tests"
        with patch.dict("os.environ", {"LIFEOS_OWNER_TOKEN": token}), patch.object(app.state, "engine", self.engine,
                                                                                   create=True):
            client = TestClient(app, raise_server_exceptions=False)
            self.addCleanup(client.close)
            headers = {"Authorization": f"Bearer {token}"}
            params = {"period": "week", "date": "2026-03-08"}
            self.assertEqual(client.get("/api/analytics", params=params).status_code, 401)
            report = client.get("/api/analytics", params=params, headers=headers)
            self.assertEqual(report.status_code, 200, report.text)
            self.assertEqual(report.json()["start_date"], "2026-03-02")
            self.assertEqual(report.json()["timezone"], "America/New_York")
            invalid = client.get("/api/analytics", params={"period": "custom"}, headers=headers)
            self.assertEqual(invalid.status_code, 422)
