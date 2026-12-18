import json
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import build_brief
import foreign_flow as flow


class ForeignFlowTests(unittest.TestCase):
    def setUp(self):
        self.day = '2026-12-18'
        self.prev = '2026-12-17'
        self.p: dict = dict(sessions=[self.prev, self.day], cash_twd=20770858207,
                      oi={self.prev: flow.position(4781, 106716, -101935),
                          self.day: flow.position(3820, 108451, -104631)},
                      settlement=dict(date=self.day, month='202701', price=38729),
                      usd_twd={self.prev: '33.120', self.day: '33.105'})

    def text(self):
        return flow.describe(self.p, self.day, {})

    def test_1218_delta_not_balance_or_trading_volume(self):
        s = self.text()
        for x in ('買超207.71', '淨空增加 2,696', '208.83', '100.5%', '避險', '尚不能確認轉多', '升值'):
            self.assertIn(x, s)
        for x in ('2,883', '104,631', '淨曝險', '觸底', '止貶'):
            self.assertNotIn(x, s)

    def test_other_directions(self):
        self.p['cash_twd'] *= -1
        self.assertIn('同向偏防禦', self.text())
        self.p['oi'][self.day] = flow.position(6000, 106000, -100000)
        self.assertIn('方向未明', self.text())
        self.p['cash_twd'] *= -1
        self.assertIn('淨空減少', self.text())
        self.assertIn('偏多訊號增強', self.text())
        self.assertNotIn('%', self.text())
        self.p['oi'][self.day] = flow.position(12000, 0, 12000)
        self.assertIn('轉為淨多', self.text())
        self.assertNotIn('淨空減少', self.text())

    def test_unknown_is_not_zero(self):
        self.p['usd_twd'] = {}
        self.p['settlement'] = None
        self.assertNotIn('新台幣', self.text())
        self.assertNotIn('%', self.text())
        self.p['cash_twd'] = 0
        self.assertIn('相抵', self.text())
        self.p['cash_twd'] = None
        self.assertIn('未齊', self.text())
        self.p['cash_twd'] = 100000000
        del self.p['oi'][self.prev]
        self.assertIn('未齊', self.text())

    def test_conflicts(self):
        for m in [{'foreign_oi': {'net': -2883}}, {'foreign_cash': {'net_twd': 0}},
                  {'foreign_cash': {'data_as_of': self.prev}}]:
            with self.assertRaises(ValueError):
                flow.describe(self.p, self.day, m)
        with self.assertRaises(ValueError):
            flow.describe(self.p, self.prev, {})
        self.p['settlement']['date'] = self.prev
        with self.assertRaises(ValueError):
            self.text()
        self.p['oi'][self.day]['net'] = -2883
        with self.assertRaises(ValueError):
            self.text()

    def test_capture_columns_and_session(self):
        row = lambda cells: '<tr>' + ''.join(f'<td>{s}</td>' for s in cells) + '</tr>'
        page = ('2026/12/18&nbsp;08:45~13:45 一般交易時段行情表' +
                row(['契約','月份','結算價','未沖銷契約量']) + row(['TX','202702','38903','2250']) +
                row(['TX','202701','38729','123886']))
        with patch.object(flow, 'get', return_value=page):
            self.assertEqual(flow.settlement(date.fromisoformat(self.day)), self.p['settlement'])
            self.assertIsNone(flow.settlement(date.fromisoformat(self.prev)))
        page = ('日期 2026/12/18' + row(['臺股期貨','自營商']) + row(['外資','65593','511644569',
                '68476','534329137','-2883','-22684568','3820','29591926','108451','840064924',
                '-104631','-810472998']))
        with patch.object(flow, 'get', return_value=page):
            self.assertEqual(flow.report_oi(date.fromisoformat(self.day)), self.p['oi'][self.day])
            self.assertIsNone(flow.report_oi(date.fromisoformat(self.prev)))

    def test_stale_anchor(self):
        with patch.object(flow, 'get', return_value='{"data":[["115/12/16"],["115/12/17"],["115/12/18"]]}'):
            with self.assertRaises(ValueError):
                flow.calendar(date(2026, 12, 17), date(2026, 12, 21))

    def test_rollover(self):
        with patch.object(flow, 'get', side_effect=['{"data":[["115/12/01"]]}', '{"data":[["115/11/30"]]}']):
            self.assertEqual(flow.calendar(date(2026, 12, 1)), ['2026-11-30','2026-12-01'])

    def test_archive_unchanged_and_future_required(self):
        self.assertEqual(flow.reader({'date': self.day}), '')
        self.assertEqual(flow.reader({'date': '2026-12-25', 'session_label': '台股休市'}), '')
        with self.assertRaises(ValueError):
            flow.reader({'date': '2026-12-21', 'capital_flow': {}})
        self.assertEqual(flow.reader({'date': '2026-12-21', 'ark': {'previous_trading_date': self.day,
                          'comparison_is_provisional': False}, 'market': {},
                          'capital_flow': {'reader': {'flow': 'test'}, 'foreign_flow': self.p}}), self.text())

    def test_archived_real_renderer_offline(self):
        folder = Path(__file__).resolve().parents[1] / 'data/issues'
        if not all((folder / file).exists() for file in ('20261218.json', '20261217.json')):
            self.skipTest('December archive not present in this checkout')
        data = json.loads((folder/'20261218.json').read_bytes())
        ctx = build_brief.enrich_issue(data)
        self.assertNotIn('外資期現貨', build_brief.render_brief(ctx))
        older = json.loads((folder/'20261217.json').read_bytes())['market']['foreign_oi']
        ctx['capital_flow']['foreign_flow'] = dict(sessions=['2026-12-16',self.prev], cash_twd=-9622156445,
            oi={'2026-12-16': {k: older[k] for k in ('long','short','net')}, self.prev: self.p['oi'][self.prev]},
            settlement=dict(date=self.prev, month='202701', price=38537),
            usd_twd={'2026-12-16': '33.098', self.prev: '33.120'})
        with patch.object(flow, 'START', '2026-12-17'), patch.object(flow, 'get', side_effect=AssertionError):
            html = build_brief.render_brief(ctx)
            self.assertEqual(html.count('外資期現貨'), 1)
            self.assertIn('淨空增加 2,364', html)
            self.assertIn('當日貶值', html)
            build_brief.validate_reader_simplicity(data, html)
