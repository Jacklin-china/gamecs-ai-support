"""Opt-in API load shape for an isolated benchmark environment only."""
import os

from locust import HttpUser, between, task


class TicketReader(HttpUser):
    wait_time = between(0.1, 0.5)

    def on_start(self):
        username = os.environ.get("GAMECS_BENCHMARK_USERNAME")
        password = os.environ.get("GAMECS_BENCHMARK_PASSWORD")
        if not username or not password:
            raise RuntimeError("Set benchmark-only GAMECS_BENCHMARK_USERNAME/PASSWORD")
        response = self.client.post("/api/v1/auth/login", json={"username": username, "password": password})
        response.raise_for_status()
        self.token = response.json()["access_token"]
        self.cursor = None

    @task(3)
    def cursor_page(self):
        params = {"limit": 50, "scope": "all"}
        if self.cursor:
            params["cursor"] = self.cursor
        with self.client.get("/api/v1/tickets/cursor", params=params, headers=self.headers(), catch_response=True) as response:
            if response.status_code != 200:
                response.failure(response.text)
                return
            body = response.json()
            self.cursor = body["next_cursor"]

    @task(1)
    def offset_deep_page(self):
        self.client.get("/api/v1/tickets", params={"limit": 50, "offset": 120000, "scope": "all"}, headers=self.headers(), name="/api/v1/tickets?offset=120000")

    def headers(self):
        return {"Authorization": f"Bearer {self.token}"}
