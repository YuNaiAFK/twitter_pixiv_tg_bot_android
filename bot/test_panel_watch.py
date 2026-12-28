import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import panel_watch as panel


class PanelWatchTests(unittest.TestCase):
    def check(self, probes, paused=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data").mkdir()
            if paused:
                (root / "data/panel.paused").touch()
            with patch.object(panel, "ROOT", root), patch.object(panel, "ready", side_effect=probes), \
                    patch.object(panel.subprocess, "run") as run, \
                    patch.object(panel.time, "sleep", side_effect=[None, None, StopIteration]), \
                    self.assertRaises(StopIteration):
                panel.watch(8090)
            return run

    def test_transient(self):
        self.check([False, True, False]).assert_not_called()

    def test_recovery(self):
        run = self.check([False, False, True, True, True])
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][-2:], ["recover", ""])

    def test_paused(self):
        self.check([], paused=True).assert_not_called()
