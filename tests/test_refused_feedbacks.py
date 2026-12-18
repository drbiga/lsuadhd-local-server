import os
import logging

import aiosqlite
import pytest

from fake_backend import (
    FakeBackend,
    accepted,
    session_over,
    not_accepting_right_now,
    make_login,
    make_laptop_app,
)


KEEP = "keep"
DELETE = "delete"

FIRST_ANSWERS = {
    "accepted": (accepted(), KEEP),
    "405 errcode 3, end of reading or a survey wait": (not_accepting_right_now(), DELETE),
    "400 errcode 1, no running session": (session_over(), DELETE),
    "400 errcode 2, not authorized": (
        (400, {"detail": {"errcode": 2, "message": "You are not authorized to perform this action"}}),
        KEEP,
    ),
    "400 without an errcode": ((400, {"detail": {"status": "err", "message": "Invalid feedback data format"}}), KEEP),
    "405 errcode 4": ((405, {"detail": {"errcode": 4, "message": "You cannot request feedback during this session"}}), KEEP),
    "500": ((500, {"detail": {"status": "err", "message": "Something went wrong while ingesting feedback data"}}), KEEP),
    "200 with a web page, not the backend": ((200, "<html><body>Blocked by your network</body></html>"), KEEP),
    "200 JSON for another sample": ((200, {"id": 99, "output": "focused", "session_info": {"session_seqnum": 2}}), KEEP),
    "400 web page": ((400, "<html>errcode 1</html>"), KEEP),
}


class TestRefusedFeedbacksAreNotKept:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("first_answer_name", FIRST_ANSWERS.keys())
    async def test_what_the_laptop_keeps_after_each_kind_of_answer(
        self, tmp_path, monkeypatch, first_answer_name
    ):
        first_answer, what_should_happen = FIRST_ANSWERS[first_answer_name]
        # The second answer ends the loop if the first one did not
        fake_backend = FakeBackend([first_answer, session_over()])
        collector, repository, screenshots_taken = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )

        await collector.start_collecting()

        saved_ids = [row["id"] for row in await repository.get_feedbacks_for_session("p768", 2)]
        first_screenshot_exists = os.path.exists(screenshots_taken[0])
        if what_should_happen == KEEP:
            assert 1 in saved_ids
            assert first_screenshot_exists
        else:
            assert 1 not in saved_ids
            assert not first_screenshot_exists

    @pytest.mark.asyncio
    async def test_a_feedback_whose_id_is_already_taken_is_kept_and_collection_goes_on(
        self, tmp_path, monkeypatch, caplog
    ):
        # The backend answers 409 errcode 6 when the session already holds a sample with this id.
        # That is not a refusal on purpose, so the feedback stays in the backup
        id_already_taken = (
            409,
            {"detail": {"errcode": 6, "message": "This session already has a sample with this feedback id"}},
        )
        fake_backend = FakeBackend([id_already_taken, accepted(), session_over()])
        collector, repository, screenshots_taken = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )

        with caplog.at_level(logging.INFO):
            await collector.start_collecting()

        assert [upload["feedback_id"] for upload in fake_backend.uploads] == [1, 2, 3]
        saved_ids = [row["id"] for row in await repository.get_feedbacks_for_session("p768", 2)]
        assert 1 in saved_ids
        assert os.path.exists(screenshots_taken[0])
        assert "'errcode': 6" in caplog.text

    @pytest.mark.asyncio
    async def test_the_loop_still_ends_when_the_session_is_over(self, tmp_path, monkeypatch):
        fake_backend = FakeBackend([accepted(), not_accepting_right_now(), session_over()])
        collector, _, screenshots_taken = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )

        await collector.start_collecting()

        assert len(fake_backend.uploads) == 3
        assert [os.path.exists(path) for path in screenshots_taken] == [True, False, False]

    @pytest.mark.asyncio
    async def test_a_screenshot_without_a_saved_row_is_deleted_after_its_upload(
        self, tmp_path, monkeypatch
    ):
        # The session number lookup fails, so the first feedback cannot be saved locally
        fake_backend = FakeBackend([accepted(), session_over()])
        fake_backend.remaining_sessions_lookups_that_fail = 3
        collector, repository, screenshots_taken = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=None)
        )

        await collector.start_collecting()

        assert await repository.get_all() == []
        assert [os.path.exists(path) for path in screenshots_taken] == [False, False]

    @pytest.mark.asyncio
    async def test_the_id_of_a_deleted_feedback_is_not_handed_out_again(
        self, tmp_path, monkeypatch
    ):
        fake_backend = FakeBackend([not_accepting_right_now(), accepted(), session_over()])
        collector, _, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )

        await collector.start_collecting()

        assert [upload["feedback_id"] for upload in fake_backend.uploads] == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_the_refused_feedback_is_deleted_even_if_the_loop_switched_session_meanwhile(
        self, tmp_path, monkeypatch
    ):
        fake_backend = FakeBackend([not_accepting_right_now(), session_over()])
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )

        def collection_call_gives_the_loop_session_3(number_of_uploads):
            if number_of_uploads == 1:
                collector.collection_login = make_login(session_num=3)

        fake_backend.after_each_upload = collection_call_gives_the_loop_session_3

        await collector.start_collecting()

        assert await repository.get_feedbacks_for_session("p768", 2) == []

    @pytest.mark.asyncio
    async def test_ids_the_backend_chose_are_not_handed_out_again_after_a_restart(
        self, tmp_path, monkeypatch
    ):
        # First run: the session number lookup fails, so the backend numbers the feedback 1
        fake_backend = FakeBackend([accepted()], remaining_session_nums=[2])
        # One failure: the lookup makes a single attempt (the owner removed retries 2026-11-20)
        fake_backend.remaining_sessions_lookups_that_fail = 1
        collector, _, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=None)
        )

        def app_stops_after_one_upload(number_of_uploads):
            if number_of_uploads == 1:
                collector.worker_is_running = False

        fake_backend.after_each_upload = app_stops_after_one_upload
        await collector.start_collecting()

        # Second run of the app, in the same session: now the lookup works
        fake_backend.after_each_upload = None
        fake_backend.upload_answers = [accepted(), session_over()]
        collector_after_restart, _, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=None)
        )
        await collector_after_restart.start_collecting()

        # Before the fix the second run started again at id 1, which the backend already holds
        assert [upload["feedback_id"] for upload in fake_backend.uploads] == [-1, 2, 3]

    @pytest.mark.asyncio
    async def test_rows_saved_by_an_older_build_are_never_deleted(self, tmp_path, monkeypatch):
        fake_backend = FakeBackend([not_accepting_right_now(), session_over()])
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )
        await repository.create_table_if_not_exists()
        older_screenshot = tmp_path / "older-build.png"
        older_screenshot.write_bytes(b"older")
        async with aiosqlite.connect(repository.db_path) as db:
            await db.execute(
                "INSERT INTO personal_analytics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (5, 2, "p768", 0, 0, 0, 0, 1, str(older_screenshot), "2026-11-04T18:00:00"),
            )
            await db.commit()

        await collector.start_collecting()

        assert [upload["feedback_id"] for upload in fake_backend.uploads] == [6, 7]
        saved_ids = [row["id"] for row in await repository.get_feedbacks_for_session("p768", 2)]
        assert saved_ids == [5]
        assert older_screenshot.exists()
