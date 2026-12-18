#!/usr/bin/env python3
"""Build Kelvin Wiggly Morning Brief HTML from JSON data."""

from __future__ import annotations

import argparse
import copy
import csv
import io
import json
import os
import re
import shutil
import sys
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
import foreign_flow
from water_market import build_water_comparison
from indicators import NAMES, load_store, latest_by_date, timestamp

from scenario_classifier import (
    build_action_guidance,
    build_morning_context,
    resolve_scenario_for_build,
)

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "templates"
SITE = ROOT / "docs"
DATA = ROOT / "data" / "issues"
WATER_HISTORY = ROOT / "data" / "water-level-history.json"
CONTEXT_LATEST = ROOT / "data" / "morning-brief-context-latest.json"
CONTEXT_DIR = ROOT / "data" / "morning-brief-context"
SCENARIO_MAP = SITE / "assets" / "covers" / "scenario-map.json"
ICONS = TEMPLATES / "icons.json"

ROMAN = (
    (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"),
    (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
    (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"),
)
MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
LEGACY_SCENARIO_TERMS = (
    "高檔分化",
    "Divergence / Rotation",
    "DIVERGENCE / ROTATION",
    "強多頭",
    "震盪整理",
    "回檔修正",
    "空頭 / 風險升高",
    "空頭／風險升高",
    "盤後觀望",
    "財報週 / 等待",
    "AI 主線爆發",
)


def to_roman(n: int) -> str:
    out = []
    for value, numeral in ROMAN:
        while n >= value:
            out.append(numeral)
            n -= value
    return "".join(out)


def fmt_pct_filter(value) -> str:
    if value is None:
        return "—"
    return f"{value:+.2f}%"


def load_json(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def scenario_by_id(scenarios: list[dict], sid: str) -> dict:
    for sc in scenarios:
        if sc["id"] == sid:
            return sc
    raise KeyError(f"Unknown scenario id: {sid}")


def scenario_label_for(data: dict, scenario_map: dict | None = None) -> str:
    if scenario_map is None:
        scenario_map = load_json(SCENARIO_MAP)
    sc = scenario_by_id(scenario_map["scenarios"], data["scenario_id"])
    return f"{sc['id']} {sc['name']}"


def _delta_phrase(ark: dict) -> str:
    prev = ark.get("prev")
    delta = ark.get("delta")
    wl = ark["water_level"]
    if prev is None or delta is None:
        return f"最新紀錄 {wl}%"
    if delta > 0:
        return f"較前次 {prev}% 上升 {abs(delta):.1f} 個百分點"
    if delta < 0:
        return f"較前次 {prev}% 下降 {abs(delta):.1f} 個百分點"
    return f"較前次 {prev}% 持平 0.0 個百分點"


def home_context(data: dict, ctx: dict) -> dict:
    """Fields for index.html — from issue JSON `home` or auto-derived."""
    home = data.get("home", {})
    ark = data["ark"]
    dt = datetime.strptime(data["date"], "%Y-%m-%d")
    md = f"{dt.month}/{dt.day}"
    delta_text = _delta_phrase(ark)

    water_note = home.get("water_note")
    if not water_note:
        water_note = (
            f"{md} 方舟水位以最新紀錄 {ark['water_level']}% 作保守基準，{delta_text}；"
            f"{ctx.get('editorial', {}).get('pull_quote', '')}"
        )

    thesis_blurb = home.get("thesis_blurb") or data.get("strategy", {}).get("playbook", "")

    risk_tagline = home.get("risk_tagline")
    if not risk_tagline:
        risk_tagline = f"{ctx['scenario_label']}｜{data.get('market', {}).get('systemic_risk', '中')}"

    recent_summary = home.get("recent_summary")
    if not recent_summary:
        recent_summary = data.get("editorial", {}).get("pull_quote", "")

    return {
        "water_note": water_note,
        "thesis_blurb": thesis_blurb,
        "risk_tagline": risk_tagline,
        "recent_summary": recent_summary,
    }



def build_verdict_from_scenario(data: dict, scenario: dict, action_guidance: dict | None = None) -> dict:
    """Derive Section XIV verdict from the new scenario classifier.

    Do not read legacy issue-level `verdict` blocks; old issues carried stale
    labels such as 高檔分化/Divergence that should not survive rebuilds.
    """
    ark = data.get("ark") or {}
    wl = ark.get("water_level")
    delta = ark.get("delta")
    risk_bias = (action_guidance or {}).get("risk_bias", "")
    risk_bias_label = {
        "constructive": "建設性擴張",
        "constructive_but_selective": "建設性但選擇性",
        "balanced_cautious": "平衡控速",
        "selective": "選擇性控速",
        "defensive": "防禦",
        "risk_off": "風險收縮",
        "constructive_but_cautious": "審慎修復",
        "event_wait": "事件觀望",
    }.get(risk_bias, risk_bias or "依情境控速")
    direction = "持平"
    try:
        d = float(delta)
        if d > 0:
            direction = f"上升 {abs(d):.1f}pt"
        elif d < 0:
            direction = f"下降 {abs(d):.1f}pt"
    except Exception:
        pass
    label = f"{scenario['id']} {scenario['name']}"
    slug = str(scenario.get("slug") or "").replace("-", "_").upper()
    reason = scenario.get("reason") or data.get("scenario_reason") or "依新版八情境分類器判定。"
    return {
        "level": label,
        "level_en": slug,
        "reason": f"方舟水位 {wl}%（{direction}）；今日情境判讀為「{scenario['name']}」。{reason} 執行風險姿態：{risk_bias_label}。",
    }

def normalize_zone_overlap(section: dict | None) -> None:
    """Normalize overlap metadata for templates.

    Historical issue JSON uses `overlap` as a list of ticker codes, while the
    2026-07-06 ETF repair wrote a richer list of objects. Templates need a
    plain code list for `item.code in section.overlap` plus `overlap_names` for
    the visual overlap box. Keep both shapes acceptable at the data boundary.
    """
    if not isinstance(section, dict):
        return

    value = section.get("value") or []
    rising = section.get("rising") or []
    names = dict(section.get("overlap_names") or {})
    by_code = {}
    for item in [*value, *rising]:
        if isinstance(item, dict) and item.get("code"):
            by_code[item["code"]] = item.get("name", "")

    raw_overlap = section.get("overlap") or []
    codes = []
    for entry in raw_overlap:
        if isinstance(entry, dict):
            code = str(entry.get("code") or "").strip()
            if code:
                codes.append(code)
                if entry.get("name"):
                    names[code] = entry["name"]
        else:
            code = str(entry).strip()
            if code:
                codes.append(code)

    # If overlap is omitted, derive it from actual value/rising intersections.
    if not codes:
        value_codes = {item.get("code") for item in value if isinstance(item, dict)}
        rising_codes = {item.get("code") for item in rising if isinstance(item, dict)}
        codes = [code for code in value_codes if code and code in rising_codes]

    deduped = []
    for code in codes:
        if code not in deduped:
            deduped.append(code)
            names.setdefault(code, by_code.get(code, ""))

    section["overlap"] = deduped
    section["overlap_names"] = names


def normalize_zone_cards(section: dict | None) -> None:
    """Derive card presentation fields from the containing zone.

    Producer JSON intentionally keeps the captured Ark fields close to source and
    therefore does not repeat presentation-only ``stamp``/``meta`` values on every
    item.  The template used to interpret a missing stamp as ``升溫``, which made
    every value-zone card display the wrong label.  Resolve the zone explicitly at
    the rendering boundary instead.
    """
    if not isinstance(section, dict):
        return

    for zone in ("value", "rising"):
        for item in section.get(zone) or []:
            if not isinstance(item, dict):
                continue
            item["stamp"] = zone
            if isinstance(item.get("meta"), str) and item["meta"].strip():
                continue
            parts = []
            industry = str(item.get("industry") or "").strip()
            change = str(item.get("change") or "").strip()
            if industry:
                parts.append(industry)
            if change and change != "—":
                parts.append(change)
            item["meta"] = " · ".join(parts) or "候選觀察"


def enrich_issue(data: dict) -> dict:
    """Add derived fields for templates.

    Always resolve through the new classifier first. This prevents legacy
    `scenario_id` / `scenario_reason` values in old issue JSON from leaking into
    regenerated pages, index cards, and water-level history.
    """
    data = copy.deepcopy(data)
    snapshots = latest_by_date(load_store(ROOT / 'data' / 'indicator-snapshots.json'))
    observation = snapshots.get(data['date'])
    if data['date'] >= '2026-11-02' and observation is None:
        # A source with unlabeled analog dials is not a numeric observation.
        # Keep the normal fail-closed rule; permit only hash-backed explicit nulls.
        import hashlib
        availability = data.get('indicator_availability') or {}
        source_path = (ROOT / availability.get('source_image', '')).resolve()
        valid_missing = (
            availability.get('status') == 'unavailable_source_has_no_numeric_scores'
            and availability.get('captured_at') is None
            and availability.get('reason')
            and source_path.is_relative_to(ROOT.resolve())
            and source_path.is_file()
            and hashlib.sha256(source_path.read_bytes()).hexdigest() == availability.get('source_sha256')
            and availability.get('values') == {name: None for name in NAMES}
        )
        if not valid_missing:
            raise ValueError('Five-indicator snapshot required for this issue date; import its explicitly dated source or provide hash-backed unavailable numeric scores.')
        data['indicator_unavailable'] = {'names': NAMES, 'reason': availability['reason']}
    if observation:
        ark = data.get('ark', {})
        previous_date = ark.get('previous_trading_date') if ark.get('comparison_is_provisional') is False else None
        previous = snapshots.get(previous_date)
        previous_values = {v['name']: v['value'] for v in previous['indicators']} if previous and previous['estimation_method_version'] == observation['estimation_method_version'] else {}
        data['indicator_display'] = {
            'captured_at': datetime.fromisoformat(observation['captured_at'].replace('Z', '+00:00')).astimezone(ZoneInfo('Asia/Taipei')).strftime('%Y/%m/%d %H:%M:%S 台北時間'),
            'rows': [{**v, 'difference': round(v['value'] - previous_values[v['name']], 2) if v['name'] in previous_values else None} for v in observation['indicators']],
            'previous_date': previous_date if previous else None,
        }
    normalize_zone_overlap(data.get("etf"))
    normalize_zone_overlap(data.get("stocks"))
    normalize_zone_cards(data.get("etf"))
    normalize_zone_cards(data.get("stocks"))
    dt = datetime.strptime(data["date"], "%Y-%m-%d")
    issue_no = data["issue_no"]
    scenario_map = load_json(SCENARIO_MAP)
    effective, _classified, _override = resolve_scenario_for_build(data, scenario_map)
    sc = scenario_by_id(scenario_map["scenarios"], effective["id"])
    scenario = {
        "id": sc["id"],
        "name": sc["name"],
        "slug": sc.get("slug", ""),
        "subtitle": sc["subtitle"],
        "position": sc["position"],
        "sprite": scenario_map.get("sprite", "ChatGPT Image 2026年7月2日 下午07_51_15.png"),
        "reason": effective.get("reason") or data.get("scenario_reason", ""),
    }
    action_guidance = build_action_guidance(data, effective)

    wl = data["ark"]["water_level"]
    ctx = {
        **data,
        "date_display": dt.strftime("%Y/%m/%d"),
        "date_iso": data["date"],
        "date_slug": dt.strftime("%Y%m%d"),
        "issue_no_padded": f"{issue_no:03d}",
        "scenario": scenario,
        "cover_caption": f"{dt.year} · {dt.strftime('%m')} · {dt.strftime('%d')} · Volume One · Issue No.{issue_no:03d}",
        "masthead_roman": to_roman(dt.year),
        "masthead_month": MONTHS[dt.month - 1],
        "masthead_day": dt.strftime("%d"),
        "ark": {
            **data["ark"],
            "water_inset_right": round(100 - wl, 1),
        },
        "filename": f"{dt.strftime('%Y%m%d')}-stock-news-kelvin.html",
        "scenario_label": f"{sc['id']} {sc['name']}",
        "verdict": build_verdict_from_scenario(data, scenario, action_guidance),
        "icons": load_json(ICONS),
        "market_summary": data.get(
            "market_summary",
            f"加權 {data['market']['tw_index']['line'].split()[0] if data.get('market') else ''}",
        ),
        "session_label": data.get("session_label") or (
            "Taipei intraday"
            if "盤中" in str(data.get("market", {}).get("tw_index", {}).get("line", ""))
            else "Taipei pre-open"
        ),
    }
    ctx["home"] = home_context(data, ctx)
    return ctx


def sync_water_level(data: dict) -> None:
    """Upsert today's ark water level into data/water-level-history.json."""
    scenario_map = load_json(SCENARIO_MAP)
    label = scenario_label_for(data, scenario_map)
    entry = {
        "date": data["date"],
        "water_level": data["ark"]["water_level"],
        "scenario_id": data["scenario_id"],
        "scenario_label": label,
    }

    store = load_json(WATER_HISTORY) if WATER_HISTORY.exists() else {"records": []}
    records = store.get("records", [])
    old = next((r for r in records if r['date'] == data['date']), {})
    entry = {**old, **entry}
    records = [r for r in records if r["date"] != data["date"]]
    records.append(entry)
    records.sort(key=lambda r: r["date"], reverse=True)
    store["records"] = records
    save_json(WATER_HISTORY, store)


def load_water_records() -> list[dict]:
    if not WATER_HISTORY.exists():
        return []
    store = load_json(WATER_HISTORY)
    scenario_map = load_json(SCENARIO_MAP)
    rows = []
    for r in store.get("records", []):
        dt = datetime.strptime(r["date"], "%Y-%m-%d")
        label = r.get("scenario_label")
        if not label:
            try:
                label = scenario_label_for({"scenario_id": r["scenario_id"]}, scenario_map)
            except KeyError:
                label = r["scenario_id"]
        rows.append({
            "date": r["date"],
            "date_display": dt.strftime("%Y-%m-%d"),
            "water_level": r["water_level"],
            "scenario_label": label,
        })
    rows.sort(key=lambda x: x["date"], reverse=True)
    return rows


def build_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["fmt_pct"] = fmt_pct_filter
    return env


def render_brief(ctx: dict) -> str:
    env = build_env()
    tpl = env.get_template("morning-brief.html.j2")
    return tpl.render(**dict(ctx, foreign_flow_reader=foreign_flow.reader(ctx)))


def validate_no_legacy_scenario_terms(html: str, *, output_name: str) -> None:
    """Guardrail: rebuilt briefs must not publish old scenario taxonomy terms."""
    hits = [term for term in LEGACY_SCENARIO_TERMS if term in html]
    if hits:
        raise SystemExit(
            f"Legacy scenario term(s) still present in {output_name}: {', '.join(hits)}. "
            "Clean the issue/template text or regenerate from the new Ark eight-regime classifier."
        )


def validate_x_signal_lineage(data: dict, html: str) -> None:
    """Fail fast if a modern Kelvin issue omits the X/xurl provenance layer.

    The report may still publish when X is unavailable, but that unavailable/no-signal
    state must be explicit in the issue JSON. This prevents the 2026-06-06 failure mode:
    xurl was only checked after publication and the rendered page did not include its
    reader-facing signal analysis.
    """
    date = data.get("date", "")
    if date < "2026-06-06":
        return

    layer = data.get("xurl_signal_layer")
    if not isinstance(layer, dict):
        raise SystemExit(
            "Missing xurl_signal_layer in issue JSON. Run scripts/collect_kelvin_x_signals.py "
            "before generation, merge/compress the result into Sections VI–IX/X/B, or record "
            "an explicit unavailable/no-material-signal status."
        )

    status = layer.get("status")
    signals_count = int(layer.get("signals_count") or 0)
    included = bool(layer.get("included_in_revision"))
    explicit_non_signal = status in {"unavailable", "blocked", "no_material_signal"}

    if signals_count > 0 and not included:
        raise SystemExit("xurl_signal_layer has signals but included_in_revision is not true.")
    if signals_count <= 0 and not explicit_non_signal:
        raise SystemExit(
            "xurl_signal_layer must contain signals_count > 0 or explicit status "
            "unavailable/blocked/no_material_signal."
        )

    if signals_count > 0:
        # A generic phrase like "X 訊號未給追價催化" is not enough; the rendered
        # page must show actual compressed first-hand signal analysis.
        detail_markers = ("White House", "Elon Musk", "Starlink", "Fed X", "consumer credit", "NVIDIA 延續", "AMD")
        has_signal_detail = any(marker in html for marker in detail_markers)
        has_lineage_wording = ("X 直接訊號" in html) or ("X 貼文" in html) or ("觀察窗" in html)
        if not (has_signal_detail and has_lineage_wording):
            raise SystemExit(
                "xurl_signal_layer exists, but rendered HTML lacks reader-facing X signal details. "
                "Wire the compressed signal packet into Sections VI–IX/X/B before publishing."
            )


def validate_required_reader_fields(data: dict) -> None:
    """Reject modern issues whose lower sections would render blank or malformed."""
    if data.get("date", "") < "2026-07-13":
        return

    analysis = data.get("analysis") or {}
    intelligence = data.get("intelligence") or {}
    validation = data.get("validation") or {}
    appendix = data.get("appendix") or {}
    axes = analysis.get("axes") or {}

    required_strings = {
        "temperature.vix_note": (data.get("temperature") or {}).get("vix_note"),
        "temperature.signal_headline": (data.get("temperature") or {}).get("signal_headline"),
        "temperature.signal_note": (data.get("temperature") or {}).get("signal_note"),
        "analysis.us_close": analysis.get("us_close"),
        "analysis.tx_night": analysis.get("tx_night"),
        "analysis.axes.thesis": axes.get("thesis"),
        "analysis.axes.policy": axes.get("policy"),
        "analysis.axes.risk": axes.get("risk"),
        "intelligence.musk": intelligence.get("musk"),
        "appendix.after_hours": appendix.get("after_hours"),
        "appendix.execution": appendix.get("execution"),
        "conclusion": data.get("conclusion"),
    }
    missing_strings = [
        path for path, value in required_strings.items()
        if not isinstance(value, str) or not value.strip()
    ]

    required_lists = {
        "validation.strengthened": validation.get("strengthened"),
        "validation.pressure": validation.get("pressure"),
        "validation.long_term": validation.get("long_term"),
        "intelligence.trump": intelligence.get("trump"),
        "intelligence.policy": intelligence.get("policy"),
        "appendix.map_bullets": appendix.get("map_bullets"),
    }
    missing_lists = [
        path for path, value in required_lists.items()
        if not isinstance(value, list) or not value
    ]

    missing = missing_strings + missing_lists
    if missing:
        raise SystemExit(
            "Missing required reader-facing field(s): " + ", ".join(missing) + ". "
            "These fields would make Sections VI–XIII, the conclusion, or appendices blank/malformed."
        )

    if data.get("date", "") >= "2026-08-26":
        capital_flow = data.get("capital_flow")
        if not isinstance(capital_flow, dict):
            raise SystemExit(
                "Missing capital_flow object. Modern Morning Briefs must keep a producer research "
                "pack plus a concise reader summary across gold, crypto, USD and duration assets."
            )

        required_capital_strings = (
            "headline", "stance", "summary", "caveat", "as_of",
        )
        missing_capital_strings = [
            f"capital_flow.{key}" for key in required_capital_strings
            if not isinstance(capital_flow.get(key), str) or not capital_flow.get(key, "").strip()
        ]
        missing_capital_lists = [
            f"capital_flow.{key}" for key in ("assets", "interpretation", "confirmation")
            if not isinstance(capital_flow.get(key), list) or not capital_flow.get(key)
        ]
        if missing_capital_strings or missing_capital_lists:
            raise SystemExit(
                "Missing capital-flow field(s): "
                + ", ".join(missing_capital_strings + missing_capital_lists)
            )

        assets = capital_flow["assets"]
        if len(assets) < 4:
            raise SystemExit("capital_flow.assets must cover at least four cross-asset sleeves.")
        required_asset_fields = (
            "asset", "role", "evidence", "flow_signal", "confidence", "watch", "tone",
        )
        asset_errors = []
        for idx, asset in enumerate(assets):
            if not isinstance(asset, dict):
                asset_errors.append(f"capital_flow.assets[{idx}]")
                continue
            for key in required_asset_fields:
                if not isinstance(asset.get(key), str) or not asset.get(key, "").strip():
                    asset_errors.append(f"capital_flow.assets[{idx}].{key}")
        if asset_errors:
            raise SystemExit("Missing capital-flow asset field(s): " + ", ".join(asset_errors))

        asset_labels = " ".join(str(asset.get("asset", "")) for asset in assets)
        if "黃金" not in asset_labels or not any(token in asset_labels for token in ("Bitcoin", "比特幣", "BTC")):
            raise SystemExit("capital_flow.assets must explicitly cover both gold and Bitcoin.")

        reader = capital_flow.get("reader")
        if not isinstance(reader, dict):
            raise SystemExit("Missing capital_flow.reader concise summary.")
        reader_fields = ("headline", "flow", "meaning", "action", "watch")
        reader_errors = [
            f"capital_flow.reader.{key}" for key in reader_fields
            if not isinstance(reader.get(key), str) or not reader.get(key, "").strip()
        ]
        if reader_errors:
            raise SystemExit("Missing capital-flow reader field(s): " + ", ".join(reader_errors))
        if len(reader["headline"]) > 72:
            raise SystemExit("capital_flow.reader.headline must stay within 72 characters.")
        overlong_reader_fields = [
            f"capital_flow.reader.{key}" for key in reader_fields[1:]
            if len(reader[key]) > 120
        ]
        if overlong_reader_fields:
            raise SystemExit(
                "Capital-flow reader lines must stay within 120 characters: "
                + ", ".join(overlong_reader_fields)
            )

        hero_reader = data.get("hero", {}).get("reader_subhead")
        if not isinstance(hero_reader, str) or not hero_reader.strip():
            raise SystemExit("Missing hero.reader_subhead concise summary.")
        if len(hero_reader) > 90:
            raise SystemExit("hero.reader_subhead must stay within 90 characters.")

        strategy_reader = data.get("strategy", {}).get("reader")
        if not isinstance(strategy_reader, dict):
            raise SystemExit("Missing strategy.reader concise four-line summary.")
        strategy_reader_fields = ("thesis", "tape", "playbook", "risk")
        strategy_reader_errors = [
            f"strategy.reader.{key}" for key in strategy_reader_fields
            if not isinstance(strategy_reader.get(key), str) or not strategy_reader.get(key, "").strip()
        ]
        if strategy_reader_errors:
            raise SystemExit("Missing strategy reader field(s): " + ", ".join(strategy_reader_errors))
        overlong_strategy_fields = [
            f"strategy.reader.{key}" for key in strategy_reader_fields
            if len(strategy_reader[key]) > 72
        ]
        if overlong_strategy_fields:
            raise SystemExit(
                "Strategy reader lines must stay within 72 characters: "
                + ", ".join(overlong_strategy_fields)
            )

        sources = data.get("research_sources")
        if not isinstance(sources, list) or not sources:
            raise SystemExit(
                "Missing research_sources. Sources stay producer-facing but are still required for audit."
            )
        source_errors = []
        for idx, source in enumerate(sources):
            if not isinstance(source, dict):
                source_errors.append(f"research_sources[{idx}]")
                continue
            title = source.get("title")
            url = source.get("url")
            if not isinstance(title, str) or not title.strip():
                source_errors.append(f"research_sources[{idx}].title")
            if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                source_errors.append(f"research_sources[{idx}].url")
        if source_errors:
            raise SystemExit("Invalid producer source field(s): " + ", ".join(source_errors))


def validate_reader_simplicity(data: dict, html: str) -> None:
    """Keep research depth in JSON while the default brief stays readable."""
    if data.get("date", "") < "2026-08-26":
        return

    required_markers = (
        'class="capital-flow-quick"',
        'class="deep-dive"',
        "大資金一句話",
        "接下來只看",
    )
    missing = [marker for marker in required_markers if marker not in html]
    if missing:
        raise SystemExit("Missing reader-simplicity marker(s): " + ", ".join(missing))

    forbidden_markers = (
        '<h4>Sources</h4>',
        'class="source-list"',
        'capital-flow-evidence',
        'capital-flow-confidence',
        'capital-flow-asof',
        '>FLOW READ<',
        '>WATCH<',
    )
    leaked = [marker for marker in forbidden_markers if marker in html]
    if leaked:
        raise SystemExit("Producer-only detail leaked into reader HTML: " + ", ".join(leaked))


def render_index(issues: list[dict]) -> str:
    env = build_env()
    sorted_issues = sorted(issues, key=lambda x: x["date"], reverse=True)
    latest_ctx = enrich_issue(sorted_issues[0])

    recent_issues = []
    for raw in sorted_issues[:2]:
        ctx = enrich_issue(raw)
        recent_issues.append({
            "filename": ctx["filename"],
            "date_display": ctx["date_display"],
            "scenario_name": ctx["scenario"]["name"],
            "summary": ctx["home"]["recent_summary"],
        })

    tpl = env.get_template("index.html.j2")
    return tpl.render(latest=latest_ctx, home=latest_ctx["home"], recent_issues=recent_issues)


def render_water_level(issues: list[dict], refresh_market: bool = True) -> str:
    env = build_env()
    records = load_water_records()
    comparison = build_water_comparison(records, ROOT, refresh=refresh_market)
    indicator_data = indicator_export(comparison['rows'])
    comparison_dates = {row['date'] for row in comparison['rows']}
    for row in indicator_data['rows']:
        if row['date'] not in comparison_dates:
            comparison['rows'].append({'date': row['date'], 'water_level': None, 'taiex_open': None, 'taiex_high': None, 'taiex_low': None, 'taiex_close': None, 'market_status': 'missing'})
    comparison['rows'].sort(key=lambda row: row['date'])
    refresh_error = comparison.pop("refresh_error", None)
    if refresh_error:
        print(f"Water chart source warning: {refresh_error}", file=sys.stderr)
    market_by_date = {row["date"]: row for row in comparison["rows"]}
    market_labels = {"pending": "尚無當日收盤", "missing": "收盤資料缺漏", "non_trading": "非交易日"}
    for row in records:
        market = market_by_date.get(row["date"], {})
        row["taiex_close"] = market.get("taiex_close")
        row["market_label"] = market_labels.get(market.get("market_status"), "尚無收盤資料")
    sorted_issues = sorted(issues, key=lambda x: x["date"], reverse=True)
    latest_ctx = enrich_issue(sorted_issues[0]) if sorted_issues else None
    tpl = env.get_template("water-level.html.j2")
    return tpl.render(
        records=records,
        comparison=comparison,
        indicator_data=indicator_data,
        latest={
            "water_level": records[0]["water_level"] if records else "—",
            "date_display": records[0]["date_display"] if records else "—",
            "scenario_label": records[0]["scenario_label"] if records else "—",
        },
        latest_brief_url=latest_ctx["filename"] if latest_ctx else "index.html",
    )


def indicator_export(comparison_rows):
    store = load_store(ROOT / 'data' / 'indicator-snapshots.json')
    snapshots = latest_by_date(store)
    market = {r['date']: r for r in comparison_rows}
    rows = []
    for date in sorted(set(market) | set(snapshots)):
        source = snapshots.get(date)
        values = {v['name']: v['value'] for v in source['indicators']} if source else {}
        rows.append({'date': date, 'water_level': market.get(date, {}).get('water_level'), 'taiex_close': market.get(date, {}).get('taiex_close'), 'indicators': {n: values.get(n) for n in NAMES}})
    events = {(e['date'], e['revision']): e['available_at'] for e in store['publication_events']}
    published = [{**s, 'available_at': events.get((s['date'], s['revision'])), 'first_publication': min((e['available_at'] for e in store['publication_events'] if e['date'] == s['date']), key=timestamp, default=None)} for s in store['snapshots']]
    return {'schema_version': 1, 'rows': rows, 'snapshots': published, 'publication_events': store['publication_events']}


def list_issue_files() -> list[Path]:
    if not DATA.exists():
        return []
    return sorted(p for p in DATA.glob("*.json") if not p.name.startswith("_"))


def load_all_issues() -> list[dict]:
    return [load_json(p) for p in list_issue_files()]


def should_update_latest_context(issue_date: str) -> bool:
    """Backfills must not move latest backwards; corrupt state fails closed."""
    datetime.strptime(issue_date, "%Y-%m-%d")
    if not CONTEXT_LATEST.exists():
        return True
    current = load_json(CONTEXT_LATEST)
    current_date = current.get("date") if isinstance(current, dict) else None
    if not isinstance(current_date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", current_date):
        raise ValueError(f"Invalid latest context date in {CONTEXT_LATEST}")
    datetime.strptime(current_date, "%Y-%m-%d")
    return issue_date >= current_date


def export_morning_context(
    data: dict,
    json_path: Path,
    scenario: dict,
    write: bool = True,
) -> dict:
    action_guidance = build_action_guidance(data, scenario)
    rel_issue = json_path.resolve().relative_to(ROOT).as_posix()
    context = build_morning_context(
        data,
        scenario,
        action_guidance,
        issue_file=rel_issue,
    )
    if write:
        date_slug = datetime.strptime(data["date"], "%Y-%m-%d").strftime("%Y%m%d")
        update_latest = should_update_latest_context(data["date"])
        if update_latest:
            save_json(CONTEXT_LATEST, context)
            print(f"Wrote {CONTEXT_LATEST}")
        save_json(CONTEXT_DIR / f"{date_slug}.json", context)
        print(f"Wrote {CONTEXT_DIR / f'{date_slug}.json'}")
    return context


def build_one(json_path: Path, write: bool = True) -> Path:
    data = load_json(json_path)
    validate_required_reader_fields(data)
    # Classification, water history, machine context, and rendered HTML must see
    # the same normalized card metadata. Without this, the first classifier pass
    # treats breadth as unknown while enrich_issue() classifies normalized cards,
    # allowing the exported context/history to disagree with the public page.
    normalize_zone_overlap(data.get("etf"))
    normalize_zone_overlap(data.get("stocks"))
    normalize_zone_cards(data.get("etf"))
    normalize_zone_cards(data.get("stocks"))
    scenario_map = load_json(SCENARIO_MAP)
    effective, _classified, _override = resolve_scenario_for_build(data, scenario_map)
    # Construct context and validate the entire rendered issue before any writes.
    export_morning_context(data, json_path, effective, write=False)
    ctx = enrich_issue(data)
    html = render_brief(ctx)
    validate_no_legacy_scenario_terms(html, output_name=ctx["filename"])
    validate_x_signal_lineage(data, html)
    validate_reader_simplicity(data, html)
    out = SITE / ctx["filename"]
    if write:
        should_update_latest_context(data["date"])
        sync_water_level(data)
        export_morning_context(data, json_path, effective, write=True)
        SITE.mkdir(parents=True, exist_ok=True)
        out.write_text(html, encoding="utf-8")
        print(f"Wrote {out}")
    return out


def build_index(write: bool = True) -> Path:
    issues = load_all_issues()
    if not issues:
        raise SystemExit("No issue JSON files in data/issues/")
    html = render_index(issues)
    validate_no_legacy_scenario_terms(html, output_name="index.html")
    out = SITE / "index.html"
    if write:
        out.write_text(html, encoding="utf-8")
        print(f"Wrote {out}")
    return out


def build_water_level_page(write: bool = True) -> Path:
    issues = load_all_issues()
    html = render_water_level(issues, refresh_market=write)
    validate_no_legacy_scenario_terms(html, output_name="water-level.html")
    out = SITE / "water-level.html"
    if write:
        comparison = build_water_comparison(load_water_records(), ROOT, refresh=False)
        exported = indicator_export(comparison['rows'])
        csv_file = io.StringIO(newline='')
        writer = csv.writer(csv_file)
        writer.writerow(['date', 'water_level', 'taiex_close', *NAMES, 'revision', 'captured_at', 'available_at', 'first_publication', 'source_sha256', 'estimation_method_version', 'approximate_flags'])
        latest = latest_by_date({'snapshots': exported['snapshots']})
        for row in exported['rows']:
            snap = latest.get(row['date'], {})
            writer.writerow([row['date'], row['water_level'], row['taiex_close'], *(row['indicators'][n] for n in NAMES), snap.get('revision'), snap.get('captured_at'), snap.get('available_at'), snap.get('first_publication'), snap.get('source_sha256'), snap.get('estimation_method_version'), json.dumps({v['name']: v['approximate'] for v in snap.get('indicators', [])}, ensure_ascii=False) if snap else None])
        # Keep this utility page and its assets consistent on every daily build.
        for destination in (ROOT, SITE, ROOT / "site"):
            destination.mkdir(parents=True, exist_ok=True)
            target = destination / "water-level.html"
            target.write_text(html, encoding="utf-8")
            (destination / 'indicator-history.json').write_text(json.dumps(exported, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
            (destination / 'indicator-history.csv').write_text(csv_file.getvalue(), encoding='utf-8')
            for asset in ("css/water-level.css", "js/water-level.js"):
                source = ROOT / "assets" / asset
                dest = destination / "assets" / asset
                if source.resolve() != dest.resolve():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, dest)
            print(f"Wrote {target}")
    return out


def build_site_pages(write: bool = True) -> None:
    build_index(write=write)
    build_water_level_page(write=write)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Morning Brief site from JSON")
    parser.add_argument("issue", nargs="?", help="Path to issue JSON (default: latest in data/issues/)")
    parser.add_argument("--all", action="store_true", help="Rebuild all issues + index + water-level")
    parser.add_argument("--index-only", action="store_true", help="Rebuild index.html only")
    parser.add_argument("--sync-water", action="store_true", help="Rebuild water-level.html only")
    args = parser.parse_args(argv)

    if args.index_only:
        build_site_pages()
        return 0

    if args.sync_water:
        build_water_level_page()
        return 0

    if args.all:
        for path in list_issue_files():
            build_one(path)
        build_site_pages()
        return 0

    if args.issue:
        path = Path(args.issue)
    else:
        files = list_issue_files()
        if not files:
            print("No JSON in data/issues/. Copy data/issues/_template.json to YYYYMMDD.json", file=sys.stderr)
            return 1
        path = files[-1]

    issue = load_json(path)
    if foreign_flow.required(issue) and not issue.get("capital_flow", {}).get("foreign_flow"):
        if issue["date"] == datetime.now(ZoneInfo("Asia/Taipei")).date().isoformat() and not os.environ.get("CI"):
            foreign_flow.prepare(path)
    build_one(path)
    build_site_pages()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
