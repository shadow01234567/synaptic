"""
Shared helpers used across multiple Synaptic agents: stopword filtering,
JSON I/O, deterministic hash-based sampling (used by the mock/simulated
agents), and the Claude API response-parsing boilerplate (used by the
real-AI agents).
"""

import hashlib
import json
import os
import re

import anthropic

STOPWORDS = {
    "a", "an", "the", "and", "or", "for", "with", "of", "to", "is", "are",
    "that", "this", "in", "on", "at", "by", "we", "our", "your", "you",
    "it", "as", "be", "from", "will", "can", "has", "have", "who", "which",
    "both", "also", "just", "business",
}


def load_json(path, hint="Run the earlier agents first."):
    if not os.path.exists(path):
        raise FileNotFoundError(f"{path} not found. {hint}")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def hash_range(text, low, high):
    """Deterministic pseudo-value in [low, high], derived from an MD5 hash of text."""
    digest = hashlib.md5(text.encode()).hexdigest()
    return low + (int(digest[:4], 16) % (high - low + 1))


def parse_claude_json(text_block):
    """Extract and parse a JSON object from Claude's response text. Tolerates a
    fenced ```json block anywhere in the text (not just at the very start) and
    leading/trailing prose -- some models (e.g. Haiku) explain themselves before
    the JSON despite being told to respond with only JSON."""
    raw_text = text_block.text.strip()

    fence_match = re.search(r"```(?:json)?\s*\n?(.*?)```", raw_text, re.DOTALL)
    if fence_match:
        raw_text = fence_match.group(1).strip()

    if not raw_text.startswith("{"):
        start, end = raw_text.find("{"), raw_text.rfind("}")
        if start != -1 and end != -1 and end > start:
            raw_text = raw_text[start:end + 1]

    return json.loads(raw_text)


def require_api_key():
    """Return an Anthropic client, or raise RuntimeError with setup instructions."""
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set. Get a key from console.anthropic.com "
            "and set it as an environment variable before running this agent."
        )
    return anthropic.Anthropic(api_key=api_key)


# Exceptions an agent call can raise that mean "this agent failed, but the
# rest of the pipeline can still continue" -- as opposed to a bug.
AGENT_FAILURE_EXCEPTIONS = (RuntimeError, ValueError, anthropic.APIError)


def describe_agent_error(e):
    """Human-readable message for an agent failure, including real Claude API errors
    (rate limits, low credit balance, server errors) alongside our own RuntimeErrors."""
    if isinstance(e, anthropic.APIError):
        return f"Claude API error: {getattr(e, 'message', str(e))}"
    return str(e)


def match_geo_targets(client, names, country_code=None):
    """Match place names to Google Ads geo targets. Returns {lowercase name: (resource_name,
    canonical_name)} with one best match per name (preferring an actual City over districts
    and neighbourhoods). Names Google can't match are absent from the result."""
    if not names:
        return {}
    service = client.get_service("GeoTargetConstantService")
    request = client.get_type("SuggestGeoTargetConstantsRequest")
    request.locale = "en"
    if country_code:   # optional: leave unset to match places anywhere in the world
        request.country_code = country_code
    request.location_names.names.extend(names)
    best = {}
    for suggestion in service.suggest_geo_target_constants(request=request).geo_target_constant_suggestions:
        key = suggestion.search_term.lower()
        geo = suggestion.geo_target_constant
        is_city = geo.target_type == "City"
        if key not in best or (is_city and not best[key][2]):
            best[key] = (geo.resource_name, geo.canonical_name, is_city)
    return {k: (resource, canonical) for k, (resource, canonical, _) in best.items()}


def resolve_geo_constants(client, names, country_code=None):
    """Google Ads geo target constants (resource names) for place names; may be empty."""
    return [resource for resource, _ in match_geo_targets(client, names, country_code).values()]


GOOGLE_ADS_ENV_KEYS = {
    "developer_token": "GOOGLE_ADS_DEVELOPER_TOKEN",
    "client_id": "GOOGLE_ADS_CLIENT_ID",
    "client_secret": "GOOGLE_ADS_CLIENT_SECRET",
    "refresh_token": "GOOGLE_ADS_REFRESH_TOKEN",
    "login_customer_id": "GOOGLE_ADS_LOGIN_CUSTOMER_ID",
}


def load_google_ads_client(yaml_path="google-ads.yaml"):
    """Google Ads client from google-ads.yaml when it exists (local use), otherwise
    from GOOGLE_ADS_* environment variables (a hosted app's secrets). Raises a
    RuntimeError saying what is missing, so callers can show a clear message."""
    from google.ads.googleads.client import GoogleAdsClient

    if os.path.exists(yaml_path):
        return GoogleAdsClient.load_from_storage(yaml_path)

    config = {key: (os.environ.get(env) or "").strip().strip('"\'') for key, env in GOOGLE_ADS_ENV_KEYS.items()}
    missing = [GOOGLE_ADS_ENV_KEYS[k] for k, v in config.items() if not v]
    if missing:
        raise RuntimeError(
            "Google Ads Keyword Planner is not set up here. Missing " + ", ".join(missing)
            + " (or a google-ads.yaml file)."
        )
    config["use_proto_plus"] = True
    return GoogleAdsClient.load_from_dict(config)


def client_for_customer(customer_id, yaml_path="google-ads.yaml"):
    """Google Ads client that can reach customer_id. Real and test accounts sit under
    different manager accounts, so try the configured manager first and then every other
    account the login can see, keeping the first one that works."""
    client = load_google_ads_client(yaml_path)
    customer_id = str(customer_id).replace("-", "")
    candidates = [client.login_customer_id]
    for name in client.get_service("CustomerService").list_accessible_customers().resource_names:
        candidates.append(name.split("/")[-1])
    last_error = None
    for login in dict.fromkeys(c for c in candidates if c):
        client.login_customer_id = login
        try:   # a fresh service each time: the login header is fixed when a service is created
            list(client.get_service("GoogleAdsService").search(customer_id=customer_id, query="SELECT customer.id FROM customer"))
            return client
        except Exception as ex:   # wrong manager for this account -> try the next one
            last_error = ex
    raise RuntimeError(f"Cannot reach Google Ads account {customer_id} with this login. Is it linked to your manager account?") from last_error


def _search_tokens(text):
    """Lowercase words with a trailing plural 's' removed, so 'plumbers' matches 'plumber'."""
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in re.findall(r"[a-z0-9']+", text.lower())]


def negative_blocks_keyword(negative, match_type, keyword):
    """True when this negative keyword could stop ads showing for this keyword's searches.
    Deliberately strict -- it errs toward 'blocks' so a good keyword is never put at risk:
    BROAD blocks any search containing all of its words (in any order), PHRASE blocks its
    words in order, EXACT blocks only the identical search."""
    neg, kw = _search_tokens(negative), _search_tokens(keyword)
    if not neg or not kw:
        return False
    match_type = (match_type or "BROAD").upper()
    if match_type == "EXACT":
        return neg == kw
    # PHRASE and BROAD are both treated as "all the negative's words appear in the keyword"
    # (the stricter of the two for PHRASE), since word order can't be trusted in ad matching.
    return set(neg) <= set(kw)


def filter_conflicting_negatives(negatives, keywords):
    """Drop every negative keyword that could block a current keyword, plus duplicates.
    `negatives` are dicts with "keyword" and optional "match_type"; `keywords` are plain
    strings. Returns (safe_negatives, dropped) where dropped is [(negative, blocked_keyword)]."""
    safe, dropped, seen = [], [], set()
    for neg in negatives:
        text = str(neg.get("keyword", "")).strip()
        key = (" ".join(_search_tokens(text)), (neg.get("match_type") or "BROAD").upper())
        if not text or key in seen:
            continue
        seen.add(key)
        blocked = next((k for k in keywords if negative_blocks_keyword(text, neg.get("match_type"), k)), None)
        if blocked:
            dropped.append((neg, blocked))
        else:
            safe.append(neg)
    return safe, dropped
