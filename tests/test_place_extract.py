import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import place_extract


class PlaceBuildTests(unittest.TestCase):
    def setUp(self):
        self.lines = [
            "第一回 山门",
            "他走进青云山，山雾很重。",
            "守门人抬头看了他一眼。",
            "",
            "山下的镇子叫清河镇。",
            "清河镇里只有一条长街。",
            "第二回 夜行",
            "云山深处传来狼嚎。",
            "他握紧刀柄，继续往云山走。",
            "清河镇的灯火已经看不见了。",
        ]
        self.chunks = {
            1: {"no": 1, "headerStart": 1, "headerEnd": 5, "text": "青云山"},
            2: {"no": 2, "headerStart": 6, "headerEnd": 10, "text": "云山 清河镇"},
        }
        self.plan = {"source": "plan", "bounds": [[0, 5], [6, 10]]}
        self.raw = [
            {"name": "青云山", "aka": ["云山"], "one_line": "山门与山路。",
             "first_stage": 0, "stages": [0, 1]},
            {"name": "清河镇", "one_line": "山下小镇。", "first_stage": 0, "stages": [0, 1]},
        ]

    def test_events_come_from_original_windows_with_ref(self):
        places = place_extract.build_places(
            self.raw, "解说正文", ["第一幕", "第二幕"],
            lines=self.lines, plan=self.plan, chunks=self.chunks)
        self.assertEqual([p["name"] for p in places], ["青云山", "清河镇"])
        mountain = places[0]
        self.assertIn("云山", mountain["aka"])
        self.assertGreaterEqual(mountain["mentions"], 2)
        self.assertEqual([event["stage"] for event in mountain["stage_events"]], [0, 1])
        for event in mountain["stage_events"]:
            self.assertTrue(1 <= event["ref"][0] <= event["ref"][1] <= len(self.lines))
            self.assertIn(event["evidence"], "\n".join(self.lines))
        self.assertIn("山雾", mountain["stage_events"][0]["text"])
        self.assertIn("狼嚎", mountain["stage_events"][1]["text"])

    def test_without_plan_falls_back_and_omits_ref(self):
        places = place_extract.build_places(
            self.raw, "青云山和清河镇都在这里。", ["第一幕"],
            lines=self.lines, plan={"source": "header", "bounds": None}, chunks=self.chunks)
        for place in places:
            for event in place["stage_events"]:
                self.assertNotIn("ref", event)
                self.assertTrue(event["evidence"])


if __name__ == "__main__":
    unittest.main()
