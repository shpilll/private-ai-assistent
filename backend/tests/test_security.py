import os
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app.main import app


TOKEN_ENV = "LIFEOS_OWNER_TOKEN"


class OwnerBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.token = os.environ[TOKEN_ENV]
        self.http = httpx.Client(base_url="http://127.0.0.1:8000", timeout=5)
        self.addCleanup(self.http.close)
        self.bearer = {"Authorization": f"Bearer {self.token}"}

    def delete_task(self, path):
        read = self.http.get(path, headers=self.bearer)
        self.assertEqual(read.status_code, 200)
        deleted = self.http.delete(path, headers={**self.bearer, "If-Match": read.headers["ETag"]})
        self.assertEqual(deleted.status_code, 204)

    def test_personal_routes_docs_and_static_require_owner(self):
        assets = ["/" + path.relative_to("static").as_posix()
                  for path in Path("static/assets").glob("*") if path.is_file()]
        self.assertTrue(assets, "Expected compiled static assets")
        routes = [("GET", path) for path in [
            "/", "/index.html", *assets, "/docs", "/docs/oauth2-redirect", "/redoc",
            "/openapi.json", "/api/categories", "/api/projects", "/api/goals",
            "/api/tasks", "/api/notes", "/api/documents", "/api/chats",
            "/api/documents/00000000-0000-0000-0000-000000000000/content",
        ]]
        routes.extend(("POST", path) for path in [
            "/api/rag/search", "/api/rag/ask", "/api/agent/run", "/api/tasks",
            "/api/chats/00000000-0000-0000-0000-000000000000/messages",
        ])
        credentials = {
            "anonymous": {},
            "wrong bearer": {"Authorization": "Bearer wrong"},
            "wrong basic": {"Authorization": "Basic b3duZXI6d3Jvbmc="},
        }
        for method, path in routes:
            for label, headers in credentials.items():
                with self.subTest(method=method, path=path, credentials=label):
                    response = self.http.request(method, path, headers=headers)
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.headers["www-authenticate"], 'Basic realm="LifeOS"')

    def test_health_is_public_only_at_exact_paths(self):
        for path, state in [("live", "alive"), ("ready", "ready")]:
            with self.subTest(path=path):
                self.assertEqual(self.http.get(f"/health/{path}").json(), {"status": state})
                self.assertEqual(self.http.get(f"/health/{path}/").status_code, 401)
                self.assertEqual(self.http.post(f"/health/{path}").status_code, 401)
        self.assertEqual(self.http.get("/health").status_code, 401)

    def test_guessed_url_credentials_are_ignored(self):
        # Use an in-process request so valid credentials never enter the HTTP server's access log.
        with patch.dict(os.environ, {TOKEN_ENV: "url-only-test"}), TestClient(app) as client:
            response = client.get("/docs", params={"token": "url-only-test", "access_token": "url-only-test"})
            self.assertEqual(response.status_code, 401)

    def test_missing_and_empty_configuration_fail_closed(self):
        for config in ({}, {TOKEN_ENV: ""}):
            with self.subTest(config_present=bool(config)), patch.dict(os.environ, config, clear=True):
                # Skip lifespan here so the empty configuration does not affect database setup.
                client = TestClient(app, raise_server_exceptions=False)
                for path in ["/", "/docs", "/openapi.json", "/api/tasks"]:
                    for headers in ({}, self.bearer):
                        self.assertEqual(client.get(path, headers=headers).status_code, 401)
                self.assertEqual(client.get("/health/live").json(), {"status": "alive"})

    def test_browser_basic_and_api_bearer_login(self):
        basic = ("owner", self.token)
        self.assertEqual(self.http.get("/", auth=basic).status_code, 200)
        self.assertEqual(self.http.get("/docs", auth=basic).status_code, 200)
        self.assertEqual(self.http.get("/openapi.json", headers=self.bearer).status_code, 200)
        self.assertEqual(self.http.get("/", auth=("other", self.token)).status_code, 401)

        response = self.http.post("/api/tasks", auth=basic, headers={"Sec-Fetch-Site": "same-origin"},
                                  json={"title": "Auth test"})
        self.assertEqual(response.status_code, 201)
        path = f"/api/tasks/{response.json()['id']}"
        self.addCleanup(self.delete_task, path)
        self.assertEqual(self.http.get(path, headers=self.bearer).json()["title"], "Auth test")
        edited = self.http.patch(path, auth=basic, json={"title": "Edited"},
                                 headers={"Origin": str(self.http.base_url).rstrip("/")})
        self.assertEqual(edited.json()["title"], "Edited")

    def test_cross_origin_basic_mutations_do_not_reach_records(self):
        created = self.http.post("/api/tasks", headers=self.bearer, json={"title": "Origin test"})
        self.assertEqual(created.status_code, 201)
        path = f"/api/tasks/{created.json()['id']}"
        self.addCleanup(self.delete_task, path)
        basic = ("owner", self.token)
        for headers in [
            {},
            {"Origin": "https://example.test"},
            {"Origin": "null"},
            {"Referer": "https://example.test/form"},
            {"Sec-Fetch-Site": "cross-site"},
        ]:
            with self.subTest(headers=headers):
                denied = self.http.patch(path, auth=basic, headers=headers, json={"title": "Changed"})
                self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.http.get(path, headers=self.bearer).json()["title"], "Origin test")
