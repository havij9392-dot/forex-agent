from __future__ import annotations

import re

CURRENCY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "USD": ("u.s.", "united states", "america", "american", "federal reserve", "fed", "fomc",
            "powell", "treasury", "dollar", "nonfarm", "non-farm", "nfp", "washington"),
    "EUR": ("euro", "eurozone", "euro area", "ecb", "lagarde", "germany", "german", "france",
            "french", "italy", "italian", "spain", "spanish", "hicp"),
    "GBP": ("pound", "sterling", "boe", "bank of england", "bailey", "britain", "british",
            "united kingdom", "uk"),
    "JPY": ("yen", "boj", "bank of japan", "ueda", "japan", "japanese", "tokyo"),
    "CHF": ("franc", "snb", "swiss", "switzerland"),
    "AUD": ("aussie", "rba", "australia", "australian"),
    "NZD": ("kiwi", "rbnz", "new zealand"),
    "CAD": ("loonie", "boc", "bank of canada", "canada", "canadian"),
}

COUNTRY_BY_CURRENCY = {
    "USD": "United States", "EUR": "Euro Area", "GBP": "United Kingdom", "JPY": "Japan",
    "CHF": "Switzerland", "AUD": "Australia", "NZD": "New Zealand", "CAD": "Canada",
}

TOPIC_KEYWORDS: dict[str, tuple[str, ...]] = {
    "monetary_policy": ("interest rate", "rate decision", "rate cut", "rate hike", "monetary policy",
                        "fomc", "hawkish", "dovish", "quantitative easing", "quantitative tightening",
                        "stimulus", "balance sheet", "policy rate"),
    "inflation": ("inflation", "cpi", "ppi", "pce", "consumer prices", "producer prices",
                  "deflation", "disinflation"),
    "employment": ("nonfarm", "non-farm", "payrolls", "unemployment", "jobless", "claims",
                   "employment", "wages", "labor market", "labour market"),
    "growth": ("gdp", "economic growth", "recession", "retail sales", "industrial production",
               "durable goods"),
    "pmi": ("pmi", "ism", "purchasing managers"),
    "geopolitics": ("war", "sanctions", "tariff", "tariffs", "conflict", "military", "missile",
                    "opec", "trade deal", "trade war", "election"),
    "risk": ("vix", "risk-off", "risk off", "sell-off", "selloff", "safe haven", "flight to safety"),
    "prices": ("oil", "crude", "gold", "commodity", "commodities"),
}

SOURCE_CURRENCY = {
    "fed_press": "USD", "ecb_press": "EUR", "boj_whatsnew": "JPY",
}

HIGH_IMPACT_WORDS = ("rate decision", "interest rate", "cpi", "inflation", "nonfarm", "non-farm",
                     "payrolls", "gdp", "pmi", "monetary policy", "statement", "minutes",
                     "press conference")
CRISIS_WORDS = ("emergency", "surprise", "unexpected", "crisis", "war", "attack", "sanctions",
                "default", "shutdown", "tariff")
KEY_TOPICS = {"monetary_policy", "inflation", "employment"}


def matches(text: str, keyword: str) -> bool:
    if any(ch in keyword for ch in ". -/"):
        return keyword in text
    return re.search(rf"\b{re.escape(keyword)}\b", text) is not None


def classify_text(title: str, summary: str, source: str, tier: int) -> dict:
    text = f"{title} {summary}".lower()

    currencies = sorted(
        set(cur for cur, kws in CURRENCY_KEYWORDS.items() if any(matches(text, k) for k in kws))
        | ({SOURCE_CURRENCY[source]} if source in SOURCE_CURRENCY else set())
    )
    topics = sorted(
        topic for topic, kws in TOPIC_KEYWORDS.items() if any(matches(text, k) for k in kws)
    )
    countries = sorted({COUNTRY_BY_CURRENCY[c] for c in currencies})

    score = 1
    if tier == 1:
        score += 1
    if KEY_TOPICS.intersection(topics):
        score += 1
    if any(matches(text, k) for k in HIGH_IMPACT_WORDS):
        score += 1
    if any(matches(text, k) for k in CRISIS_WORDS):
        score += 1
    importance = max(1, min(5, score))

    return {
        "currencies": currencies,
        "countries": countries,
        "topics": topics,
        "importance": importance,
    }
