from unittest.mock import Mock, AsyncMock

import pytest

from api import create_app
from fake_backend import FakeBackend, make_login, make_laptop_app, endpoint_of


class TestOldSyncRoutesDoNothing:
    @pytest.mark.asyncio
    async def test_an_old_website_tab_finds_nothing_to_sync_and_nothing_is_sent(
        self, tmp_path, monkeypatch
    ):
        fake_backend = FakeBackend([])
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )
        # A sample in the backup that the cloud does not have
        feedback = await collector._collect_feedback_data()
        await repository.insert_new(feedback, make_login(session_num=2))
        old_sync_calls = collector.session_service
        old_sync_calls.get_cloud_feedback_ids = AsyncMock(return_value=[])
        old_sync_calls.store_feedback = AsyncMock(return_value="stored")
        old_sync_calls.finalize_session = AsyncMock(return_value={"total": 1, "pending": 0, "processed": 1})
        app = create_app(collector, Mock())

        pending = await endpoint_of(app, "GET", "/reconcile/pending")()
        summary = await endpoint_of(app, "POST", "/reconcile")()

        assert pending == {"pending": 0}
        assert summary["feedbacks_recovered"] == 0
        old_sync_calls.get_cloud_feedback_ids.assert_not_called()
        old_sync_calls.store_feedback.assert_not_called()
        old_sync_calls.finalize_session.assert_not_called()
        assert [row["id"] for row in await repository.get_all()] == [1]

    @pytest.mark.asyncio
    async def test_the_routes_answer_even_before_anyone_logged_in(self):
        collector = Mock()
        collector.iam_service.get_iam_session.return_value = None
        app = create_app(collector, Mock())

        assert await endpoint_of(app, "GET", "/reconcile/pending")() == {"pending": 0}
