import os
import asyncio
from unittest.mock import Mock

import pytest

import api
from api import create_app
from services import SessionService
from fake_backend import (
    FakeBackend,
    accepted,
    session_over,
    make_login,
    make_laptop_app,
    endpoint_of,
)


class TestSessionsAreNotLostOnTheLaptop:
    @pytest.mark.asyncio
    async def test_a_start_check_that_fails_does_not_block_later_starts(
        self, tmp_path, monkeypatch
    ):
        fake_backend = FakeBackend([accepted(), session_over()])
        fake_backend.progress_checks_that_cannot_connect = 1
        collector, _, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )

        await collector.start_collecting()
        assert collector.worker_is_running is False

        # The next start (for instance the website's call after the server is back) collects
        await collector.start_collecting()
        assert len(fake_backend.uploads) == 2

    @pytest.mark.asyncio
    async def test_the_session_check_waits_as_long_as_the_other_calls(
        self, tmp_path, monkeypatch
    ):
        fake_backend = FakeBackend([session_over()])
        collector, _, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )

        await collector.start_collecting()

        # httpx's own default is 5 s
        assert fake_backend.timeout_of_last_progress_check["read"] == SessionService.TIMEOUT_SECONDS

    @pytest.mark.asyncio
    async def test_a_login_posted_during_collection_does_not_move_feedbacks_to_that_account(
        self, tmp_path, monkeypatch
    ):
        fake_backend = FakeBackend([accepted(), accepted(), session_over()])
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )
        other_account = make_login(username="p999", token="other-token")

        def other_account_logs_in_after_the_first_upload(number_of_uploads):
            if number_of_uploads == 1:
                # What POST /session does with the services
                collector.iam_service.set_iam_session(other_account)
                collector.session_service.iam_session = other_account

        fake_backend.after_each_upload = other_account_logs_in_after_the_first_upload

        await collector.start_collecting()

        assert [upload["student_name"] for upload in fake_backend.uploads] == ["p768", "p768", "p768"]
        assert [row["student_name"] for row in await repository.get_all()] == ["p768", "p768"]

    @pytest.mark.asyncio
    async def test_a_login_posted_during_the_session_number_lookup_does_not_mix_two_accounts(
        self, tmp_path, monkeypatch
    ):
        fake_backend = FakeBackend([], remaining_session_nums=[2])
        collector, _, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )
        other_account = make_login(username="p999", token="other-token")
        real_lookup = collector.session_service.get_remaining_sessions_seqnum

        async def other_account_logs_in_as_the_lookup_starts(*args, **kwargs):
            # What POST /session does with the services
            collector.iam_service.set_iam_session(other_account)
            collector.session_service.iam_session = other_account
            return await real_lookup(*args, **kwargs)

        collector.session_service.get_remaining_sessions_seqnum = other_account_logs_in_as_the_lookup_starts

        await collector.refresh_collection_login()

        # Before the fix the copy kept p768, but the lookup asked for p999's session numbers
        assert collector.collection_login.user.username == "p768"
        assert fake_backend.remaining_sessions_lookups_for == ["p768"]


class TestEnsureUpdated:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("collection_is_running, app_should_quit", [(True, False), (False, True)])
    async def test_an_out_of_date_app_quits_only_when_it_is_not_collecting(
        self, monkeypatch, collection_is_running, app_should_quit
    ):
        quit_signals_sent = []
        monkeypatch.setattr(api, "is_stale", lambda: True)
        monkeypatch.setattr(os, "kill", lambda pid, signal: quit_signals_sent.append(signal))
        collector = Mock()
        collector.worker_is_running = collection_is_running
        ensure_updated_route = endpoint_of(create_app(collector, Mock()), "POST", "/ensure_updated")

        answer = await ensure_updated_route()
        # The app quits 0.5 s after it answers
        await asyncio.sleep(0.7)

        assert answer == {"status": "out_of_date"}
        assert (len(quit_signals_sent) == 1) == app_should_quit

    @pytest.mark.asyncio
    async def test_a_loop_that_starts_during_the_shutdown_delay_cancels_the_quit(
        self, monkeypatch
    ):
        # The website fires its pre-session checks in one burst: /ensure_updated can
        # schedule the quit while another check starts the collection loop. The quit
        # must re-check at fire time and stand down.
        quit_signals_sent = []
        monkeypatch.setattr(api, "is_stale", lambda: True)
        monkeypatch.setattr(os, "kill", lambda pid, signal: quit_signals_sent.append(signal))
        collector = Mock()
        collector.worker_is_running = False
        ensure_updated_route = endpoint_of(create_app(collector, Mock()), "POST", "/ensure_updated")

        answer = await ensure_updated_route()
        collector.worker_is_running = True  # the loop starts inside the 0.5 s window
        await asyncio.sleep(0.7)

        assert answer == {"status": "out_of_date"}
        assert quit_signals_sent == []
