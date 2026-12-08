from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from dial_fixture import DialConflict, LinkUnavailable, LostReply, open_dial


class TestDialFixture(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="river-dial-test-")
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "encoder.sqlite3"
        with open_dial(self.database) as dial:
            dial.initialize()
            self.first = dial.capture(10)
            self.second = dial.capture(-10)

    def test_pause_receipt_and_capture_boundary_survive_reopen(self):
        with open_dial(self.database) as dial:
            self.assertEqual(dial.event(2), self.second)
            dial.set_online(False)
            with self.assertRaises(LinkUnavailable):
                dial.command("pause-request", "pause")
            dial.set_online(True)
            self.assertIsNone(dial.receipt("pause-request"))
            dial.drop_next_reply()
            with self.assertRaises(LostReply):
                dial.command("pause-request", "pause")

        with open_dial(self.database) as dial:
            dial.initialize()
            saved = dial.receipt("pause-request")
            self.assertEqual(saved, {"operation": "pause-request", "kind": "pause",
                                     "through": 2, "paused": True})
            with self.assertRaises(DialConflict):
                dial.capture(10)
            self.assertEqual(dial.event(1), self.first)
            dial.drop_next_reply()
            with self.assertRaises(LostReply):
                dial.command("resume-request", "resume")

        with open_dial(self.database) as dial:
            self.assertEqual(dial.capture(10)["seq"], 3)
            self.assertEqual(dial.receipt("resume-request"), {
                "operation": "resume-request", "kind": "resume", "through": 2, "paused": False,
            })
            self.assertEqual(dial.command("pause-request", "pause"), saved)
            self.assertEqual(dial.observe(), {"through": 3, "paused": False})
            with self.assertRaises(DialConflict):
                dial.command("pause-request", "resume")

    def test_marker_keeps_its_position_while_turns_continue_offline(self):
        with open_dial(self.database) as dial:
            self.assertEqual(dial.event(2), self.second)
            dial.drop_next_reply()
            with self.assertRaises(LostReply):
                dial.command("marker-request", "mark")
            dial.set_online(False)
            third = dial.capture(10)
            self.assertEqual(third, {"dial": "dial-1", "event": "turn-3", "seq": 3, "delta": 10})
            with self.assertRaises(LinkUnavailable):
                dial.receipt("marker-request")

        with open_dial(self.database) as dial:
            dial.set_online(True)
            self.assertEqual(dial.event(3), third)
            self.assertEqual(dial.event(1), self.first)
            self.assertEqual(dial.receipt("marker-request"), {
                "operation": "marker-request", "kind": "mark", "through": 2, "paused": False,
            })
            self.assertEqual(dial.command("marker-request", "mark")["through"], 2)
            self.assertEqual(dial.observe(), {"through": 3, "paused": False})
