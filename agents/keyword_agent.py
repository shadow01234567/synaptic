"""
Keyword Agent (Phase 2)

Takes the business description (plus the owner's target locations and budget),
has Claude write the search phrases a real customer would type, and pulls real
keyword data for them from Google Ads Keyword Planner (GenerateKeywordIdeas):
real average monthly searches, competition level and top-of-page click prices
for the owner's own locations.

Only high-intent, conversion-focused keywords are kept: informational and
job-seeker searches are dropped, near-copies are merged, keywords that do not
fit the business are removed by Claude, and keywords whose click price is too
high for the daily budget are dropped.

No fabricated/hashed data is generated anywhere in this file.
"""

import json
import os
import re
import statistics
import sys

from google.ads.googleads.errors import GoogleAdsException
from google.auth.exceptions import GoogleAuthError

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents._shared import (
    AGENT_FAILURE_EXCEPTIONS, STOPWORDS, load_google_ads_client, parse_claude_json, require_api_key,
    resolve_geo_constants,
)

GOOGLE_ADS_YAML_PATH = "google-ads.yaml"
LANGUAGE_CONSTANT = "languageConstants/1000"       # English
GEO_TARGET_CONSTANT = "geoTargetConstants/2586"    # Pakistan (Google Ads)
OUTPUT_PATH = os.path.join("output", "keywords.json")
MAX_RESULTS = 30
SEED_MODEL = "claude-haiku-4-5"
DAILY_BUDGET_PER_KEYWORD = 60   # Rs. of daily budget needed to test one keyword properly
MIN_KEYWORDS = 5
MIN_CPC_SAMPLES = 3       # need at least this many priced keywords to trust a typical click price
COMMERCIAL_BOOST = 1.5
MIN_DAILY_CLICKS = 4        # a keyword must let the daily budget buy at least this many clicks
MIN_KEPT_AFTER_FILTER = 5   # never filter down to fewer keywords than this
RELEVANCE_CANDIDATES = 60
NUM_AI_SEEDS = 8

SOURCE_LABELS = {"google_ads": "Keyword Planner"}


def describe_source(source):
    return SOURCE_LABELS.get(source, source or "Unknown")


def keyword_score(idea):
    """Rank/sort value for a keyword idea, regardless of which real source produced it."""
    if idea.get("avg_monthly_searches") is not None:
        # Advertisers paying for a keyword is a real sign buyers search it, so keywords
        # with a Google click price rank above equally-popular ones without one.
        boost = COMMERCIAL_BOOST if idea.get("cpc_high_pkr") else 1
        return idea["avg_monthly_searches"] * boost
    if idea.get("relative_interest") is not None:
        return idea["relative_interest"]
    return 0


def extract_seed_keywords(business_description, max_seeds=15):
    # Bigrams are built per sentence, not across the whole text -- otherwise the
    # last word of one sentence gets glued to the first word of the next
    # (e.g. "...heating service. Business name: Sucoy..." -> bogus "service name").
    text = re.sub(r"https?://\S+", " ", business_description)
    sentences = re.split(r"[.\n]", text)

    unigrams = []
    bigrams = []
    for sentence in sentences:
        words = re.findall(r"[a-zA-Z']+", sentence.lower())
        significant = [w for w in words if w not in STOPWORDS and len(w) > 2]
        for w in significant:
            if w not in unigrams:
                unigrams.append(w)
        for i in range(len(significant) - 1):
            bigram = f"{significant[i]} {significant[i + 1]}"
            if bigram not in bigrams:
                bigrams.append(bigram)

    seeds = []
    for seed in bigrams + unigrams:
        if seed not in seeds:
            seeds.append(seed)
        if len(seeds) >= max_seeds:
            break
    return seeds


# ---------------------------------------------------------------------------
# Google Ads Keyword Planner (requires Basic Access)
# ---------------------------------------------------------------------------

def fetch_keyword_ideas_google_ads(seed_keywords, location_names=None):
    client = load_google_ads_client(GOOGLE_ADS_YAML_PATH)
    customer_id = client.login_customer_id

    keyword_plan_idea_service = client.get_service("KeywordPlanIdeaService")
    competition_enum = client.enums.KeywordPlanCompetitionLevelEnum

    request = client.get_type("GenerateKeywordIdeasRequest")
    request.customer_id = customer_id
    request.language = LANGUAGE_CONSTANT
    # Use the owner's own cities when Google can match them; otherwise worldwide.
    geo_constants = []
    if location_names:
        try:
            geo_constants = resolve_geo_constants(client, location_names)
        except GoogleAdsException as ex:
            print(f"Could not match locations, searching worldwide: {ex}")
    if geo_constants:   # no locations -> leave unset so Keyword Planner covers all countries
        request.geo_target_constants = geo_constants
    request.include_adult_keywords = False
    request.keyword_plan_network = (
        client.enums.KeywordPlanNetworkEnum.GOOGLE_SEARCH
    )
    request.keyword_seed.keywords.extend(seed_keywords)

    response = keyword_plan_idea_service.generate_keyword_ideas(request=request)

    ideas = []
    for result in response:
        metrics = result.keyword_idea_metrics
        ideas.append({
            "keyword": result.text,
            "avg_monthly_searches": metrics.avg_monthly_searches if metrics else None,
            "competition": (
                competition_enum(metrics.competition).name if metrics else None
            ),
            "relative_interest": None,
            # Typical top-of-page click price, in the account's currency (PKR); 0 = Google has no data.
            "cpc_low_pkr": round(metrics.low_top_of_page_bid_micros / 1_000_000, 1) if metrics else 0,
            "cpc_high_pkr": round(metrics.high_top_of_page_bid_micros / 1_000_000, 1) if metrics else 0,
            "source": "google_ads",
        })
    return ideas


def keyword_limit(monthly_budget):
    """How many keywords this budget can test properly. A small budget spread over many
    keywords tells you nothing, so start with a few and widen later using real results."""
    if not monthly_budget:
        return MAX_RESULTS
    return max(MIN_KEYWORDS, min(MAX_RESULTS, int((monthly_budget / 30) // DAILY_BUDGET_PER_KEYWORD)))


def filter_and_rank(ideas, top_n=MAX_RESULTS):
    filtered = [i for i in ideas if keyword_score(i) > 0]
    filtered.sort(key=keyword_score, reverse=True)
    return filtered[:top_n]


def _dedupe_key(keyword):
    """Same key for near-copies: 'plumbers near near me' == 'near me plumber'."""
    tokens = []
    for word in re.findall(r"[a-z0-9']+", keyword.lower()):
        word = word[:-1] if len(word) > 3 and word.endswith("s") else word
        if word in STOPWORDS or (tokens and tokens[-1] == word):
            continue
        tokens.append(word)
    return " ".join(sorted(set(tokens)))


def dedupe_ideas(ideas):
    """Keep only the best-scoring keyword from each group of near-copies."""
    best = {}
    for idea in ideas:
        key = _dedupe_key(idea["keyword"])
        if key not in best or keyword_score(idea) > keyword_score(best[key]):
            best[key] = idea
    return list(best.values())


INFORMATIONAL_PATTERN = re.compile(
    r"\b(how to|how do|what is|what are|why|meaning|definition|diy|do it yourself|free|"
    r"jobs?|careers?|hiring|salary|course|courses|training|tutorial|pdf|ppt|images?|"
    r"wikipedia|reddit|quora|youtube|video|videos|books?|syllabus|exam|interview)\b",
    re.IGNORECASE,
)


def drop_informational(ideas):
    """Remove searches that show research or job-seeking intent, not buying intent."""
    kept = [i for i in ideas if not INFORMATIONAL_PATTERN.search(i["keyword"])]
    return kept if len(kept) >= MIN_KEPT_AFTER_FILTER else ideas


def drop_unaffordable(ideas, monthly_budget):
    """Drop keywords whose click price is so high the daily budget buys fewer than
    4 clicks. Only uses real Google click prices; keywords with no price data stay.
    Skipped if it would leave too few keywords."""
    if not monthly_budget:
        return ideas
    max_cpc = (monthly_budget / 30) / MIN_DAILY_CLICKS
    kept = [i for i in ideas if not i.get("cpc_high_pkr") or i["cpc_high_pkr"] <= max_cpc]
    return kept if len(kept) >= MIN_KEPT_AFTER_FILTER else ideas


def select_high_intent_keywords(business_description, ideas):
    """Ask Claude to keep only high-intent, conversion-focused keywords that fit this
    business. Returns the ideas unchanged if the AI step fails or keeps too few."""
    candidates = ideas[:RELEVANCE_CANDIDATES]
    if len(candidates) <= MIN_KEPT_AFTER_FILTER:
        return ideas
    try:
        client = require_api_key()
        listing = ", ".join(i["keyword"] for i in candidates)
        response = client.messages.create(
            model=SEED_MODEL,
            max_tokens=1500,
            thinking={"type": "disabled"},
            messages=[{"role": "user", "content": (
                "A business is described as: " + business_description + "\n\n"
                "Below are candidate Google search keywords. Keep ONLY high-intent, "
                "conversion-focused keywords: searches by someone ready to hire, buy, book or "
                "call THIS business (service + location, 'near me', price/cost/quote, emergency, "
                "book/hire/order). Remove: informational or research searches (how to, what is, "
                "ideas, guides), job seekers, students, DIY, free-stuff seekers, keywords about "
                "other kinds of business, other cities the business does not serve, and "
                "competitor brand names.\n\n"
                "Candidates: " + listing + "\n\n"
                'Respond with ONLY valid JSON: {"keep": ["exact keyword", "..."]}'
            )}],
        )
        text_block = next(b for b in response.content if b.type == "text")
        keep = {k.strip().lower() for k in parse_claude_json(text_block).get("keep", []) if isinstance(k, str)}
    except (*AGENT_FAILURE_EXCEPTIONS, StopIteration, AttributeError) as e:
        print(f"Intent check skipped ({e}).")
        return ideas
    kept = [i for i in candidates if i["keyword"].lower() in keep]
    return kept if len(kept) >= MIN_KEPT_AFTER_FILTER else ideas


def generate_seed_keywords_with_claude(business_description, num=NUM_AI_SEEDS):
    """Ask Claude for search phrases a customer ready to buy would type, to seed Keyword Planner."""
    client = require_api_key()
    shape = (
        f"List {num} short Google search phrases (2-4 words each) that a customer who is "
        "ready to hire or buy from this business would type: commercial or transactional "
        "intent (service + location, 'near me', 'price', 'cost', 'book', 'hire', 'emergency'), "
        "not informational questions. Include the location only when the business is local. "
        "No brand names.\n"
    )
    prompt = (
        f"A business is described as: {business_description}\n\n"
        + shape +
        'Respond with ONLY valid JSON: {"seeds": ["...", "..."]}'
    )
    response = client.messages.create(
        model=SEED_MODEL,
        max_tokens=512,
        thinking={"type": "disabled"},
        messages=[{"role": "user", "content": prompt}],
    )
    text_block = next(b for b in response.content if b.type == "text")
    seeds = parse_claude_json(text_block).get("seeds", [])
    return [s.strip().lower() for s in seeds if isinstance(s, str) and s.strip()]


def typical_cpc_pkr(business_description, location_names=None):
    """Typical top-of-page click price (PKR) for this business's buying-intent searches,
    from real Keyword Planner data. Returns {"cpc": float or None, "samples": int}; the
    cpc is None when Google has no price data (common for small local keywords) or
    Keyword Planner is not available here. Never raises."""
    try:
        seeds = generate_seed_keywords_with_claude(business_description) or extract_seed_keywords(business_description)
        ideas = fetch_keyword_ideas_google_ads(seeds, location_names)
    except (*AGENT_FAILURE_EXCEPTIONS, GoogleAdsException, GoogleAuthError):
        return {"cpc": None, "samples": 0}
    ideas = drop_informational(ideas)
    prices = [(i["cpc_low_pkr"] + i["cpc_high_pkr"]) / 2 for i in ideas if i.get("cpc_high_pkr")]
    if len(prices) < MIN_CPC_SAMPLES:
        return {"cpc": None, "samples": len(prices)}
    return {"cpc": round(statistics.median(prices), 1), "samples": len(prices)}


def run(business_description, targeting=None, monthly_budget=None):
    seeds = extract_seed_keywords(business_description)
    # Word-splitting gives poor, unrelated seeds; AI-written phrases understand the
    # whole sentence. Falls back to word-splitting only if the AI step fails.
    try:
        ai_seeds = generate_seed_keywords_with_claude(business_description)
        if ai_seeds:
            seeds = ai_seeds
    except AGENT_FAILURE_EXCEPTIONS as e:
        print(f"AI seed phrases failed ({e}); using word-split seeds instead.")
    print(f"Seed keywords: {seeds}")

    location_names = (targeting or {}).get("locations") or []

    try:
        ideas = fetch_keyword_ideas_google_ads(seeds, location_names)
    except (GoogleAdsException, GoogleAuthError) as ex:
        print(f"Google Ads API error: {type(ex).__name__}")
        ideas = []
    except RuntimeError as ex:
        # Keyword Planner is the only keyword source, so surface a missing setup clearly --
        # but still write the (empty) output file so no stale keywords linger.
        print(ex)
        os.makedirs("output", exist_ok=True)
        with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
            json.dump([], f, indent=2)
        raise

    # Clean up: sort, merge near-copies, keep only high-intent keywords that fit the
    # business, then drop ones too expensive for the budget.
    # Low search numbers are fine -- local buying searches are small. Only drop keywords
    # Google gave no data for at all.
    ideas = [i for i in ideas if i.get("avg_monthly_searches") is not None]
    ideas.sort(key=keyword_score, reverse=True)
    ideas = dedupe_ideas(ideas)
    ideas = drop_informational(ideas)
    ideas.sort(key=keyword_score, reverse=True)
    ideas = select_high_intent_keywords(business_description, ideas)
    ideas = drop_unaffordable(ideas, monthly_budget)
    ranked = filter_and_rank(ideas, top_n=keyword_limit(monthly_budget))

    # Always write the file, even when empty -- otherwise a failed run leaves
    # downstream agents (and the dashboard) silently reading a stale
    # keywords.json left over from a previous, unrelated business description.
    os.makedirs("output", exist_ok=True)
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(ranked, f, indent=2)

    print(f"Saved {len(ranked)} high-intent keywords (limit {keyword_limit(monthly_budget)} for this budget) (real Google Keyword Planner data) to {OUTPUT_PATH}")
    return ranked


if __name__ == "__main__":
    description = input("Enter your business description: ")
    run(description)
