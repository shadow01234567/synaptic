"""
Optimization Agent

Runs AFTER a campaign has been live for a while. Reads what really happened in
the Google Ads account -- how each keyword performed and which real search
terms people typed -- and suggests what to do next:

- ADD a search term as a keyword when real people typed it and it is working
  (or at least getting clicks) but it is not a keyword yet. This is how good
  keywords we missed at the start get found.
- Add a search term as a NEGATIVE keyword when it spent money and clearly does
  not fit the business.
- PAUSE a keyword that got plenty of clicks and no conversions.
- Say a keyword is doing WELL when it converts.

A small budget starts with only a few keywords on purpose, so this agent is how
the campaign widens: first test, then expand using real results.

Nothing here changes the account unless apply_* is called with confirm=True.
Suggestions are never applied automatically.

Usage:
    python agents/optimization_agent.py <customer_id> <campaign_id>
"""

import json
import os
import re
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents._shared import (
    AGENT_FAILURE_EXCEPTIONS, load_google_ads_client, negative_blocks_keyword, parse_claude_json, require_api_key,
)
from agents.keyword_agent import INFORMATIONAL_PATTERN, SEED_MODEL, _dedupe_key

OUTPUT_PATH = os.path.join("output", "optimization_suggestions.json")

MIN_CLICKS_TO_JUDGE = 30     # below this the campaign is too new to judge keywords
MIN_TERM_CLICKS_TO_ADD = 3   # a search term needs this many clicks to be worth adding
MIN_CLICKS_TO_PAUSE = 10     # a keyword needs this many clicks with no conversion to be paused
MIN_TERM_CLICKS_NEGATIVE = 3


def _campaign_id(campaign_id):
    """Campaign ids go straight into the query text, so only accept plain digits."""
    campaign_id = str(campaign_id).strip()
    if not campaign_id.isdigit():
        raise ValueError("campaign_id must be digits only")
    return campaign_id


def _row_metrics(row):
    m = row.metrics
    return {
        "impressions": m.impressions,
        "clicks": m.clicks,
        "cost_pkr": round(m.cost_micros / 1_000_000, 1),
        "conversions": round(m.conversions, 2),
    }


def fetch_keyword_performance(client, customer_id, campaign_id, date_range="LAST_30_DAYS"):
    """How each keyword in the campaign performed."""
    query = f"""
        SELECT ad_group.resource_name, ad_group_criterion.keyword.text,
               ad_group_criterion.keyword.match_type, metrics.impressions,
               metrics.clicks, metrics.cost_micros, metrics.conversions
        FROM keyword_view
        WHERE campaign.id = {_campaign_id(campaign_id)} AND segments.date DURING {date_range}
    """
    rows = []
    for row in client.get_service("GoogleAdsService").search(customer_id=customer_id, query=query):
        rows.append({
            "keyword": row.ad_group_criterion.keyword.text,
            "match_type": row.ad_group_criterion.keyword.match_type.name,
            "ad_group": row.ad_group.resource_name,
            **_row_metrics(row),
        })
    return rows


def fetch_search_terms(client, customer_id, campaign_id, date_range="LAST_30_DAYS"):
    """The real searches people typed that triggered the ads."""
    query = f"""
        SELECT search_term_view.search_term, ad_group.resource_name, metrics.impressions,
               metrics.clicks, metrics.cost_micros, metrics.conversions
        FROM search_term_view
        WHERE campaign.id = {_campaign_id(campaign_id)} AND segments.date DURING {date_range}
    """
    rows = []
    for row in client.get_service("GoogleAdsService").search(customer_id=customer_id, query=query):
        rows.append({
            "term": row.search_term_view.search_term,
            "ad_group": row.ad_group.resource_name,
            **_row_metrics(row),
        })
    return rows


def _fits_business(business_description, terms):
    """Ask Claude which search terms a real customer of this business would type with buying
    intent. Falls back to the plain informational-word filter if the AI step fails."""
    plain = {t for t in terms if not INFORMATIONAL_PATTERN.search(t)}
    if not business_description or not plain:
        return plain
    try:
        client = require_api_key()
        response = client.messages.create(
            model=SEED_MODEL,
            max_tokens=800,
            thinking={"type": "disabled"},
            messages=[{"role": "user", "content": (
                "A business is described as: " + business_description + "\n\n"
                "Below are real Google searches that triggered its ads. Keep ONLY those typed by "
                "someone ready to hire, buy or book THIS business. Remove research or job searches, "
                "other kinds of business, and competitor names.\n\n"
                "Searches: " + ", ".join(sorted(plain)) + "\n\n"
                'Respond with ONLY valid JSON: {"keep": ["exact search", "..."]}'
            )}],
        )
        text_block = next(b for b in response.content if b.type == "text")
        keep = {k.strip().lower() for k in parse_claude_json(text_block).get("keep", []) if isinstance(k, str)}
        return {t for t in plain if t.lower() in keep}
    except (*AGENT_FAILURE_EXCEPTIONS, StopIteration, AttributeError):
        return plain


def build_suggestions(keyword_rows, term_rows, business_description=None):
    """Turn real performance into suggestions. Returns {"status", "total_clicks", "suggestions"}.
    status is "too_early" until the campaign has MIN_CLICKS_TO_JUDGE clicks; in that state
    nothing is paused or blocked, because there isn't enough evidence yet."""
    total_clicks = sum(r["clicks"] for r in keyword_rows)
    enough_data = total_clicks >= MIN_CLICKS_TO_JUDGE
    suggestions = []

    existing = {_dedupe_key(r["keyword"]) for r in keyword_rows}
    total_impr = sum(r["impressions"] for r in term_rows) or 0
    avg_ctr = (sum(r["clicks"] for r in term_rows) / total_impr) if total_impr else 0

    # 1. Search terms worth adding as keywords (good ones we missed).
    candidates = [
        r for r in term_rows
        if _dedupe_key(r["term"]) not in existing
        and (r["conversions"] > 0 or (r["clicks"] >= MIN_TERM_CLICKS_TO_ADD
                                      and r["impressions"] and r["clicks"] / r["impressions"] >= avg_ctr))
    ]
    fits = _fits_business(business_description, {r["term"] for r in candidates})
    for r in sorted(candidates, key=lambda r: (r["conversions"], r["clicks"]), reverse=True):
        if r["term"] in fits:
            converts = r["conversions"] > 0
            suggestions.append({
                "action": "ADD_KEYWORD",
                "target": r["term"],
                "match_type": "PHRASE",
                "ad_group": r["ad_group"],
                "why": (f"Real searchers typed this, it got {r['clicks']} clicks"
                        + (f" and {r['conversions']} conversions" if converts else "")
                        + " and it is not a keyword yet."),
            })

    # 2. Wasteful search terms -> negatives; 3. keyword verdicts. Only with enough data.
    if enough_data:
        wasteful = [
            r for r in term_rows
            if r["clicks"] >= MIN_TERM_CLICKS_NEGATIVE and r["conversions"] == 0 and r["cost_pkr"] > 0
        ]
        fitting = _fits_business(business_description, {r["term"] for r in wasteful})
        for r in wasteful:
            blocked = next((k["keyword"] for k in keyword_rows if negative_blocks_keyword(r["term"], "PHRASE", k["keyword"])), None)
            if blocked:
                continue   # never block a search that one of our keywords is meant to catch
            if r["term"] not in fitting:
                suggestions.append({
                    "action": "ADD_NEGATIVE",
                    "target": r["term"],
                    "match_type": "PHRASE",
                    "ad_group": r["ad_group"],
                    "why": f"Spent Rs. {r['cost_pkr']:,.0f} on {r['clicks']} clicks, no conversions, and it does not look like a buyer.",
                })
        for r in keyword_rows:
            if r["conversions"] > 0:
                suggestions.append({
                    "action": "KEEP_AND_GROW",
                    "target": r["keyword"],
                    "why": f"{r['conversions']} conversions from {r['clicks']} clicks -- give it more budget.",
                })
            elif r["clicks"] >= MIN_CLICKS_TO_PAUSE:
                suggestions.append({
                    "action": "PAUSE_KEYWORD",
                    "target": r["keyword"],
                    "why": f"{r['clicks']} clicks and Rs. {r['cost_pkr']:,.0f} spent with no conversions.",
                })

    return {
        "status": "ready" if enough_data else "too_early",
        "total_clicks": total_clicks,
        "message": (
            "Enough data to judge the keywords." if enough_data else
            f"Only {total_clicks} clicks so far. Wait until about {MIN_CLICKS_TO_JUDGE} clicks before "
            "pausing or blocking anything. Good new search terms can still be added."
        ),
        "suggestions": suggestions,
    }


def add_keywords(client, customer_id, additions, confirm=False):
    """Add suggested search terms to the campaign as keywords. Nothing is written unless
    confirm=True; with confirm=False the request is only validated by Google."""
    from google.ads.googleads.errors import GoogleAdsException  # noqa: F401  (raised to the caller)

    service = client.get_service("AdGroupCriterionService")
    ops = []
    for a in additions:
        op = client.get_type("AdGroupCriterionOperation")
        op.create.ad_group = a["ad_group"]
        op.create.status = client.enums.AdGroupCriterionStatusEnum.ENABLED
        op.create.keyword.text = a["target"]
        op.create.keyword.match_type = client.enums.KeywordMatchTypeEnum.PHRASE   # keywords are always Phrase match
        ops.append(op)
    if not ops:
        return []
    request = client.get_type("MutateAdGroupCriteriaRequest")
    request.customer_id = customer_id
    request.operations.extend(ops)
    request.validate_only = not confirm
    response = service.mutate_ad_group_criteria(request=request)
    return [r.resource_name for r in response.results] if confirm else ["validated only"] * len(ops)


def run(customer_id, campaign_id, business_description=None):
    client = load_google_ads_client()
    keywords = fetch_keyword_performance(client, customer_id, campaign_id)
    terms = fetch_search_terms(client, customer_id, campaign_id)
    result = build_suggestions(keywords, terms, business_description)

    os.makedirs("output", exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("Usage: python agents/optimization_agent.py <customer_id> <campaign_id>")
    out = run(sys.argv[1].replace("-", ""), sys.argv[2])
    print(out["message"])
    for s in out["suggestions"]:
        print(f"  {s['action']:14} {s['target']}  --  {s['why']}")
    print(f"Saved to {OUTPUT_PATH} (nothing was changed in Google Ads).")
