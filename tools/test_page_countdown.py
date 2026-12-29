import json
import unittest
from pathlib import Path

import build_brief as builder


class PageCountdownTest(unittest.TestCase):
    def test_source_text_cannot_replace_reader_timer(self):
        path = Path(__file__).resolve().parents[1] / 'data/issues/20261229.json'
        ctx = builder.enrich_issue(json.loads(path.read_text()))
        for issue_date in (ctx['date_iso'], '2027-01-04'):
            with self.subTest(date=issue_date):
                html = builder.render_brief(dict(ctx, date_iso=issue_date))
                self.assertIn('id="holdingCountdown"', html)
                self.assertIn('頁面倒數 · 30 分鐘循環', html)
                self.assertNotIn('data-source-countdown="true"', html)
                self.assertNotIn('約59分鐘', html)


if __name__ == '__main__':
    unittest.main()
