"""The sent-state file: persistence, atomic writes, damage handling."""

from __future__ import annotations

import json
import os
import stat
import unittest
from unittest import mock

import support
from moneymoney_cospend.errors import StateError
from moneymoney_cospend.state import SentState


class SentStateTest(support.TempEnv):
    def test_new_state_is_empty_and_writes_nothing_until_marked(self):
        state = SentState()
        self.assertFalse(state.is_sent("p", "1"))
        self.assertFalse(self.state_path.exists())

    def test_marked_ids_survive_reload_per_project(self):
        SentState().mark_sent("p1", "1", 101)
        reloaded = SentState()
        self.assertTrue(reloaded.is_sent("p1", "1"))
        self.assertFalse(reloaded.is_sent("p2", "1"))
        self.assertEqual(json.loads(self.state_path.read_text())["projects"]["p1"]["1"]["billId"], 101)
        self.assertEqual(stat.S_IMODE(self.state_path.stat().st_mode), 0o600)

    def test_marking_twice_is_harmless(self):
        state = SentState()
        state.mark_sent("p", "1", 101)
        state.mark_sent("p", "1", 101)
        self.assertEqual(SentState().sent_count("p"), 1)

    # breaks-if: _write writes in place instead of temp file + os.replace
    def test_failed_write_keeps_previous_file_and_leaves_no_temp(self):
        state = SentState()
        state.mark_sent("p", "1", 101)
        before = self.state_path.read_bytes()
        with mock.patch("moneymoney_cospend.state.os.replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaisesRegex(StateError, "Bill 102 was created.*No space left"):
                state.mark_sent("p", "2", 102)
        self.assertEqual(self.state_path.read_bytes(), before)
        self.assertEqual(sorted(os.listdir(self.state_path.parent)), ["sent.json"])
        # breaks-if: the in-memory entry is kept after a failed write
        self.assertFalse(state.is_sent("p", "2"))

    # breaks-if: a failed write deletes an entry that was recorded before the re-mark
    def test_failed_re_mark_keeps_the_earlier_entry(self):
        state = SentState()
        state.mark_sent("p", "1", 101)
        with mock.patch("moneymoney_cospend.state.os.replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(StateError):
                state.mark_sent("p", "1", 102)
        self.assertTrue(state.is_sent("p", "1"))
        self.assertEqual(state._data["projects"]["p"]["1"]["billId"], 101)

    # breaks-if: a failed first mark for a new project leaves an empty project entry behind
    def test_failed_first_mark_leaves_no_empty_project(self):
        state = SentState()
        with mock.patch("moneymoney_cospend.state.os.replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(StateError):
                state.mark_sent("new", "1", 101)
        self.assertNotIn("new", state._data["projects"])
        self.assertFalse(state.is_sent("new", "1"))
        self.assertEqual(os.listdir(self.state_path.parent), [])  # no half-written state file, no temp file

    # breaks-if: a failure before the temp file exists (mkstemp) escapes unwrapped or is not rolled back in memory
    def test_failed_temp_file_creation_is_a_state_error(self):
        state = SentState()
        with mock.patch("moneymoney_cospend.state.tempfile.mkstemp", side_effect=OSError(13, "Permission denied")):
            with self.assertRaisesRegex(StateError, "Bill 7 was created.*Permission denied"):
                state.mark_sent("p", "1", 7)
        self.assertFalse(state.is_sent("p", "1"))

    # breaks-if: a damaged state file (also one with undecodable bytes) is silently replaced by an empty one or crashes
    def test_damaged_file_is_an_error_not_a_reset(self):
        self.state_path.parent.mkdir(parents=True)
        for content in (b"{not json", b"[]", b'{"projects": []}', b"\xff\xfe\x00",
                        b'{"projects": {"p": []}}', b'{"projects": {"p": null}}'):
            self.state_path.write_bytes(content)
            with self.assertRaisesRegex(StateError, "is damaged"):
                SentState()
            self.assertEqual(self.state_path.read_bytes(), content)

    # breaks-if: unreadable state (e.g. a directory) crashes with a traceback
    def test_unreadable_state_path(self):
        self.state_path.mkdir(parents=True)
        with self.assertRaisesRegex(StateError, "Cannot read state file"):
            SentState()


if __name__ == "__main__":
    unittest.main()
