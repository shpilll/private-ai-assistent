from dataclasses import FrozenInstanceError, dataclass, replace
import os
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient

from app import policy, security


class OwnerExecutionTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.add_middleware(security.OwnerAuthMiddleware)

        def summarize(context):
            if context is None:
                return None
            return {
                "request_id": str(context.request_id),
                "origin": context.origin.value,
                "actor": context.actor,
                "allowed_actions": sorted(context.allowed_actions),
                "allowed_area_ids": sorted(context.allowed_area_ids),
                "proposal_id": context.proposal_id,
            }

        @app.post("/context")
        def inspect_context(request: Request, payload: dict):
            return summarize(getattr(request.state, "execution_context", None))

        @app.get("/health/live")
        def public_health(request: Request):
            return summarize(getattr(request.state, "execution_context", None))

        @app.get("/health/ready")
        def required_context(context=Depends(security.owner_execution)):
            return summarize(context)

        @app.get("/dependent")
        def normal_dependency(context=Depends(security.owner_execution)):
            return summarize(context)

        self.enterContext(patch.dict(os.environ, {security.OWNER_TOKEN_ENV: "test-owner"}))
        self.client = self.enterContext(TestClient(app))
        self.bearer = {"Authorization": "Bearer test-owner"}

    def test_only_authenticated_requests_receive_backend_generated_owner_context(self):
        spoofed_id = str(uuid4())
        spoofed_headers = {
            "X-Request-ID": spoofed_id,
            "X-Actor": "owner",
            "X-Origin": "owner_http",
            "X-Allowed-Actions": "task_create",
            "X-Allowed-Area-Ids": "17",
            "X-Approval-Id": spoofed_id,
        }
        spoofed_body = {
            "request_id": spoofed_id,
            "actor": "owner",
            "origin": "scheduled",
            "allowed_actions": ["task_create"],
            "allowed_area_ids": [17],
            "proposal_id": spoofed_id,
        }
        self.assertEqual(self.client.post("/context", headers=spoofed_headers, json=spoofed_body).status_code, 401)
        self.assertEqual(self.client.post("/context", auth=("owner", "test-owner"),
                                         headers=spoofed_headers, json=spoofed_body).status_code, 403)
        first = self.client.post("/context", headers=spoofed_headers | self.bearer, json=spoofed_body)
        second = self.client.post("/context", auth=("owner", "test-owner"),
                                  headers=spoofed_headers | {"Sec-Fetch-Site": "same-origin"}, json=spoofed_body)
        ids = []
        for response in (first, second):
            self.assertEqual(response.status_code, 200)
            context = response.json()
            self.assertIsNotNone(context, "Successful authentication must issue an owner context")
            ids.append(context.pop("request_id"))
            self.assertEqual(context, {"actor": "owner", "origin": "owner_http", "allowed_actions": [],
                                       "allowed_area_ids": [], "proposal_id": None})
        self.assertEqual({UUID(value).version for value in ids}, {4})
        self.assertEqual(len(set(ids + [spoofed_id])), 3)

    def test_public_health_context_is_absent_even_with_authentication(self):
        self.assertIsNone(self.client.get("/health/live", headers=self.bearer).json())

    def test_owner_dependency_fails_closed_when_middleware_issues_no_context(self):
        self.assertEqual(self.client.get("/health/ready", headers=self.bearer).status_code, 401)
        response = self.client.get("/dependent", headers=self.bearer)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["actor"], "owner")


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.Action = policy.Action
        self.Outcome = policy.Outcome
        self.task_actions = {self.Action.TASK_CREATE, self.Action.TASK_UPDATE, self.Action.TASK_DELETE}

    def area(self, autonomy_level, *, active=True, area_id=17):
        return policy.AreaPolicy(id=area_id, active=active, autonomy_level=autonomy_level)

    def scoped(self, *, origin=None, actions=None, area_ids=(17,)):
        return policy.issue_scoped_context(
            origin=origin or policy.Origin.SCHEDULED,
            actor="test-worker",
            allowed_actions=self.task_actions if actions is None else actions,
            allowed_area_ids=area_ids,
        )

    def owner(self):
        owner_contexts = []
        app = FastAPI()
        app.add_middleware(security.OwnerAuthMiddleware)

        @app.get("/owner")
        def capture(context=Depends(security.owner_execution)):
            owner_contexts.append(context)

        with patch.dict(os.environ, {security.OWNER_TOKEN_ENV: "test-owner"}), TestClient(app) as client:
            response = client.get("/owner", headers={"Authorization": "Bearer test-owner"})
        self.assertEqual(response.status_code, 200)
        return owner_contexts[0]

    def test_owner_can_mutate_without_area_policy_and_sensitive_changes_require_confirmation(self):
        context = self.owner()
        for action in set(self.Action) - {self.Action.PLAN_ACTIVATE}:
            for area in (None, self.area("L0"), self.area("L2", active=False)):
                with self.subTest(action=action, area=area):
                    self.assertIs(policy.decide(context, action, area), self.Outcome.ALLOW)
                    self.assertIs(policy.decide(context, action, area, sensitive=True),
                                  self.Outcome.REQUIRE_APPROVAL)
        self.assertIs(policy.decide(context, "unknown", None), self.Outcome.DENY)

    def test_owner_plan_activation_always_requires_review(self):
        context = self.owner()
        for sensitive in (False, True):
            with self.subTest(sensitive=sensitive):
                self.assertIs(policy.decide(context, self.Action.PLAN_ACTIVATE, None, sensitive=sensitive),
                              self.Outcome.REQUIRE_APPROVAL)

    def test_granted_task_actions_follow_area_autonomy(self):
        context = self.scoped()
        expectations = (
            (None, ("deny", "deny", "deny")),
            (self.area("L0"), ("deny", "deny", "deny")),
            (self.area("L1"), ("require_approval", "require_approval", "require_approval")),
            (self.area("L2"), ("allow", "require_approval", "require_approval")),
            (self.area("L2", active=False), ("deny", "deny", "deny")),
            (self.area("L3"), ("deny", "deny", "deny")),
        )
        actions = (self.Action.TASK_CREATE, self.Action.TASK_UPDATE, self.Action.TASK_DELETE)
        for area, outcomes in expectations:
            for action, expected in zip(actions, outcomes, strict=True):
                with self.subTest(area=area, action=action):
                    self.assertIs(policy.decide(context, action, area), self.Outcome(expected))
        self.assertIs(policy.decide(context, self.Action.TASK_CREATE, self.area("L2"), sensitive=True),
                      self.Outcome.REQUIRE_APPROVAL)

    def test_nonowners_need_explicit_action_and_area_grants(self):
        action = self.Action
        for origin in (policy.Origin.SCHEDULED, policy.Origin.AGENT):
            cases = (
                (self.scoped(origin=origin, actions={action.TASK_CREATE}), action.TASK_UPDATE, self.area("L2")),
                (self.scoped(origin=origin, actions={action.TASK_UPDATE}), action.TASK_UPDATE,
                 self.area("L2", area_id=18)),
                (self.scoped(origin=origin, area_ids=()), action.TASK_CREATE, self.area("L2")),
                (self.scoped(origin=origin, actions=set()), action.TASK_DELETE, self.area("L1")),
            )
            for context, operation, area in cases:
                with self.subTest(origin=origin, action=operation, context=context, area=area):
                    self.assertIs(policy.decide(context, operation, area), self.Outcome.DENY)

    def test_owner_only_actions_cannot_be_granted_to_scoped_contexts(self):
        owner_only_actions = set(self.Action) - self.task_actions
        context = self.scoped(actions=set(self.Action))
        for action in owner_only_actions | {"task_create", "update_memory"}:
            with self.subTest(action=action):
                self.assertIs(policy.decide(context, action, self.area("L2")), self.Outcome.DENY)

    def test_area_projection_never_uses_strategic_priority_to_infer_access(self):
        @dataclass(frozen=True, slots=True)
        class RankedArea(policy.AreaPolicy):
            strategic_priority: int

        context = self.scoped(area_ids=())
        for priority in (1, 5):
            with self.subTest(priority=priority):
                area = RankedArea(id=17, active=True, autonomy_level="L2", strategic_priority=priority)
                self.assertIs(policy.decide(context, self.Action.TASK_CREATE, area), self.Outcome.DENY)

    def test_context_copies_grants_and_cannot_be_replaced_with_owner_identity(self):
        actions = {self.Action.TASK_CREATE}
        areas = {17}
        context = self.scoped(actions=actions, area_ids=areas)
        actions.add(self.Action.TASK_UPDATE)
        areas.add(18)
        self.assertIsInstance(context.request_id, UUID)
        self.assertEqual(context.allowed_actions, frozenset({self.Action.TASK_CREATE}))
        self.assertEqual(context.allowed_area_ids, frozenset({17}))
        with self.assertRaises(FrozenInstanceError):
            context.actor = "owner"
        with self.assertRaises((TypeError, ValueError)):
            replace(context, origin=policy.Origin.OWNER_HTTP, actor="owner")
        for origin in (policy.Origin.OWNER_HTTP, policy.Origin.APPROVAL, "scheduled"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                self.scoped(origin=origin)
        with self.assertRaises(ValueError):
            policy.issue_scoped_context(origin=policy.Origin.AGENT, actor="owner",
                                             allowed_actions=actions, allowed_area_ids=areas)

    def test_approval_is_bound_to_one_proposal_action_area_and_sensitivity(self):
        owner = self.owner()
        operation = self.Action.TASK_UPDATE
        original = self.scoped(area_ids=(17, 18))
        area = self.area("L2")
        proposal_id = uuid4()
        approved = policy.issue_approved_context(approver=owner, original=original,
                                                      proposal_id=proposal_id, action=operation, area=area,
                                                      sensitive=True)
        self.assertIs(approved.origin, policy.Origin.APPROVAL)
        self.assertNotEqual(approved.actor, owner.actor)
        self.assertEqual(approved.proposal_id, proposal_id)
        self.assertEqual(approved.request_id, owner.request_id)
        self.assertIs(policy.decide(approved, operation, area, sensitive=True), self.Outcome.ALLOW)
        cases = (
            (operation, self.area("L2", area_id=18), True),
            (operation, self.area("L2", active=False), True),
            (operation, self.area("L0"), True),
            (operation, None, True),
            (operation, area, False),
            (self.Action.TASK_DELETE, area, True),
            (self.Action.CORE_CREATE, area, True),
        )
        for action, current_area, sensitive in cases:
            with self.subTest(action=action, area=current_area, sensitive=sensitive):
                self.assertIs(policy.decide(approved, action, current_area, sensitive=sensitive),
                              self.Outcome.DENY)

    def test_approval_identity_cannot_override_a_denied_original_or_approve_itself(self):
        owner = self.owner()
        original = self.scoped()
        action = self.Action.TASK_UPDATE
        proposal_id = uuid4()
        denied = (
            (owner, original, action, self.area("L0")),
            (owner, original, action, self.area("L2", area_id=18)),
            (owner, original, self.Action.CORE_UPDATE, self.area("L2")),
            (original, original, action, self.area("L2")),
        )
        for approver, requester, operation, area in denied:
            with self.subTest(approver=approver, original=requester, action=operation, area=area):
                with self.assertRaises(ValueError):
                    policy.issue_approved_context(approver=approver, original=requester, proposal_id=proposal_id,
                                                       action=operation, area=area)

    def test_owner_sensitive_approval_remains_bound_even_without_area(self):
        owner = self.owner()
        action = self.Action.CORE_DELETE
        approved = policy.issue_approved_context(approver=owner, original=owner, proposal_id=uuid4(),
                                                      action=action, area=None, sensitive=True)
        self.assertIs(policy.decide(approved, action, None, sensitive=True), self.Outcome.ALLOW)
        self.assertIs(policy.decide(approved, self.Action.CORE_UPDATE, None, sensitive=True), self.Outcome.DENY)
