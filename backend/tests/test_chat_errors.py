"""The chat endpoint's last-resort error handling (Step 5C-2).

run_agent_loop answers and saves its own failures. These tests cover what is left:
a failure OUTSIDE the agent loop must still come back as one classified, helpful
sentence instead of HTTP 500.
"""

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.errors import USER_MESSAGES
from app.data.locking import LockTimeoutError


class TestChatEndpointErrors:
    @pytest.fixture
    async def client(self, engine, setup_db):
        from fastapi.testclient import TestClient

        from app.data.database import get_db
        from app.main import app

        async with engine.connect() as conn:
            trans = await conn.begin()
            async_session = AsyncSession(
                bind=conn, join_transaction_mode="rollback_only", expire_on_commit=False,
            )

            async def override_get_db():
                yield async_session

            app.dependency_overrides[get_db] = override_get_db
            with TestClient(app) as c:
                yield c
            app.dependency_overrides.clear()
            await async_session.close()
            await trans.rollback()

    def _auth(self, client) -> dict:
        resp = client.post("/auth/signup", json={
            "name": "Test", "email": "chat-errors@test.com", "password": "password123",
        })
        return {"Authorization": f"Bearer {resp.json()['access_token']}"}

    @pytest.mark.parametrize("error, category", [
        (TimeoutError(), "timeout"),
        (RuntimeError("HTTP 429 Too Many Requests"), "rate_limit"),
        (RuntimeError("something nobody expected"), "unknown"),
    ])
    @patch("app.api.chat.run_agent_loop", new_callable=AsyncMock)
    def test_a_failure_outside_the_loop_answers_with_its_category(
        self, mock_loop, client, error, category
    ):
        mock_loop.side_effect = error
        resp = client.post("/chat", json={"message": "hello"}, headers=self._auth(client))

        assert resp.status_code == 200
        assert resp.json() == {"reply_text": USER_MESSAGES[category], "cards": []}

    @patch("app.api.chat.run_agent_loop", new_callable=AsyncMock)
    def test_the_lock_timeout_reply_is_unchanged(self, mock_loop, client):
        mock_loop.side_effect = LockTimeoutError()
        resp = client.post("/chat", json={"message": "hello"}, headers=self._auth(client))

        assert resp.status_code == 200
        assert "still working on your previous message" in resp.json()["reply_text"]

    @patch("app.api.chat.run_agent_loop", new_callable=AsyncMock)
    def test_the_exception_text_never_reaches_the_customer(self, mock_loop, client):
        mock_loop.side_effect = RuntimeError("password=hunter2 host=db.internal")
        resp = client.post("/chat", json={"message": "hello"}, headers=self._auth(client))

        body = resp.text
        assert "hunter2" not in body and "db.internal" not in body
        assert resp.json()["reply_text"] == USER_MESSAGES["unknown"]
