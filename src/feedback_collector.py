import os
import json
import logging

import asyncio

import traceback

from feedback import (
    Feedback,
    PaFeedback,
    get_feedback_personal_analytics,
    take_screenshot,
)
from feedback_repository import FeedbackRepository
from timing import TimingService
from services import SessionService, IamService, LiveUploadAnswer, LiveUploadOutcome
from session import IamSession


class FeedbackCollector:
    """This class will take care of collecting the feedback data from the laptop,
    including both personal analytics and screenshots."""

    def __init__(
        self,
        session_service: SessionService,
        iam_service: IamService,
        repository: FeedbackRepository,
        timing_service: TimingService,
    ):
        self.session_service = session_service
        self.iam_service = iam_service
        assert (
            repository is not None
        ), "[ FeedbackCollector.start_collecting ] FeedbackRepository cannot be None"
        assert (
            timing_service is not None
        ), "[ FeedbackCollector.start_collecting ] TimingService cannot be None"
        self.repository = repository
        self.timing_service = timing_service

        self.feedback_count = 0
        self.worker_is_running = False
        self.lock_worker_is_running = asyncio.Lock()
        # The login the loop saves its feedbacks under (see refresh_collection_login)
        self.collection_login: IamSession | None = None
        # The highest sample id this session may no longer use, so numbering continues above
        # it instead of repeating an id the cloud already holds. Set from the cloud when
        # collection starts, then raised by every upload (see start_collecting)
        self.highest_id_in_cloud = 0

    async def start_collecting(self):
        """Loop that collects the feedbacks for the session.

        Pre-conditions:
            - The backend has the session set
            - The user has started a session in the backend

        Post-conditions:
            - At least 1 feedback was collected
            - All collected feedbacks were sent to the backend, but no guarantees are made. The collector will try once
            - All collected feedbacks were saved in the local database
            - The session is over

        Invariants:
            - The session is active throughout the entire collection loop
            - The worker method can only run once at a time, meaning a second call to it
                while it is still running should raise an exception

        Uses the timing service to implement the proper collection frequency.
        Proceeds to the next iteration if the server is not able to respond in time
        Uses the backend to
            - Send the data to the server
            - Receive the computed feedback back
            - Determine loop condition
        If there is no active session, the loop should not run
        Uses the database module to create a local copy of the feedback data that
            is sent to the server.
        """
        async with self.lock_worker_is_running:
            if self.worker_is_running:
                logging.info("[ FeedbackCollector ] Worker already running")
                return
            self.worker_is_running = True

        try:
            await self._check_and_run_collection_loop()
        except Exception:
            logging.error(
                f"[ FeedbackCollector ] Collection stopped by an error: {traceback.format_exc()}"
            )
        finally:
            # Clear the flag however the loop ends. A start check that raised (for instance
            # the server did not answer) used to leave it set, so every later start answered
            # "already running" and the session got no feedbacks
            async with self.lock_worker_is_running:
                self.worker_is_running = False

        logging.info(
            "Session worker exited."
        )

    async def _check_and_run_collection_loop(self):
        # Pre-condition checks
        if self.iam_service.get_iam_session() is None:
            logging.error("[ FeedbackCollector ] IamSession is not set, cannot start collection")
            return

        session_still_active = await self.session_service.is_session_active()
        if not session_still_active:
            logging.error("[ FeedbackCollector ] No active session, cannot start collection")
            return

        # The session number set at login goes stale when the app stays open between
        # sessions, so look it up again every time a collection starts
        await self.refresh_collection_login()

        # Feedback ids restart at 1 for every session, so this counter has to restart too.
        self.feedback_count = 0

        logging.info("Starting worker...")
        while session_still_active:
            async with self.lock_worker_is_running:
                if not self.worker_is_running:
                    # Added a new method to stop collection, so now I'm adding this break
                    # statement in case the stop method changed the state of the worker_is_running
                    # attribute to false
                    break

            # Waits for the amount of time needed to run the loop once every minute
            await self.timing_service.wait()

            # Computing how much time it takes to run the feedback
            # to account for that in the wait method. If sending
            # the feedback and getting it back takes 20 seconds,
            # then the wait method will wait for 40 seconds, making
            # the whole loop execute once every minute
            self.timing_service.start_iteration()

            try:
                feedback = await self._collect_feedback_data()
            except Exception:
                # Personal Analytics or the screenshot grab failed 
                # (for insance, the PA app is not running).
                logging.error(
                    "[ FeedbackCollector ] Error collecting feedback data (PA/screenshot): "
                    + traceback.format_exc()
                )
                self.timing_service.finish_iteration()
                await asyncio.sleep(1)
                continue

            # Save locally before sending, so the data survives upload failure
            # insert_new gives the feedback its per-session id. Until then it has none (-1),
            # and -1 makes the backend assign the id itself, the same path it uses for
            # older clients that send no id at all. If insert_new recorded an id before its
            # save failed, the feedback keeps that recorded id instead of falling back to -1.
            # One login for this feedback's save, upload and clean-up, even if a /collection
            # call gives the loop a new one meanwhile
            feedback.seqnum = -1
            login_for_this_feedback = self.collection_login
            feedback_was_saved_locally = False
            try:
                await self.repository.insert_new(
                    feedback, login_for_this_feedback, self.highest_id_in_cloud
                )
                feedback_was_saved_locally = True
            except Exception as e:
                logging.error(
                    f"[ worker ] Error while saving the feedback locally: {traceback.format_exc()}"
                )

            logging.info("Sending feedback")
            logging.info(json.dumps(feedback.model_dump()))
            answer = LiveUploadAnswer(outcome=LiveUploadOutcome.NO_DECISION)
            try:
                answer = await self.session_service.ingest_feedback(
                    feedback, login_for_this_feedback
                )
            except TimeoutError:
                logging.error("[ worker ] The server took too long to respond")
            except Exception as e:
                logging.error(
                    f"[ worker ] Error while sending feedback: {traceback.format_exc()}"
                )

            await self._handle_live_upload_answer(
                answer, feedback, login_for_this_feedback, feedback_was_saved_locally
            )
            session_still_active = (
                answer.outcome != LiveUploadOutcome.REFUSED_SESSION_OVER
            )

            # No later sample of this session may be numbered at or below this one. An
            # accepted answer names the id the cloud filed this sample under (the cloud
            # chose it itself when the laptop sent -1). After a failed upload the local id
            # still counts: the cloud may have stored it anyway, so it stays out of use too
            highest_id_this_iteration = feedback.seqnum
            if (
                answer.outcome == LiveUploadOutcome.ACCEPTED
                and answer.stored_feedback_id is not None
                and answer.stored_feedback_id > highest_id_this_iteration
            ):
                highest_id_this_iteration = answer.stored_feedback_id
            if highest_id_this_iteration > self.highest_id_in_cloud:
                self.highest_id_in_cloud = highest_id_this_iteration


            logging.info(f"Session is still active: {session_still_active}")

            self.timing_service.finish_iteration()

            if not session_still_active:
                logging.info("Session is not active anymore or collection stopped.")
                break

    async def _collect_feedback_data(self) -> Feedback:
        self.feedback_count += 1

        pa_feedback = await self._get_feedback_personal_analytics()
        screenshot = take_screenshot()
        feedback = Feedback(
            seqnum=self.feedback_count,
            personal_analytics_data=pa_feedback,
            screenshot=screenshot,
        )
        return feedback

    def get_feedback_count_for_session(self) -> int:
        return self.feedback_count


    async def _handle_live_upload_answer(
        self,
        answer: LiveUploadAnswer,
        feedback: Feedback,
        login: IamSession,
        feedback_was_saved_locally: bool,
    ) -> None:
        """Keep or delete this feedback's local copy, by what the server decided"""
        logging.info(f"[ FeedbackCollector ] Live upload answer: {answer.outcome}")
        student_name = login.user.username
        refused_on_purpose = answer.outcome in (
            LiveUploadOutcome.REFUSED_SESSION_OVER,
            LiveUploadOutcome.REFUSED_NOT_ACCEPTING,
        )
        try:
            if answer.outcome == LiveUploadOutcome.ACCEPTED:
                # For a feedback sent with id -1 the backend chose the id, so record it too
                await self.repository.record_used_feedback_id(
                    student_name, answer.stored_session_num, answer.stored_feedback_id
                )
                if login.session_num is None:
                    # The session number lookup failed, but the backend just said which session
                    # it filed this feedback in. Later feedbacks are saved and numbered again
                    login.session_num = answer.stored_session_num
                    logging.info(
                        f"[ FeedbackCollector ] Collecting feedbacks for session {login.session_num}, taken from the live upload answer"
                    )
            if refused_on_purpose and feedback_was_saved_locally:
                # Feedbacks the server refuses on purpose are not study data (the owner's
                # 2026-11-18 rule), so they are never kept on the laptop
                await self.repository.delete_feedback(
                    student_name, login.session_num, feedback.seqnum
                )
        except Exception:
            logging.error(
                f"[ FeedbackCollector ] Error while updating the local backup: {traceback.format_exc()}"
            )

        # A screenshot without a saved row can never be sent again
        if refused_on_purpose or not feedback_was_saved_locally:
            try:
                os.remove(feedback.screenshot)
            except OSError:
                logging.error(
                    f"[ FeedbackCollector ] Could not delete screenshot {feedback.screenshot}: {traceback.format_exc()}"
                )

    async def refresh_collection_login(self) -> None:
        """Save and upload feedbacks under a copy of the current login, with the number of the
        session running now. It is a copy, so a login posted later (even by another account on
        this laptop) cannot change the account or the number mid-collection. If the lookup
        fails, the number stays None: feedbacks still upload live but are not saved locally.
        The first accepted upload gives the number back (see _handle_live_upload_answer)."""
        collection_login = self.iam_service.get_iam_session().model_copy(deep=True)
        collection_login.session_num = await self._look_up_current_session_num(collection_login)
        if collection_login.session_num is None:
            logging.error(
                "[ FeedbackCollector ] Could not look up the current session number, "
                "feedbacks will not be saved locally until an upload is accepted"
            )
        else:
            logging.info(
                f"[ FeedbackCollector ] Collecting feedbacks for session {collection_login.session_num}"
            )
        self.collection_login = collection_login
        self.highest_id_in_cloud = await self._look_up_highest_id_in_cloud(collection_login)

    async def _look_up_highest_id_in_cloud(self, login: IamSession) -> int:
        """The highest sample id the cloud already holds for this session. Numbering continues
        above it, so a sample is never sent with an id the cloud gave to another one.
        It is above the local rows whenever samples were uploaded without an id, which happens
        while the session number is still unknown. Returns 0 when there is nothing to continue
        from, and also when the question could not be answered: the local rows are then the
        only thing to count, which is what this build did before."""
        if login.session_num is None:
            return 0
        try:
            highest_id_in_cloud = (
                await self.session_service.get_highest_feedback_id_in_cloud(
                    login, login.session_num
                )
            )
            logging.info(
                f"[ FeedbackCollector ] The cloud holds ids up to {highest_id_in_cloud} "
                f"for session {login.session_num}"
            )
            return highest_id_in_cloud
        except Exception:
            logging.error(
                "[ FeedbackCollector ] Could not read the cloud's highest id: "
                + traceback.format_exc()
            )
            return 0

    async def _look_up_current_session_num(self, login: IamSession) -> int | None:
        """The running session is the lowest one the student has not finished yet.
        Returns None if the backend could not tell. One try, no retries: the owner
        removed the retries on 2026-11-20 to keep this simple, and the data backed
        it (1 failed lookup in 938 since)."""
        try:
            # Ask about this login's student, even if another account logs in meanwhile
            remaining_session_nums = (
                await self.session_service.get_remaining_sessions_seqnum(login)
            )
            if remaining_session_nums:
                return min(remaining_session_nums)
            logging.error("[ FeedbackCollector ] Session number lookup: no session came back")
        except Exception:
            logging.error(
                "[ FeedbackCollector ] Session number lookup failed: " + traceback.format_exc()
            )
        return None

    async def _get_feedback_personal_analytics(self) -> PaFeedback:
        pa_feedback = await get_feedback_personal_analytics()
        return PaFeedback(
            numMouseClicks=pa_feedback.clickTotal,
            keyboardStrokes=pa_feedback.keyTotal,
            mouseMoveDistance=pa_feedback.movedDistance,
            mouseScrollDistance=pa_feedback.scrollDelta,
            isFocused=pa_feedback.isFocused,
        )

    async def stop_collecting(self):
        async with self.lock_worker_is_running:
            if not self.worker_is_running:
                raise RuntimeError(
                    "[ FeedbackCollector.stop_collecting ] Collector is not running"
                )
            # Setting this variable to false will trigger a break statement on the
            # collection loop
            self.worker_is_running = False
