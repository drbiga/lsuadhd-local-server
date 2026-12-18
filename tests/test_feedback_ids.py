import pytest

from feedback import Feedback, PaFeedback
from fake_backend import FakeBackend, accepted, session_over, make_login, make_laptop_app


def a_sample_to_save_locally() -> Feedback:
    """A sample with no id yet. insert_new is what gives it one."""
    return Feedback(
        seqnum=0,
        personal_analytics_data=PaFeedback(
            isFocused=1,
            numMouseClicks=0,
            mouseMoveDistance=0,
            mouseScrollDistance=0,
            keyboardStrokes=0,
        ),
        screenshot="screenshot.png",
    )


class TestNumberingContinuesAboveTheCloud:
    @pytest.mark.asyncio
    async def test_ids_continue_above_the_ones_the_cloud_already_holds(
        self, tmp_path, monkeypatch
    ):
        # What happened to p768 session 2: the first run of the app never got the session
        # number, so it saved nothing locally and the cloud numbered its 18 samples itself.
        # The app then restarted with an empty local table for the session
        fake_backend = FakeBackend([accepted(), session_over()], remaining_session_nums=[2])
        fake_backend.highest_feedback_id_by_session = {2: 18}
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )

        await collector.start_collecting()

        # Before this fix the local table was empty, so numbering restarted at 1 and the
        # cloud had to refuse ids 1 to 18 one by one
        assert [upload["feedback_id"] for upload in fake_backend.uploads] == [19, 20]
        # The second sample was refused with "session over", so its local copy is deleted:
        # refused-on-purpose samples are not study data
        saved_ids = [row["id"] for row in await repository.get_feedbacks_for_session("p768", 2)]
        assert saved_ids == [19]

    @pytest.mark.asyncio
    async def test_a_session_the_cloud_knows_nothing_about_starts_at_one(
        self, tmp_path, monkeypatch
    ):
        fake_backend = FakeBackend([accepted(), session_over()], remaining_session_nums=[2])
        fake_backend.highest_feedback_id_by_session = {}
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )

        await collector.start_collecting()

        assert fake_backend.uploads[0]["feedback_id"] == 1

    @pytest.mark.asyncio
    async def test_local_rows_still_count_when_they_are_ahead_of_the_cloud(
        self, tmp_path, monkeypatch
    ):
        # Samples 1 to 5 were saved locally but their uploads failed, so the cloud holds
        # fewer than the laptop. Numbering must follow the laptop here, not the cloud
        fake_backend = FakeBackend(
            [accepted(), accepted(), session_over()],
            remaining_session_nums=[2],
        )
        fake_backend.highest_feedback_id_by_session = {2: 2}
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )
        # The five rows the earlier uploads left behind in the local backup
        for _ in range(5):
            await repository.insert_new(
                a_sample_to_save_locally(), make_login(session_num=2)
            )

        await collector.start_collecting()

        # 6, not 3: the cloud only holds up to 2, but the laptop must not hand out an id a
        # local row already has
        assert [upload["feedback_id"] for upload in fake_backend.uploads] == [6, 7, 8]
        # Sample 8 was refused with "session over", so its local copy is deleted
        saved_ids = [row["id"] for row in await repository.get_feedbacks_for_session("p768", 2)]
        assert saved_ids == [1, 2, 3, 4, 5, 6, 7]

    @pytest.mark.asyncio
    async def test_an_id_the_cloud_chose_itself_is_not_handed_out_again(
        self, tmp_path, monkeypatch
    ):
        # The local save of the first sample fails, so it is sent with -1 and the cloud picks
        # its id. Nothing local records that id, so without reading the cloud's answer the
        # next sample would be sent with the same id and the cloud would have to refuse it
        fake_backend = FakeBackend([accepted(), session_over()], remaining_session_nums=[2])
        fake_backend.highest_feedback_id_by_session = {}
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )

        save_locally = repository.insert_new
        saves_so_far = []

        async def save_locally_but_fail_the_first_time(*args, **kwargs):
            saves_so_far.append(1)
            if len(saves_so_far) == 1:
                raise RuntimeError("the local database was locked")
            return await save_locally(*args, **kwargs)

        repository.insert_new = save_locally_but_fail_the_first_time

        await collector.start_collecting()

        # The cloud filed the first sample under id 1 and said so, so the second is sent as 2
        assert [upload["feedback_id"] for upload in fake_backend.uploads] == [-1, 2]
        assert collector.highest_id_in_cloud == 2
        # No local rows remain: the first save failed, and the second sample was refused
        # with "session over" so its local copy is deleted
        saved_ids = [row["id"] for row in await repository.get_feedbacks_for_session("p768", 2)]
        assert saved_ids == []

    @pytest.mark.asyncio
    async def test_an_id_is_only_read_back_from_the_backend_s_own_answer(
        self, tmp_path, monkeypatch
    ):
        # A proxy or a web filter can answer 200 with a page of its own. A body that is not a
        # stored feedback must not move this session's numbering, however it is shaped
        fake_backend = FakeBackend(
            [(200, {"id": 99}), accepted(), session_over()], remaining_session_nums=[2]
        )
        fake_backend.highest_feedback_id_by_session = {}
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )

        await collector.start_collecting()

        # 2 and 3, not 100 and 101
        assert [upload["feedback_id"] for upload in fake_backend.uploads] == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_a_failed_lookup_falls_back_to_the_local_rows(self, tmp_path, monkeypatch):
        # The question is answered in under half a second in production and has never timed
        # out, but if it ever fails the laptop keeps numbering from its own rows
        fake_backend = FakeBackend([accepted(), session_over()], remaining_session_nums=[2])
        fake_backend.highest_feedback_id_by_session = {2: 18}
        fake_backend.highest_feedback_id_lookups_that_fail = 1
        collector, repository, _ = make_laptop_app(
            tmp_path, monkeypatch, fake_backend, make_login(session_num=2)
        )

        await collector.start_collecting()

        assert fake_backend.uploads[0]["feedback_id"] == 1
