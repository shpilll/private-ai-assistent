import itertools
import json
import unittest
from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.planning import engine
from app.scheduling.calendar import capacity_for_day, day_window
from app.scheduling.schemas import AvailabilityView, CalendarDay, EventView, Interval, SettingsView


DAY = date(2027, 1, 2)


def at(hour, minute=0, *, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


def task(task_id=1, **fields):
    return engine.RankTask(task_id=task_id, title=f'Task {task_id}', **{
        'status': 'todo', 'priority': 'normal', 'area_priority': None,
        'due_date': None, 'due_at': None, 'deferred_until': None,
        'estimated_minutes': 30, 'last_area_completion': None, **fields,
    })


def event(event_id, start, end):
    return EventView(
        id=event_id, title=f'Event {event_id}', description='', category_id=None,
        start_at=start, end_at=end, source='owner_direct', version=1,
    )


def calendar(*, day=DAY, zone='UTC', free=None, busy=(), events=(), reserve=None, limit=None):
    window = day_window(day, ZoneInfo(zone))
    if free is None:
        free = [(window.start_at, window.end_at)]
    entries = [
        AvailabilityView(id=index, start_at=start, end_at=end, state=state,
                         local_date=None, timezone=None, version=1)
        for index, (start, end, state) in enumerate(
            itertools.chain(((a, b, 'free') for a, b in free), ((a, b, 'busy') for a, b in busy)), 1
        )
    ]
    snapshots = sorted(events, key=lambda row: (row.start_at, row.id))
    known, unknown, diagnostics = capacity_for_day(window, snapshots, entries)
    return CalendarDay(
        local_date=day, timezone=zone, window=window, free=known, unknown=unknown,
        events=snapshots, availability=entries, diagnostics=diagnostics,
        settings=SettingsView(timezone=zone, daily_limit_minutes=limit, reserve_minutes=reserve, version=1),
    )


def codes(result):
    return {entry.code for entry in result.diagnostics}


class PlanningEngineTests(unittest.TestCase):
    def test_deadline_can_outrank_strategy_and_ties_are_stable(self):
        tasks = [task(4, area_priority=5), task(3, priority='low', area_priority=1, due_date=DAY),
                 task(2, area_priority=5), task(1, area_priority=1)]
        args = dict(local_date=DAY, reference_at=at(9), free=[])
        for order in itertools.permutations(tasks):
            ranked = engine.rank_tasks(order, **args)
            self.assertEqual([row.task.task_id for row in ranked], [3, 2, 4, 1])
        ranked = engine.rank_tasks(tasks, weights=engine.RankingWeights(urgency=0), **args)
        self.assertEqual([row.task.task_id for row in ranked], [2, 4, 1, 3])

    def test_exact_deadlines_compare_instants_and_take_precedence(self):
        plus_two = timezone(timedelta(hours=2))
        tasks = [task(1, due_at=at(10)), task(2, due_at=at(11, 30).replace(tzinfo=plus_two)),
                 task(3, due_at=at(12), due_date=DAY - timedelta(days=1))]
        ranked = engine.rank_tasks(tasks, local_date=DAY, reference_at=at(9), free=[])
        self.assertEqual([row.task.task_id for row in ranked], [2, 1, 3])
        self.assertEqual(ranked[0].task.due_at, at(9, 30))
        self.assertTrue(all(row.explanation.deadline_state == 'due_today' for row in ranked))

    def test_date_only_deadline_remains_due_today_until_local_date_changes(self):
        task_row = task(due_date=DAY)
        asia = 'Asia/Novosibirsk'
        before_midnight = engine.generate_draft(calendar(day=DAY, zone=asia), [task_row], now=at(16, 59))
        self.assertEqual(before_midnight.items[0].explanation.deadline_state, 'due_today')
        self.assertNotIn('overdue_task', codes(before_midnight))
        after_midnight = engine.generate_draft(calendar(day=DAY + timedelta(days=1), zone=asia), [task_row], now=at(17))
        self.assertEqual(after_midnight.items[0].explanation.deadline_state, 'overdue')
        self.assertIn('overdue_task', codes(after_midnight))
        self.assertEqual(after_midnight.items[0].due_date, DAY)
        self.assertIsNone(after_midnight.items[0].due_at)

    def test_stalled_work_uses_known_completion_only_and_distinguishes_fit(self):
        known_slot = [Interval(start_at=at(9), end_at=at(10))]
        tasks = [task(1), task(2, last_area_completion=DAY - timedelta(days=35)),
                 task(3, estimated_minutes=None), task(4, estimated_minutes=70),
                 task(5, last_area_completion=DAY + timedelta(days=1))]
        ranked = engine.rank_tasks(tasks, local_date=DAY, reference_at=at(9), free=known_slot)
        self.assertEqual([row.task.task_id for row in ranked], [2, 1, 5, 3, 4])
        by_id = {row.task.task_id: row.explanation for row in ranked}
        self.assertEqual([by_id[i].fit for i in (1, 3, 4)], ['fits', 'unknown_duration', 'no_contiguous_slot'])
        self.assertEqual([by_id[i].stalled_score for i in (1, 5)], [0, 0])

    def test_direct_ranking_ignores_free_time_before_reference(self):
        ranked = engine.rank_tasks(
            [task()], local_date=DAY, reference_at=at(9, 45),
            free=[Interval(start_at=at(9), end_at=at(10))],
        )
        self.assertEqual(ranked[0].explanation.fit, 'no_contiguous_slot')

    def test_eligibility_preserves_the_released_deferred_status(self):
        tasks = [task(1), task(2, status='in_progress'), task(3, status='deferred', deferred_until=at(9)),
                 task(4, status='deferred', deferred_until=at(9, 1)), task(5, status='deferred'),
                 task(6, status='inbox'), task(7, status='waiting'), task(8, status='done'),
                 task(9, status='cancelled')]
        draft = engine.generate_draft(calendar(reserve=0), tasks, now=at(9))
        self.assertEqual([(item.task_id, item.status) for item in draft.items],
                         [(1, 'todo'), (2, 'in_progress'), (3, 'deferred')])
        self.assertEqual(draft.items[2].scheduled_start, at(10))
        self.assertEqual(tasks[2].status, 'deferred')

    def test_first_fit_does_not_split_or_use_past_time_and_is_json_serializable(self):
        fixed = event(1, at(9, 45), at(10, 15))
        day = calendar(free=[(at(9), at(11, 30))], events=[fixed], reserve=0)
        tasks = [task(1, estimated_minutes=70), task(2, estimated_minutes=15),
                 task(3, estimated_minutes=90), task(4, estimated_minutes=None)]
        result = engine.generate_draft(day, tasks, now=at(9, 30))
        payload = json.loads(result.model_dump_json())
        by_id = {row['task_id']: row for row in payload['items']}
        self.assertEqual(by_id[1]['scheduled_start'], '2027-01-02T10:15:00Z')
        self.assertEqual(by_id[1]['scheduled_end'], '2027-01-02T11:25:00Z')
        self.assertEqual(by_id[2]['scheduled_start'], '2027-01-02T09:30:00Z')
        self.assertIsNone(by_id[3]['scheduled_start'])
        self.assertIsNone(by_id[4]['estimated_minutes'])
        self.assertIn('unknown_task_duration', codes(result))
        self.assertEqual(result.fixed_events, (fixed,))
        self.assertEqual(result.metrics.known_free_minutes, 90)
        self.assertEqual(result.metrics.scheduled_minutes, 85)
        with self.assertRaises(ValueError):
            result.items[0].title = 'mutated'

    def test_fragmented_capacity_cannot_bypass_default_reserve(self):
        day = calendar(free=[(at(9), at(9, 20)), (at(10), at(10, 20)), (at(11), at(11, 20))])
        result = engine.generate_draft(day, [task(i, estimated_minutes=10) for i in range(1, 7)], now=at(9))
        self.assertEqual(result.metrics.reserve_minutes, 30)
        self.assertEqual(result.metrics.task_budget_minutes, 30)
        self.assertEqual(result.metrics.scheduled_minutes, 30)
        self.assertEqual([item.task_id for item in result.items if item.scheduled_start is None], [4, 5, 6])

    def test_workload_cap_counts_union_of_clipped_fixed_event_time(self):
        previous_day = at(23, 30, day=DAY - timedelta(days=1))
        events = [event(1, previous_day, at(0, 45)), event(2, at(0, 30), at(1))]
        day = calendar(events=events, reserve=0, limit=90)
        result = engine.generate_draft(day, [task(1), task(2)], now=at(8))
        self.assertEqual(result.metrics.fixed_minutes, 60)
        self.assertEqual(result.metrics.task_budget_minutes, 30)
        self.assertEqual(result.metrics.scheduled_minutes, 30)
        self.assertEqual(result.items[0].scheduled_start, at(8))
        self.assertIsNone(result.items[1].scheduled_start)
        self.assertEqual(result.fixed_events[0].start_at, previous_day)
        self.assertIn('overlapping_events', codes(result))

    def test_invalid_budget_configuration_is_rejected(self):
        for field, value in (('reserve_minutes', -1), ('daily_limit_minutes', 0),
                             ('reserve_minutes', True), ('daily_limit_minutes', 1.1)):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                day = calendar()
                day.settings = day.settings.model_copy(update={field: value})
                engine.generate_draft(day, [], now=at(8))

    def test_open_end_cannot_create_capacity_and_fixed_event_retains_unknown_end(self):
        day = calendar(events=[event(1, at(10), None)], reserve=0)
        result = engine.generate_draft(day, [task(estimated_minutes=90, due_date=DAY)], now=at(9))
        self.assertEqual(result.metrics.known_free_minutes, 60)
        self.assertEqual(result.metrics.unknown_minutes, 840)
        self.assertIsNone(result.fixed_events[0].end_at)
        self.assertIsNone(result.items[0].scheduled_start)
        self.assertTrue({'unknown_availability', 'open_ended_event', 'urgent_overload'} <= codes(result))

    def test_urgent_unknown_duration_remains_visible_without_inferred_estimate(self):
        day = calendar(free=[], reserve=0)
        result = engine.generate_draft(day, [task(estimated_minutes=None, priority='critical')], now=at(9))
        self.assertIsNone(result.items[0].estimated_minutes)
        self.assertIsNone(result.items[0].scheduled_end)
        self.assertTrue({'unknown_task_duration', 'unknown_availability', 'urgent_overload'} <= codes(result))

    def test_projected_late_urgent_task_is_warned_even_if_placed(self):
        day = calendar(free=[(at(9), at(11))], reserve=0)
        result = engine.generate_draft(day, [task(due_at=at(9, 15))], now=at(9))
        self.assertEqual(result.items[0].scheduled_end, at(9, 30))
        self.assertTrue({'slot_after_deadline', 'urgent_overload'} <= codes(result))

    def test_dst_elapsed_time_and_future_day_start(self):
        for target, start, elapsed in (
            (date(2027, 3, 14), datetime(2027, 3, 14, 5, tzinfo=UTC), 1380),
            (date(2027, 11, 7), datetime(2027, 11, 7, 4, tzinfo=UTC), 1500),
        ):
            with self.subTest(target=target):
                result = engine.generate_draft(
                    calendar(day=target, zone='America/New_York'),
                    [task(1, estimated_minutes=elapsed - 30), task(2, estimated_minutes=1)], now=at(9),
                )
                self.assertEqual(result.reference_at, start)
                self.assertEqual(result.metrics.day_minutes, elapsed)
                self.assertEqual(result.metrics.known_free_minutes, elapsed)
                self.assertEqual(result.items[0].scheduled_end, start + timedelta(minutes=elapsed - 30))
                self.assertIsNone(result.items[1].scheduled_start)

    def test_past_day_has_no_actionable_capacity(self):
        result = engine.generate_draft(calendar(reserve=0), [task()], now=at(0, day=DAY + timedelta(days=1)))
        self.assertEqual(result.metrics.known_free_minutes, 0)
        self.assertIsNone(result.items[0].scheduled_start)

    def test_manual_slot_keeps_null_estimate_and_uses_actual_slot_minutes(self):
        offset = timezone(timedelta(hours=3))
        placements = [
            engine.ManualPlacement(task=task(2, estimated_minutes=None),
                                   scheduled_start=at(12).replace(tzinfo=offset), scheduled_end=at(9, 20)),
            engine.ManualPlacement(task=task(1, estimated_minutes=45),
                                   scheduled_start=at(9, 20), scheduled_end=at(9, 30)),
        ]
        result = engine.validate_manual_plan(calendar(reserve=0), placements, now=at(9))
        self.assertIsNotNone(result.content)
        first, second = result.content.items
        self.assertEqual((first.task_id, second.task_id), (2, 1))
        self.assertEqual(first.scheduled_start.isoformat(), '2027-01-02T09:00:00+00:00')
        self.assertIsNone(first.estimated_minutes)
        self.assertEqual(second.estimated_minutes, 45)
        self.assertEqual(result.content.metrics.scheduled_minutes, 30)
        self.assertIn('unknown_task_duration', codes(result))

    def test_short_manual_slot_reports_urgent_estimate_shortfall_with_actual_minutes(self):
        day = calendar(free=[(at(9), at(9, 15))], reserve=0)
        for estimate, expected_shortfall in ((90, 80), (10, 0)):
            with self.subTest(estimate=estimate):
                result = engine.validate_manual_plan(day, [engine.ManualPlacement(
                    task=task(estimated_minutes=estimate, due_at=at(9, 15)),
                    scheduled_start=at(9), scheduled_end=at(9, 10),
                )], now=at(9))
                self.assertIsNotNone(result.content)
                self.assertEqual(result.content.items[0].estimated_minutes, estimate)
                self.assertEqual(result.content.metrics.scheduled_minutes, 10)
                self.assertEqual(result.content.metrics.remaining_budget_minutes, 5)
                diagnostics = {entry.code: entry.metadata for entry in result.diagnostics}
                self.assertNotIn('slot_after_deadline', diagnostics)
                if expected_shortfall:
                    self.assertEqual(diagnostics.get('slot_estimate_shortfall'), {
                        'task_id': 1, 'estimated_minutes': 90, 'scheduled_minutes': 10, 'shortfall_minutes': 80,
                    })
                    self.assertEqual(diagnostics.get('urgent_overload'), {'task_ids': [1]})
                else:
                    self.assertNotIn('slot_estimate_shortfall', diagnostics)
                    self.assertNotIn('urgent_overload', diagnostics)

    def test_manual_slots_reject_unknown_busy_fixed_past_and_other_slots(self):
        day = calendar(free=[(at(8), at(10)), (at(11), at(15))],
                       busy=[(at(11), at(12))], events=[event(1, at(13), at(13, 30))], reserve=0)
        for start, end, expected in [
            (at(8, 59), at(9, 30), 'slot_in_past'),
            (at(9, 30), at(9, 45), 'slot_overlap'),
            (at(10), at(11), 'slot_outside_free'),
            (at(11), at(12), 'slot_outside_free'),
            (at(13), at(14), 'slot_outside_free'),
            (at(23), at(0, day=DAY + timedelta(days=1)), 'slot_outside_free'),
        ]:
            with self.subTest(start=start):
                result = engine.validate_manual_plan(day, [
                    engine.ManualPlacement(task=task(1), scheduled_start=at(9), scheduled_end=at(9, 45)),
                    engine.ManualPlacement(task=task(2), scheduled_start=start, scheduled_end=end),
                ], now=at(9))
                self.assertIsNone(result.content)
                self.assertIn(expected, codes(result))

    def test_manual_validation_rejects_bad_geometry_duplicate_and_ineligible_timed_tasks(self):
        day = calendar(reserve=0)
        for placements, expected in [
            ([engine.ManualPlacement(task=task(), scheduled_start=at(9))], 'invalid_slot'),
            ([engine.ManualPlacement(task=task(), scheduled_start=at(10), scheduled_end=at(9))], 'invalid_slot'),
            ([engine.ManualPlacement(task=task()), engine.ManualPlacement(task=task())], 'duplicate_task'),
            ([engine.ManualPlacement(task=task(status='done'))], 'ineligible_task'),
            ([engine.ManualPlacement(task=task(status='cancelled'))], 'ineligible_task'),
            ([engine.ManualPlacement(task=task(status='waiting'), scheduled_start=at(9),
                                     scheduled_end=at(10))], 'ineligible_task'),
        ]:
            with self.subTest(expected=expected):
                result = engine.validate_manual_plan(day, placements, now=at(9))
                self.assertIsNone(result.content)
                self.assertIn(expected, codes(result))

    def test_manual_validation_enforces_aggregate_reserve_and_cap(self):
        placements = [
            engine.ManualPlacement(task=task(1), scheduled_start=at(9), scheduled_end=at(9, 16)),
            engine.ManualPlacement(task=task(2), scheduled_start=at(10), scheduled_end=at(10, 15)),
        ]
        for day in (
            calendar(free=[(at(9), at(9, 30)), (at(10), at(10, 30))]),
            calendar(limit=30, reserve=0),
        ):
            with self.subTest(settings=day.settings):
                result = engine.validate_manual_plan(day, placements, now=at(9))
                self.assertIsNone(result.content)
                self.assertIn('workload_exceeded', codes(result))

    def test_manual_lateness_warns_without_overwriting_deadline(self):
        plan = engine.validate_manual_plan(calendar(reserve=0), [
            engine.ManualPlacement(task=task(due_at=at(9, 30)), scheduled_start=at(10), scheduled_end=at(11)),
        ], now=at(9))
        self.assertIsNotNone(plan.content)
        self.assertIn('slot_after_deadline', codes(plan))
        self.assertEqual(plan.content.items[0].due_at, at(9, 30))

    def test_pure_clock_and_manual_endpoints_reject_naive_timestamps(self):
        with self.assertRaises(ValueError):
            engine.generate_draft(calendar(), [], now=at(9).replace(tzinfo=None))
        with self.assertRaises(ValueError):
            engine.ManualPlacement(task=task(), scheduled_start=at(9).replace(tzinfo=None))

    def test_owner_can_leave_a_waiting_task_untimed_with_explicit_diagnostic(self):
        plan = engine.validate_manual_plan(calendar(reserve=0), [
            engine.ManualPlacement(task=task(status='waiting', priority='critical')),
        ], now=at(9))
        self.assertIsNotNone(plan.content)
        self.assertIsNone(plan.content.items[0].scheduled_start)
        self.assertIn('ineligible_task', codes(plan))
        self.assertNotIn('urgent_overload', codes(plan))

    def test_fractional_minutes_cannot_erode_reserve_through_rounding(self):
        day = calendar(free=[(at(9), at(10))])
        result = engine.validate_manual_plan(day, [
            engine.ManualPlacement(task=task(1), scheduled_start=at(9),
                                   scheduled_end=at(9, 15) + timedelta(seconds=30)),
            engine.ManualPlacement(task=task(2), scheduled_start=at(9, 30), scheduled_end=at(9, 45)),
        ], now=at(9))
        self.assertIsNone(result.content)
        self.assertIn('workload_exceeded', codes(result))

    def test_exact_utc_deadline_past_local_datetime_range_is_future(self):
        due_at = datetime.max.replace(tzinfo=UTC)
        plan = engine.generate_draft(calendar(zone='Asia/Novosibirsk', reserve=0), [task(due_at=due_at)], now=at(9))
        self.assertEqual(plan.items[0].explanation.deadline_state, 'future')
        self.assertEqual(plan.items[0].due_at, due_at)

    def test_past_day_draft_classifies_both_deadline_types_as_of_owner_today(self):
        day = calendar(zone='Asia/Novosibirsk', reserve=0)
        tasks = [task(1, due_date=DAY), task(2, due_at=at(16)), task(3, due_at=at(18))]
        result = engine.generate_draft(day, tasks, now=at(17, 30))
        by_id = {item.task_id: item for item in result.items}
        self.assertEqual(result.reference_at, at(17, 30))
        self.assertEqual(result.local_date, DAY)
        self.assertEqual({i: row.explanation.deadline_state for i, row in by_id.items()},
                         {1: 'overdue', 2: 'overdue', 3: 'due_today'})
        self.assertEqual({entry.metadata['task_id'] for entry in result.diagnostics if entry.code == 'overdue_task'},
                         {1, 2})
        self.assertTrue(all(item.scheduled_start is None for item in result.items))

    def test_past_day_manual_plan_uses_current_local_day_for_untimed_deadlines(self):
        day = calendar(zone='Asia/Novosibirsk', reserve=0)
        result = engine.validate_manual_plan(day, [
            engine.ManualPlacement(task=task(1, due_date=DAY)),
            engine.ManualPlacement(task=task(2, due_at=at(16))),
            engine.ManualPlacement(task=task(3, due_date=date(2027, 1, 3))),
        ], now=at(17, 30))
        self.assertIsNotNone(result.content)
        self.assertEqual(result.content.local_date, DAY)
        self.assertEqual([item.explanation.deadline_state for item in result.content.items],
                         ['overdue', 'overdue', 'due_today'])

    def test_direct_rank_uses_reference_in_owner_zone_for_past_day_deadlines(self):
        zone = ZoneInfo('Asia/Novosibirsk')
        day = calendar(zone=zone.key, reserve=0)
        ranked = engine.rank_tasks([task(due_date=DAY)], local_date=DAY,
                                   reference_at=at(17, 30).astimezone(zone), free=day.free)
        self.assertEqual(ranked[0].explanation.deadline_state, 'overdue')
        self.assertEqual(ranked[0].explanation.fit, 'no_contiguous_slot')

    def test_automatic_ranking_and_draft_reject_duplicate_task_ids(self):
        day = calendar(reserve=0)
        repeated = [task(1, status='waiting'), task(1)]
        with self.assertRaisesRegex(ValueError, 'Task ID 1 appears more than once'):
            engine.rank_tasks(repeated, local_date=DAY, reference_at=at(9), free=day.free)
        with self.assertRaisesRegex(ValueError, 'Task ID 1 appears more than once'):
            engine.generate_draft(day, [task(1), task(1)], now=at(9))
