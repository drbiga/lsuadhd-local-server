from unittest.mock import Mock

import pytest

from api import create_app
from fake_backend import (
    FakeBackend,
    accepted,
    session_over,
    make_login,
    make_laptop_app,
    endpoint_of,
)


class TestFeedbacksAreSavedUnderTheSessionRunningNow:
    @pytest.mark.asyncio
    async def test_a_stale_login_number_is_replaced_when_collection_starts(
        self, tmp_path, monkeypatch
    ):
        # The student logged in during session 8 and the app stayed open; session 9 runs now
        fake_backend = FakeBackend([accepted(), session_over()], remaining_session_nums=[9, 10, 11])
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=8)
        )

        await collector.start_collecting()

        assert await repository.get_local_session_seqnums("p768") == [9]

    @pytest.mark.asyncio
    async def test_a_failed_lookup_saves_nothing_rather_than_using_the_stale_number(
        self, tmp_path, monkeypatch
    ):
        fake_backend = FakeBackend([accepted(), session_over()], remaining_session_nums=[9])
        fake_backend.remaining_sessions_lookups_that_fail = 1
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=8)
        )

        await collector.start_collecting()

        assert await repository.get_local_session_seqnums("p768") == []
        # No id is known, so the backend numbers the first feedback itself
        assert fake_backend.uploads[0]["feedback_id"] == -1

    @pytest.mark.asyncio
    async def test_the_login_time_lookup_cannot_change_the_number_mid_collection(
        self, tmp_path, monkeypatch
    ):
        login = make_login(session_num=9)
        fake_backend = FakeBackend(
            [accepted(), accepted(), session_over()], remaining_session_nums=[9]
        )
        collector, repository, _ = make_laptop_app(tmp_path, monkeypatch, fake_backend, login)

        def late_login_time_lookup_writes_an_old_number(number_of_uploads):
            if number_of_uploads == 1:
                login.session_num = 8

        fake_backend.after_each_upload = late_login_time_lookup_writes_an_old_number

        await collector.start_collecting()

        assert await repository.get_local_session_seqnums("p768") == [9]

    @pytest.mark.asyncio
    async def test_collection_call_during_a_running_loop_looks_the_number_up_again(
        self, tmp_path, monkeypatch
    ):
        # A loop left over from session 1 (the laptop slept through its end); session 2 just started
        fake_backend = FakeBackend([], remaining_session_nums=[2])
        collector, _, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=1)
        )
        collector.worker_is_running = True
        collector.collection_login = make_login(session_num=1)
        start_collection_route = endpoint_of(create_app(collector, Mock()), "POST", "/collection")

        await start_collection_route()

        assert collector.collection_login.session_num == 2
