"""Sprint 1 verification tests for Empirical Bayes baselines, strict Breakout gates,
Wilson engagement rates, DM-funnel detection, generic tag stripping, and Wide Niche Search."""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import studio_engine as eng


def _enrich(item: dict) -> dict:
    score_hook, formulas, classify = eng.load_hooks_helper()
    return eng.enrich_creator_item(item, score_hook, formulas, classify, videos={}, analyses={})


def test_low_view_micro_channel_not_breakout():
    """(a) A 27-view / 239-follower channel must NOT be labeled Breakout (<10K)."""
    item = {
        "id": "yt-test-low",
        "handle": "@tinycreator",
        "name": "Tiny Creator",
        "category": "Breakout (<10K)",
        "workflow": "niche",
        "platform": "youtube",
        "followers": 239,
        "median_views": 30,
        "sample_n": 10,
        "views": 27,
        "likes": 2,
        "comments": 0,
        "duration": 25,
        "hook": "How to build a brand in 30 days",
        "stop_scroll_words": ["shorts", "branding"],
    }
    enriched = _enrich(item)
    assert enriched["category"] != "Breakout (<10K)"
    assert enriched["category"] == "Low Traction"
    assert enriched["fit_score"] < 60
    assert enriched["sample_confidence"] == "medium"


def test_empirical_bayes_floor_prevents_extreme_outlier():
    """(b) A 105-median / 11M-view channel gets EB baseline >= 500 instead of 105,374x."""
    for sample_n in (0, 3, 12, 15):
        b_hat, n_used, conf = eng.compute_eb_baseline(105, sample_n)
        assert b_hat >= 500.0
        assert n_used == sample_n

    item = {
        "id": "yt-test-eb",
        "handle": "@megaoutlier",
        "name": "Mega Outlier",
        "category": "Viral Benchmark",
        "workflow": "niche",
        "platform": "youtube",
        "followers": 4200,
        "median_views": 105,
        "sample_n": 15,
        "views": 11_000_000,
        "likes": 450_000,
        "comments": 1200,
        "duration": 34,
        "hook": "Why 90% of founders waste 6 months editing",
        "stop_scroll_words": ["founders", "editing"],
    }
    enriched = _enrich(item)
    assert enriched["baseline_views"] >= 500.0
    assert enriched["outlier"] == round(11_000_000 / enriched["baseline_views"], 2)
    assert enriched["outlier"] < 25_000.0  # far below naive 11M/105 = 104,761x
    assert enriched["category"] == "Breakout (<10K)"
    assert enriched["sample_confidence"] == "high"


def test_generic_tags_stripped_from_stop_scroll_words():
    """(c) #shorts, #ytshorts, #youtubeshorts, #reels, #viral, #trending, #fyp are stripped."""
    cleaned = eng.clean_stop_scroll_words(
        ["#shorts", "ytshorts", "#YouTubeShorts", "Reels", "viral", "TRENDING", "fyp", "SaaS", "#Founders", "saas"]
    )
    assert cleaned == ["SaaS", "Founders"]

    detail = {
        "id": "abc12345678",
        "uploader_id": "@testchan",
        "channel": "Test Channel",
        "channel_follower_count": 5000,
        "view_count": 20000,
        "comment_count": 30,
        "like_count": 900,
        "duration": 30,
        "title": "3 mistakes killing your hooks #shorts #ytshorts #viral #retention",
        "description": "",
    }
    ch_stats = {"entries": [{"view_count": 1000}] * 12, "median": 1000, "followers": 5000, "handle": "@testchan"}
    score_hook, formulas, classify = eng.load_hooks_helper()
    rec = eng.build_yt_creator_record(
        detail, ch_stats, workflow="niche", search_query="hooks",
        score_hook=score_hook, formulas=formulas, classify=classify,
    )
    low_words = {w.lower() for w in rec["stop_scroll_words"]}
    assert not (low_words & {"shorts", "ytshorts", "youtubeshorts", "reels", "viral", "trending", "fyp"})
    assert "retention" in low_words


def test_wilson_rates_and_dm_funnel_detection():
    """(d) 95% Wilson lower bound rates and DM-funnel detection calculate accurately."""
    assert eng.wilson_lower_bound_pct(0, 1000) == 0.0
    assert eng.wilson_lower_bound_pct(10, 0) == 0.0

    # Small sample shrinkage: 2/20 = 10% raw -> Wilson lower ~2.79%
    small_rate = eng.wilson_lower_bound_pct(2, 20)
    assert 2.0 <= small_rate <= 4.0

    # Large sample: 5000/100000 = 5% raw -> Wilson lower ~4.87%
    large_rate = eng.wilson_lower_bound_pct(5000, 100_000)
    assert 4.8 <= large_rate <= 5.0

    dm_item = _enrich({
        "id": "ig-dm",
        "handle": "@dmcreator",
        "name": "DM Creator",
        "category": "Viral Benchmark",
        "workflow": "competitor",
        "platform": "instagram",
        "followers": 25000,
        "median_views": 5000,
        "sample_n": 12,
        "views": 80000,
        "likes": 3200,
        "comments": 2400,
        "duration": 28,
        "hook": 'Comment "MOTION" to get my AI workflow template',
        "stop_scroll_words": ["MOTION"],
    })
    assert dm_item["is_dm_funnel"] is True
    assert dm_item["like_rate_pct"] == eng.wilson_lower_bound_pct(3200, 80000)
    assert dm_item["comment_rate_pct"] == eng.wilson_lower_bound_pct(2400, 80000)

    organic_item = _enrich({
        "id": "yt-org",
        "handle": "@organiccreator",
        "name": "Organic Creator",
        "category": "Format & Positioning",
        "workflow": "niche",
        "platform": "youtube",
        "followers": 15000,
        "median_views": 3000,
        "sample_n": 6,
        "views": 12000,
        "likes": 600,
        "comments": 18,
        "duration": 72,
        "hook": "Why founder podcasts lose retention after 10 seconds",
        "stop_scroll_words": ["podcasts", "retention"],
    })
    assert organic_item["is_dm_funnel"] is False
    assert organic_item["sample_confidence"] == "medium"
    assert "Retention risk" in organic_item["lacking"]


def test_niche_query_expansion_and_prefilter(monkeypatch):
    """Wide niche search expands angles, includes India variants, and drops <min_views or >120s."""
    global_angles = eng.expand_niche_queries("personal branding", region="global")
    assert any("mistakes shorts" in q for q in global_angles)
    assert any("strategy shorts" in q for q in global_angles)
    assert any("case study shorts" in q for q in global_angles)

    india_angles = eng.expand_niche_queries("personal branding", region="india")
    assert any("india shorts" in q for q in india_angles)
    assert any("hindi shorts" in q for q in india_angles)

    monkeypatch.setattr(eng, "_fetch_html_shorts_candidates", lambda angle, timeout=10.0: [
        ("lowView11111", 400),
        ("goodVid11111", 15000),
    ])
    monkeypatch.setattr(eng, "_fetch_flat_ytsearch_candidates", lambda angle, count=12, timeout=14.0: [
        {"id": "tooLong11111", "view_count": 90000, "duration": 240},
        {"id": "flatLow11111", "view_count": 900, "duration": 30},
        {"id": "goodFlat1111", "view_count": 8200, "duration": 42},
    ])
    cands = eng.discover_yt_shorts_candidates("personal branding", limit=8, region="global", min_views=2500)
    assert "goodVid11111" in cands
    assert "goodFlat1111" in cands
    assert "lowView11111" not in cands
    assert "tooLong11111" not in cands
    assert "flatLow11111" not in cands


def test_pacing_md_backfills_spoken_hook(tmp_path, monkeypatch):
    """Enrichment backfills hook & hook_source='spoken_3s' when matching pacing.md exists."""
    an_dir = tmp_path / "yt-testHook123-analysis"
    an_dir.mkdir()
    (an_dir / "pacing.md").write_text(
        '# Pacing: demo.mp4\n- Words in the first 3 seconds (the spoken hook): "Stop wasting 4 hours on bad hooks"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(eng, "ANALYZER_DIR", str(tmp_path))
    videos, analyses = eng.scan_local_media()
    score_hook, formulas, classify = eng.load_hooks_helper()
    enriched = eng.enrich_creator_item(
        {
            "id": "yt-testHook123",
            "handle": "@hooktest",
            "name": "Hook Test",
            "workflow": "niche",
            "platform": "youtube",
            "reel_url": "https://www.youtube.com/shorts/testHook123",
            "followers": 3200,
            "median_views": 1200,
            "sample_n": 14,
            "views": 14000,
            "likes": 650,
            "comments": 24,
            "duration": 28,
            "hook": "Original fallback title",
        },
        score_hook, formulas, classify, videos, analyses,
    )
    assert enriched["analysis_name"] == "yt-testHook123-analysis"
    assert enriched["hook"] == "Stop wasting 4 hours on bad hooks"
    assert enriched["hook_source"] == "spoken_3s"
