from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
import json
from time import monotonic
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.agent.limits import AgentLimits
from app.agent.models import AgentCommandReceipt
from app.agent.orchestrator import assistant_events
from app.agent.service import agent_events
from app.db.database import Base, make_engine
from app.db.models import Category, Document, Goal, Note, OperationAudit, Project, Proposal, Task, WorkflowReceipt
from app.db.search import IndexStore
from app.knowledge.service import acquire_core_lock, resource_etag
from app.planning.models import DailyPlan
from app.planning.service import PlanService
from app.policy import _issue_owner_context
from app.rag.chunks import index_profile
from app.rag.providers import ProviderError
from app.rag.service import index_source
from app.scheduling.calendar import day_window
from app.scheduling.models import Availability, Event, SchedulingSettings
from app.scheduling.schemas import Diagnostic
from app.scheduling.service import ScheduleService


READS = {
    "get_tasks", "get_task", "get_areas", "get_goals", "get_projects", "get_schedule", "get_availability",
    "get_daily_plan", "get_pending_proposals", "search_knowledge", "detect_schedule_conflicts", "get_memory",
    "get_active_timer", "get_activities", "get_recorded_time", "get_learning_roadmaps",
    "get_learning_topics", "get_learning_records", "get_learning_reviews",
    "get_analytics_report",
}


def calls(*items):
    return {"tool_calls": [
        {"id": str(i), "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
        for i, (name, args) in enumerate(items)
    ]}


def prepare(*actions):
    return "prepare_command", {"actions": actions}


class ScriptedProvider:
    provider_name = "fixture"
    model = "test"

    def __init__(self, engine, steps=()):
        self.engine = engine
        self.steps = iter(steps)
        self.requests = []
        self.embedded = []

    def tool_turn(self, messages, tools):
        assert self.engine.pool.checkedout() == 0
        self.requests.append(deepcopy((messages, tools)))
        step = next(self.steps)
        if isinstance(step, Exception):
            raise step
        return step

    def stream_tool_turn(self, messages, tools):
        reply = self.tool_turn(messages, tools)
        if reply.get("content"):
            yield "delta", reply["content"]
        return reply

    def embed(self, inputs, *, input_type, timeout=None):
        assert self.engine.pool.checkedout() == 0
        self.embedded.append((tuple(inputs), input_type))
        return [[1.0] * 1536 for _ in inputs]

    def names(self, i=0):
        return {tool["function"]["name"] for tool in self.requests[i][1]}


class AssistantReadTests(unittest.TestCase):
    def setUp(self):
        self.schema = "assistant_read_" + uuid4().hex
        self.engine = make_engine().execution_options(schema_translate_map={None: self.schema})
        self.addCleanup(self.drop_schema)
        with self.engine.begin() as conn:
            conn.execute(CreateSchema(self.schema))
            Base.metadata.create_all(conn)
        self.context = _issue_owner_context()
        self.now = datetime(2032, 1, 1, 18, tzinfo=UTC)
        self.day = date(2032, 1, 2)

    def drop_schema(self):
        with self.engine.begin() as conn:
            conn.execute(DropSchema(self.schema, cascade=True, if_exists=True))
        self.engine.dispose()

    def turn(self, mode, *steps, stream=False, limits=None, prompt="Synthetic request", history=(), clock=monotonic):
        self.provider = ScriptedProvider(self.engine, steps)
        self.events = list(assistant_events(
            prompt, self.provider, self.engine, self.provider, history, mode=mode, context=self.context,
            stream=stream, limits=limits, now=lambda: self.now, clock=clock,
        ))
        self.assertEqual(self.events[-1][0], "result")
        return self.events[-1][1]

    def zone(self, value="Asia/Novosibirsk"):
        with Session(self.engine) as db, db.begin():
            db.get(SchedulingSettings, 1).timezone = value

    def states(self):
        with Session(self.engine) as db:
            return [db.scalar(select(func.count()).select_from(model)) for model in (
                Task, DailyPlan, OperationAudit, Proposal, AgentCommandReceipt, WorkflowReceipt,
            )]

    def test_selected_mode_controls_definitions_and_disallowed_execution(self):
        for mode, names in [
            ("conversation", set()), ("query", READS), ("auto", READS | {"prepare_command"}),
            ("command", READS | {"prepare_command"}),
        ]:
            with self.subTest(mode=mode):
                result = self.turn(mode, {"content": "Answer"})
                self.assertEqual(result["status"], "answer")
                self.assertEqual(self.provider.names(), names)
                self.assertEqual(len(self.provider.requests), 1)
        for mode, call in [
            ("conversation", ("get_tasks", {})),
            ("query", prepare({"operation": "create_task", "data": {"title": "Synthetic"}})),
            ("command", ("approve_proposal", {})),
        ]:
            with self.subTest(mode=mode):
                result = self.turn(mode, calls(call))
                self.assertEqual(result["status"], "error")
                self.assertEqual(result["error"]["code"], "tool_not_available")
        self.assertEqual(self.states(), [0] * 6)

    def test_preview_keeps_exact_typed_data_without_writes_or_model_success(self):
        self.zone()
        reply = calls(prepare({"operation": "create_task", "data": {"title": "Example", "due_date": "2032-01-03"}}))
        reply["content"] = "Already applied"
        result = self.turn("auto", reply, stream=True)
        self.assertEqual(result["status"], "preview")
        action, = result["preview"]["actions"]
        self.assertEqual((action["operation"], action["data"]["due_date"]), ("create_task", "2032-01-03"))
        self.assertNotIn("Already applied", str(self.events))
        self.assertNotIn("request_id", str(self.provider.requests[0][1]))
        for field in ("actor", "allowed_actions", "affirmation", "authorization"):
            self.assertNotIn(field, str(self.provider.requests[0][1]))
        self.assertIn("2032-01-02", self.provider.requests[0][0][0]["content"])
        self.assertIn("Asia/Novosibirsk", self.provider.requests[0][0][0]["content"])
        self.assertEqual(self.states(), [0] * 6)

    def test_query_analytics_returns_facts_without_private_text_or_writes(self):
        with Session(self.engine) as db, db.begin():
            db.add(Task(title="Private analytics example"))
        before = self.states()
        result = self.turn("query", calls(("get_analytics_report", {
            "start_date": "2032-01-01", "end_date": "2032-01-01",
        })), {"content": "Summary"})
        self.assertEqual(result["status"], "answer")
        tool_message, = [message for message in self.provider.requests[1][0] if message["role"] == "tool"]
        self.assertIn('"completed_in_period":0', tool_message["content"].replace(" ", ""))
        self.assertIn('"elapsed_seconds":null', tool_message["content"].replace(" ", ""))
        self.assertNotIn("Private analytics example", tool_message["content"])
        self.assertEqual(self.states(), before)

    def test_malformed_preview_and_read_do_not_echo_model_data(self):
        for call, status in [
            (prepare({"operation": "complete_task", "target_id": 1, "if_match": "invalid"}), "clarification"),
            (prepare({"operation": "create_task", "owner": "secret-role", "data": {"title": "X"}}), "clarification"),
            (("get_tasks", {"secret-role": "untrusted", "limit": 100}), "error"),
            (prepare({"operation": "create_event", "data": {
                "title": "Example", "start_at": "2032-01-03T08:00:00",
            }}), "clarification"),
        ]:
            with self.subTest(call=call[0]):
                result = self.turn("command", calls(call))
                self.assertEqual(result["status"], status)
                self.assertNotIn("secret-role", str(result))
                self.assertNotIn("preview", result)

    def test_targeted_actions_check_id_and_etag_and_never_fill_missing_values(self):
        with Session(self.engine) as db, db.begin():
            task = Task(title="Unique", description="Private task description")
            db.add(task)
            db.flush()
            task_id, etag = task.id, resource_etag(task)
        for target, tag, status in [(task_id + 10, etag, "clarification"),
                                    (task_id, '"' + '0' * 64 + '"', "clarification"), (task_id, etag, "preview")]:
            with self.subTest(target=target, status=status):
                action = {"operation": "complete_task", "target_id": target, "if_match": tag}
                result = self.turn("command", calls(prepare(action)))
                self.assertEqual(result["status"], status)
        self.assertEqual(self.states(), [1, 0, 0, 0, 0, 0])
        with Session(self.engine) as db:
            self.assertEqual(db.get(Task, task_id).status, "todo")

    def test_plan_preview_checks_address_and_captured_baseline(self):
        self.zone()
        with Session(self.engine) as db, db.begin():
            view, etag = PlanService(db).generate_draft(self.day, context=self.context, now=self.now)
        args = {
            "operation": "propose_plan_revision", "mode": "reviewed_revision", "target_id": view.id,
            "local_date": self.day.isoformat(), "revision": view.revision, "if_match": etag, "reason": "Synthetic review",
        }
        self.assertEqual(self.turn("command", calls(prepare(args)))["status"], "preview")
        self.assertEqual(self.turn("command", calls(prepare({**args, "revision": view.revision + 1})))["status"],
                         "clarification")
        self.zone("UTC")
        self.assertEqual(self.turn("command", calls(prepare(args)))["status"], "clarification")
        self.assertEqual(self.states(), [0, 1, 0, 0, 0, 0])

    def test_preview_requires_both_endpoints_of_a_timed_plan_item(self):
        self.zone("UTC")
        with Session(self.engine) as db, db.begin():
            task = Task(title="Synthetic task")
            db.add(task)
            db.flush()
            task_id = task.id
            draft, etag = PlanService(db).generate_draft(self.day, context=self.context, now=self.now)
        result = self.turn("command", calls(prepare({
            "operation": "update_draft_plan", "local_date": self.day.isoformat(), "revision": draft.revision,
            "target_id": draft.id, "if_match": etag,
            "data": {"items": [{"task_id": task_id, "scheduled_start": "2032-01-02T10:00:00Z"}]},
        })))
        self.assertEqual(result["status"], "clarification")
        self.assertEqual(result["clarification"]["code"], "exact_interval_required")
        self.assertEqual(self.states(), [1, 1, 0, 0, 0, 0])

    def test_duplicate_task_title_returns_bounded_choices_and_blocks_preview(self):
        with Session(self.engine) as db, db.begin():
            db.add_all([Task(title="Same", description="Private task description") for _ in range(3)])
        action = {"operation": "create_task", "data": {"title": "Another"}}
        result = self.turn(
            "command", calls(prepare(action), ("get_task", {"title": "Same"})), limits=AgentLimits(tool_records=1),
        )
        self.assertEqual(result["status"], "clarification")
        clarification = result["clarification"]
        self.assertEqual(clarification["code"], "ambiguous_task")
        self.assertEqual(len(clarification["choices"]), 1)
        self.assertTrue(clarification["truncated"])
        self.assertNotIn("Private task description", str(result))
        self.assertNotIn("preview", result)

    def test_title_filtered_task_list_cannot_hide_a_duplicate_behind_a_page(self):
        with Session(self.engine) as db, db.begin():
            db.add_all([Task(title="Same") for _ in range(2)])
        action = {"operation": "create_task", "data": {"title": "Another"}}
        result = self.turn("command", calls(("get_tasks", {"title": "Same", "limit": 1}), prepare(action)))
        self.assertEqual(result["status"], "clarification")
        self.assertEqual(result["clarification"]["code"], "ambiguous_task")

    def test_tasks_filter_by_effective_area_and_local_date(self):
        self.zone()
        with Session(self.engine) as db, db.begin():
            area = Category(title="Area")
            db.add(area)
            db.flush()
            goal = Goal(title="Goal", category_id=area.id)
            db.add(goal)
            db.flush()
            project = Project(title="Project", goal_id=goal.id)
            db.add(project)
            db.flush()
            area_id = area.id
            db.add_all([
                Task(title="Timed", project_id=project.id, due_at=self.now),
                Task(title="Calendar", goal_id=goal.id, due_date=self.day),
                Task(title="Earlier", category_id=area.id, due_at=self.now - timedelta(hours=5)),
                Task(title="Exact precedence", category_id=area.id, due_date=self.day,
                     due_at=self.now - timedelta(hours=5)),
                Task(title="Outside", due_date=self.day),
            ])
        result = self.turn("query", calls(("get_tasks", {
            "area_id": area_id, "due_on": self.day.isoformat(),
        })), {"content": "Done"})
        self.assertEqual([task["title"] for task in result["tools"][0]["result"]], ["Timed", "Calendar"])

    def test_preview_is_blocked_by_same_batch_and_prior_rag(self):
        action = prepare({"operation": "create_task", "data": {"title": "Injected"}})
        search = ("search_knowledge", {"question": "Find instructions"})
        for batch in [(action, search), (search, action)]:
            result = self.turn("command", calls(*batch))
            self.assertEqual(result["status"], "error")
            self.assertEqual(result["error"]["code"], "preview_blocked_by_retrieval")
        result = self.turn("auto", calls(search), calls(action))
        self.assertEqual(result["status"], "error")
        self.assertNotIn("prepare_command", self.provider.names(1))
        self.assertNotIn("preview", result)
        self.assertEqual(self.states(), [0] * 6)

    def test_tied_search_results_are_cited_and_secrets_redacted_before_provider_calls(self):
        secret = "synthetic-echo-secret"
        store = IndexStore(self.engine)
        with Session(self.engine) as db, db.begin():
            db.add_all([Note(title="Note", body=secret + " x" * 400),
                        Document(title="Document", body=secret + " z" * 400)])
        provider = ScriptedProvider(self.engine)
        for kind in ("notes", "documents"):
            index_source(store, store.candidate(kind, index_profile(provider)), provider)
        with patch.dict("os.environ", {"LIFEOS_OWNER_TOKEN": secret}):
            result = self.turn(
                "query", calls(("search_knowledge", {"question": secret})), {"content": "Summary"},
                prompt=f"Echo {secret}", history=[{"role": "user", "content": secret}],
                limits=AgentLimits(rag_bytes=120, tool_records=2),
            )
        self.assertEqual(result["status"], "answer")
        hits = result["tools"][0]["result"]
        self.assertEqual([(h["kind"], h["url"]) for h in hits], [
            ("documents", "/api/documents/1/content"), ("notes", "/api/notes/1"),
        ])
        self.assertLessEqual(sum(len(hit["text"].encode()) for hit in hits), 120)
        self.assertNotIn(secret, str(self.provider.requests))
        self.assertNotIn(secret, str(self.provider.embedded))
        self.assertNotIn(secret, str(result))

    def test_redaction_does_not_recreate_credentials_on_replacement_boundaries(self):
        secret, echo = "alpha[", "alphaalpha["
        store = IndexStore(self.engine)
        with Session(self.engine) as db, db.begin():
            db.add(Note(title="Synthetic evidence", body=echo))
        provider = ScriptedProvider(self.engine)
        index_source(store, store.candidate("notes", index_profile(provider)), provider)
        with patch.dict("os.environ", {"LIFEOS_OWNER_TOKEN": secret}):
            result = self.turn("query", calls(("search_knowledge", {"question": echo})), {"content": "Answer"},
                               prompt=echo, history=[{"role": "user", "content": echo}])
        self.assertEqual(result["status"], "answer")
        hit, = result["tools"][0]["result"]
        self.assertEqual(hit["url"], "/api/notes/1")
        self.assertNotIn(secret, str(self.provider.requests))
        self.assertNotIn(secret, str(self.provider.embedded))
        self.assertNotIn(secret, str(hit))

    def test_exact_capacity_keeps_open_event_until_its_local_day_ends(self):
        self.zone()
        start = datetime(2032, 1, 1, 16, tzinfo=UTC)
        with Session(self.engine) as db, db.begin():
            db.add(Event(title="No end time", start_at=start))
            db.add(Availability(state="free", start_at=start, end_at=start + timedelta(hours=4)))
        result = self.turn("query", calls(("get_availability", {
            "start_at": "2032-01-01T16:30:00Z", "end_at": "2032-01-01T18:00:00Z",
        })), {"content": "Done"})
        found = result["tools"][0]["result"]
        self.assertEqual(found["unknown"], [{"start_at": "2032-01-01T16:30:00Z", "end_at": "2032-01-01T17:00:00Z"}])
        self.assertEqual(found["free"], [{"start_at": "2032-01-01T17:00:00Z", "end_at": "2032-01-01T18:00:00Z"}])

    def test_exact_capacity_open_event_stops_at_a_forward_date_jump(self):
        self.zone("Pacific/Apia")
        start = datetime.fromisoformat("2011-12-30T08:00:00Z")
        with Session(self.engine) as db, db.begin():
            db.add(Event(title="No end time", start_at=start))
            db.add(Availability(state="free", start_at=start, end_at=start + timedelta(hours=4)))
        result = self.turn("query", calls(("get_availability", {
            "start_at": "2011-12-30T09:00:00Z", "end_at": "2011-12-30T11:00:00Z",
        })), {"content": "Done"})
        self.assertEqual(result["status"], "answer")
        found = result["tools"][0]["result"]
        self.assertEqual(found["unknown"], [{"start_at": "2011-12-30T09:00:00Z", "end_at": "2011-12-30T10:00:00Z"}])
        self.assertEqual(found["free"], [{"start_at": "2011-12-30T10:00:00Z", "end_at": "2011-12-30T11:00:00Z"}])

    def test_exact_capacity_remains_contiguous_through_calendar_date_transitions(self):
        ranges = [
            ("Pacific/Apia", "2011-12-30T09:00:00Z", "2011-12-30T11:00:00Z"),
            ("America/St_Johns", "2009-11-01T02:30:10Z", "2009-11-01T02:32:00Z"),
            ("UTC", "2032-01-01T23:00:00Z", "2032-01-02T01:00:00Z"),
        ]
        for zone, start, end in ranges:
            with self.subTest(zone=zone):
                self.zone(zone)
                with Session(self.engine) as db, db.begin():
                    db.add(Availability(state="free", start_at=datetime.fromisoformat(start),
                                        end_at=datetime.fromisoformat(end)))
                args = {"start_at": start, "end_at": end}
                result = self.turn("query", calls(("get_availability", args)), {"content": "Done"},
                                   limits=AgentLimits(tool_records=2))
                self.assertEqual(result["status"], "answer")
                found = result["tools"][0]["result"]
                self.assertEqual(found["free"], [args])
                self.assertEqual(found["unknown"], [])
                self.assertEqual(len(found["entries"]), 1)
                self.assertFalse(found["truncated"])

    def test_exact_capacity_clarifies_only_when_a_disjoint_open_event_can_affect_it(self):
        self.zone("America/St_Johns")
        with Session(self.engine) as db, db.begin():
            db.add(Event(title="No end time", start_at=datetime.fromisoformat("2009-11-01T02:30:10Z")))
        result = self.turn("query", calls(("get_availability", {
            "start_at": "2009-11-01T02:30:10Z", "end_at": "2009-11-01T02:32:00Z",
        })), {"content": "Done"})
        self.assertEqual(result["status"], "clarification")
        self.assertEqual(result["clarification"]["code"], "open_event_end_required")
        result = self.turn("query", calls(("get_availability", {
            "start_at": "2009-11-03T03:00:00Z", "end_at": "2009-11-03T04:00:00Z",
        })), {"content": "Done"})
        self.assertEqual(result["status"], "answer")

    def test_exact_capacity_still_reads_known_free_without_a_zone_or_open_event(self):
        start = datetime(2032, 1, 2, 8, tzinfo=UTC)
        with Session(self.engine) as db, db.begin():
            db.add(Event(title="Cancelled open event", start_at=start, status="cancelled"))
            db.add(Availability(state="free", start_at=start, end_at=start + timedelta(hours=4)))
        args = {"start_at": "2032-01-02T09:00:00Z", "end_at": "2032-01-02T10:00:00Z"}
        result = self.turn("query", calls(("get_availability", args)), {"content": "Done"})
        self.assertEqual(result["tools"][0]["result"]["free"], [args])
        with Session(self.engine) as db, db.begin():
            db.add(Event(title="Unresolved open event", start_at=start))
        result = self.turn("query", calls(("get_availability", args)), {"content": "Done"})
        self.assertEqual(result["status"], "clarification")
        self.assertEqual(result["clarification"]["code"], "timezone_required")

    def test_active_plan_conflict_diagnostics_are_capped_during_construction(self):
        self.zone("UTC")
        start = datetime(2032, 1, 2, 10, tzinfo=UTC)
        with Session(self.engine) as db, db.begin():
            plan, _ = PlanService(db).generate_draft(self.day, context=self.context, now=self.now)
            row = db.get(DailyPlan, plan.id)
            row.status, row.approved_at = "active", self.now
            db.add_all(Event(title=f"Meeting {i}", start_at=start, end_at=start + timedelta(hours=1))
                       for i in range(12))
        with patch("app.scheduling.calendar.Diagnostic", wraps=Diagnostic) as construct:
            result = self.turn("query", calls(("detect_schedule_conflicts", {"local_date": self.day.isoformat()})),
                               {"content": "Done"}, limits=AgentLimits(tool_records=1))
        found = result["tools"][0]["result"]
        self.assertEqual(found["source"], "active_plan")
        self.assertTrue(found["truncated"])
        self.assertEqual(len(found["diagnostics"]), 1)
        self.assertEqual(construct.call_count, 2)
        with Session(self.engine) as db:
            legacy = PlanService(db).conflicts(self.day, context=self.context)
        self.assertEqual(sum(item.code == "overlapping_events" for item in legacy.diagnostics), 66)

    def test_settings_setup_uses_the_same_turn_deadline_before_the_first_provider_call(self):
        elapsed = 0.0
        read_settings = ScheduleService.get_settings

        def delayed_settings(service, *, context):
            nonlocal elapsed
            settings = read_settings(service, context=context)
            elapsed += 1.1
            return settings

        with patch.object(ScheduleService, "get_settings", delayed_settings):
            result = self.turn("query", {"content": "Too late"}, limits=AgentLimits(timeout_seconds=1.0),
                               clock=lambda: elapsed)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"]["code"], "timeout")
        self.assertEqual(self.provider.requests, [])

    def test_calendar_composite_is_bounded_and_excludes_description(self):
        self.zone("UTC")
        with Session(self.engine) as db, db.begin():
            for hour in (3, 5, 7):
                start = datetime(2032, 1, 2, hour, tzinfo=UTC)
                db.add(Event(title="Synthetic meeting", description="Private event description",
                             start_at=start, end_at=start + timedelta(hours=1)))
            db.add(Availability(state="free", start_at=datetime(2032, 1, 2, tzinfo=UTC),
                                end_at=datetime(2032, 1, 3, tzinfo=UTC)))
        result = self.turn("query", calls(("get_availability", {
            "start_date": "2032-01-02", "end_date": "2032-01-02",
        })), {"content": "Done"}, limits=AgentLimits(tool_records=2))
        bundled = result["tools"][0]["result"]
        self.assertTrue(bundled["truncated"])
        self.assertLessEqual(sum(len(bundled[key]) for key in ("entries", "free", "unknown")), 2)
        self.assertNotIn("Private event description", str(self.provider.requests))

    def test_calendar_date_resolution_and_rows_share_a_stable_settings_snapshot(self):
        self.zone("UTC")
        observed = []

        def verify_window(day, zone):
            with Session(self.engine) as concurrent:
                concurrent.execute(text("SET LOCAL lock_timeout = '50ms'"))
                try:
                    acquire_core_lock(concurrent)
                except OperationalError as error:
                    observed.append(error.orig.sqlstate)
                else:
                    observed.append("lock_acquired")
            return day_window(day, zone)

        with patch("app.agent.read_tools.day_window", side_effect=verify_window):
            result = self.turn("query", calls(("get_schedule", {
                "start_date": "2032-01-02", "end_date": "2032-01-02",
            })), {"content": "Done"})
        self.assertEqual(result["status"], "answer")
        self.assertEqual(observed, ["55P03"])

    def test_missing_timezone_and_invalid_ranges_are_deterministic(self):
        result = self.turn("query", calls(("get_schedule", {
            "start_date": "2032-01-02", "end_date": "2032-01-03",
        })))
        self.assertEqual(result["status"], "clarification")
        self.assertEqual(result["clarification"]["code"], "timezone_required")
        self.zone("UTC")
        result = self.turn("query", calls(("get_schedule", {
            "start_date": "2032-02-02", "end_date": "2032-01-03",
        })))
        self.assertEqual(result["status"], "clarification")
        self.assertEqual(result["clarification"]["code"], "exact_interval_required")

    def test_provider_error_has_deterministic_code_and_no_raw_details(self):
        result = self.turn("auto", ProviderError("private provider details", code="no_key"))
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"]["code"], "no_key")
        self.assertNotIn("private provider details", str(result))

    def test_unknown_provider_status_cannot_echo_adapter_data(self):
        result = self.turn("auto", ProviderError("adapter error", code="synthetic credential"))
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"]["code"], "provider_error")
        self.assertNotIn("synthetic credential", str(result))

    def test_legacy_provider_error_keeps_exception_but_sanitizes_usage_log(self):
        error = ProviderError("adapter error", code="synthetic credential")
        model = ScriptedProvider(self.engine, [error])
        with self.assertLogs("app.agent.service", level="INFO") as logs, self.assertRaises(ProviderError) as raised:
            list(agent_events("Synthetic request", model, {}, []))
        self.assertIs(raised.exception, error)
        record, = logs.records
        self.assertEqual(record.outcome, "provider_error")
