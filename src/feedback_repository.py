import os

import logging

from datetime import datetime

import aiosqlite

from feedback import Feedback
from session import IamSession


class FeedbackRepository:
    def __init__(self):
        self.db_path = os.getenv("SQLITE_DB_PATH", None)
        if self.db_path is None:
            raise ValueError(
                "[ FeedbackRepository ] The database path was not set in the environment variables"
            )

        self.table_was_created = False

    async def create_table_if_not_exists(self):
        """        
        Reflects the cloud's session_execution__personal_analytics table (same activity columns and primary key)
        but also adds the local screenshot path and the capture time
        """
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                    CREATE TABLE IF NOT EXISTS personal_analytics (
                        id INTEGER NOT NULL,
                        session_seqnum INTEGER NOT NULL,
                        student_name TEXT NOT NULL,
                        num_mouse_clicks INTEGER,
                        mouse_move_distance REAL,
                        mouse_scroll_distance REAL,
                        num_keyboard_strokes INTEGER,
                        is_focused INTEGER,
                        screenshot TEXT,
                        created_at TEXT,
                        PRIMARY KEY (id, session_seqnum, student_name)
                    );
                """
            )
            # A separate table, not a new column: older builds insert into personal_analytics
            # with exactly 10 values and would fail on an 11th column
            await db.execute(
                """
                    CREATE TABLE IF NOT EXISTS highest_feedback_id_per_session (
                        student_name TEXT NOT NULL,
                        session_seqnum INTEGER NOT NULL,
                        highest_feedback_id INTEGER NOT NULL,
                        PRIMARY KEY (student_name, session_seqnum)
                    );
                """
            )
            await db.commit()
            if not self.table_was_created:
                logging.info(
                    "[ FeedbackRepository.create_table_if_not_exists ] personal_analytics table was created"
                )
                self.table_was_created = True

    async def insert_new(
        self, feedback: Feedback, session: IamSession, highest_id_in_cloud: int = 0
    ) -> int:
        """
        Save one set of feedback locally, give it a per-session id and return it.

        The id is "largest id this session already used + 1", counting both the rows saved
        here and highest_id_in_cloud, the highest id the cloud holds for the session (the
        collector asks for it when collection starts). The cloud can be ahead of the local
        rows: it numbers the samples itself whenever the laptop uploads without an id.
        Counting both is what stops a second sample being sent with an id the cloud already
        gave to another one, which the cloud has to refuse.
        """
        if not self.table_was_created:
            await self.create_table_if_not_exists()

        if session.session_num is None:
            raise RuntimeError(
                "[ FeedbackRepository.insert_new ] Session num was not yet set"
            )

        personal_analytics = feedback.personal_analytics_data

        async with aiosqlite.connect(self.db_path) as db:
            # Lock the database while the id is chosen, so two writers cannot pick the same id
            await db.execute("BEGIN IMMEDIATE")
            next_id = await self._next_feedback_id(
                db, session.user.username, session.session_num, highest_id_in_cloud
            )
            # Record the id as used before saving the feedback, so it is never handed
            # out again even if the save below fails
            await self._record_used_feedback_id(
                db, session.user.username, session.session_num, next_id
            )
            await db.commit()
            feedback.seqnum = next_id
            await db.execute(
                """
                INSERT INTO personal_analytics VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    next_id,
                    session.session_num,
                    session.user.username,
                    personal_analytics.numMouseClicks,
                    personal_analytics.mouseMoveDistance,
                    personal_analytics.mouseScrollDistance,
                    personal_analytics.keyboardStrokes,
                    personal_analytics.isFocused,
                    feedback.screenshot,
                    datetime.now().isoformat(),
                ),
            )
            await db.commit()

        return next_id

    async def _next_feedback_id(
        self,
        db: aiosqlite.Connection,
        student_name: str,
        session_seqnum: int,
        highest_id_in_cloud: int = 0,
    ) -> int:
        """
        Return the next per-session feedback id. Getting the ID from the table
        (instead of memory counter) ensures itll stay correct even if the collector
        restarts mid-session.
        """
        cursor = await db.execute(
            """
                SELECT MAX(id) FROM personal_analytics
                WHERE student_name = ? AND session_seqnum = ?
            """,
            (student_name, session_seqnum),
        )
        (max_saved_id,) = await cursor.fetchone()

        cursor = await db.execute(
            """
                SELECT highest_feedback_id FROM highest_feedback_id_per_session
                WHERE student_name = ? AND session_seqnum = ?
            """,
            (student_name, session_seqnum),
        )
        row = await cursor.fetchone()
        highest_used_id = row[0] if row is not None else 0

        return max(max_saved_id or 0, highest_used_id, highest_id_in_cloud) + 1

    async def record_used_feedback_id(
        self, student_name: str, session_seqnum: int, feedback_id: int
    ) -> None:
        """Remember an id the backend stored a feedback under, so it is never handed out again"""
        if not self.table_was_created:
            await self.create_table_if_not_exists()

        async with aiosqlite.connect(self.db_path) as db:
            await self._record_used_feedback_id(db, student_name, session_seqnum, feedback_id)
            await db.commit()

    async def _record_used_feedback_id(
        self,
        db: aiosqlite.Connection,
        student_name: str,
        session_seqnum: int,
        feedback_id: int,
    ) -> None:
        """Remember that this id was used in the session. A lower id never lowers the record."""
        await db.execute(
            """
                INSERT INTO highest_feedback_id_per_session
                    (student_name, session_seqnum, highest_feedback_id)
                VALUES (?, ?, ?)
                ON CONFLICT (student_name, session_seqnum) DO UPDATE SET
                    highest_feedback_id = MAX(highest_feedback_id, excluded.highest_feedback_id)
            """,
            (student_name, session_seqnum, feedback_id),
        )

    async def delete_feedback(
        self, student_name: str, session_seqnum: int, feedback_id: int
    ) -> None:
        """Delete one locally-saved feedback. Its id stays recorded as used."""
        if not self.table_was_created:
            await self.create_table_if_not_exists()

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                    DELETE FROM personal_analytics
                    WHERE id = ? AND session_seqnum = ? AND student_name = ?
                """,
                (feedback_id, session_seqnum, student_name),
            )
            await db.commit()

    async def get_all(self) -> list[dict]:
        if not self.table_was_created:
            await self.create_table_if_not_exists()

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            response = await db.execute(
                """
                    SELECT
                        id,
                        session_seqnum,
                        student_name,
                        num_mouse_clicks,
                        mouse_move_distance,
                        mouse_scroll_distance,
                        num_keyboard_strokes,
                        is_focused,
                        screenshot,
                        created_at
                    FROM personal_analytics
                """
            )
            rows = await response.fetchall()

        return [dict(row) for row in rows]

    async def get_local_session_seqnums(self, student_name: str) -> list[int]:
        """Return the session numbers a student has any locally-saved feedback for"""
        if not self.table_was_created:
            await self.create_table_if_not_exists()

        async with aiosqlite.connect(self.db_path) as db:
            cursor = await db.execute(
                """
                    SELECT DISTINCT session_seqnum FROM personal_analytics
                    WHERE student_name = ?
                    ORDER BY session_seqnum
                """,
                (student_name,),
            )
            rows = await cursor.fetchall()
        return [row[0] for row in rows]

    async def get_feedbacks_for_session(
        self, student_name: str, session_seqnum: int
    ) -> list[dict]:
        """
        Return all locally-saved feedback rows for one session, with the oldest id first.
        This is used to re-send the ones the cloud might be missing
        """
        if not self.table_was_created:
            await self.create_table_if_not_exists()

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                    SELECT
                        id,
                        session_seqnum,
                        student_name,
                        num_mouse_clicks,
                        mouse_move_distance,
                        mouse_scroll_distance,
                        num_keyboard_strokes,
                        is_focused,
                        screenshot,
                        created_at
                    FROM personal_analytics
                    WHERE student_name = ? AND session_seqnum = ?
                    ORDER BY id
                """,
                (student_name, session_seqnum),
            )
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]
