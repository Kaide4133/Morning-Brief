"""Dated TW cash/TX position comparison. Capture once; render without network access."""
from __future__ import annotations

import argparse
from html import unescape
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path

START = '2026-12-18'  # last legacy issue; never retrofit post-close data
TWSE = 'https://www.twse.com.tw/'
TAI = 'https://www.taifex.com.tw/cht/3/'
API = 'https://openapi.taifex.com.tw/v1/'
CBC = 'https://www.cbc.gov.tw/tw/lp-645-1.html'
MULTIPLIER = 200  # TAIFEX TX; not MTX/TMF
UNIT = 100_000_000


def get(url):
    raw = subprocess.check_output(['curl', '-fsSL', '--max-time', '15', '--retry', '1',
                                   '--proto', '=https', url], timeout=35)
    return raw.decode('utf-8-sig')


class Rows(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.rows, self.row, self.cell = [], [], None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == 'tr':
            self.row = []
        if tag in ('td', 'th'):
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.cell is not None:
            self.row.append(''.join(''.join(self.cell).split()))
            self.cell = None
        if tag == 'tr' and self.row:
            self.rows.append(self.row)
            self.row = []


def num(s):
    return int(str(s).replace(',', ''))


def calendar(day, issue_day=None):
    sessions = set()
    end = issue_day - timedelta(days=1) if issue_day else day
    if not day <= end <= day + timedelta(days=31):
        raise ValueError('Invalid publication interval')
    for month in (end, end.replace(day=1) - timedelta(days=1)):
        url = TWSE + f'exchangeReport/FMTQIK?response=json&date={month:%Y%m}01'
        body = json.loads(get(url))
        if 'data' not in body and not ('沒有符合條件' in body.get('stat', '') and month.replace(day=1) > day):
            raise ValueError('TWSE calendar unavailable')
        for row in body.get('data', []):
            y, m, d = map(int, row[0].split('/'))
            dt = date(y+1911, m, d)
            if dt <= end and dt.replace(day=1) == month.replace(day=1):
                sessions.add(dt.isoformat())
        if len(sessions) >= 2:
            break
    if len(sessions) < 2 or max(sessions) != day.isoformat():
        raise ValueError('TWSE trading dates not verified')
    return sorted(sessions)[-2:]


def cash(day):
    url = TWSE + f'rwd/zh/fund/BFI82U?response=json&dayDate={day:%Y%m%d}&type=day'
    body = json.loads(get(url))
    if body['date'] != day.strftime('%Y%m%d'):
        raise ValueError('TWSE cash date mismatch')
    row, = [r for r in body['data'] if r[0] == '外資及陸資(不含外資自營商)']
    if num(row[1])-num(row[2]) != num(row[3]):
        raise ValueError('TWSE cash mismatch')
    return num(row[3])


def position(long, short, net):
    if min(long, short) < 0 or long-short != net:
        raise ValueError('Invalid TX open interest')
    return dict(long=long, short=short, net=net)


def report_oi(day):
    html = get(TAI + 'futContractsDate')
    text = re.sub(r'\s+', '', unescape(re.sub('<[^>]+>', '', html)))
    if f'日期{day:%Y/%m/%d}' not in text:
        return None
    tx = False
    for row in Rows(html).rows:
        if '臺股期貨' in row and '自營商' in row:
            tx = True
        elif tx and '自營商' in row:
            break
        elif tx and len(row) >= 13 and row[-13].startswith('外資'):
            return position(*(num(row[i]) for i in (-6, -4, -2)))
    return None


def settlement(day):
    html = get(TAI + f'futDailyMarketReport?queryType=2&marketCode=0&commodity_id=TX&queryDate={day:%Y%%2F%m%%2F%d}')
    text = re.sub(r'\s+', '', unescape(re.sub('<[^>]+>', '', html)))
    if not re.search(f'{day:%Y/%m/%d}08:45.13:45一般交易時段行情表', text):
        return None
    table = Rows(html).rows
    header, = [r for r in table if '結算價' in r and '契約' in r]
    rows = [r for r in table if len(r) == len(header) and r[0] == 'TX' and re.fullmatch(r'[0-9]{6}', r[1])]
    if not rows:
        return None
    front = min(rows, key=lambda r: r[1])
    return {'date': day.isoformat(), 'month': front[1], 'price': num(front[header.index('結算價')])}


def fx_rates():
    return {r[0].replace('/', '-'): r[1] for r in Rows(get(CBC)).rows
            if len(r) == 2 and re.fullmatch(r'[0-9]{4}/[0-9]{2}/[0-9]{2}', r[0])}


def optional(fn, *args):
    try:
        return fn(*args)
    except (subprocess.SubprocessError, OSError, KeyError, IndexError, ValueError, TypeError) as exc:
        print(f'{fn.__name__}: {exc}', file=sys.stderr)
        return None


def oi_feed():
    return json.loads(get(API + 'MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate'))


def collect(day, folder, market=None, issue_day=None):
    with ThreadPoolExecutor(5) as pool:
        jobs = [pool.submit(optional, fn, *args) for fn, args in
                [(cash, (day,)), (settlement, (day,)), (fx_rates, ()), (oi_feed, ()), (report_oi, (day,))]]
        dates = calendar(day, issue_day)
        amount, settle, rates, feed, daily = [j.result() for j in jobs]
    positions, sources = {}, {}
    for r in feed or []:
        for dt in dates:
            if (r.get('Date') == dt.replace('-', '') and r.get('ContractCode') == '臺股期貨'
                    and r.get('Item', '').startswith('外資')):
                positions[dt] = position(*(num(r['OpenInterest('+k+')']) for k in ('Long', 'Short', 'Net')))
                sources[dt] = 'TAIFEX OpenAPI'
    before, now = dates
    if daily:
        if now in positions and positions[now] != daily:
            raise ValueError('TAIFEX OI sources disagree')
        positions[now], sources[now] = daily, 'TAIFEX futContractsDate'
    archive = folder / (day.strftime('%Y%m%d') + '.json')
    if before not in positions and archive.exists():
        old = json.loads(archive.read_text(encoding='utf-8'))
        if old.get('date') == now:
            oi = old.get('market', {}).get('foreign_oi') or {}
            if oi.get('data_as_of') == before and all(type(oi.get(k)) is int for k in ('long','short','net')):
                positions[before] = position(oi['long'], oi['short'], oi['net'])
                sources[before] = archive.name + ':market.foreign_oi'
    if market:
        oi, spot = market.get('foreign_oi') or {}, market.get('foreign_cash') or {}
        if now not in positions and oi.get('data_as_of') == now and all(type(oi.get(k)) is int for k in ('long','short','net')):
            positions[now] = position(oi['long'], oi['short'], oi['net'])
            sources[now] = 'market.foreign_oi'
        if amount is None and spot.get('data_as_of') == now and spot.get('net_twd') is not None:
            amount = int(spot['net_twd'])
    return dict(sessions=dates, cash_twd=amount, oi=positions, oi_sources=sources,
                settlement=settle, usd_twd={d: rates[d] for d in dates if rates and d in rates},
                captured_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))


def describe(p, anchor, market):
    before, now = p['sessions']
    if now != anchor or date.fromisoformat(before) >= date.fromisoformat(now):
        raise ValueError('Foreign flow does not match the previous TWSE session')
    amount = p['cash_twd']
    oi = p['oi']
    for dt, r in oi.items():
        if dt not in (before, now) or any(type(r[k]) is not int for k in ('long','short','net')):
            raise ValueError('TX position dates or types invalid')
        position(**r)
    if amount is not None and type(amount) is not int:
        raise ValueError('Cash must be whole TWD')
    for key in ('foreign_oi', 'foreign_cash'):
        row = market.get(key) or {}
        if row.get('data_as_of') not in (None, 'unavailable', now):
            raise ValueError(f'{key} date conflict')
        if key == 'foreign_oi' and now in oi and any(row.get(k) not in (None, v) for k,v in oi[now].items()):
            raise ValueError('TX OI conflict')
        if key == 'foreign_cash' and amount is not None:
            if row.get('net_twd') not in (None, amount) or (row.get('net') is not None and
                    abs(Decimal(str(row['net']))*UNIT - amount) > 500000):
                raise ValueError('TWSE cash conflict')
    if amount is None or before not in oi or now not in oi:
        return '期現貨資料未齊，暫不判定外資方向。'
    old, net = oi[before]['net'], oi[now]['net']
    diff = net - old
    side = '買超' if amount > 0 else '賣超' if amount < 0 else '買賣相抵'
    money = f'{abs(amount)/UNIT:,.2f} 億' if amount else ''
    if abs(amount) < 500000 and amount:
        money = '不到 0.01 億'
    label = '淨空' if net < 0 else '淨多' if net > 0 else '多空平衡'
    if not diff:
        move = '持平'
    elif net == 0:
        move = '淨部位歸零'
    elif net*old <= 0:
        move = f'轉為{label}'
    else:
        move = label + ('增加' if abs(net)>abs(old) else '減少') + f' {abs(diff):,} 口'
    s = f"{now[5:].replace('-', '/')} 上市外資{side}{money}，臺指期{move}"
    quote = p['settlement']
    if quote and diff:
        if quote['date'] != now or type(quote['price']) is not int or quote['price'] <= 0 or not re.fullmatch(r'\d{4}(0[1-9]|1[0-2])', quote['month']) or quote['month'] < now[:7].replace('-', ''):
            raise ValueError('Invalid TX settlement')
        value = abs(diff)*quote['price']*MULTIPLIER
        s += f'（按近月結算價估約 {value/UNIT:,.2f} 億'
        if amount*diff < 0 and abs(amount) >= 1000000:
            s += f'，約為現貨{side}的 {value*100/abs(amount):,.1f}%'
        s += '）'
    session = date.fromisoformat(now)
    if 15 <= session.day <= 21 and session.weekday() == 2:
        view = '月結算可能影響未平倉變化，暫不判定方向'
    elif amount > 0 and diff < 0 and net < 0:
        view = '期現反向，可能有避險需求，尚不能確認轉多'
    elif amount > 0 and diff > 0 and old < 0 and net <= 0:
        view = '現貨買超、淨空減少，偏多訊號增強，仍看價格能否守穩'
    elif amount*diff < 0:
        view = '期現反向，方向未明'
    elif amount*diff > 0:
        view = '期現同向偏多' if diff > 0 else '期現同向偏防禦'
    else:
        view = '期現未形成同向訊號'
    fx = p['usd_twd']
    if now in fx and before in fx:
        a, b = [Decimal(str(fx[d])) for d in (before, now)]
        if not all(v.is_finite() and v>0 for v in (a,b)):
            raise ValueError('Invalid CBC exchange rate')
        view += '。新台幣當日' + ('升值' if b<a else '貶值' if b>a else '持平') + f'，收 {b:.3f} 元兌 1 美元'
    return s+'。'+view+'。'


def required(issue):
    return issue['date'] > START and not (issue.get('is_holiday') or '休市' in str(issue.get('session_label', '')))


def reader(issue):
    if not required(issue):
        return ''
    flow = issue['capital_flow']
    if not flow.get('foreign_flow') or not flow.get('reader'):
        raise ValueError('Run tools/foreign_flow.py --issue data/issues/YYYYMMDD.json before building')
    return describe(flow['foreign_flow'], previous(issue), issue['market'])


def previous(issue):
    ark = issue['ark']
    anchor = ark['previous_trading_date']
    if ark.get('comparison_is_provisional') is not False or date.fromisoformat(anchor) >= date.fromisoformat(issue['date']):
        raise ValueError('Verify previous TWSE trading date first')
    return anchor


def prepare(path):
    raw = path.read_bytes()
    issue = json.loads(raw)
    if not required(issue):
        return
    packet = collect(date.fromisoformat(previous(issue)), path.parent, issue['market'], date.fromisoformat(issue['date']))
    issue['capital_flow']['foreign_flow'] = packet
    print(reader(issue))
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write((json.dumps(issue, ensure_ascii=False, indent=2, allow_nan=False)+'\n').encode())
    temp = Path(tmp.name)
    try:
        if path.read_bytes() != raw:
            raise ValueError('Issue changed during capture')
        temp.chmod(path.stat().st_mode & 0o777)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--issue', type=Path)
    mode.add_argument('--as-of', type=date.fromisoformat)
    args = parser.parse_args()
    if args.issue:
        prepare(args.issue)
    else:
        result = collect(args.as_of, Path(__file__).resolve().parents[1]/'data/issues')
        print(json.dumps(result, ensure_ascii=False))
        print(describe(result, args.as_of.isoformat(), {}), file=sys.stderr)
