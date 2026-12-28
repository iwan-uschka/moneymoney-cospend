"""The test base class itself: a failing setUp must not leak its temp dir."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from unittest import mock

import support


class TempEnvCleanupTest(unittest.TestCase):
    # breaks-if: TempEnv removes its temp dir in tearDown again (unittest skips tearDown when setUp raises)
    def test_temp_dir_is_removed_when_setup_fails_partway(self):
        class Broken(support.TempEnv):
            def test_nothing(self):  # never reached, setUp fails first
                pass

        made = []
        real = tempfile.TemporaryDirectory

        def tracking(*args, **kwargs):
            made.append(real(*args, **kwargs))
            return made[-1]

        with mock.patch.object(support.tempfile, "TemporaryDirectory", tracking), \
                mock.patch.object(support, "FakeSecurity", side_effect=RuntimeError("boom")):
            result = unittest.TextTestRunner(stream=io.StringIO()).run(
                unittest.defaultTestLoader.loadTestsFromTestCase(Broken))
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(len(made), 1)
        self.assertFalse(os.path.exists(made[0].name))
