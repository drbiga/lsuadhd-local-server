"""A stand-in for the real backend, so tests can run the real laptop code without a network.

It answers the laptop's HTTP calls the way the backend does: the same paths, status codes
and JSON bodies. Every request goes through httpx's MockTransport, so no socket is opened.
"""
from unittest.mock import Mock, AsyncMock

import httpx

import services
from session import IamSession, User
from feedback import Feedback, PaFeedback
from feedback_repository import FeedbackRepository
from feedback_collector import FeedbackCollector


def accepted():
    return ("accepted", None)


def session_over():
    return (400, {"detail": {"errcode": 1, "message": "This student does not have an active session"}})


def not_accepting_right_now():
    return (405, {"detail": {"errcode": 3, "message": "You cannot request feedback at this moment"}})


class FakeBackend:
    def __init__(self, upload_answers, remaining_session_nums=(2,)):
        # One answer per live upload, in order: accepted(), session_over(), or (status, body)
        self.upload_answers = list(upload_answers)
        self.remaining_session_nums = list(remaining_session_nums)
        self.remaining_sessions_lookups_that_fail = 0
        # Whose session numbers the laptop asked for: one student name per lookup
        self.remaining_sessions_lookups_for = []
        self.progress_checks_that_cannot_connect = 0
        self.timeout_of_last_progress_check = None
        # Called with the number of uploads so far, after each live upload is answered
        self.after_each_upload = None
        # What the laptop sent: one dict per live upload
        self.uploads = []
        self.stored_ids_by_session = {}
        # The highest id the cloud already holds per session, as the laptop will be told
        self.highest_feedback_id_by_session = {}
        self.highest_feedback_id_lookups_that_fail = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/session/feedback"):
            return self._answer_live_upload(request)
        if request.method == "GET" and path.endswith("/highest_feedback_id"):
            if self.highest_feedback_id_lookups_that_fail > 0:
                self.highest_feedback_id_lookups_that_fail -= 1
                return httpx.Response(500, json={"status": "err", "message": "Something went wrong"})
            session_seqnum = int(path.split("/")[-2])
            return httpx.Response(
                200, json=self.highest_feedback_id_by_session.get(session_seqnum, 0)
            )
        if path.endswith("/remaining_sessions"):
            self.remaining_sessions_lookups_for.append(path.split("/")[3])
            if self.remaining_sessions_lookups_that_fail > 0:
                self.remaining_sessions_lookups_that_fail -= 1
                return httpx.Response(500, json={"status": "err", "message": "Something went wrong"})
            return httpx.Response(200, json=[{"seqnum": n} for n in self.remaining_session_nums])
        if request.method == "GET" and path.endswith("/session"):
            self.timeout_of_last_progress_check = request.extensions.get("timeout")
            if self.progress_checks_that_cannot_connect > 0:
                self.progress_checks_that_cannot_connect -= 1
                raise httpx.ConnectError("The server did not answer", request=request)
            return httpx.Response(200, json={"stage": "homework", "remaining_time": 600})
        return httpx.Response(404, json={"detail": "Not Found"})

    def _answer_live_upload(self, request: httpx.Request) -> httpx.Response:
        response = self._decide_live_upload(request)
        if self.after_each_upload is not None:
            self.after_each_upload(len(self.uploads))
        return response

    def _decide_live_upload(self, request: httpx.Request) -> httpx.Response:
        student_name = request.url.path.split("/")[3]
        sent_feedback_id = int(request.url.params["feedback_id"])
        self.uploads.append({"student_name": student_name, "feedback_id": sent_feedback_id})
        status, body = self.upload_answers.pop(0)
        if status != "accepted":
            if isinstance(body, str):
                return httpx.Response(status, text=body)
            return httpx.Response(status, json=body)

        # Like the backend: the session running now, and its own numbering for id -1
        session_num = min(self.remaining_session_nums)
        stored_ids = self.stored_ids_by_session.setdefault(session_num, [])
        stored_id = sent_feedback_id
        if sent_feedback_id < 0:
            stored_id = (stored_ids[-1] if stored_ids else 0) + 1
        stored_ids.append(stored_id)
        return httpx.Response(
            200,
            json={
                "id": stored_id,
                "personal_analytics_data": {"id": stored_id},
                "classifier_data": {"id": stored_id, "screenshot": "x.jpg", "prediction": "focused"},
                "session_info": {"student_name": student_name, "session_seqnum": session_num},
                "output": "focused",
                "created_at": "2026-11-19T10:00:00",
            },
        )


# Taken before any test replaces it
REAL_ASYNC_CLIENT = httpx.AsyncClient


def route_laptop_http_to(fake_backend: FakeBackend, monkeypatch) -> None:
    """Send every httpx request the laptop code makes to the fake backend."""
    transport = httpx.MockTransport(fake_backend.handle)

    def async_client_on_fake_backend(*args, **kwargs):
        return REAL_ASYNC_CLIENT(*args, transport=transport, **kwargs)

    monkeypatch.setattr(services.httpx, "AsyncClient", async_client_on_fake_backend)


def make_login(username="p768", session_num=None, token="valid-token") -> IamSession:
    return IamSession(
        token=token,
        user=User(username=username, password=None, role="student"),
        ip_address="localhost",
        session_num=session_num,
    )


def make_laptop_app(tmp_path, monkeypatch, fake_backend: FakeBackend, login: IamSession):
    """The real collector, services and local backup, wired like main.py does it."""
    monkeypatch.setenv("BACKEND_HOST", "backend.test")
    monkeypatch.setenv("BACKEND_PORT", "8000")
    monkeypatch.setenv("PATH_PREFIX", "")
    monkeypatch.setenv("ENV", "TEST")
    monkeypatch.setenv("SQLITE_DB_PATH", str(tmp_path / "feedback.db"))
    route_laptop_http_to(fake_backend, monkeypatch)

    session_service = services.SessionService()
    iam_service = services.IamService()
    # Set the login directly, so the login-time lookup cannot change it behind the test
    session_service.iam_session = login
    iam_service.set_iam_session(login)
    repository = FeedbackRepository()

    timing_service = Mock()
    timing_service.wait = AsyncMock(return_value=None)

    collector = FeedbackCollector(session_service, iam_service, repository, timing_service)

    screenshots_taken = []

    async def take_sample_with_a_real_screenshot_file() -> Feedback:
        screenshot_path = tmp_path / f"screenshot-{len(screenshots_taken) + 1}.png"
        screenshot_path.write_bytes(b"not really a png")
        screenshots_taken.append(str(screenshot_path))
        return Feedback(
            seqnum=0,
            personal_analytics_data=PaFeedback(
                isFocused=1,
                numMouseClicks=len(screenshots_taken),
                mouseMoveDistance=0,
                mouseScrollDistance=0,
                keyboardStrokes=0,
            ),
            screenshot=str(screenshot_path),
        )

    collector._collect_feedback_data = take_sample_with_a_real_screenshot_file
    return collector, repository, screenshots_taken


def endpoint_of(app, method: str, path: str):
    """The function behind one route of the laptop's FastAPI app, to call it directly."""
    for route in app.routes:
        if getattr(route, "path", None) == path and method in route.methods:
            return route.endpoint
    raise LookupError(f"No route {method} {path}")
