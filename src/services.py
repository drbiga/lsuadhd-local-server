import os
import requests
import httpx
import traceback

import logging

import json

import asyncio

from enum import StrEnum, auto

from pydantic import BaseModel
from pydantic_core import ValidationError

from session import IamSession
from feedback import Feedback


class HealthCheckError(Exception):
    def __init__(self) -> None:
        super().__init__("Health Check Error. Could not connect to the server")


class LiveUploadOutcome(StrEnum):
    ACCEPTED = auto()
    # 400 errcode 1: the student has no running session
    REFUSED_SESSION_OVER = auto()
    # 405 errcode 3: the session takes no feedback right now (end of reading, the survey waits)
    REFUSED_NOT_ACCEPTING = auto()
    # No answer, an error, or a page that is not the backend's own answer
    NO_DECISION = auto()


class LiveUploadAnswer(BaseModel):
    outcome: LiveUploadOutcome
    # Only for an accepted upload: the id and session the backend stored the feedback under
    stored_feedback_id: int | None = None
    stored_session_num: int | None = None


def read_live_upload_answer(
    status_code: int, response: object, sent_feedback_id: int
) -> LiveUploadAnswer:
    """Decide by the backend's own errcode, never by the status alone. A 400 can also mean
    "not authorized", and a proxy or web filter can answer with a page of its own. So a 200
    counts as accepted only when the body is the backend's stored feedback for this upload."""
    if not isinstance(response, dict):
        return LiveUploadAnswer(outcome=LiveUploadOutcome.NO_DECISION)

    if status_code == 200:
        stored_feedback_id = response.get("id")
        session_info = response.get("session_info")
        stored_session_num = (
            session_info.get("session_seqnum") if isinstance(session_info, dict) else None
        )
        is_the_stored_feedback_for_this_upload = (
            isinstance(stored_feedback_id, int)
            and isinstance(stored_session_num, int)
            and "output" in response
            and (sent_feedback_id < 0 or stored_feedback_id == sent_feedback_id)
        )
        if is_the_stored_feedback_for_this_upload:
            return LiveUploadAnswer(
                outcome=LiveUploadOutcome.ACCEPTED,
                stored_feedback_id=stored_feedback_id,
                stored_session_num=stored_session_num,
            )
        return LiveUploadAnswer(outcome=LiveUploadOutcome.NO_DECISION)

    detail = response.get("detail")
    errcode = detail.get("errcode") if isinstance(detail, dict) else None
    if errcode == 6:
        # FEEDBACK_ID_ALREADY_TAKEN: the cloud stored nothing, the sample stays in the
        # local backup. Logged on its own line because it means this session's numbering
        # disagrees with the cloud's
        logging.error(
            f"[ read_live_upload_answer ] The cloud refused id {sent_feedback_id}: "
            "another feedback of this session already has it"
        )
    if status_code == 400 and errcode == 1:
        return LiveUploadAnswer(outcome=LiveUploadOutcome.REFUSED_SESSION_OVER)
    if status_code == 405 and errcode == 3:
        return LiveUploadAnswer(outcome=LiveUploadOutcome.REFUSED_NOT_ACCEPTING)
    return LiveUploadAnswer(outcome=LiveUploadOutcome.NO_DECISION)

class SessionProgress(BaseModel):
    stage: str
    remaining_time: int

    def has_finished_homework(self) -> bool:
        if self.stage.lower() == "homework" and self.remaining_time < 5:
            return True
        if self.stage.lower() in ["survey", "finished"]:
            return True
        return False

class SessionService:
    TIMEOUT_SECONDS = 15
    # Each finalize call is ONE bounded batch (a handful of OCRs), so it returns in well under a
    # minute. We allow a bit above the backend's reverse-proxy timeout (~60s) so we still receive
    # the response (or its 504) instead of hanging. Idempotent, so a timed-out call is safe to retry.
    FINALIZE_TIMEOUT_SECONDS = 120

    # Session Progress errors
    SESSION_PROGRESS_ERR_NO_ACTIVE_SESSION = "You do not have an active session yet"
    SESSION_PROGRESS_ERR_UNAUTHORIZED = "You are not authorized to perform this action"

    def __init__(self):
        """Handles all requests to the endpoints related to the session service in the backend

        This class performs data validation for the following environment variables
        - BACKEND_HOST
        - BACKEND_PORT
        - PATH_PREFIX
        - ENV
        """
        host = os.getenv("BACKEND_HOST", None)
        port_str: str = os.getenv("BACKEND_PORT", None)
        path_prefix = os.getenv("PATH_PREFIX", None)
        env = os.getenv("ENV", None)

        if host is None:
            raise ValueError("[ SessionService.__init__ ] Host cannot be None")
        if port_str is None:
            raise ValueError("[ SessionService.__init__ ] Port cannot be None")
        if not port_str.isdigit():
            raise ValueError("[ SessionService.__init__ ] Port has to be a number")
        if path_prefix is None:
            raise ValueError("[ SessionService.__init__ ] Path prefix cannot be None")
        if env is None:
            raise ValueError("[ SessionService.__init__ ] Env cannot be None")
        if env not in ["TEST", "PROD"]:
            raise ValueError(
                "[ SessionService.__init__ ] Env has to be one of TEST or PROD"
            )

        port = int(port_str)

        self.base_url = f"http{'s' if port == 443 else ''}://{host}:{port}{path_prefix}"

        if env == "PROD":
            try:
                response = requests.get(f"{self.base_url}/health_check")
            except requests.exceptions.ConnectionError:
                raise HealthCheckError()
            if response.status_code != 200 or response.json()["status"] != "ok":
                raise HealthCheckError()
        self.iam_session = None
        self.get_remaining_sessions_seqnum_task = None
        self.host = host
        self.port = port

    def get_websocket_url(self) -> str:
        if self.iam_session is None:
            raise RuntimeError("IamSession is none")
        
        ws_scheme = "wss" if self.port == 443 else "ws"
        return f"{ws_scheme}://{self.host}:{self.port}{os.getenv('PATH_PREFIX')}/session_execution/student/{self.iam_session.user.username}/session/observer?token={self.iam_session.token}"

    async def get_session_progress(self) -> SessionProgress:
        """Get the session progress for the current authenticated student.

        Pre-conditions
        - An IamSession object needs to be set
        - A session needs to be running (see associated error)

        Post-conditions
        - Return value is not none (see associated error)
        - Type is enforced

        Raises
        ------
            ValueError - If the server returned something that json cannot parse
            RuntimeError - If there is no authenticated users
            RuntimeError - If there is no active session for the authenticated user
            RuntimeError - If the backend returns an unknown exception
        """
        if self.iam_session is None:
            raise RuntimeError(
                "[ Backend.get_session_progress ] IamSession is still none"
            )
        async with httpx.AsyncClient(timeout=SessionService.TIMEOUT_SECONDS) as client:
            progress = await client.get(
                f"{self.base_url}/session_execution/student/{self.iam_session.user.username}/session",
                headers={"Authorization": f"Bearer {self.iam_session.token}"}
            )

        if progress.status_code != 200:
            raise RuntimeError(
                f"[ Backend.get_session_progress ] Backend returned {progress.status_code}"
            )

        if progress is None:
            raise ValueError("[ Backend.get_session_progress ] SessionProgress is None")

        try:
            progress = progress.json()
        except json.JSONDecodeError:
            raise ValueError(
                "[ Backend.get_session_progress ] JSON cannot parse the response"
            )

        if "status" in progress and progress["status"] == "err":
            logging.error(f"[ Backend.get_session_progress ] Backend returned error: {progress}")
            if (
                progress["message"]
                == SessionService.SESSION_PROGRESS_ERR_NO_ACTIVE_SESSION
            ):
                raise RuntimeError(
                    "[ Backend.get_session_progress ] There is no session running for the authenticated user"
                )
            elif (
                progress["message"] == SessionService.SESSION_PROGRESS_ERR_UNAUTHORIZED
            ):
                raise RuntimeError(
                    "[ Backend.get_session_progress ] Unauthorized error"
                )
            else:
                raise RuntimeError(f"[ Backend.get_session_progress ] Unknown exception: {progress.get('message', 'no message')}")

        try:
            session_progress = SessionProgress(**progress)
        except ValidationError:
            raise ValueError(
                "[ Backend.get_session_progress ] The returned value is not a session progress object (validation failed)"
            )

        return session_progress

    def get_iam_session(self) -> IamSession:
        return self.iam_session

    def set_iam_session(self, iam_session: IamSession) -> None:
        self.iam_session = iam_session
        self.get_remaining_sessions_seqnum_task = asyncio.create_task(
            self.get_remaining_sessions_seqnum()
        )

        def callback(task: asyncio.Task):
            try:
                result = task.result()
                if result:
                    self.iam_session.session_num = sorted(result)[0]
                else:
                    logging.warning("[ SessionService.set_iam_session ] No remaining sessions found")
            except Exception as e:
                logging.error(f"[ SessionService.set_iam_session ] Callback error: {e}")

        self.get_remaining_sessions_seqnum_task.add_done_callback(callback)

    async def is_session_active(self) -> bool:
        try:
            session_progress = await self.get_session_progress()
            if session_progress.stage.lower() == "finished":
                return False
        except RuntimeError:
            # A runtime error can be caused either by 1) a user not having an active session, or 2) a user not being authenticated
            # in the backend, both of which should be considered "Inactive"
            return False
        except ValueError:
            # The two situations where a ValueError is raised is when 1) the server returns something that is not a JSON, which
            # should not even happen, and 2) when the object the server returned is neither a session progress object nor an error
            # Both of these should be considered anomalies and the local server should proceed checking
            return True

        return True

    async def ingest_feedback(
        self, feedback: Feedback, iam_session: IamSession
    ) -> LiveUploadAnswer:
        """Upload one feedback live, for the login the collection loop runs under"""
        response = None
        status_code = None
        try:
            with open(feedback.screenshot, "rb") as screenshot_file:
                logging.info("Sending feedback")
                async with httpx.AsyncClient(
                    timeout=SessionService.TIMEOUT_SECONDS
                ) as client:
                    http_response = await client.post(
                        f"{self.base_url}/session_execution/student/{iam_session.user.username}/session/feedback",
                        headers={"Authorization": f"Bearer {iam_session.token}"},
                        params={
                            "pa_feedback_str": json.dumps(
                                feedback.personal_analytics_data.model_dump()
                            ),
                            "feedback_id": feedback.seqnum,
                        },
                        files={"screenshot_file": screenshot_file},
                    )
                response = http_response.json()
                status_code = http_response.status_code
        except httpx.TimeoutException:
            raise TimeoutError()
        except json.JSONDecodeError:
            logging.error(
                "[ SessionService.ingest_feedback ] Error while trying to decode (json) the response from the server"
            )
        except Exception as e:
            logging.error(
                "[ SessionService.ingest_feedback ] There was an error while sending the feedback"
            )
            logging.error(traceback.format_exc())

        if response is None:
            logging.error("[ SessionService.ingest_feedback ] response was none")
            return LiveUploadAnswer(outcome=LiveUploadOutcome.NO_DECISION)

        logging.info("[ SessionService.ingest_feedback ] Feedback sent")
        logging.info(f"[ SessionService.ingest_feedback ] Server response: {response}")

        return read_live_upload_answer(status_code, response, feedback.seqnum)

    async def get_remaining_sessions_seqnum(
        self, iam_session: IamSession | None = None
    ) -> list[int]:
        """The session numbers the student has not finished yet. Without iam_session it asks
        for the last login posted to the laptop"""
        if iam_session is None:
            iam_session = self.iam_session
        async with httpx.AsyncClient(timeout=SessionService.TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{self.base_url}/session_execution/student/{iam_session.user.username}/remaining_sessions",
                headers={"Authorization": f"Bearer {iam_session.token}"},
            )

            # Check for HTTP error status
            if response.status_code != 200:
                logging.error(f"[ SessionService.get_remaining_sessions_seqnum ] HTTP {response.status_code}: {response.text}")
                return []

            try:
                session_list = response.json()
            except json.JSONDecodeError:
                logging.error("[ SessionService.get_remaining_sessions_seqnum ] Invalid JSON in response")
                return []

            if not isinstance(session_list, list):
                logging.error(f"[ SessionService.get_remaining_sessions_seqnum ] Unexpected response: {session_list}")
                return []

            return [s["seqnum"] for s in session_list]

    async def get_highest_feedback_id_in_cloud(
        self, iam_session: IamSession, session_seqnum: int
    ) -> int:
        """
        The highest sample id the cloud holds for this session, or 0 when it holds none.
        The collector asks for it when collection starts and numbers above it, so a sample is
        never sent with an id the cloud already gave to another one. Unlike
        get_cloud_feedback_ids this counts every row the cloud has, not only the labelled ones.
        """
        async with httpx.AsyncClient(timeout=SessionService.TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{self.base_url}/session_execution/student/{iam_session.user.username}/session/{session_seqnum}/highest_feedback_id",
                headers={"Authorization": f"Bearer {iam_session.token}"},
            )

        if response.status_code != 200:
            logging.error(
                f"[ SessionService.get_highest_feedback_id_in_cloud ] HTTP {response.status_code}: {response.text}"
            )
            return 0

        highest_id = response.json()
        return highest_id if isinstance(highest_id, int) and highest_id > 0 else 0

    async def get_cloud_feedback_ids(
        self, student_name: str, session_seqnum: int
    ) -> list[int]:
        """
        To perform feedback sync (locally collected data wasn't sent to the backend), 
        we need to check with the backend to see which feedback ids it already
        has fully processed (with a computed label) for a given session. An id the laptop has
        but the backend doesn't report still needs syncing.
        """
        async with httpx.AsyncClient(timeout=SessionService.TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{self.base_url}/session_execution/student/{student_name}/session/{session_seqnum}/feedback_ids",
                headers={"Authorization": f"Bearer {self.iam_session.token}"},
            )

        if response.status_code != 200:
            logging.error(
                f"[ SessionService.get_cloud_feedback_ids ] HTTP {response.status_code}: {response.text}"
            )
            return []

        ids = response.json()
        return ids if isinstance(ids, list) else []

    async def store_feedback(
        self, student_name: str, session_seqnum: int, local_row: dict
    ) -> str:
        """
        Sync phase 1: quickly push one locally-saved feedback (PA + screenshot) to the cloud
        for storage. Returns the backend's status ('stored' or 'already_present'). 
        Raises if the upload/store itself fails (e.g. the local screenshot file is gone -> FileNotFoundError).
        """
        pa_feedback = {
            # Note: isFocused code (1/2/3) -> FOCUSED, NORMAL, DISTRACTED
            "isFocused": local_row["is_focused"],
            "numMouseClicks": local_row["num_mouse_clicks"],
            "mouseScrollDistance": local_row["mouse_scroll_distance"],
            "mouseMoveDistance": local_row["mouse_move_distance"],
            "keyboardStrokes": local_row["num_keyboard_strokes"],
        }
        with open(local_row["screenshot"], "rb") as screenshot_file:
            async with httpx.AsyncClient(
                timeout=SessionService.TIMEOUT_SECONDS
            ) as client:
                response = await client.post(
                    f"{self.base_url}/session_execution/student/{student_name}/session/{session_seqnum}/feedback/store",
                    headers={"Authorization": f"Bearer {self.iam_session.token}"},
                    params={
                        "pa_feedback_str": json.dumps(pa_feedback),
                        "feedback_id": local_row["id"],
                        "created_at": local_row["created_at"],
                    },
                    files={"screenshot_file": screenshot_file},
                )
        response.raise_for_status()
        return response.json().get("status", "stored")

    async def finalize_session(
        self, student_name: str, session_seqnum: int, limit: int | None = None
    ) -> dict:
        """
        Sync phase 2: ask the backend to label (OCR + replay) up to limit not-yet-labeled feedbacks 
        and return {"total", "pending", "processed"}
        """
        params = {}
        if limit is not None:
            params["limit"] = limit
        async with httpx.AsyncClient(
            timeout=SessionService.FINALIZE_TIMEOUT_SECONDS
        ) as client:
            response = await client.post(
                f"{self.base_url}/session_execution/student/{student_name}/session/{session_seqnum}/finalize",
                headers={"Authorization": f"Bearer {self.iam_session.token}"},
                params=params,
            )
        response.raise_for_status()
        return response.json()


class IamService:
    def __init__(self):
        self._iam_session: IamSession | None = None

    def set_iam_session(self, s: IamSession) -> None:
        if s is None:
            raise ValueError("[ IamService.set_iam_session ] IamSession cannot be none")

        self._iam_session = s

        logging.info(f"Session set: {self._iam_session}")

    def get_iam_session(self) -> IamSession:
        return self._iam_session

    def set_session_num(self, session_num: int) -> None:
        if self._iam_session is None:
            raise RuntimeError(
                "[ IamService.set_session_num ] IamSession was not set yet"
            )
        self._iam_session.session_num = session_num
