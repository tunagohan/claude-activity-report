import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import report  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


class AggregateTest(unittest.TestCase):
    def test_fixture(self):
        start = datetime(2026, 11, 30).astimezone()
        end = datetime(2026, 12, 3).astimezone()
        recs = list(report.iter_records(FIXTURES, datetime(2000, 1, 1).astimezone()))
        s = report.aggregate(recs, start, end)
        t = s["totals"]
        self.assertEqual(t["sessions"], 1)
        self.assertEqual(t["human"], 3)  # tool_result・system-reminder・サブエージェントへの依頼は除く
        self.assertEqual(t["assistant"], 2)  # 同じ message.id の 2 行は 1 件、サブエージェントは除く
        self.assertEqual(t["tools"], 4)  # サブエージェントのツールは含む
        self.assertEqual(t["input_tokens"], 18)  # 10（重複行は 1 回）+ 1 + サブエージェント 7
        self.assertEqual(t["cache_read_input_tokens"], 1000)
        self.assertEqual(s["bash_alt"]["Edit"], ["sed -i '' s/a/b/ x.txt"])
        self.assertEqual(sorted(s["bash_alt"]), ["Edit", "Read", "Write"])  # `| grep` は数えない
        self.assertEqual(s["streaks"]["Bash"], {"runs": 1, "max": 3})
        self.assertEqual(len(s["errors"]), 1)
        self.assertEqual(s["repeated"], [("テストを書いてほしい", 2)])
        self.assertEqual(s["long_sessions"][0]["msgs"], 5)
        self.assertEqual(s["long_sessions"][0]["active"].total_seconds(), 9)  # 30 分以上の間隔は数えない
        self.assertIn("<svg", report.render(s))

    def test_mask(self):
        self.assertEqual(report.mask(f"cat {report.HOME}/x TOKEN=abc"), "cat ~/x TOKEN=***")

    def test_mask_home_and_aws_key(self):
        self.assertEqual(report.mask("ls /home/someone/x AKIAABCDEFGHIJKLMNOP"), "ls ~/x ***")

    def test_mask_authorization(self):
        self.assertEqual(report.mask("Authorization: Bearer abc.def"), "Authorization: Bearer ***")
        self.assertEqual(report.mask("authorization: basic dXNlcjpwYXNz"), "authorization: basic ***")

    def test_keywords_drop_tokens(self):
        text = "テスト sk-ant-api03-abc ghp_abcdef gho_abcdef AKIAABCDEFGHIJKLMNOP xoxb-123-abc " + "a" * 40
        self.assertEqual(report.keywords(text), ["テスト"])


if __name__ == "__main__":
    unittest.main()
