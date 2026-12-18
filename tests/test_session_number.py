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

    @pytest.mark.asyncio
    async def test_a_number_lost_to_failed_lookups_comes_back_with_the_next_accepted_upload(
        self, tmp_path, monkeypatch
    ):
        # The loop collects in session 2. In its second round the website calls /collection
        # (for instance after a backend outage) and every session number lookup fails
        fake_backend = FakeBackend(
            [accepted(), accepted(), accepted(), session_over()], remaining_session_nums=[2]
        )
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )
        start_collection_route = endpoint_of(create_app(collector, Mock()), "POST", "/collection")
        rounds_started = 0

        async def wait_then_a_collection_call_whose_lookups_all_fail():
            nonlocal rounds_started
            rounds_started += 1
            if rounds_started == 2:
                fake_backend.remaining_sessions_lookups_that_fail = 3
                await start_collection_route()

        collector.timing_service.wait = wait_then_a_collection_call_whose_lookups_all_fail

        await collector.start_collecting()

        # The second feedback goes up as -1 and the backend files it as id 2 in session 2.
        # Before the fix every later feedback also went up as -1 and was not saved
        assert [upload["feedback_id"] for upload in fake_backend.uploads] == [1, -1, 3, 4]
        saved_ids = [row["id"] for row in await repository.get_feedbacks_for_session("p768", 2)]
        assert saved_ids == [1, 3]
