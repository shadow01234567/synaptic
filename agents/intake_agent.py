"""
Intake Agent

Runs before the main pipeline. Collects the business description from the
owner, a short set of intake questions, and (optionally) their website --
fetched with Claude's real web_fetch tool -- then folds everything into a
single enriched business_description string, which is the shape every other
agent in the pipeline already expects.

Website fetching is best-effort: if it's skipped or fails, the pipeline
still runs on the description + question answers alone.
"""

import json
import os
import re
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agents._shared import AGENT_FAILURE_EXCEPTIONS, describe_agent_error, parse_claude_json, require_api_key

MODEL = "claude-haiku-4-5"
MAX_FETCH_USES = 3
PROFILE_PATH = os.path.join("output", "business_profile.json")

QUESTIONS = [
    ("product", "What do you sell, and what's your single most profitable product/service?"),
    ("ideal_customer", "Who is your ideal customer (age, location, income, interests)?"),
    ("geography", "What locations do you want to target (city, radius, nationwide, online-only)?"),
    ("budget", "What's your monthly ad budget?"),
    ("goal", "What's the goal -- sales, leads/calls, website traffic, app installs, foot traffic?"),
    ("differentiation", "What makes you different / why should someone pick you over competitors?"),
]

FETCH_PROMPT_TEMPLATE = """Fetch this business website and summarize it for someone about to run a Google Ads campaign for this business: {url}

Cover: what they sell, who they seem to target, any pricing or offers mentioned, service area/locations, and anything distinctive about their positioning. Be factual -- only report what's actually on the site. Keep it to a few sentences.
"""


def fetch_website_summary(url):
    """Use Claude's real web_fetch tool to pull the business website and
    summarize anything relevant to an ad campaign. Returns None on any
    failure -- this is a nice-to-have, not a blocker for the pipeline."""
    try:
        client = require_api_key()
    except RuntimeError as e:
        print(f"Website fetch skipped: {e}")
        return None

    prompt = FETCH_PROMPT_TEMPLATE.format(url=url)
    messages = [{"role": "user", "content": prompt}]
    tools = [{
        "type": "web_fetch_20260209",
        "name": "web_fetch",
        "max_uses": MAX_FETCH_USES,
        "allowed_callers": ["direct"],  # required for models below Sonnet 4.5+/Opus 4.5+, e.g. Haiku
    }]

    try:
        while True:
            response = client.messages.create(
                model=MODEL,
                max_tokens=1024,
                tools=tools,
                messages=messages,
            )
            if response.stop_reason == "pause_turn":
                messages = [
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": response.content},
                ]
                continue
            break
    except AGENT_FAILURE_EXCEPTIONS as e:
        print(f"Website fetch skipped: {describe_agent_error(e)}")
        return None

    text_blocks = [b for b in response.content if b.type == "text" and b.text.strip()]
    if not text_blocks:
        return None
    return text_blocks[-1].text.strip()


ANALYZE_PROMPT_TEMPLATE = """A business owner described their business for a Google Ads campaign:

"{description}"

Pull out what they already told us. Use null for anything not stated -- never guess.
Respond with ONLY valid JSON in this exact shape, no other text:
{{"business_type": "...", "product": "...", "ideal_customer": "...", "geography": "...", "goal": "...", "differentiation": "...", "budget_pkr": null}}
Use a plain number for budget_pkr (monthly, in Pakistani rupees) only if a budget was given.
"""


def parse_budget(text):
    """Turn answers like '30000', '30,000', 'Rs 30k' or '1.5 lakh' into a whole number, or None."""
    if not text:
        return None
    t = text.lower().replace(",", "")
    match = re.search(r"(\d+(?:\.\d+)?)\s*(k|lakh|lac|m)?", t)
    if not match:
        return None
    value = float(match.group(1))
    value *= {"k": 1_000, "lakh": 100_000, "lac": 100_000, "m": 1_000_000}.get(match.group(2), 1)
    return int(value) if value > 0 else None


def name_from_url(url):
    """Business name guess from a website address: 'https://www.sucoy-hvac.com/x' -> 'Sucoy Hvac'."""
    host = re.sub(r"^[a-z]+://", "", url.strip().lower()).split("/")[0]
    host = re.sub(r"^www\.", "", host)
    label = host.split(".")[0]
    return re.sub(r"[-_]+", " ", label).title() or "Business"


def check_locations(locations, mode="cities"):
    """Check every typed place against a real map so a typo or a wrong match is caught
    before any money is spent. Returns [{"input", "ok", "matched", "suspicious"}], where "matched" is the
    real place we found (shown to the owner to confirm) or None when nothing matched.
    Cities are matched the way Google Ads will target them; radius places use the map,
    which is more exact for neighbourhoods. Never raises."""
    from agents import campaign_agent
    from agents._shared import load_google_ads_client, match_geo_targets

    results = []
    google_matches = {}
    if mode == "cities":
        try:
            google_matches = match_geo_targets(load_google_ads_client(), locations)
        except Exception:
            google_matches = None   # no Google keys here (or Google unavailable): fall back to the map

    for i, name in enumerate(locations):
        matched = None
        if google_matches:
            hit = google_matches.get(name.lower())
            matched = hit[1] if hit else None
        elif google_matches is None or mode != "cities":
            try:
                if i:
                    time.sleep(1.1)   # the free map service allows about one request a second
                place = campaign_agent.lookup_place(name)
                matched = place["name"] if place else None
            except Exception:
                matched = None
        # A match sharing no word with what was typed (e.g. "DHA Lahore" -> Multan) is
        # probably the wrong place, so it is flagged for the owner to look at.
        words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if len(w) > 2]
        text = (matched or "").lower()
        suspicious = bool(matched) and not any(w in text for w in words)
        results.append({"input": name, "ok": bool(matched), "matched": matched, "suspicious": suspicious})
    return results


BUDGET_PROMPT_TEMPLATE = """A business will run a Google Ads Search campaign in Pakistan.

Business summary (from its website): {summary}
Target locations ({num_locations}): {locations}

Work out the business's niche, then recommend three MONTHLY ad budgets in Pakistani rupees (PKR): Starter, Recommended and Aggressive. Base them on typical cost-per-click and competition for this niche in Pakistan, and on how many locations are targeted (more locations need more budget). Starter must be enough to get a meaningful number of clicks, not a token amount. Give a one-sentence reason for each.

Respond with ONLY valid JSON in this exact shape, no other text:
{{"niche": "...", "options": [{{"label": "Starter", "monthly_pkr": 0, "reason": "..."}}, {{"label": "Recommended", "monthly_pkr": 0, "reason": "..."}}, {{"label": "Aggressive", "monthly_pkr": 0, "reason": "..."}}]}}
"""


def fallback_budget_options(num_locations):
    """Plain per-location tiers, used only when the AI recommendation is unavailable."""
    n = max(1, num_locations)
    return [
        {"label": "Starter", "monthly_pkr": 15000 * n, "reason": "Enough to test the campaign."},
        {"label": "Recommended", "monthly_pkr": 30000 * n, "reason": "A steady budget for most small businesses."},
        {"label": "Aggressive", "monthly_pkr": 60000 * n, "reason": "For fast growth and more competitive niches."},
    ]


BUDGET_CLICKS_PER_DAY = (("Starter", 5), ("Recommended", 15), ("Aggressive", 30))
MIN_MONTHLY_BUDGET = 6000   # Rs. -- about Rs. 200 a day, the least that is worth running
MAX_LOCATION_FACTOR = 5


def budgets_from_click_price(cpc, num_locations):
    """Three monthly budgets worked out from a real Google click price: how many clicks a
    day each tier buys at that price, scaled up for more locations."""
    factor = max(1, min(num_locations, MAX_LOCATION_FACTOR))
    options = []
    for label, clicks in BUDGET_CLICKS_PER_DAY:
        amount = max(MIN_MONTHLY_BUDGET, int(round(cpc * clicks * 30 * factor / 500.0) * 500))
        if options:   # at a very low click price the floor would make all tiers equal
            amount = max(amount, options[-1]["monthly_pkr"] * 2)
        options.append({
            "label": label,
            "monthly_pkr": amount,
            "reason": f"About {clicks} clicks a day at roughly Rs. {cpc:,.0f} per click (real Google price)"
                      + (f", across {factor} locations." if factor > 1 else "."),
        })
    return options


def recommend_budgets(site_summary, locations, cpc=None, niche=None):
    """Suggest three monthly budgets (PKR). When a real Google click price is known the
    amounts are worked out from it; otherwise Claude estimates them for the niche.
    Returns {"niche", "options", "source": "google"|"estimate"}; never raises."""
    if cpc:
        return {"niche": niche or "your business", "options": budgets_from_click_price(cpc, len(locations)), "source": "google"}

    fallback = {"niche": niche or "your business", "options": fallback_budget_options(len(locations)), "source": "estimate"}
    try:
        client = require_api_key()
        response = client.messages.create(
            model=MODEL,
            max_tokens=600,
            messages=[{"role": "user", "content": BUDGET_PROMPT_TEMPLATE.format(
                summary=site_summary, locations=", ".join(locations), num_locations=len(locations),
            )}],
        )
        text_block = next(b for b in response.content if b.type == "text")
        data = parse_claude_json(text_block)
        options = []
        for o in data.get("options", [])[:3]:
            amount = int(round(float(o["monthly_pkr"]) / 500.0) * 500)
            if amount <= 0:
                raise ValueError("non-positive budget")
            options.append({"label": str(o["label"]), "monthly_pkr": amount, "reason": str(o.get("reason", ""))})
        if len(options) != 3 or [o["monthly_pkr"] for o in options] != sorted(o["monthly_pkr"] for o in options):
            raise ValueError("unusable budget options")
        return {"niche": niche or str(data.get("niche") or "your business"), "options": options, "source": "estimate"}
    except (*AGENT_FAILURE_EXCEPTIONS, StopIteration, KeyError, TypeError):
        return fallback


REVIEW_PROMPT_TEMPLATE = """You are preparing a Google Ads Search campaign for a business.

Website summary: {summary}
Target locations: {locations}
Campaign goal: {goal}
Why it is better than competitors: {usp}

1. Write "niche": the business's niche in 2-4 words (for example "HVAC installation and repair").
2. Write "understood": two short plain sentences saying what this business does and who it serves, so the owner can confirm we got it right.
3. Ask up to {max_questions} clarifying questions, ONLY about things that are unclear AND would change the keywords, ads or targeting (for example: home visits or shop only, services offered, who the customers are). Do not ask about anything already answered above. If nothing important is unclear, return an empty list.
Each question needs 2 to 4 short answer options. The owner picks one, so do not include "Other" or "Not sure".

Respond with ONLY valid JSON in this exact shape, no other text:
{{"niche": "...", "understood": "...", "questions": [{{"question": "...", "options": ["...", "..."]}}]}}
"""

MAX_REVIEW_QUESTIONS = 3


def review_business(site_summary, locations, goal="", usp=""):
    """Claude's check of what we know about the business. Returns
    {"understood": str, "questions": [{"question", "options"}]}; never raises,
    and returns no questions if the AI step fails so the form is never blocked by it."""
    empty = {"niche": "", "understood": "", "questions": []}
    try:
        client = require_api_key()
        response = client.messages.create(
            model=MODEL,
            max_tokens=700,
            messages=[{"role": "user", "content": REVIEW_PROMPT_TEMPLATE.format(
                summary=site_summary,
                locations=", ".join(locations) or "not given",
                goal=goal or "not chosen yet",
                usp=usp or "not given",
                max_questions=MAX_REVIEW_QUESTIONS,
            )}],
        )
        text_block = next(b for b in response.content if b.type == "text")
        data = parse_claude_json(text_block)
        questions = []
        for q in data.get("questions", [])[:MAX_REVIEW_QUESTIONS]:
            options = [str(o) for o in q.get("options", []) if str(o).strip()][:4]
            if str(q.get("question", "")).strip() and len(options) >= 2:
                questions.append({"question": str(q["question"]).strip(), "options": options})
        niche = str(data.get("niche") or "").strip()
        if re.match(r"(?i)(unable|unknown|unclear|n/a|not )", niche):
            niche = ""
        return {"niche": niche, "understood": str(data.get("understood") or "").strip(), "questions": questions}
    except (*AGENT_FAILURE_EXCEPTIONS, StopIteration, KeyError, TypeError, AttributeError):
        return empty


def analyze_description(description):
    """Ask Claude which intake details the owner's description already contains.
    Returns a dict with the profile keys (None where unknown), or None on failure
    so callers can fall back to the fixed question list."""
    try:
        client = require_api_key()
        response = client.messages.create(
            model=MODEL,
            max_tokens=400,
            messages=[{"role": "user", "content": ANALYZE_PROMPT_TEMPLATE.format(description=description)}],
        )
        text_block = next(b for b in response.content if b.type == "text")
        data = parse_claude_json(text_block)
    except (*AGENT_FAILURE_EXCEPTIONS, StopIteration) as e:
        print(f"Smart intake skipped: {describe_agent_error(e) if isinstance(e, AGENT_FAILURE_EXCEPTIONS) else e}")
        return None

    keys = ["business_type", "product", "ideal_customer", "geography", "goal", "differentiation", "budget_pkr"]
    profile = {k: (data.get(k) or None) for k in keys}
    if profile["budget_pkr"] is not None:
        profile["budget_pkr"] = parse_budget(str(profile["budget_pkr"]))
    return profile


def ask_questions(known=None):
    """Ask only for the details we don't have yet. `known` maps question keys to values."""
    known = known or {}
    missing = [(k, q) for k, q in QUESTIONS if not known.get(k)]
    answers = dict(known)
    if not missing:
        return answers

    print()
    print("A few quick questions before we start (press Enter to skip any):")
    for key, question in missing:
        while True:
            answer = input(f"  {question} ").strip()
            if key == "budget" and answer and parse_budget(answer) is None:
                print("    Please enter the budget as a number, e.g. 30000 (or press Enter to skip).")
                continue
            break
        answers[key] = answer
    return answers


def save_profile(description, answers, website_url=None, clarifications=None):
    """Write the structured intake details to output/business_profile.json."""
    profile = {
        "description": description.strip(),
        "website": website_url or None,
        "product": answers.get("product") or None,
        "ideal_customer": answers.get("ideal_customer") or None,
        "geography": answers.get("geography") or None,
        "monthly_budget_pkr": parse_budget(str(answers.get("budget") or "")),
        "goal": answers.get("goal") or None,
        "differentiation": answers.get("differentiation") or None,
        "clarifications": clarifications or {},
    }
    os.makedirs("output", exist_ok=True)
    with open(PROFILE_PATH, "w", encoding="utf-8") as f:
        json.dump(profile, f, indent=2)
    return profile



OTHER_ANSWER = "Other (write your own)"


def ask_review_questions(review):
    """Terminal version of the dashboard's 'Claude checks' step: show what Claude
    understood, then ask each question as a numbered list with a write-your-own option."""
    if review.get("understood"):
        print()
        print(f"What I understood: {review['understood']}")
    answers = {}
    for q in review.get("questions", []):
        options = [*q["options"], OTHER_ANSWER]
        print()
        print(q["question"])
        for n, option in enumerate(options, start=1):
            print(f"  {n}. {option}")
        while True:
            choice = input(f"  Pick 1-{len(options)}: ").strip()
            if not (choice.isdigit() and 1 <= int(choice) <= len(options)):
                continue
            picked = options[int(choice) - 1]
            if picked == OTHER_ANSWER:
                picked = " ".join(input("  Your answer: ").split())[:200]
                if not picked:
                    continue
            answers[q["question"]] = picked
            break
    return answers


def build_business_description(description, answers, website_summary, clarifications=None):
    parts = [description.strip()]

    labeled = [
        ("Most profitable product/service", answers.get("product")),
        ("Ideal customer", answers.get("ideal_customer")),
        ("Target locations", answers.get("geography")),
        ("Monthly ad budget", answers.get("budget")),
        ("Campaign goal", answers.get("goal")),
        ("Differentiation from competitors", answers.get("differentiation")),
    ]
    detail_lines = [f"- {label}: {value}" for label, value in labeled if value]
    if detail_lines:
        parts.append("Additional details:\n" + "\n".join(detail_lines))

    if website_summary:
        parts.append(f"Website summary:\n{website_summary}")

    if clarifications:
        lines = [f"- {q} {a}" for q, a in clarifications.items()]
        parts.append("Extra details from the owner:\n" + "\n".join(lines))

    return "\n\n".join(parts)


def collect_business_context():
    description = input("Enter your business description: ").strip()
    website_url = input("Business website (optional, press Enter to skip): ").strip()

    website_summary = None
    if website_url:
        print("Fetching website...")
        website_summary = fetch_website_summary(website_url)
        if website_summary:
            print("Got it.")

    # Skip questions the description already answers; fall back to all six if the AI step fails.
    known = {}
    profile = analyze_description(description)
    if profile:
        known = {k: profile.get(k) for k in ("product", "ideal_customer", "geography", "goal", "differentiation")}
        if profile.get("budget_pkr"):
            known["budget"] = str(profile["budget_pkr"])

    answers = ask_questions(known)

    clarifications = {}
    if website_summary:
        clarifications = ask_review_questions(review_business(website_summary, [answers.get("geography") or ""], "", answers.get("differentiation") or ""))
    save_profile(description, answers, website_url, clarifications)

    return build_business_description(description, answers, website_summary, clarifications)


if __name__ == "__main__":
    print()
    print("=" * 60)
    print(collect_business_context())
    print("=" * 60)
