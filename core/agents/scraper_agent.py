"""
H.Huddair's Nexus-Pulse - Production Build
Agent Module: Deep Scraper & Tech-Stack Detector

Extracts real B2B contact emails, phones, and tech-stack from target domains.
Prioritises high-value estimating & tender contacts over generic mailboxes.

Search Discovery: Cascading multi-provider pipeline that is Railway cloud-resilient:
  Provider 1 — ddgs / duckduckgo-search Python library (DDGS().text, backend='lite' then 'html')
  Provider 2 — Bing Web Search HTML scraping (base64 URL unpack)
  Provider 3 — DuckDuckGo Lite HTTP POST (legacy fallback)

Zero-Seed Policy: Never returns hardcoded or fake lead data.
"""

from __future__ import annotations

import asyncio
import base64
import html
import logging
import os
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import urlparse, urljoin
from bs4 import BeautifulSoup
from dotenv import load_dotenv
import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
load_dotenv(PROJECT_ROOT / ".env", override=False)

from ..models import Lead, TechStack, EmailTier, ScrapedEmail
from .priority_finder import PriorityEmailFinder
from core.hygiene.lead_validator import LeadValidationFilter

logger = logging.getLogger("nexus.scraper")


class SerperAPIError(RuntimeError):
    """Raised when Serper.dev API returns an error status or error message."""
    pass


class MissingSerperApiKeyError(SerperAPIError):
    """Raised when SERPER_API_KEY is missing in env or .env."""
    pass

# ---------------------------------------------------------------------------
# Try modern `ddgs` package first, fall back to legacy `duckduckgo_search`
# ---------------------------------------------------------------------------
_DDGS = None
try:
    from ddgs import DDGS as _DDGS_import  # type: ignore
    _DDGS = _DDGS_import
    logger.info("[DDGS] Loaded via `ddgs` package (v9+)")
except ImportError:
    try:
        from duckduckgo_search import DDGS as _DDGS_import  # type: ignore
        _DDGS = _DDGS_import
        logger.info("[DDGS] Loaded via legacy `duckduckgo_search` package")
    except ImportError:
        logger.warning("[DDGS] Neither `ddgs` nor `duckduckgo_search` available — Provider 1 disabled")


# ---------------------------------------------------------------------------
# Regexes
# ---------------------------------------------------------------------------
EMAIL_REGEX = re.compile(
    r'[a-zA-Z0-9_.+-]+(?:\s*\[at\]\s*|\s*\(at\)\s*|@)[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+'
)
PHONE_REGEX = re.compile(
    r'(?:\+?\d{1,4}[-.\\s]?)?(?:\(\d{2,5}\)[-.\\s]?)?\d{3,5}[-.\\s]?\d{3,5}'
)

# ---------------------------------------------------------------------------
# Domains that are search engines, social networks, or aggregate directories
# (never valid B2B leads)
# ---------------------------------------------------------------------------
DISCARD_DOMAINS = {
    "google.", "duckduckgo.", "bing.", "yahoo.", "microsoft.",
    "facebook.", "instagram.", "twitter.", "x.com", "linkedin.",
    "youtube.", "wikipedia.", "wikimedia.", "reddit.", "amazon.", "apple.",
    "github.", "pinterest.", "tiktok.", "medium.", "quora.", "zhihu.",
    "tripadvisor.", "yelp.", "w3schools.", "stackoverflow.", "t.me", "whatsapp.",
    "wixpress.com", "sentry-next.wixpress.com", "sentry.io",
    "lexisnexis.com", "m-w.com", "f6s.com", "imdb.com", "rottentomatoes.com",
    "yellowpages.", "houzz.", "checkatrade.", "bark.com",
    "buildzoom.", "blockrenovation.", "govdelivery.", "homeadvisor.",
    "angi.com", "angieslist.", "thumbtack.", "porch.com", "networx.",
    "expertise.com", "upcity.", "goodfirms.", "thomasnet.", "manta.com",
    "kompass.", "bizapedia.", "opencorporates.",
    "clutch.co", "trustpilot.", "glassdoor.", "indeed.", "example.com",
    "aeroleads.", "hunter.io", "apollo.io", "openai.", "chatgpt.",
    "slideshare.", "scribd.", "baidu.", "carigold.", "meta.com", "threads.net",
    "merriam-webster.", "dictionary.", "thefreedictionary.", "vocabulary.com",
    "cambridge.org", "collinsdictionary.", "oxfordlearnersdictionaries.", "britannica.",
    "rozee.pk", "mustakbil.com", "olx.com", "olx.com.pk", "daraz.pk", "zameen.com", "graana.com", "pakwheels.com",
}

# Junk email domains / prefixes handled by LeadValidationFilter but also
# enforced explicitly here as a fast path:
JUNK_EMAIL_PREFIXES = (
    # True system/daemon/junk addresses only — do NOT block legitimate B2B contacts
    # like privacy@, support@, admin@, press@, careers@ which are real business emails
    "noreply", "no-reply", "webmaster", "sentry", "mailer-daemon",
    "donotreply", "do-not-reply", "bounce", "example", "test",
    "demo", "sample", "placeholder", "postmaster", "hostmaster", "abuse",
    "unsubscribe", "optout", "opt-out", "notifications", "alerts",
)
JUNK_EMAIL_DOMAINS = {
    "example.com", "email.com", "sample.com", "domain.com", "test.com",
    "company.com", "yourdomain.com", "mydomain.com",
    "facebook.com", "linkedin.com", "yelp.com",
    "yellowpages.com", "houzz.com", "checkatrade.com", "bark.com",
}

# ---------------------------------------------------------------------------
# Realistic desktop browser headers for all outbound HTTP requests
# ---------------------------------------------------------------------------
_UA_POOL = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:131.0) Gecko/20100101 Firefox/131.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36 Edg/129.0.0.0",
]
_ua_index = 0

def _rotated_headers(accept_language: str = "en-US,en;q=0.9") -> Dict[str, str]:
    global _ua_index
    ua = _UA_POOL[_ua_index % len(_UA_POOL)]
    _ua_index += 1
    return {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": accept_language,
        "Accept-Encoding": "gzip, deflate",
        "DNT": "1",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Ch-Ua": '"Chromium";v="130", "Not?A_Brand";v="99"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
    }

DEFAULT_HEADERS = _rotated_headers()

# ---------------------------------------------------------------------------
# Contact subpage discovery keywords (multilingual & global)
# ---------------------------------------------------------------------------
CONTACT_SUBPAGE_KEYWORDS = [
    "kontakt", "contact", "impressum", "about", "ueber-uns", "uber-uns",
    "ansprechpartner", "team", "our-team", "leadership", "people", "staff", "mentions", "mentions-legales", "legal",
    "contacto", "contatti", "contacts", "direction", "firmensitz", "standort", "imprint",
    "qui-sommes-nous", "chi-siamo", "quienes-somos", "fale-conosco", "faleconosco", "over-ons",
    "equipo", "management", "directors", "inquiries", "enquiries", "location", "sede",
    "estimating", "estimate", "bids", "bidding", "tenders", "tender", "quote", "get-a-quote", "request-quote", "rfp",
    "privacy", "privacy-policy", "terms", "terms-of-service", "datenschutz", "policy",
]
COMMON_SUBPATHS = [
    "/contact", "/contact/", "/contact-us", "/contact-us/",
    "/about", "/about-us", "/about-us/", "/about/",
    "/team", "/team/", "/our-team", "/our-team/",
    "/kontakt", "/kontakt/", "/impressum", "/impressum/",
    "/contacto", "/contacto/", "/contatti", "/contatti/",
    "/contactez-nous", "/contactez-nous/",
    "/imprint", "/imprint/", "/legal", "/legal/",
    "/contato", "/contato/", "/over-ons", "/over-ons/",
    # Privacy & legal pages frequently contain real business email addresses
    "/privacy-policy", "/privacy-policy/", "/privacy", "/privacy/",
    "/terms", "/terms/", "/terms-of-service", "/terms-of-service/",
    "/terms-of-use", "/terms-of-use/",
    "/legal/privacy", "/legal/privacy/",
    "/gdpr", "/gdpr/", "/data-protection", "/data-protection/",
]


# ===========================================================================
# Tech-Stack Detector (unchanged)
# ===========================================================================
class TechStackDetector:
    """Detects website CMS, frameworks, analytics, CDN, and marketing stacks."""

    SIGNATURES = {
        "cms": {
            "WordPress": [r"wp-content", r"wp-includes", r"name=\"generator\" content=\"WordPress"],
            "Webflow": [r"assets\.website-files\.com", r"data-wf-site", r"Webflow"],
            "Shopify": [r"cdn\.shopify\.com", r"Shopify\.shop"],
            "Wix": [r"wix\.com", r"wix-warmup-data", r"_wixStaticPath"],
            "Squarespace": [r"squarespace\.com", r"static1\.squarespace\.com"],
            "Drupal": [r"Drupal\.settings", r"sites/default/files"],
            "Joomla": [r"media/jui", r"joomla!"],
            "HubSpot CMS": [r"hs-scripts\.com", r"hs-content-id"]
        },
        "frontend_frameworks": {
            "Next.js": [r"/_next/static", r"__NEXT_DATA__"],
            "React": [r"react\.production\.min\.js", r"_reactListening", r"react-root"],
            "Vue.js": [r"vue\.runtime", r"vue\.global", r"data-v-[a-z0-9]"],
            "Nuxt.js": [r"/_nuxt/", r"__NUXT__"],
            "Angular": [r"ng-version", r"zone\.js"],
            "Tailwind CSS": [r"tailwind", r"border-t-transparent"],
            "Bootstrap": [r"bootstrap(?:\.min)?\.css", r"bootstrap(?:\.bundle)?\.js"],
            "jQuery": [r"jquery(?:\.min)?\.js"]
        },
        "crm_and_marketing": {
            "HubSpot": [r"js\.hs-scripts\.com", r"js\.hubspot\.com", r"hbspt\.forms"],
            "Salesforce": [r"pardot\.com", r"salesforce\.com"],
            "Google Analytics 4": [r"googletagmanager\.com/gtag/js\?id=G-", r"gtag\('config',\s*'G-"],
            "Google Tag Manager": [r"googletagmanager\.com/gtm\.js\?id=GTM-"],
            "Hotjar": [r"static\.hotjar\.com"],
            "Klaviyo": [r"static\.klaviyo\.com"],
            "Mailchimp": [r"chimpstatic\.com", r"list-manage\.com"],
            "Intercom": [r"widget\.intercom\.io"]
        },
        "web_server_and_cdn": {
            "Cloudflare": [r"cloudflare", r"cf-ray", r"cdnjs\.cloudflare\.com"],
            "AWS CloudFront": [r"cloudfront\.net"],
            "Vercel": [r"vercel\.app", r"x-vercel-id"],
            "Netlify": [r"netlify"],
            "Nginx": [r"nginx"],
            "Apache": [r"apache"]
        }
    }

    @classmethod
    def detect(cls, html_text: str, headers: Optional[Dict[str, str]] = None) -> TechStack:
        headers = headers or {}
        header_str = " ".join(f"{k}: {v}" for k, v in headers.items())
        combined_text = f"{header_str}\n{html_text}"
        stack = TechStack()
        raw_detected: Set[str] = set()
        for category, signatures in cls.SIGNATURES.items():
            for tech_name, patterns in signatures.items():
                for pat in patterns:
                    if re.search(pat, combined_text, re.IGNORECASE):
                        getattr(stack, category).append(tech_name)
                        raw_detected.add(tech_name)
                        break
        server_header = headers.get("server", "").lower()
        if "cloudflare" in server_header and "Cloudflare" not in stack.web_server_and_cdn:
            stack.web_server_and_cdn.append("Cloudflare")
            raw_detected.add("Cloudflare")
        if "nginx" in server_header and "Nginx" not in stack.web_server_and_cdn:
            stack.web_server_and_cdn.append("Nginx")
            raw_detected.add("Nginx")
        if "apache" in server_header and "Apache" not in stack.web_server_and_cdn:
            stack.web_server_and_cdn.append("Apache")
            raw_detected.add("Apache")
        stack.raw_technologies = sorted(list(raw_detected))
        return stack


# ===========================================================================
# Serper.dev Country & Language Mapping
# ===========================================================================
SERPER_COUNTRY_CODES: Dict[str, str] = {
    "pakistan": "pk",
    "germany": "de",
    "deutschland": "de",
    "united kingdom": "gb",
    "uk": "gb",
    "great britain": "gb",
    "england": "gb",
    "united states": "us",
    "usa": "us",
    "canada": "ca",
    "australia": "au",
    "france": "fr",
    "italy": "it",
    "spain": "es",
    "netherlands": "nl",
    "switzerland": "ch",
    "austria": "at",
    "belgium": "be",
    "united arab emirates": "ae",
    "uae": "ae",
    "saudi arabia": "sa",
    "qatar": "qa",
    "singapore": "sg",
    "malaysia": "my",
    "india": "in",
    "brazil": "br",
    "mexico": "mx",
    "turkey": "tr",
    "poland": "pl",
    "sweden": "se",
    "norway": "no",
    "denmark": "dk",
    "finland": "fi",
    "ireland": "ie",
    "new zealand": "nz",
    "south africa": "za",
    "china": "cn",
    "japan": "jp",
}

SERPER_LANGUAGE_CODES: Dict[str, str] = {
    "pk": "en",
    "de": "de",
    "at": "de",
    "ch": "de",
    "gb": "en",
    "us": "en",
    "ca": "en",
    "au": "en",
    "fr": "fr",
    "be": "fr",
    "it": "it",
    "es": "es",
    "mx": "es",
    "nl": "nl",
    "ae": "en",
    "sa": "ar",
    "qa": "ar",
    "sg": "en",
    "my": "en",
    "in": "en",
    "br": "pt",
    "tr": "tr",
    "pl": "pl",
    "se": "sv",
    "no": "no",
    "dk": "da",
    "fi": "fi",
}

def resolve_serper_gl(country: str) -> str:
    c = (country or "").strip().lower()
    return SERPER_COUNTRY_CODES.get(c, "us")

def resolve_serper_hl(country: str) -> str:
    gl = resolve_serper_gl(country)
    return SERPER_LANGUAGE_CODES.get(gl, "en")


# ===========================================================================
# SearchDiscoveryAgent — Serper.dev Fast Lead Discovery Engine
# ===========================================================================
def _normalize_phone(raw_phone: Optional[str]) -> str:
    """Decodes URL-encoded phone strings (e.g. %2B61...) and strips tel: prefixes cleanly."""
    if not raw_phone:
        return ""
    p = urllib.parse.unquote(str(raw_phone).strip())
    if p.lower().startswith("tel:"):
        p = p[4:].strip()
    p = p.split("?")[0].strip()
    p = re.sub(r"\s+", " ", p).strip()
    return p


def _dedupe_phones(phones: List[str]) -> List[str]:
    """Decodes, normalizes, and deduplicates phone numbers by normalized trailing digits."""
    seen: Set[str] = set()
    cleaned: List[str] = []
    for raw in phones or []:
        p = _normalize_phone(str(raw or ""))
        if not p or p.upper() == "N/A":
            continue
        digits = re.sub(r"\D", "", p)
        if len(digits) < 7 or len(digits) > 15:
            continue
        key = digits[-10:] if len(digits) >= 10 else digits
        if key not in seen:
            seen.add(key)
            cleaned.append(p)
    return cleaned


_LINKEDIN_NON_COMPANY_DOMAINS = (
    "glassdoor.", "indeed.", "ziprecruiter.", "zoominfo.", "mapquest.", "yellowpages.",
    "yelp.", "bbb.org", "dnb.com", "owler.com", "crunchbase.com", "wikipedia.org",
    "reddit.com", "bloomberg.com", "apollo.io", "rocketreach.", "lusha.com",
    "signalhire.com", "contactout.com", "thebluebook.com", "linkedin.com", "facebook.com",
    "instagram.com", "x.com", "twitter.com", "youtube.com",
    "buildzoom.", "blockrenovation.", "govdelivery.", "homeadvisor.", "angi.", "angieslist.",
    "thumbtack.", "porch.com", "networx.", "expertise.com", "upcity.", "thomasnet.", "manta.com",
)


def _domain_matches_company(company_name: str, cand_url: str) -> bool:
    """Checks candidate external website is not a directory/aggregator and relates to company name."""
    if not cand_url:
        return False
    low_u = cand_url.lower()
    if any(b in low_u for b in _LINKEDIN_NON_COMPANY_DOMAINS):
        return False
    if any(b in low_u for b in DISCARD_DOMAINS):
        return False
    dom = urlparse(low_u).netloc.replace("www.", "").split(":")[0]
    if not dom:
        return False
    stop = {"inc", "llc", "ltd", "corp", "corporation", "co", "company", "group", "the", "and", "services", "solutions", "commercial", "builders", "contracting"}
    tokens = [t for t in re.findall(r"[a-z0-9]{2,}", (company_name or "").lower()) if t not in stop]
    if not tokens:
        return True
    dom_alpha = re.sub(r"[^a-z0-9]", "", dom.split(".")[0])
    if any(tok in dom_alpha or (len(dom_alpha) >= 4 and dom_alpha in tok) for tok in tokens if len(tok) >= 3):
        return True
    # Match initials/acronym (e.g. "Apex Mechanical Group" -> amg / amech) or numeric suffix + prefix
    initials = "".join(t[0] for t in tokens if t)
    if len(initials) >= 2 and initials in dom_alpha:
        return True
    if any(len(t) >= 4 and t[:4] in dom_alpha for t in tokens):
        return True
    return False


class SearchDiscoveryAgent:
    """
    High-Speed Autonomous B2B Lead Discovery Engine powered by Serper.dev JSON APIs.
    Endpoints:
      - https://google.serper.dev/places (Google Places / Verified Local Commercial Businesses)
      - https://google.serper.dev/search (Google Organic Commercial Web Search)
    Authenticated via header 'X-API-KEY' loaded from SERPER_API_KEY (.env / os.environ).

    Features:
      - Resilient HTTP timeouts (15s) with exponential backoff retries on transient errors
      - Continual query and pagination expansion for exact lead quota fulfillment (1-100)
      - Instant cancellation checks between calls to halt execution without hanging
      - Automatic directory, social network, and aggregator exclusion
      - Zero-Seed Policy: 100% real leads from live web sources; zero dummy/mock data.
    """

    def __init__(
        self,
        timeout_seconds: float = 15.0,
        serper_api_key: Optional[str] = None,
        query_mode: Optional[str] = None,
    ):
        self.timeout = max(float(timeout_seconds or 15.0), 10.0)
        self._api_key = serper_api_key
        self._configured_query_mode = query_mode
        self._free_tier_fallback_active = False
        self.discovered_metadata: Dict[str, Dict[str, Any]] = {}
        self._executed_places_queries: Set[Tuple[str, str]] = set()
        self._executed_search_pages: Set[Tuple[str, str, int]] = set()

    @property
    def query_mode(self) -> str:
        """
        Reads SERPER_QUERY_MODE from constructor, environment, or .env.
        Allowed values: 'auto' (default), 'simple', 'advanced'.
        """
        if self._configured_query_mode and self._configured_query_mode.strip():
            mode = self._configured_query_mode.strip().lower()
        else:
            try:
                load_dotenv(PROJECT_ROOT / ".env", override=False)
            except Exception:
                pass
            mode = os.environ.get("SERPER_QUERY_MODE", "auto").strip().lower()
        if mode not in ("auto", "simple", "advanced"):
            mode = "auto"
        return mode

    @property
    def is_simple_mode(self) -> bool:
        """True if explicitly configured for simple queries or auto-fallback is active."""
        return self.query_mode == "simple" or (self.query_mode == "auto" and self._free_tier_fallback_active)

    @classmethod
    def to_simple_query(cls, query: str) -> str:
        """
        Converts an advanced search query into a clean, simple search query
        for Serper.dev free-tier accounts without boolean operators or syntax restrictions.
        Strips quotes, parentheses, OR/AND operators, site:/inurl:/mailto: prefixes, and special symbols.
        """
        if not query:
            return ""
        q = str(query)
        # Keep target domain/path tokens for thebluebook.com and linkedin.com/in or /company in simple mode
        _protected_tokens: Dict[str, str] = {}

        def _protect_domain_path(m: re.Match) -> str:
            tok = m.group(1)
            key = f"__NPPATH{len(_protected_tokens)}__"
            _protected_tokens[key] = tok
            return f" {key} "

        q = re.sub(
            r'(?:\bsite:)?(?:https?://)?(?:www\.)?(thebluebook\.com(?:/iProView)?|linkedin\.com(?:/in|/company)?)\S*',
            _protect_domain_path,
            q,
            flags=re.IGNORECASE,
        )
        # Strip other operators like site:..., inurl:..., intitle:..., filetype:..., mailto:...
        q = re.sub(r'(?:^|\s)[+-]?(?:site|inurl|intitle|filetype|mailto):[^\s\)]+', ' ', q, flags=re.IGNORECASE)
        q = re.sub(r'\b(?:site|inurl|intitle|filetype|mailto):[^\s\)]+', '', q, flags=re.IGNORECASE)
        # Strip standalone "mailto:"
        q = re.sub(r'["\']?mailto:?["\']?', '', q, flags=re.IGNORECASE)
        # Convert prefix@ patterns like "info@" or "contact@" cleanly without gluing words
        q = re.sub(r'([a-zA-Z0-9._+-]+)@(?=[\s"\'\)]|$)', r'\1 email ', q)
        # Convert standalone "@" or (@) to " email "
        q = re.sub(r'["\']?@["\']?', ' email ', q)
        # Strip boolean keywords OR, AND, NOT
        q = re.sub(r'\b(?:OR|AND|NOT)\b', ' ', q, flags=re.IGNORECASE)
        # Strip quotes, curly quotes, parentheses, brackets, ampersands, and wildcards
        q = re.sub(r'["\'\u201c\u201d\u2018\u2019\(\)\[\]\{\}\*&]', ' ', q)
        # Strip colons, semicolons, pipe symbols, slashes, punctuation operators
        q = re.sub(r'[:;\|/\\~^,?!#$%=]', ' ', q)
        # Strip leading search inclusion/exclusion +/- operators on standalone tokens
        q = re.sub(r'(?:^|\s)[+-]+(?=[a-zA-Z0-9])', ' ', q)
        # Restore protected directory/social path tokens with their slash intact
        for _pk, _pv in _protected_tokens.items():
            q = q.replace(_pk, _pv)
        # Collapse multiple spaces
        q = " ".join(q.split())
        return q.strip()

    @staticmethod
    def is_free_tier_error(resp_status: int, resp_text: str) -> bool:
        """Detects whether an HTTP 400 response from Serper indicates free-tier query pattern restrictions."""
        if resp_status != 400:
            return False
        txt = resp_text.lower()
        if "free" in txt and ("account" in txt or "plan" in txt or "tier" in txt):
            return True
        if "query pattern" in txt or "pattern not allowed" in txt:
            return True
        if "not allowed for free" in txt:
            return True
        return False

    def get_api_key(self) -> str:
        """Reads SERPER_API_KEY from environment or .env without hardcoding."""
        if self._api_key and self._api_key.strip():
            return self._api_key.strip()
        try:
            load_dotenv(PROJECT_ROOT / ".env", override=False)
        except Exception:
            pass
        return os.environ.get("SERPER_API_KEY", "").strip()

    def check_api_key(self) -> str:
        """Verifies SERPER_API_KEY is present; raises explicit MissingSerperApiKeyError if missing."""
        key = self.get_api_key()
        if not key:
            raise MissingSerperApiKeyError(
                "SERPER_API_KEY is not configured in .env or environment variables. "
                "Please add a valid Serper.dev API key to enable live lead discovery."
            )
        return key

    # ------------------------------------------------------------------
    # URL cleaning & validation helpers
    # ------------------------------------------------------------------
    @classmethod
    def clean_candidate_url(
        cls,
        raw_url: str,
        workspace_mode: str = "google",
        linkedin_target_type: str = "",
    ) -> Optional[str]:
        """Validates, unpacks, and normalises a raw search result URL for the target workspace_mode."""
        if not raw_url:
            return None
        mode = (workspace_mode or "google").strip().lower()

        # DuckDuckGo redirect /uddg=
        if "uddg=" in raw_url:
            raw_url = urllib.parse.unquote(raw_url.split("uddg=")[1].split("&")[0])

        # Bing redirect /ck/a?!...&u=a1<base64>
        if "bing.com/ck/a" in raw_url and "u=a1" in raw_url:
            try:
                u_param = raw_url.split("u=a1")[1].split("&")[0]
                # Proper base64 padding
                u_param += "=" * ((4 - len(u_param) % 4) % 4)
                raw_url = base64.urlsafe_b64decode(u_param).decode("utf-8", errors="ignore")
            except Exception:
                pass

        # Yahoo redirect /RU=.../RK=
        if "r.search.yahoo.com" in raw_url and "/RU=" in raw_url:
            try:
                ru_param = raw_url.split("/RU=")[1].split("/RK=")[0]
                raw_url = urllib.parse.unquote(ru_param)
            except Exception:
                pass

        # Google redirect /url?q=...
        if "google.com/url" in raw_url and "q=" in raw_url:
            try:
                raw_url = urllib.parse.unquote(raw_url.split("q=")[1].split("&")[0])
            except Exception:
                pass

        if not raw_url.startswith("http://") and not raw_url.startswith("https://"):
            return None

        parsed = urlparse(raw_url)
        domain = parsed.netloc.lower().replace("www.", "").split(":")[0]
        if not domain:
            return None

        # Mode-specific URL handling: preserve full profile/company URLs for Bluebook and LinkedIn
        if mode == "bluebook":
            if "thebluebook.com" not in domain:
                return None
            clean_path = parsed.path or ""
            query_str = f"?{parsed.query}" if parsed.query else ""
            return f"{parsed.scheme}://{parsed.netloc}{clean_path}{query_str}"

        if mode == "linkedin":
            if "linkedin.com" not in domain:
                return None
            clean_path = (parsed.path or "").rstrip("/")
            low_p = clean_path.lower()
            if "/in/" not in low_p and "/company/" not in low_p:
                return None
            lt = (linkedin_target_type or "").strip().lower()
            if lt in ("company", "companies", "organization", "business", "agency", "general contractor", "subcontractor", "contractor") and "/company/" not in low_p:
                return None
            # Trim extra subpaths like /about, /posts, /jobs, /people so canonical profile/company URL is preserved
            m_li = re.match(r'^/(in|company)/([^/?#]+)', clean_path, flags=re.IGNORECASE)
            canon_path = f"/{m_li.group(1).lower()}/{m_li.group(2)}" if m_li else clean_path
            return f"https://www.linkedin.com{canon_path}"

        if any(d in domain for d in DISCARD_DOMAINS):
            return None

        # Filter out placeholder seed domains (like example-contractor.de)
        if (
            domain.startswith("example-")
            or domain == "example.com"
            or domain.endswith(".example.com")
            or domain.startswith("example.")
            or domain.endswith(".example")
            or "example-contractor" in domain
            or domain.startswith("test-")
            or domain.startswith("dummy-")
            or domain == "test.com"
        ):
            return None

        # Filter out off-niche media, magazine, blog, directory domains
        try:
            is_off, _ = LeadValidationFilter.is_off_niche_domain(domain)
            if is_off:
                return None
        except Exception:
            pass

        # Delegate .gov/.edu/.mil and system tracker blocks to LeadValidationFilter
        try:
            is_allowed, _ = LeadValidationFilter.check_role_and_domain_blocker("check@" + domain, domain)
            if not is_allowed:
                return None
        except Exception:
            pass

        return f"{parsed.scheme}://{parsed.netloc}"

    @classmethod
    def sanitize_search_query(cls, query: str) -> str:
        """Sanitises search query string."""
        cleaned = re.sub(r'["()]', '', query)
        cleaned = re.sub(r'\bOR\b', '', cleaned)
        cleaned = re.sub(r'site:\S+', '', cleaned)
        cleaned = " ".join(cleaned.split())
        return cleaned

    @staticmethod
    def build_query_variations(niche: str, city: str, country: str) -> List[str]:
        """Generates diverse free-tier-safe search queries for niche, city, and country."""
        n = " ".join(re.sub(r'[&"\(\)]+', " ", niche or "").split())
        c = " ".join(re.sub(r'[&"\(\)]+', " ", city or "").split())
        co = " ".join(re.sub(r'[&"\(\)]+', " ", country or "").split())
        return [
            f"{n} in {c} {co}",
            f"{n} companies {c}",
            f"{n} contractors in {c} contact",
            f"{n} firms {c} email",
            f"best {n} {c} official website",
            f"{n} services in {c}",
            f"{n} {c} contact email",
            f"{n} {c} tenders projects",
            f"{n} commercial {c} contact",
            f"{n} suppliers in {c} {co}",
            f"commercial {n} companies in {c}",
            f"{n} group {c} official",
            f"{n} corporate office {c} {co}",
            f"{n} headquarters {c}",
            f"{n} specialists {c} contact",
            f"{n} commercial engineering {c}",
            f"{n} developers in {c} {co}",
            f"{n} solutions {c} email",
        ]

    # ------------------------------------------------------------------
    # Serper Places JSON API (https://google.serper.dev/places)
    # ------------------------------------------------------------------
    async def query_serper_places(
        self,
        query: str,
        country: str,
        client: httpx.AsyncClient,
        is_cancelled: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """Queries Serper Places API to discover verified local commercial businesses."""
        if is_cancelled and is_cancelled():
            return []
        key = self.check_api_key()
        gl = resolve_serper_gl(country)
        hl = resolve_serper_hl(country)
        headers = {
            "X-API-KEY": key,
            "Content-Type": "application/json",
        }

        # Apply simple query mode if configured or fallen back
        effective_query = self.to_simple_query(query) if self.is_simple_mode else query.strip()
        if not effective_query:
            effective_query = query.strip()

        payload = {
            "q": effective_query,
            "gl": gl,
            "hl": hl,
        }
        logger.info(f"[SERPER:PLACES] Requesting: '{effective_query}' (gl={gl}, hl={hl}, mode={self.query_mode})")
        resp = None
        last_ex = None
        for attempt in range(3):
            if is_cancelled and is_cancelled():
                return []
            try:
                resp = await client.post(
                    "https://google.serper.dev/places",
                    json=payload,
                    headers=headers,
                    timeout=self.timeout,
                )
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    logger.warning(
                        f"[SERPER:PLACES] Transient HTTP {resp.status_code} on attempt {attempt + 1}/3: "
                        f"{(resp.text or '')[:200]}"
                    )
                    await asyncio.sleep(0.7 * (attempt + 1))
                    continue
                break
            except Exception as ex:
                last_ex = ex
                err_txt = str(ex).strip() or repr(ex)
                logger.warning(
                    f"[SERPER:PLACES] Network/HTTP error attempt {attempt + 1}/3 "
                    f"({type(ex).__name__}): {err_txt}"
                )
                if attempt < 2:
                    await asyncio.sleep(0.7 * (attempt + 1))
                    continue
                raise SerperAPIError(
                    f"Serper.dev places request failed ({type(ex).__name__}): {err_txt}"
                ) from ex

        if resp is None:
            err_txt = (str(last_ex).strip() or repr(last_ex)) if last_ex else "Empty HTTP response"
            raise SerperAPIError(f"Serper.dev places request failed: {err_txt}")

        if resp.status_code == 401:
            raise SerperAPIError("Serper.dev API error (401): Unauthorized. Invalid SERPER_API_KEY.")
        if resp.status_code == 403:
            raise SerperAPIError("Serper.dev API error (403): Forbidden. Check account permissions.")
        if resp.status_code == 429:
            raise SerperAPIError("Serper.dev API error (429): Quota exceeded or rate limited on Serper.dev.")

        # Automatic fallback on free-tier 400 restriction
        if resp.status_code == 400:
            resp_text = resp.text
            if self.is_free_tier_error(resp.status_code, resp_text) and self.query_mode in ("auto", "simple") and not self._free_tier_fallback_active:
                logger.warning(
                    f"[SERPER:PLACES:FALLBACK] Serper free-tier query restriction on '{effective_query}'. "
                    f"Auto-switching to clean simple query mode."
                )
                self._free_tier_fallback_active = True
                fallback_query = self.to_simple_query(effective_query)
                if fallback_query and fallback_query != effective_query:
                    logger.info(f"[SERPER:PLACES:FALLBACK] Retrying places with clean simple query: '{fallback_query}'")
                    return await self.query_serper_places(fallback_query, country, client, is_cancelled=is_cancelled)
            raise SerperAPIError(f"Serper.dev API error (400): {resp_text}")

        if resp.status_code >= 400:
            raise SerperAPIError(f"Serper.dev API error ({resp.status_code}): {resp.text}")

        try:
            data = resp.json()
        except Exception as parse_err:
            raise SerperAPIError(f"Serper.dev places response JSON parse error: {parse_err}") from parse_err

        places = data.get("places", [])
        logger.info(f"[SERPER:PLACES] Found {len(places)} listings for '{effective_query}'")
        return places

    # ------------------------------------------------------------------
    # Serper Search JSON API (https://google.serper.dev/search)
    # ------------------------------------------------------------------
    async def query_serper_search(
        self,
        query: str,
        country: str,
        page: int,
        client: httpx.AsyncClient,
        num: int = 20,
        is_cancelled: Optional[Any] = None,
        _allow_site_simple_retry: bool = True,
    ) -> List[Dict[str, Any]]:
        """Queries Serper Search API for Google organic search results with pagination."""
        if is_cancelled and is_cancelled():
            return []
        key = self.check_api_key()
        gl = resolve_serper_gl(country)
        hl = resolve_serper_hl(country)
        headers = {
            "X-API-KEY": key,
            "Content-Type": "application/json",
        }

        # Apply simple query mode if configured or fallen back
        effective_query = self.to_simple_query(query) if self.is_simple_mode else query.strip()
        if not effective_query:
            effective_query = query.strip()

        payload = {
            "q": effective_query,
            "gl": gl,
            "hl": hl,
            "num": num,
            "page": page,
            "start": max(0, (page - 1) * num),
        }
        logger.info(f"[SERPER:SEARCH] Requesting: '{effective_query}' (page={page}, num={num}, gl={gl}, hl={hl}, mode={self.query_mode})")
        resp = None
        last_ex = None
        for attempt in range(3):
            if is_cancelled and is_cancelled():
                return []
            try:
                resp = await client.post(
                    "https://google.serper.dev/search",
                    json=payload,
                    headers=headers,
                    timeout=self.timeout,
                )
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    logger.warning(
                        f"[SERPER:SEARCH] Transient HTTP {resp.status_code} on attempt {attempt + 1}/3: "
                        f"{(resp.text or '')[:200]}"
                    )
                    await asyncio.sleep(0.7 * (attempt + 1))
                    continue
                break
            except Exception as ex:
                last_ex = ex
                err_txt = str(ex).strip() or repr(ex)
                logger.warning(
                    f"[SERPER:SEARCH] Network/HTTP error attempt {attempt + 1}/3 "
                    f"({type(ex).__name__}): {err_txt}"
                )
                if attempt < 2:
                    await asyncio.sleep(0.7 * (attempt + 1))
                    continue
                raise SerperAPIError(
                    f"Serper.dev search request failed ({type(ex).__name__}): {err_txt}"
                ) from ex

        if resp is None:
            err_txt = (str(last_ex).strip() or repr(last_ex)) if last_ex else "Empty HTTP response"
            raise SerperAPIError(f"Serper.dev search request failed: {err_txt}")

        if resp.status_code == 401:
            raise SerperAPIError("Serper.dev API error (401): Unauthorized. Invalid SERPER_API_KEY.")
        if resp.status_code == 403:
            raise SerperAPIError("Serper.dev API error (403): Forbidden. Check account permissions.")
        if resp.status_code == 429:
            raise SerperAPIError(f"Serper.dev API error (429): Quota exceeded or rate limited ({(resp.text or '')[:160]}).")

        # Automatic fallback on 400 restriction:
        # 1. Explicit free-tier pattern restriction -> switch to simple query (keeping domain/path tokens intact)
        # 2. Non-free-tier 400 with num > 10 -> retry num=10 FIRST while preserving site: accuracy
        # 3. Last-resort per-query simple fallback for site: queries without poisoning _free_tier_fallback_active
        if resp.status_code == 400:
            resp_text = resp.text or ""
            logger.warning(f"[SERPER:SEARCH] HTTP 400 for '{effective_query}' (num={num}, page={page}): {resp_text[:240]}")
            if self.is_free_tier_error(resp.status_code, resp_text) and self.query_mode in ("auto", "simple") and not self._free_tier_fallback_active:
                self._free_tier_fallback_active = True
                fallback_query = self.to_simple_query(effective_query)
                if fallback_query and fallback_query != effective_query:
                    logger.info(f"[SERPER:SEARCH:FALLBACK] Retrying search with clean simple query: '{fallback_query}' (page={page})")
                    return await self.query_serper_search(
                        fallback_query, country, page=page, client=client, num=min(num, 10),
                        is_cancelled=is_cancelled, _allow_site_simple_retry=False
                    )
            if num > 10:
                return await self.query_serper_search(
                    query, country, page=page, client=client, num=10,
                    is_cancelled=is_cancelled, _allow_site_simple_retry=_allow_site_simple_retry
                )
            if "site:" in effective_query.lower() and self.query_mode in ("auto", "simple") and _allow_site_simple_retry:
                fallback_query = self.to_simple_query(effective_query)
                if fallback_query and fallback_query != effective_query:
                    logger.info(f"[SERPER:SEARCH:FALLBACK] Per-query simple fallback for site query: '{fallback_query}' (page={page})")
                    return await self.query_serper_search(
                        fallback_query, country, page=page, client=client, num=min(num, 10),
                        is_cancelled=is_cancelled, _allow_site_simple_retry=False
                    )
            raise SerperAPIError(f"Serper.dev API error (400): {resp_text}")

        if resp.status_code >= 400:
            raise SerperAPIError(f"Serper.dev API error ({resp.status_code}): {resp.text}")

        try:
            data = resp.json()
        except Exception as parse_err:
            raise SerperAPIError(f"Serper.dev search response JSON parse error: {parse_err}") from parse_err

        items: List[Dict[str, Any]] = []
        for org in data.get("organic", []):
            link = org.get("link", "")
            title = org.get("title", "")
            snippet = org.get("snippet", "")
            if link:
                items.append({
                    "title": title,
                    "link": link,
                    "snippet": snippet,
                    "source": "serper_organic"
                })
        for pl in data.get("places", []):
            website = pl.get("website", "")
            if website:
                items.append({
                    "title": pl.get("title", ""),
                    "link": website,
                    "phone": pl.get("phoneNumber", ""),
                    "address": pl.get("address", ""),
                    "source": "serper_places"
                })
        logger.info(f"[SERPER:SEARCH] Found {len(items)} candidate links for '{effective_query}' (page={page})")
        return items

    # ------------------------------------------------------------------
    # Main Discovery Entry Point: Fast Serper Places & Search Pipeline
    # ------------------------------------------------------------------
    @staticmethod
    def build_bluebook_queries(niche: str, city: str, state: str) -> List[str]:
        """Builds US-focused Serper queries targeting The Bluebook with resilient fallback variations."""
        n = " ".join(re.sub(r'[&"\(\)]+', " ", niche or "Commercial Construction").split())
        c = " ".join(re.sub(r'[&"\(\)]+', " ", city or "").split())
        s = " ".join(re.sub(r'[&"\(\)]+', " ", state or "").split())
        if c.lower() in ("united states", "usa", "us"):
            c = ""
        if s.lower() in ("united states", "usa", "us") and c:
            s = ""
        loc = " ".join(p for p in (c, s) if p).strip() or "United States"
        raw_queries = [
            f"site:thebluebook.com {n} {loc}",
            f"site:thebluebook.com/iProView {n} {loc}",
            f"thebluebook.com {n} {loc} contractors",
            f"site:thebluebook.com {n} contractors {s or loc}",
            f"site:thebluebook.com {n} subcontractors {loc}",
            f"thebluebook.com {n} {loc} phone email",
            f"site:thebluebook.com {n} suppliers {loc}",
            f"thebluebook construction {n} {s or loc}",
        ]
        cleaned = [" ".join(q.split()) for q in raw_queries if q and q.strip()]
        return [q for i, q in enumerate(cleaned) if q not in cleaned[:i]]

    @staticmethod
    def build_linkedin_queries(target_type: str, job_title: str, niche: str, location: str) -> List[str]:
        """Builds B2B Serper queries targeting LinkedIn company pages, people, or custom roles/segments (free-tier safe)."""
        t = (target_type or "company").strip().lower()
        company_types = {"company", "companies", "organization", "business", "agency"}
        people_role_map = {
            "people": ("", ""),
            "executives": ("CEO Founder President", "Director VP"),
            "estimating": ("Estimator", "Preconstruction"),
            "operations": ("Project Manager", "Operations Director"),
            "recruiters": ("Recruiter", "Talent Acquisition"),
            "sales": ("Business Development", "Sales Manager"),
        }
        is_people = (t in people_role_map) or any(k in t for k in ("people", "person", "exec", "founder", "manager", "director", "estimat", "recruit", "sales"))
        site_prefix = "site:linkedin.com/in" if is_people else "site:linkedin.com/company"
        role = (job_title or "").strip()
        alt_role = ""
        if not role and t in people_role_map:
            role, alt_role = people_role_map[t]
        elif not role and t not in company_types and t not in people_role_map:
            role = target_type.strip()

        ind = " ".join(re.sub(r'[&"\(\)]+', " ", niche or "").split())
        loc = " ".join(re.sub(r'[&"\(\)]+', " ", location or "").split())
        role = " ".join(re.sub(r'\b(?:OR|AND|NOT)\b', " ", re.sub(r'[&"\(\)]+', " ", role or ""), flags=re.IGNORECASE).split()) if role else ""
        alt_role = " ".join(re.sub(r'[&"\(\)]+', " ", alt_role or "").split()) if alt_role else ""

        if is_people:
            raw_queries = [
                f"{site_prefix} {role} {ind} {loc}",
                f"{site_prefix} {role} {ind} {loc} contact",
                f"{site_prefix} {alt_role or role} {ind} {loc} email",
                f"{site_prefix} {ind} {loc}",
                f"linkedin.com/in {role} {ind} {loc}",
                f"site:linkedin.com/in {role} {ind} {loc} company",
            ]
        else:
            # Company Pages: keep primary queries clean of individual job_title tokens so company pages match broadly
            raw_queries = [
                f"{site_prefix} {ind} {loc}",
                f"{site_prefix} {ind} contractors {loc}",
                f"{site_prefix} {ind} {loc} contact",
                f"linkedin.com/company {ind} {loc}",
                f"{site_prefix} {ind} companies {loc}",
            ]
            if role:
                raw_queries.append(f"{site_prefix} {ind} {role} {loc}")
        cleaned = [" ".join(q.split()) for q in raw_queries if q and q.strip()]
        return [q for i, q in enumerate(cleaned) if q not in cleaned[:i]]

    async def discover_candidate_urls(
        self,
        queries: Optional[List[Any]] = None,
        limit: int = 20,
        country: str = "Pakistan",
        city: str = "Lahore",
        niche: str = "Commercial Construction",
        excluded_domains: Optional[Set[str]] = None,
        is_cancelled: Optional[Any] = None,
        workspace_mode: str = "google",
        state: str = "",
        linkedin_target_type: str = "company",
        job_title: str = "",
        on_progress: Optional[Any] = None,
    ) -> List[str]:
        """
        Runs high-speed domain/profile discovery via Serper.dev Places and Search APIs
        across workspace_mode ('google', 'bluebook', 'linkedin').
        Expands queries and pagination (FIX-SCRAPE40) until target candidate count is met.
        """
        if is_cancelled and is_cancelled():
            logger.info("[SERPER:DISCOVERY] Cancellation signal observed before start — aborting.")
            return []

        # Validate that SERPER_API_KEY is present; raises explicit MissingSerperApiKeyError if missing
        self.check_api_key()

        mode = (workspace_mode or "google").strip().lower()
        discovered_urls: List[str] = []
        seen_domains: Set[str] = set()
        seen_urls_norm: Set[str] = set()
        excluded: Set[str] = {d.strip().lower() for d in (excluded_domains or set()) if d}

        # Dynamic domain quota & pagination scaling (credit-safe for small counts, deep for >30 & directory modes)
        mult = 4 if mode in ("bluebook", "linkedin") else 3
        if limit <= 5:
            needed_domains = max(8 if mode in ("bluebook", "linkedin") else 5, limit * mult)
            max_pages = 3
        elif limit <= 20:
            needed_domains = max(limit * mult, 28 if mode in ("bluebook", "linkedin") else 22)
            max_pages = 5
        elif limit <= 50:
            needed_domains = max(limit * mult, 85 if mode in ("bluebook", "linkedin") else 70)
            max_pages = 8
        else:
            needed_domains = max(limit * mult, 240 if mode in ("bluebook", "linkedin") else 200)
            max_pages = 10

        def _register_candidate(raw_url: str, title: str = "", phone: str = "", address: str = "", source: str = "", snippet: str = "") -> bool:
            if not raw_url:
                return False
            clean_u = self.clean_candidate_url(raw_url, workspace_mode=mode, linkedin_target_type=linkedin_target_type)
            if not clean_u:
                return False
            u_low = clean_u.lower().rstrip("/")
            dom = urlparse(clean_u).netloc.replace("www.", "").lower().split(":")[0]
            if not dom:
                return False
            # For directory/social modes, dedup by full URL; for google mode, dedup by domain
            if mode in ("bluebook", "linkedin"):
                if u_low in seen_urls_norm or u_low in excluded:
                    return False
                seen_urls_norm.add(u_low)
            else:
                if dom in excluded or dom in seen_domains:
                    return False
                seen_domains.add(dom)
            discovered_urls.append(clean_u)
            meta = {
                "url": clean_u,
                "title": title.strip() if title else "",
                "phone": phone.strip() if phone else "",
                "address": address.strip() if address else "",
                "snippet": snippet.strip() if snippet else "",
                "source": source,
                "workspace_mode": mode,
            }
            self.discovered_metadata[u_low] = meta
            if mode == "google":
                self.discovered_metadata[dom] = meta
            logger.info(f"[SERPER:DISCOVERY:{mode.upper()}] ✓ Accepted [{source}] {clean_u}")
            return True

        logger.info(
            f"[SERPER:DISCOVERY] Starting Serper lead discovery | niche='{niche}' | city='{city}' "
            f"| country='{country}' | target_domains={needed_domains} | excluded={len(excluded)} | mode={self.query_mode}"
        )

        gl_key = resolve_serper_gl(country)
        is_constr = any(
            k in niche.lower()
            for k in ("construction", "contractor", "roofing", "mep", "building", "civil", "infrastructure", "plumbing", "electrical")
        )

        any_serper_success = False
        last_serper_err: Optional[SerperAPIError] = None

        async with httpx.AsyncClient(
            timeout=self.timeout,
            headers=_rotated_headers(),
            follow_redirects=True,
            verify=False,
        ) as client:
            # 1. Serper Places API: Real local commercial businesses (Google Web mode only)
            if mode == "google":
                if is_constr:
                    places_queries = [
                        f"{niche} in {city} {country}".strip(),
                        f"{niche} companies in {city}".strip(),
                        f"{niche} contractors in {city}".strip(),
                        f"{niche} firms in {city}".strip(),
                    ]
                else:
                    places_queries = [
                        f"{niche} in {city} {country}".strip(),
                        f"{niche} companies in {city}".strip(),
                        f"{niche} services in {city}".strip(),
                        f"{niche} firms in {city}".strip(),
                    ]
                if needed_domains > 35:
                    places_queries.extend([
                        f"{niche} specialists in {city}".strip(),
                        f"commercial {niche} in {city}".strip(),
                        f"{niche} suppliers in {city}".strip(),
                        f"best {niche} in {city}".strip(),
                    ])
                elif limit <= 5:
                    places_queries = places_queries[:2]
                elif limit <= 15:
                    places_queries = places_queries[:3]

                places_to_run = []
                for pq in places_queries:
                    pq_norm = (gl_key, pq.strip().lower())
                    if pq_norm not in self._executed_places_queries:
                        places_to_run.append((pq, pq_norm))

                disc_sem = asyncio.Semaphore(4)
                fatal_places_err: Optional[SerperAPIError] = None

                async def _run_place_q(pq_str: str, pq_key: tuple):
                    nonlocal any_serper_success, last_serper_err, fatal_places_err
                    async with disc_sem:
                        if fatal_places_err or (is_cancelled and is_cancelled()) or len(discovered_urls) >= needed_domains:
                            return
                        self._executed_places_queries.add(pq_key)
                        try:
                            places = await self.query_serper_places(pq_str, country, client, is_cancelled=is_cancelled)
                            any_serper_success = True
                            added = False
                            for pl in places:
                                w = pl.get("website")
                                if w:
                                    if _register_candidate(
                                        w,
                                        title=pl.get("title", ""),
                                        phone=pl.get("phoneNumber", ""),
                                        address=pl.get("address", ""),
                                        source="serper_places"
                                    ):
                                        added = True
                                    if len(discovered_urls) >= needed_domains:
                                        break
                            if added and callable(on_progress):
                                try:
                                    on_progress(len(discovered_urls))
                                except Exception:
                                    pass
                        except SerperAPIError as ser_err:
                            err_low = str(ser_err).lower()
                            if "(401)" in err_low or "(403)" in err_low or "unauthorized" in err_low or "api key" in err_low:
                                fatal_places_err = ser_err
                                return
                            last_serper_err = ser_err
                            logger.warning(f"[SERPER:DISCOVERY] Places query '{pq_str}' failed: {ser_err}")
                        except Exception as ex:
                            logger.warning(f"[SERPER:DISCOVERY] Places query '{pq_str}' warning: {ex}")

                if places_to_run:
                    await asyncio.gather(*[_run_place_q(pq_s, pq_k) for pq_s, pq_k in places_to_run])
                if fatal_places_err is not None:
                    raise fatal_places_err

            # 2. Serper Search API: Multi-page organic search (all modes)
            search_query_list: List[str] = []
            if queries:
                for q in queries:
                    q_str = q.get("query") if isinstance(q, dict) else str(q)
                    q_str = q_str.strip() if q_str else ""
                    if q_str and q_str not in search_query_list:
                        search_query_list.append(q_str)

            # Only generate default built_queries when caller did NOT pass an explicit wave batch
            if not search_query_list:
                if mode == "bluebook":
                    built_queries = self.build_bluebook_queries(niche, city, state or country)
                elif mode == "linkedin":
                    loc_parts = []
                    for p in (city, country):
                        ps = (p or "").strip()
                        if ps and ps.lower() != "global" and ps.lower() not in {x.lower() for x in loc_parts}:
                            if not any(ps.lower() in x.lower() for x in loc_parts):
                                loc_parts.append(ps)
                    loc_str = ", ".join(loc_parts) or country
                    built_queries = self.build_linkedin_queries(linkedin_target_type, job_title, niche, loc_str)
                else:
                    built_queries = self.build_query_variations(niche, city, country)
                for bq in built_queries:
                    if bq not in search_query_list:
                        search_query_list.append(bq)

            search_sem = asyncio.Semaphore(4)
            fatal_search_err: Optional[SerperAPIError] = None

            async def _run_search_query_pages(sq: str):
                nonlocal any_serper_success, last_serper_err, fatal_search_err
                for page in range(1, max_pages + 1):
                    if fatal_search_err or (is_cancelled and is_cancelled()) or len(discovered_urls) >= needed_domains:
                        break
                    sq_norm = (mode, gl_key, sq.strip().lower(), page)
                    if sq_norm in self._executed_search_pages:
                        continue
                    async with search_sem:
                        if fatal_search_err or (is_cancelled and is_cancelled()) or len(discovered_urls) >= needed_domains:
                            break
                        if sq_norm in self._executed_search_pages:
                            continue
                        self._executed_search_pages.add(sq_norm)
                        try:
                            search_items = await self.query_serper_search(
                                sq, country, page=page, client=client, num=20, is_cancelled=is_cancelled
                            )
                            any_serper_success = True
                            if not search_items:
                                break
                            added = False
                            for item in search_items:
                                link = item.get("link")
                                if link:
                                    if _register_candidate(
                                        link,
                                        title=item.get("title", ""),
                                        phone=item.get("phone", ""),
                                        address=item.get("address", ""),
                                        source=item.get("source", f"serper_{mode}"),
                                        snippet=item.get("snippet", ""),
                                    ):
                                        added = True
                                    if len(discovered_urls) >= needed_domains:
                                        break
                            if added and callable(on_progress):
                                try:
                                    on_progress(len(discovered_urls))
                                except Exception:
                                    pass
                        except SerperAPIError as ser_err:
                            err_low = str(ser_err).lower()
                            if "(401)" in err_low or "(403)" in err_low or "unauthorized" in err_low or "api key" in err_low:
                                fatal_search_err = ser_err
                                break
                            last_serper_err = ser_err
                            logger.warning(f"[SERPER:DISCOVERY] Search query '{sq}' (page {page}) failed: {ser_err}")
                            break
                        except Exception as ex:
                            logger.warning(f"[SERPER:DISCOVERY] Search query '{sq}' (page {page}) warning: {ex}")
                            break

            if search_query_list and len(discovered_urls) < needed_domains:
                await asyncio.gather(*[_run_search_query_pages(sq) for sq in search_query_list])
            if fatal_search_err is not None:
                raise fatal_search_err

        if not any_serper_success and not discovered_urls and last_serper_err is not None:
            raise last_serper_err

        total = len(discovered_urls)
        logger.info(f"[SERPER:DISCOVERY] Discovery complete — {total} unique candidate domains collected (limit={limit})")
        return discovered_urls[:needed_domains]


# ===========================================================================
# DeepScraperAgent — scrapes individual company websites
# ===========================================================================
class DeepScraperAgent:
    """
    Scraper Agent with Tech-Stack Detection, Priority Contact Extraction,
    and Deep Contact Subpage Crawling.
    Crawls root page + up to 2 contact/about subpages per domain.
    Applies strict email hygiene: rejects noreply, support, privacy,
    webmaster, sentry, example.com, .png/.jpg and social media addresses.
    """

    def __init__(self, timeout_seconds: float = 6.0):
        self.timeout = timeout_seconds

    # ------------------------------------------------------------------
    # Static email hygiene guard (fast path before LeadValidationFilter)
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_extracted_email(raw_email: str) -> str:
        """Strips leading/trailing HTML or unicode artifacts (e.g. u003e, \\u003e, &gt;, quotes) from email."""
        if not raw_email or "@" not in raw_email:
            return ""
        clean = raw_email.strip().lower()
        clean = re.sub(r'^(?:u003[ec]|\\u003[ec]|&[gl]t;|[<>"\'\s\\])+', '', clean)
        clean = re.sub(r'(?:&[gl]t;|[<>"\'\s\\])+$', '', clean)
        return clean.strip()

    @staticmethod
    def _decode_cfemail(hex_str: str) -> str:
        """Decodes Cloudflare /cdn-cgi/l/email-protection hex strings into plaintext email addresses."""
        try:
            raw = hex_str.strip()
            if len(raw) < 4:
                return ""
            key = int(raw[:2], 16)
            return "".join(chr(int(raw[i:i + 2], 16) ^ key) for i in range(2, len(raw), 2))
        except Exception:
            return ""

    @classmethod
    def _extract_valid_emails_from_text(cls, text: str, domain_hint: str = "") -> List[str]:
        """Extracts and validates clean emails from raw HTML/JSON/snippet text (handling obfuscations and cfemail)."""
        if not text:
            return []
        normalized_blob = html.unescape(text)
        normalized_blob = normalized_blob.replace("\\u0040", "@").replace("\\u003e", " ").replace("\\u003c", " ")
        normalized_blob = re.sub(r'\s*[\[\(](?:at|AT)[\]\)]\s*', '@', normalized_blob)
        normalized_blob = re.sub(r'\s*[\[\(](?:dot|DOT)[\]\)]\s*', '.', normalized_blob)
        decoded_cfs = [
            cls._decode_cfemail(cf_hex)
            for cf_hex in re.findall(r'email-protection#([0-9a-fA-F]{6,})', normalized_blob)
        ]
        if decoded_cfs:
            normalized_blob = normalized_blob + " " + " ".join(d for d in decoded_cfs if d)
        found: List[str] = []
        seen_e: Set[str] = set()
        for match in EMAIL_REGEX.findall(normalized_blob):
            em = cls._clean_extracted_email(match.replace(" ", "")).rstrip(".,;:")
            if not em or em in seen_e or cls._is_junk_email(em):
                continue
            dom_ctx = domain_hint or (em.split("@")[-1] if "@" in em else "")
            try:
                is_valid, clean_mail, _ = LeadValidationFilter.sanitize_and_validate_email(em, dom_ctx)
                if is_valid and clean_mail:
                    is_allowed, _ = LeadValidationFilter.check_role_and_domain_blocker(clean_mail, dom_ctx)
                    if is_allowed and clean_mail not in seen_e:
                        seen_e.add(clean_mail)
                        found.append(clean_mail)
            except Exception:
                continue
        return found

    @classmethod
    def _is_junk_email(cls, email: str) -> bool:
        """Returns True if the email is a known junk/role/system address."""
        if not email or "@" not in email:
            return True
        clean_email = cls._clean_extracted_email(email)
        if not clean_email or "@" not in clean_email:
            return True
        local, domain = clean_email.split("@", 1)
        # Block unsubscribe / optout addresses and unicode remnants
        if (
            "unsubscribe" in local
            or "optout" in local
            or "opt-out" in local
            or local.startswith("remove")
            or local.startswith("u003")
            or "%" in local
        ):
            return True
        # Strict dummy / placeholder / example checks
        if local in {"example", "test", "demo", "sample", "placeholder", "user", "you", "yourname", "name", "someone"}:
            return True
        if domain in {"email.com", "example.com", "sample.com", "domain.com", "company.com", "test.com", "yourdomain.com", "mydomain.com"}:
            return True
        if domain.startswith("example.") or domain.startswith("example-") or domain.startswith("test-"):
            return True
        if local.startswith("example") or local.startswith("test-") or local.startswith("noreply") or local.startswith("no-reply"):
            return True
        # Junk domains
        if any(domain == jd or domain.endswith("." + jd) for jd in JUNK_EMAIL_DOMAINS):
            return True
        # Junk prefixes
        for prefix in JUNK_EMAIL_PREFIXES:
            if local == prefix or local.startswith(prefix + ".") or local.startswith(prefix + "-") or local.startswith(prefix + "_"):
                return True
        # Strictly exclude compliance, privacy, legal, and investor-relations mailboxes
        for comp_prefix in ("privacy", "pir", "ir", "legal", "person", "dpo", "gdpr", "compliance", "dataprotection", "data-protection"):
            if local == comp_prefix or local.startswith((comp_prefix + ".", comp_prefix + "-", comp_prefix + "_")):
                return True
        # Reject malformed concatenated domain-as-local-part patterns (e.g. alexmartinez.com@gmail.com)
        if re.search(r'\.(?:com|net|org|co|io|uk|de|ca|au|info|biz|us|edu|gov)$', local):
            return True
        # Reject non-commercial educational / governmental / military email domains
        if re.search(r'\.(?:gov|edu|mil|ac\.[a-z]{2})(?:\.[a-z]{2})?$', domain):
            return True
        # Asset false positives (.png, .jpg, etc.)
        if any(clean_email.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".css", ".js")):
            return True
        return False

    # ------------------------------------------------------------------
    # Company name cleaner: prioritized multi-layer brand extraction
    # ------------------------------------------------------------------
    @classmethod
    def extract_clean_company_name(cls, soup: Optional[BeautifulSoup], raw_title: str, domain: str) -> str:
        """
        Derives an authentic clean brand/company name using a prioritized hierarchy:
        1. Schema.org JSON-LD (Organization, LocalBusiness, GeneralContractor, ConstructionBusiness)
        2. OpenGraph meta (og:site_name) or application-name
        3. Title parsing with strict generic SEO pattern rejection (ignoring taglines like
           'Best Construction Company in X', 'Find local contractors for free')
        4. Fallback to clean domain brand extraction.
        """
        import json

        GENERIC_SEO_PATTERNS = [
            r"^(?:home|welcome|contact|contact\s+us|about|about\s+us|services?|solutions|official\s+site|privacy|privacy\s+notice|privacy\s+policy|terms|terms\s+of\s+(?:service|use)|legal|legal\s+notice|cookie\s+policy|cookie\s+notice|datenschutz|impressum|imprint|sitemap|site\s*map|accessibility(?:\s+statement)?|404)$",
            r"\bbest\s+.*(?:in|near|across)\b",
            r"\btop\s+\d+\s+",
            r"\b\d+\s+(?:best|top)\b",
            r"\bfind\s+(?:local\s+)?(?:contractors?|builders?|companies)\b",
            r"\bfree\s+(?:estimates?|quotes?)\b",
            r"\bwelcome\s+to\b",
            r"\bhome\s*page?\b",
            r"\bcontact\s+us\b",
            r"\babout\s+us\b",
            r"\bservices?\s*overview\b",
            r"\bour\s+services\b",
            r"\bleading\s+(?:provider|contractor|construction|builder)\b",
            r"\btrusted\s+(?:local|commercial)?\s*(?:contractors?|builders?)\b",
            r"\bcommercial\s+construction\s+(?:services|companies|contractors|firms)\b",
            r"\b(?:companies|contractors?|builders?|firms?|services?)\s+(?:in|near|across)\s+[a-z\s]+\b",
            r"\baffordable\s+(?:construction|roofing|cladding)\b",
            r"\bfor\s+free\b",
            r"\bprivacy\s+(?:policy|notice|statement)\b",
            r"\bterms\s+(?:of\s+(?:service|use)|and\s+conditions)\b",
            r"\bcookie\s+(?:policy|notice)\b",
            r"\blegal\s+notice\b",
            r"\bdatenschutz\b",
            r"\bimpressum\b",
            r"\bsite\s*map\b",
            r"^(?:schedule|request|book|get|claim|call|speak\s+with|talk\s+to|start)\s+(?:a|an|your|our|free)?\b",
            r"\bconsultation\s*(?:&|and)\s*quote\b",
            r"\b(?:remodeling|consultancy|construction|roofing|plumbing|hvac|electrical|contracting)\s+(?:consultation|services?)\b",
        ]

        def _strip_contact(val: str) -> str:
            return re.sub(r'^(?:contact\s+us\s*[:\-–—]?\s*|contact\s+)', '', str(val or "").strip(), flags=re.IGNORECASE).strip()

        def is_generic_phrase(text: str) -> bool:
            if not text or len(text.strip()) <= 2:
                return True
            if text.strip().upper() in {"AI", "IT", "HR", "PR", "HQ", "CO", "IO", "APP", "DEV", "TECH", "THE", "AND", "OR"}:
                return True
            t_lower = text.strip().lower()
            generic_exact = {
                "privacy policy", "privacy notice", "privacy", "terms of service", "terms of use", "terms",
                "terms and conditions", "terms & conditions", "legal notice", "legal", "cookie policy",
                "cookie notice", "datenschutz", "impressum", "imprint", "data protection", "gdpr",
                "contact us", "contact", "about us", "about", "home", "homepage", "welcome", "our services",
                "services", "solutions", "overview", "site map", "sitemap", "disclaimer", "accessibility",
                "accessibility statement", "404", "page not found"
            }
            if t_lower in generic_exact or any(t_lower == g or t_lower.startswith(g + " -") or t_lower.startswith(g + " |") for g in generic_exact):
                return True
            if any(re.search(pat, t_lower) for pat in GENERIC_SEO_PATTERNS):
                return True
            if any(re.search(pat, t_lower) for pat in (
                r"\byour\s+trusted\s+(?:partner|choice|team|source|contractor)\b",
                r"\bbuilding\s+(?:your|the)\s+(?:dreams|future|vision)\b",
                r"\bquality\s+you\s+can\s+trust\b",
                r"\bwhere\s+quality\s+meets\b",
                r"\bmaking\s+your\s+vision\b",
                r"\bdelivering\s+excellence\b",
                r"\btransforming\s+the\s+way\b",
                r"\bthe\s+future\s+of\b",
                r"\byour\s+one[- ]stop\b",
                r"\bserving\s+.+\s+since\s+\d{4}\b",
                r"\bwe\s+(?:build|deliver|provide|create|specialize)\b",
            )):
                return True
            words = text.strip().split()
            if len(words) > 6:
                return True
            return False

        # Priority 1: Schema.org JSON-LD structured data
        if soup:
            try:
                for script in soup.find_all("script", type="application/ld+json"):
                    if not script.string:
                        continue
                    try:
                        data = json.loads(script.string.strip())
                    except Exception:
                        continue

                    items = data if isinstance(data, list) else [data]
                    if isinstance(data, dict) and "@graph" in data and isinstance(data["@graph"], list):
                        items.extend(data["@graph"])

                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        schema_type = str(item.get("@type", "")).lower()
                        if any(target in schema_type for target in ("organization", "business", "contractor", "corporation")):
                            name_val = _strip_contact(item.get("name") or item.get("legalName") or "")
                            if name_val and not is_generic_phrase(name_val):
                                return name_val
            except Exception:
                pass

        # Priority 2: OpenGraph og:site_name or application-name meta tag
        if soup:
            try:
                og_site = soup.find("meta", property=re.compile(r"^og:site_name$", re.I)) or soup.find("meta", attrs={"name": re.compile(r"^og:site_name$", re.I)})
                if og_site and og_site.get("content"):
                    site_name = _strip_contact(og_site["content"])
                    if site_name and not is_generic_phrase(site_name) and len(site_name) >= 2:
                        return site_name

                app_name = soup.find("meta", attrs={"name": re.compile(r"^application-name$", re.I)})
                if app_name and app_name.get("content"):
                    app_name_val = _strip_contact(app_name["content"])
                    if app_name_val and not is_generic_phrase(app_name_val) and len(app_name_val) >= 2:
                        return app_name_val
            except Exception:
                pass

        # Priority 3: Refined title cleaning & segment ranking
        if raw_title:
            cleaned = re.sub(
                r'\s*[\|\-\–\—•:]\s*(?:'
                r'home\s*page?|home|welcome|contact\s+us|contact|about\s+us|about|'
                r'official\s+site|official\s+website|main\s+page|our\s+services|'
                r'services|solutions|get\s+a\s+quote|quote|estimating'
                r')$',
                "", raw_title, flags=re.IGNORECASE
            ).strip()

            parts = [_strip_contact(p) for p in re.split(r'[\|\-\–\—•:]', cleaned) if p.strip()]
            valid_candidates = []
            for p in parts:
                if len(p) >= 2 and not is_generic_phrase(p):
                    valid_candidates.append(p)

            if valid_candidates:
                domain_brand = LeadValidationFilter.extract_brand_name_from_domain(domain).lower()
                for cand in valid_candidates:
                    cand_clean = re.sub(r'[^a-zA-Z0-9]', '', cand).lower()
                    if domain_brand in cand_clean or cand_clean in domain_brand:
                        return cand

                return min(valid_candidates, key=lambda c: len(c.split()))

        # Priority 4: Fallback to domain-derived brand name
        return LeadValidationFilter.extract_brand_name_from_domain(domain)

    @classmethod
    def _clean_company_name(cls, raw_title: str, domain: str) -> str:
        return cls.extract_clean_company_name(None, raw_title, domain)

    @staticmethod
    def _is_listicle_or_blog_article(raw_title: str, source_url: str, domain: str = "") -> bool:
        """Detects third-party listicle/roundup blog articles (e.g. 'Top 10 Contractors...') that are not target businesses."""
        title_l = (raw_title or "").strip().lower()
        path_l = (urlparse(source_url or "").path or "").lower()
        listicle_title = bool(
            re.search(r'(?:^|\b)(?:top|best)\s+\d{1,3}\b', title_l)
            or re.search(r'^\s*\d{1,3}\s+(?:best|top)\b', title_l)
            or re.search(r'\bbest\s+[a-z\s&]{2,45}\s+(?:contractors?|companies|builders?|firms?|electricians?|plumbers?|roofers?|services)\s+(?:in|near|around|across|of)\b', title_l)
            or re.search(r'\bhow\s+to\s+(?:choose|hire|find)\s+(?:a|the)?\b', title_l)
        )
        if not listicle_title:
            return False
        # Skip if URL looks like a blog/editorial post OR if the title is a pure roundup without the site's own brand segment
        if re.search(r'/(?:blog|blogs|article|articles|news|guide|guides|top-\d+|best-\d+|lists?|roundup|directory)/', path_l):
            return True
        brand_stem = re.sub(r'[^a-z0-9]', '', LeadValidationFilter.extract_brand_name_from_domain(domain or "").lower())
        parts = [re.sub(r'[^a-z0-9]', '', p.lower()) for p in re.split(r'[\|\-\–\—•:]', title_l)]
        if brand_stem and any(brand_stem in p and not re.search(r'(?:top|best)\d+', p) for p in parts):
            return False
        return True

    # ------------------------------------------------------------------
    # HTML parser (single page → Lead or None)
    # ------------------------------------------------------------------
    def parse_html_content(
        self,
        html_content: str,
        source_url: str,
        country: str = "United Kingdom",
        city: str = "London",
        niche: str = "Commercial Construction",
        headers: Optional[Dict[str, str]] = None,
        inherited_niche_score: Optional[int] = None,
    ) -> Optional[Lead]:
        """
        Parses raw HTML through the 4-Layer validation pipeline:
        Layer 1: HTML entity sanitisation + email regex extraction + junk email rejection
        Layer 2: Role-based / .gov/.edu/.mil / system tracker domain blocker
        Layer 3: Junk title / bot-shield filter + clean brand name extraction
        Layer 4: Niche relevance scoring (0–100); requires ≥ 70 to pass
        """
        if not html_content or len(html_content.strip()) < 50:
            return None

        raw_text = html.unescape(html_content)
        soup = BeautifulSoup(raw_text, "html.parser")

        parsed_url = urlparse(source_url)
        domain = parsed_url.netloc.replace("www.", "").lower().split(":")[0]

        # ── Layer 2: Domain-level blocker ──────────────────────────────
        try:
            is_dom_ok, dom_reason = LeadValidationFilter.check_role_and_domain_blocker("check@" + domain, domain)
            if not is_dom_ok:
                logger.info(f"[LAYER-2 FILTER] Rejecting {source_url}: {dom_reason}")
                return None
        except Exception:
            pass

        # ── Layer 3: Title / Bot-Shield filter ─────────────────────────
        raw_title = ""
        title_tag = soup.find("title")
        if title_tag and title_tag.text:
            raw_title = title_tag.text.strip()

        if self._is_listicle_or_blog_article(raw_title, source_url, domain):
            logger.info(f"[LISTICLE-FILTER] Skipping third-party blog/listicle page: {source_url} ('{raw_title[:80]}')")
            return None

        try:
            is_title_valid, lv_company_name, title_reason = LeadValidationFilter.evaluate_page_title(raw_title, domain)
            if not is_title_valid:
                logger.info(f"[LAYER-3 FILTER] Rejecting {source_url}: {title_reason}")
                return None
        except Exception:
            lv_company_name = ""

        # Clean company name using our multi-priority extractor
        extracted_name = self.extract_clean_company_name(soup, raw_title, domain) or lv_company_name
        fallback_brand = LeadValidationFilter.extract_brand_name_from_domain(domain)
        if not extracted_name or extracted_name.lower().strip() in {
            "privacy policy", "privacy notice", "privacy", "terms of service", "terms of use", "terms",
            "terms and conditions", "terms & conditions", "legal notice", "legal", "cookie policy",
            "cookie notice", "datenschutz", "impressum", "imprint", "sitemap", "site map",
            "accessibility", "accessibility statement", "data protection", "gdpr", "404"
        }:
            company_name = fallback_brand
        else:
            company_name = extracted_name

        # ── Layer 4: Niche relevance scoring ───────────────────────────
        if inherited_niche_score is not None:
            niche_score = inherited_niche_score
            score_summary = f"Inherited from root domain: {niche_score}/100"
        else:
            meta_desc = ""
            desc_tag = soup.find("meta", attrs={"name": re.compile(r"description", re.I)})
            if desc_tag and desc_tag.get("content"):
                meta_desc = desc_tag["content"].strip()
            page_text = soup.get_text(separator=" ", strip=True)
            try:
                niche_score, score_summary = LeadValidationFilter.calculate_niche_score(
                    niche=niche,
                    page_title=raw_title,
                    page_content=page_text,
                    meta_description=meta_desc,
                    domain=domain,
                )
            except Exception:
                niche_score, score_summary = 0, "niche_score_error"

        if niche_score < 10 and inherited_niche_score is None:
            logger.debug(
                f"[LAYER-4 INFO] Low literal niche score ({niche_score}/100) on {source_url} for '{niche}' — keeping discovered site for contact extraction"
            )

        # ── Layer 1: Extract & sanitise emails ─────────────────────────
        emails_found: Set[str] = set()
        context_map: Dict[str, str] = {}

        # mailto: links + Cloudflare data-cfemail protection decoding (highest fidelity)
        for a_tag in soup.find_all("a", href=True):
            href = a_tag["href"].strip()
            cf_hex = a_tag.get("data-cfemail") or ""
            if not cf_hex and "email-protection#" in href:
                cf_hex = href.split("email-protection#", 1)[-1].split("?")[0].strip()
            if cf_hex:
                decoded_cf = self._decode_cfemail(cf_hex)
                if decoded_cf:
                    href = f"mailto:{decoded_cf}"
            if href.lower().startswith("mailto:"):
                raw_mail = self._clean_extracted_email(href[7:].split("?")[0].strip()).rstrip(".,;:")
                if not raw_mail or self._is_junk_email(raw_mail):
                    logger.info(f"[EMAIL-FILTER] Rejected junk mailto: {raw_mail} on {source_url}")
                    continue
                try:
                    is_valid, clean_mail, reason = LeadValidationFilter.sanitize_and_validate_email(raw_mail, domain)
                except Exception:
                    is_valid, clean_mail = False, None
                if is_valid and clean_mail:
                    try:
                        is_allowed, _ = LeadValidationFilter.check_role_and_domain_blocker(clean_mail, domain)
                    except Exception:
                        is_allowed = True
                    if is_allowed:
                        emails_found.add(clean_mail)
                        context_map[clean_mail.lower()] = a_tag.get_text(strip=True) or "mailto anchor"
                        logger.info(f"[EMAIL] ✓ Accepted (mailto): {clean_mail} on {source_url}")
                    else:
                        logger.info(f"[EMAIL-FILTER] Rejected (Layer-2 role block): {clean_mail}")

        for cf_span in soup.find_all(attrs={"data-cfemail": True}):
            decoded_cf = self._decode_cfemail(cf_span.get("data-cfemail", ""))
            if decoded_cf:
                for cl_em in self._extract_valid_emails_from_text(decoded_cf, domain):
                    emails_found.add(cl_em)

        # Regex & obfuscation sweep across full HTML/JSON text
        for clean_mail in self._extract_valid_emails_from_text(raw_text, domain):
            if clean_mail not in emails_found:
                emails_found.add(clean_mail)
                logger.info(f"[EMAIL] ✓ Accepted (regex): {clean_mail} on {source_url}")

        if not emails_found:
            logger.info(f"[SCRAPER] No valid emails after hygiene pass on {source_url}")
            return None

        # Prioritise emails
        try:
            ranked_emails: List[ScrapedEmail] = PriorityEmailFinder.rank_emails(
                raw_emails=list(emails_found),
                page_source=source_url,
                context_map=context_map,
            )
            primary = PriorityEmailFinder.pick_primary_email(ranked_emails)
        except Exception:
            ranked_emails = []
            primary = None

        if not primary:
            return None

        if not company_name or len(company_name) <= 2 or company_name.upper().strip() in {"AI", "IT", "HR", "PR", "HQ", "CO", "IO", "APP", "DEV", "TECH"}:
            company_name = LeadValidationFilter.clean_company_name(company_name, domain)

        # Extract phone numbers from tel: links first, then text fallback
        phones: Set[str] = set()
        for a_tag in soup.find_all("a", href=True):
            href = a_tag["href"].strip()
            if href.lower().startswith("tel:"):
                phone_num = _normalize_phone(href[4:])
                digits_only = re.sub(r'\D', '', phone_num)
                if 7 <= len(digits_only) <= 15:
                    phones.add(phone_num)
        if not phones:
            # Scan labeled or formatted phone numbers in page text (e.g. (312) 555-0192, +44 20 7946 0958)
            for pm in re.findall(r'(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)[\s.-]?|\d{3}[\s.-])\d{3,4}[\s.-]\d{4}\b', raw_text):
                cand = pm.strip()
                digits_only = re.sub(r'\D', '', cand)
                if 7 <= len(digits_only) <= 15 and not re.match(r'^(19|20)\d{2}[-/]', cand):
                    phones.add(cand)
                    if len(phones) >= 3:
                        break

        tech_stack = TechStackDetector.detect(raw_text, headers)

        tier_tag_map = {
            EmailTier.TIER_1_ESTIMATING: "TIER-1-ESTIMATING",
            EmailTier.TIER_2_EXECUTIVE: "TIER-2-EXECUTIVE",
            EmailTier.TIER_3_OPERATIONAL: "TIER-3-OPERATIONAL",
            EmailTier.TIER_GENERIC: "TIER-GENERIC",
            EmailTier.UNKNOWN: "TIER-UNRATED",
        }
        quality_tag = tier_tag_map.get(primary.tier, "TIER-GENERIC")

        return Lead(
            company_name=company_name,
            domain=domain,
            website_url=source_url,
            target_country=country,
            target_city=city,
            industry_niche=niche,
            primary_email=primary.email,
            primary_email_tier=primary.tier,
            priority_score=max(primary.priority_score, niche_score),
            all_emails=ranked_emails,
            phone_numbers=_dedupe_phones(list(phones)),
            tech_stack=tech_stack,
            quality_tag=quality_tag,
            metadata={"niche_score": niche_score, "niche_summary": score_summary},
        )

    @classmethod
    def _build_lead_from_metadata_snippet(
        cls,
        target_url: str,
        country: str,
        city: str,
        niche: str,
        known_metadata: Optional[Dict[str, Any]],
        workspace_mode: str = "google",
    ) -> Optional[Lead]:
        """Recovers a verified Lead when live HTML blocks/uses JS but Serper snippet already contains a valid business email."""
        if not known_metadata:
            return None
        parsed = urlparse(target_url)
        dom = parsed.netloc.replace("www.", "").lower().split(":")[0]
        if not dom:
            return None
        snippet_blob = " ".join(
            str(known_metadata.get(k) or "") for k in ("email", "snippet", "title")
        ).strip()
        emails = cls._extract_valid_emails_from_text(snippet_blob, dom)
        if not emails:
            return None
        ranked = PriorityEmailFinder.rank_emails(emails, page_source=target_url)
        prim = PriorityEmailFinder.pick_primary_email(ranked) or ranked[0]
        title_raw = (known_metadata.get("title") or "").strip()
        if cls._is_listicle_or_blog_article(title_raw, target_url, dom):
            return None
        company = cls.extract_clean_company_name(None, title_raw, dom)
        phones: List[str] = []
        if known_metadata.get("phone"):
            phones.append(str(known_metadata["phone"]).strip())
        for pm in re.findall(r'(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)[\s.-]?|\d{3}[\s.-])\d{3,4}[\s.-]\d{4}\b', snippet_blob):
            phones.append(pm.strip())
        tier_tag_map = {
            EmailTier.TIER_1_ESTIMATING: "TIER-1-ESTIMATING",
            EmailTier.TIER_2_EXECUTIVE: "TIER-2-EXECUTIVE",
            EmailTier.TIER_3_OPERATIONAL: "TIER-3-OPERATIONAL",
            EmailTier.TIER_GENERIC: "TIER-GENERIC",
            EmailTier.UNKNOWN: "TIER-UNRATED",
        }
        return Lead(
            company_name=company,
            domain=dom,
            website_url=target_url,
            target_country=country,
            target_city=city,
            industry_niche=niche,
            primary_email=prim.email,
            primary_email_tier=prim.tier,
            priority_score=max(60, prim.priority_score),
            all_emails=ranked[:4],
            phone_numbers=_dedupe_phones(phones),
            workspace_mode=workspace_mode,
            quality_tag=tier_tag_map.get(prim.tier, "TIER-GENERIC"),
            metadata={"source": "serper_snippet_fallback"},
        )

    # ------------------------------------------------------------------
    # Main URL scraper (crawls root + up to 2 contact subpages)
    # ------------------------------------------------------------------
    async def scrape_url(
        self,
        url: str,
        country: str = "United Kingdom",
        city: str = "London",
        niche: str = "Commercial Construction",
        is_cancelled: Optional[Any] = None,
        known_metadata: Optional[Dict[str, Any]] = None,
        discovery_agent: Optional[SearchDiscoveryAgent] = None,
    ) -> Optional[Lead]:
        """
        Asynchronously scrapes a target company URL with strict short connect/read timeouts.
        Immediately skips dead/unreachable placeholder seed domains (like example-contractor.de).
        Honors cancellation tokens so aborted crawls stop cleanly and never insert zombie leads.
        """
        if is_cancelled and is_cancelled():
            return None

        target_url = url.strip()
        if not target_url.startswith("http://") and not target_url.startswith("https://"):
            target_url = f"https://{target_url}"

        # Immediately skip placeholder, dummy, or off-niche media/blog/directory domains
        try:
            parsed_u = urlparse(target_url)
            dom_check = parsed_u.netloc.lower().replace("www.", "").split(":")[0]
            if (
                dom_check in {"example.com", "company.com", "domain.com", "test.com"}
                or dom_check.startswith("example-")
                or "example" in dom_check
                or dom_check.endswith(".example")
                or "placeholder" in dom_check
                or "example-contractor" in dom_check
            ):
                logger.info(f"[SCRAPER] ⊘ Immediately skipping placeholder seed domain: {dom_check}")
                return None

            is_off, off_reason = LeadValidationFilter.is_off_niche_domain(dom_check, niche)
            if is_off:
                logger.info(f"[SCRAPER] ⊘ Skipping off-niche domain {dom_check}: {off_reason}")
                return None
        except Exception:
            pass

        logger.info(f"[SCRAPER] ▶ Crawling {target_url}")

        req_timeout = httpx.Timeout(connect=3.0, read=min(self.timeout, 5.0), write=5.0, pool=5.0)
        try:
            async with httpx.AsyncClient(
                headers=_rotated_headers(),
                timeout=req_timeout,
                follow_redirects=True,
                verify=False,
            ) as client:
                if is_cancelled and is_cancelled():
                    return None

                # ── Attempt 1: Root page (with www. toggle & transient 429/503 retry) ──
                resp = None
                try:
                    resp = await client.get(target_url)
                    if resp is not None and resp.status_code in (403, 429, 502, 503):
                        alt_host = f"www.{dom_check}" if not urlparse(target_url).netloc.lower().startswith("www.") else dom_check
                        alt_url = f"https://{alt_host}"
                        if resp.status_code in (429, 502, 503):
                            await asyncio.sleep(0.4)
                        try:
                            resp2 = await client.get(alt_url, headers=_rotated_headers())
                            if resp2 is not None and resp2.status_code < 400:
                                resp = resp2
                        except Exception:
                            pass
                except Exception as fetch_err:
                    logger.debug(f"[SCRAPER] Fetch failed for {target_url}: {fetch_err}")
                    # Try www. / scheme fallback once before giving up on a live domain
                    try:
                        alt_host = f"www.{dom_check}" if not urlparse(target_url).netloc.lower().startswith("www.") else dom_check
                        resp = await client.get(f"https://{alt_host}", headers=_rotated_headers())
                    except Exception:
                        resp = None
                    if not resp or resp.status_code >= 400:
                        snip_hit = self._build_lead_from_metadata_snippet(target_url, country, city, niche, known_metadata)
                        if snip_hit:
                            return snip_hit
                        return None

                if not resp or resp.status_code >= 400:
                    logger.debug(
                        f"[SCRAPER] {target_url} non-success: "
                        f"{resp.status_code if resp else 'NO_RESPONSE'}"
                    )
                    snip_hit = self._build_lead_from_metadata_snippet(target_url, country, city, niche, known_metadata)
                    if snip_hit:
                        return snip_hit
                    return None

                base_url = str(resp.url)
                base_domain = urlparse(base_url).netloc.replace("www.", "").lower()
                headers_dict = dict(resp.headers)

                lead = self.parse_html_content(
                    html_content=resp.text,
                    source_url=base_url,
                    country=country,
                    city=city,
                    niche=niche,
                    headers=headers_dict,
                )

                if lead and lead.all_emails and len(lead.all_emails) >= 3:
                    logger.info(
                        f"[SCRAPER] ✅ Root page hit on {target_url} ({len(lead.all_emails)} emails): "
                        f"{len(lead.all_emails)} email(s) | Primary: {lead.primary_email} | "
                        f"Company: {lead.company_name}"
                    )
                    lead.all_emails = lead.all_emails[:4]
                    if known_metadata:
                        k_title = (known_metadata.get("title") or "").strip()
                        if k_title and (not lead.company_name or len(lead.company_name) <= 3 or lead.company_name.lower() == base_domain.split('.')[0]):
                            lead.company_name = self.extract_clean_company_name(None, k_title, base_domain) or k_title
                        k_phone = _normalize_phone(known_metadata.get("phone") or "")
                        if k_phone:
                            lead.phone_numbers = _dedupe_phones(list(lead.phone_numbers) + [k_phone])
                    return lead

                # ── Attempt 2: Discover contact subpages ─────────────
                if lead and lead.all_emails:
                    logger.info(
                        f"[SCRAPER] Root page found {len(lead.all_emails)} email(s) on {target_url}. "
                        f"Scanning subpages to extract up to 3 distinct contacts..."
                    )
                else:
                    logger.info(
                        f"[SCRAPER] No emails on root of {target_url}. "
                        f"Scanning for contact/about subpages..."
                    )
                soup = BeautifulSoup(resp.text, "html.parser")
                candidate_subpages: List[str] = []
                primary_contacts: List[str] = []
                legal_privacy: List[str] = []
                other_subpages: List[str] = []

                for a_tag in soup.find_all("a", href=True):
                    href = a_tag["href"].strip()
                    text = a_tag.get_text(strip=True).lower()
                    href_lower = href.lower()
                    if any(kw in href_lower or kw in text for kw in CONTACT_SUBPAGE_KEYWORDS):
                        full_sub_url = urljoin(base_url, href)
                        sub_domain = urlparse(full_sub_url).netloc.replace("www.", "").lower()
                        if sub_domain == base_domain and full_sub_url != base_url:
                            if any(k in href_lower for k in ("privacy", "legal", "terms", "datenschutz", "impressum", "imprint")):
                                if full_sub_url not in legal_privacy:
                                    legal_privacy.append(full_sub_url)
                            elif any(k in href_lower or k in text for k in ("contact", "kontakt", "about", "team", "estimating", "bid", "leadership", "staff", "ansprechpartner", "locations")):
                                if full_sub_url not in primary_contacts:
                                    primary_contacts.append(full_sub_url)
                            else:
                                if full_sub_url not in other_subpages:
                                    other_subpages.append(full_sub_url)

                # Prioritize commercial contact/about/team/estimating pages FIRST (keep legal/imprint as last resort)
                candidate_subpages = (primary_contacts[:4] + other_subpages[:2] + legal_privacy[:1])

                # Ensure key contact/about/team paths are probed when not already discovered
                for sp in ("/contact", "/contact-us", "/about", "/about-us", "/team", "/estimating"):
                    if len(candidate_subpages) >= 5:
                        break
                    guess_url = urljoin(base_url, sp)
                    if guess_url not in candidate_subpages and guess_url != base_url:
                        candidate_subpages.append(guess_url)

                for sp in COMMON_SUBPATHS:
                    if len(candidate_subpages) >= 6:
                        break
                    guess_url = urljoin(base_url, sp)
                    if guess_url not in candidate_subpages and guess_url != base_url:
                        candidate_subpages.append(guess_url)

                # Limit to 5 commercial subpages crawled in parallel
                candidate_subpages = candidate_subpages[:5]
                logger.info(
                    f"[SCRAPER] {len(candidate_subpages)} contact subpage(s) queued for "
                    f"{base_domain}: {candidate_subpages}"
                )

                # Pre-compute root niche score for subpage inheritance
                root_niche_score = 40
                try:
                    root_title = soup.find("title").text.strip() if soup.find("title") and soup.find("title").text else ""
                    root_meta = ""
                    desc_tag = soup.find("meta", attrs={"name": re.compile(r"description", re.I)})
                    if desc_tag and desc_tag.get("content"):
                        root_meta = desc_tag["content"].strip()
                    root_text = soup.get_text(separator=" ", strip=True)
                    sc, _ = LeadValidationFilter.calculate_niche_score(niche, root_title, root_text, root_meta, base_domain)
                    root_niche_score = max(sc, 1)
                except Exception:
                    pass

                # Fetch candidate subpages concurrently with tight per-subpage timeout
                async def _fetch_subpage(sub_url: str):
                    if is_cancelled and is_cancelled():
                        return None
                    try:
                        sub_to = httpx.Timeout(connect=2.5, read=3.5, write=3.0, pool=3.0)
                        sub_resp = await client.get(sub_url, timeout=sub_to)
                        if sub_resp.status_code < 400:
                            return (sub_url, sub_resp)
                    except Exception as sub_err:
                        logger.debug(f"[SCRAPER] Subpage fetch error for {sub_url}: {sub_err}")
                    return None

                subpage_tasks = [_fetch_subpage(su) for su in candidate_subpages]
                sub_results = await asyncio.gather(*subpage_tasks, return_exceptions=True)

                # Aggregate emails across root and subpages up to 3 distinct contacts
                all_found_emails: Dict[str, ScrapedEmail] = {}
                if lead and lead.all_emails:
                    for em in lead.all_emails:
                        all_found_emails[em.email.lower().strip()] = em

                for res in sub_results:
                    if is_cancelled and is_cancelled():
                        return None
                    if isinstance(res, tuple) and res[1] is not None:
                        sub_url, sub_resp = res
                        try:
                            sub_lead = self.parse_html_content(
                                html_content=sub_resp.text,
                                source_url=str(sub_resp.url),
                                country=country,
                                city=city,
                                niche=niche,
                                headers=dict(sub_resp.headers),
                                inherited_niche_score=root_niche_score,
                            )
                            if sub_lead and sub_lead.all_emails:
                                for em in sub_lead.all_emails:
                                    em_clean = em.email.lower().strip()
                                    if em_clean not in all_found_emails:
                                        all_found_emails[em_clean] = em
                                if not lead:
                                    lead = sub_lead
                                elif (not lead.company_name or len(lead.company_name) <= 2) and sub_lead.company_name:
                                    lead.company_name = sub_lead.company_name
                                if len(all_found_emails) >= 4:
                                    break
                            else:
                                logger.debug(f"[SCRAPER] No valid emails on subpage {sub_url}")
                        except Exception as parse_err:
                            logger.debug(f"[SCRAPER] Subpage parsing error for {sub_url}: {parse_err}")

                if all_found_emails and lead:
                    # Sort by priority score descending
                    ranked_list = sorted(all_found_emails.values(), key=lambda e: e.priority_score, reverse=True)
                    # Keep up to 4 distinct valid emails
                    lead.all_emails = ranked_list[:4]
                    lead.primary_email = lead.all_emails[0].email
                    lead.primary_email_tier = lead.all_emails[0].tier
                    if known_metadata:
                        k_title = (known_metadata.get("title") or "").strip()
                        if k_title and (not lead.company_name or len(lead.company_name) <= 3 or lead.company_name.lower() == base_domain.split('.')[0]):
                            lead.company_name = self.extract_clean_company_name(None, k_title, base_domain) or k_title
                        k_phone = _normalize_phone(known_metadata.get("phone") or "")
                        if k_phone:
                            lead.phone_numbers = _dedupe_phones(list(lead.phone_numbers) + [k_phone])
                    logger.info(
                        f"[SCRAPER] ✅ Aggregated {len(lead.all_emails)} distinct email(s) for {base_domain} "
                        f"(Primary: {lead.primary_email}): {[e.email for e in lead.all_emails]}"
                    )
                    return lead

                snip_fb = self._build_lead_from_metadata_snippet(base_url, country, city, niche, known_metadata)
                if snip_fb:
                    logger.info(f"[SCRAPER] ✅ Recovered snippet email {snip_fb.primary_email} for {target_url}")
                    return snip_fb

                # Last-chance Serper public email lookup for JS/SPA/contact-form domains
                if discovery_agent and base_domain and not (is_cancelled and is_cancelled()):
                    try:
                        q_dom_em = f"{base_domain} email contact"
                        dom_items = await discovery_agent.query_serper_search(
                            q_dom_em, country, page=1, client=client, num=5, is_cancelled=is_cancelled
                        )
                        dom_snippets = " ".join(
                            f"{it.get('title', '')} {it.get('snippet', '')}" for it in (dom_items or [])
                        ).strip()
                        if dom_snippets:
                            merged_meta = dict(known_metadata or {})
                            merged_meta["snippet"] = f"{merged_meta.get('snippet', '')} {dom_snippets}".strip()
                            dom_lead = self._build_lead_from_metadata_snippet(base_url, country, city, niche, merged_meta)
                            if dom_lead:
                                logger.info(f"[SCRAPER] ✅ Recovered indexed public email {dom_lead.primary_email} for JS/form domain {base_domain}")
                                return dom_lead
                    except Exception as _dom_ex:
                        logger.debug(f"[SCRAPER] Domain email fallback warning for {base_domain}: {_dom_ex}")

                logger.warning(
                    f"[SCRAPER] ✗ Discarding {target_url}: "
                    f"0 business emails after root + {len(candidate_subpages)} subpages."
                )
                return None

        except Exception as ex:
            logger.error(
                f"[SCRAPER] Unexpected error for {target_url}: "
                f"{type(ex).__name__} — {ex}",
                exc_info=False,
            )
            return self._build_lead_from_metadata_snippet(target_url, country, city, niche, known_metadata)

    async def scrape_mode_candidate(
        self,
        url: str,
        workspace_mode: str = "google",
        discovery_agent: Optional[SearchDiscoveryAgent] = None,
        country: str = "United States",
        city: str = "",
        niche: str = "Commercial Construction",
        is_cancelled: Optional[Any] = None,
        known_metadata: Optional[Dict[str, Any]] = None,
        linkedin_target_type: str = "",
    ) -> Optional[Lead]:
        """
        Mode-aware candidate scraper supporting:
          - 'google': Standard company website DeepScraperAgent crawl (preserves existing logic).
          - 'bluebook': Crawls The Bluebook profile URL + external official contractor website for 4 fields.
          - 'linkedin': Resolves B2B company website / snippet contacts from Serper metadata + crawls website.
        """
        mode = (workspace_mode or "google").strip().lower()
        if mode == "google":
            lead = await self.scrape_url(
                url=url, country=country, city=city, niche=niche,
                is_cancelled=is_cancelled, known_metadata=known_metadata,
            )
            if lead:
                lead.workspace_mode = "google"
            return lead

        if mode == "bluebook":
            return await self._scrape_bluebook_candidate(
                url=url, discovery_agent=discovery_agent, country=country, city=city, niche=niche,
                is_cancelled=is_cancelled, known_metadata=known_metadata,
            )

        if mode == "linkedin":
            return await self._scrape_linkedin_candidate(
                url=url, discovery_agent=discovery_agent, country=country, city=city, niche=niche,
                is_cancelled=is_cancelled, known_metadata=known_metadata,
                linkedin_target_type=linkedin_target_type,
            )

        return None

    async def _scrape_bluebook_candidate(
        self,
        url: str,
        discovery_agent: Optional[SearchDiscoveryAgent] = None,
        country: str = "United States",
        city: str = "",
        niche: str = "Commercial Construction",
        is_cancelled: Optional[Any] = None,
        known_metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[Lead]:
        """Extracts Company Name, Phone, Website URL, and Emails from a Bluebook listing or linked site."""
        if is_cancelled and is_cancelled():
            return None
        if "thebluebook.com" not in url.lower():
            site_lead = await self.scrape_url(
                url=url,
                country=country or "United States",
                city=city,
                niche=niche,
                is_cancelled=is_cancelled,
                known_metadata=known_metadata,
                discovery_agent=discovery_agent,
            )
            if site_lead:
                site_lead.workspace_mode = "bluebook"
            return site_lead
        meta = known_metadata or {}
        raw_title = (meta.get("title") or "").strip()
        if self._is_listicle_or_blog_article(raw_title, url, urlparse(url).netloc):
            return None
        meta_title = re.split(r'\s*[\|\-]\s*The Blue Book', raw_title, flags=re.IGNORECASE)[0].split("|")[0].strip()
        meta_title = re.sub(r'\s+in\s+[A-Za-z\s]+,\s*[A-Z]{2}$', '', meta_title).strip()
        meta_title = re.sub(r'^(?:contact\s+us\s*[:\-–—]?\s*|contact\s+)', '', meta_title, flags=re.IGNORECASE).strip()
        meta_phone = (meta.get("phone") or "").strip()
        meta_snippet = (meta.get("snippet") or "").strip()

        # Guard against single-specialty off-trade mismatches (e.g., Fence company returned during Plumbing & Mechanical hunt)
        _n_low = (niche or "").strip().lower()
        _t_low = f"{meta_title} {raw_title}".lower()
        if _n_low and any(k in _n_low for k in ("plumbing", "mechanical", "hvac", "electrical", "roofing", "concrete", "masonry", "drywall", "painting", "flooring")):
            for _off_trade in ("fence", "fencing", "pest control", "lawn care", "moving company", "carpet cleaning"):
                if _off_trade in _t_low and _off_trade not in _n_low:
                    if not any(req_w in _t_low for req_w in re.findall(r"[a-z]{4,}", _n_low) if req_w not in ("contractors", "commercial", "construction", "services", "companies")):
                        logger.debug(f"[BLUEBOOK] Skipping off-trade listing '{meta_title}' for niche='{niche}'")
                        return None

        req_timeout = httpx.Timeout(connect=2.0, read=3.5, write=3.0, pool=3.0)
        ext_website = ""
        emails_found: Set[str] = set()
        phones: List[str] = [meta_phone] if meta_phone else []

        try:
            async with httpx.AsyncClient(headers=_rotated_headers(), timeout=req_timeout, follow_redirects=True, verify=False) as client:
                resp = await client.get(url)
                if resp.status_code < 400:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    raw_text = soup.get_text(" ", strip=True)
                    h1 = soup.find("h1")
                    if h1 and h1.get_text(strip=True):
                        h1_txt = re.split(r'\s*[\|\-]\s*The Blue Book', h1.get_text(strip=True), flags=re.IGNORECASE)[0].strip()
                        if h1_txt:
                            meta_title = h1_txt[:120]
                    for a in soup.find_all("a", href=True):
                        href = a["href"].strip()
                        if href.lower().startswith("mailto:"):
                            em = self._clean_extracted_email(href[7:].split("?")[0].strip())
                            if em and not self._is_junk_email(em):
                                emails_found.add(em)
                        elif href.lower().startswith("tel:"):
                            ph = _normalize_phone(href[4:])
                            if ph and len(re.sub(r"\D", "", ph)) >= 7:
                                phones.append(ph)
                        elif href.startswith("http") and "thebluebook.com" not in href.lower():
                            cand_u = SearchDiscoveryAgent.clean_candidate_url(href, workspace_mode="google")
                            if cand_u and not ext_website and _domain_matches_company(meta_title, cand_u):
                                ext_website = cand_u
                    if not ext_website:
                        for m_url in re.findall(r'"(?:website|url|sameAs)"\s*:\s*"(https?://[^"]+)"', resp.text, flags=re.IGNORECASE):
                            if "thebluebook.com" not in m_url.lower():
                                cand_u = SearchDiscoveryAgent.clean_candidate_url(m_url, workspace_mode="google")
                                if cand_u:
                                    ext_website = cand_u
                                    break
                    for m in EMAIL_REGEX.findall(raw_text):
                        em = self._clean_extracted_email(m)
                        if em and not self._is_junk_email(em):
                            emails_found.add(em)
                    for pm in re.findall(r'(?:\+1[\s.-]?)?(?:\(\d{3}\)[\s.-]?|\d{3}[\s.-])\d{3}[\s.-]\d{4}\b', raw_text):
                        phones.append(pm.strip())
                else:
                    logger.debug(f"[BLUEBOOK] Profile HTTP {resp.status_code} for {url} — resolving company website via Serper")
        except Exception as ex:
            logger.debug(f"[BLUEBOOK] Profile fetch failed for {url}: {ex}")

        # Scan snippet as fallback (handles obfuscated [at]/(dot)/cfemail too)
        for em in self._extract_valid_emails_from_text(meta_snippet, ""):
            emails_found.add(em)
        for pm in re.findall(r'(?:\+1[\s.-]?)?(?:\(\d{3}\)[\s.-]?|\d{3}[\s.-])\d{3}[\s.-]\d{4}\b', meta_snippet):
            phones.append(pm.strip())

        # Resolve official contractor website via Serper when Bluebook profile blocks scraping or hides link
        site_snippets: List[str] = []
        if not ext_website and discovery_agent and meta_title and len(meta_title) >= 3 and not (is_cancelled and is_cancelled()):
            try:
                async with httpx.AsyncClient(headers=_rotated_headers(), timeout=5.5, follow_redirects=True, verify=False) as s_client:
                    clean_bb_title = " ".join(re.sub(r'[&"\(\)]+', " ", meta_title).split())
                    q_site = f"{clean_bb_title} {city} official website".strip()
                    res_items = await discovery_agent.query_serper_search(
                        q_site, country or "United States", page=1, client=s_client, num=6, is_cancelled=is_cancelled
                    )
                    fallback_clean = ""
                    for it in res_items:
                        blob = f"{it.get('title', '')} {it.get('snippet', '')}".strip()
                        if blob:
                            site_snippets.append(blob)
                            for em in self._extract_valid_emails_from_text(blob, ""):
                                emails_found.add(em)
                        cand_u = SearchDiscoveryAgent.clean_candidate_url(it.get("link", ""), workspace_mode="google")
                        if not cand_u:
                            continue
                        if _domain_matches_company(meta_title, cand_u):
                            if not ext_website:
                                ext_website = cand_u
                            if it.get("phone"):
                                phones.append(it["phone"])
                        elif not fallback_clean and not any(b in cand_u.lower() for b in _LINKEDIN_NON_COMPANY_DOMAINS):
                            fallback_clean = cand_u
                    if not ext_website and fallback_clean:
                        ext_website = fallback_clean
            except Exception as ex:
                logger.debug(f"[BLUEBOOK] Site resolution fallback warning for '{meta_title}': {ex}")

        phones = _dedupe_phones(phones)

        # Follow official company website to extract/enrich emails & phones
        if ext_website and not (is_cancelled and is_cancelled()):
            site_lead = await self.scrape_url(
                url=ext_website, country=country or "United States", city=city, niche=niche,
                is_cancelled=is_cancelled,
                known_metadata={
                    "title": meta_title,
                    "phone": phones[0] if phones else "",
                    "snippet": " ".join([meta_snippet] + site_snippets).strip(),
                },
                discovery_agent=discovery_agent,
            )
            if site_lead:
                site_lead.workspace_mode = "bluebook"
                site_lead.phone_numbers = _dedupe_phones(phones + list(site_lead.phone_numbers))
                site_lead.metadata["bluebook_url"] = url
                if meta_title and (not site_lead.company_name or len(site_lead.company_name) <= 3):
                    site_lead.company_name = meta_title
                return site_lead

        # Last-chance Serper public contact email snippet lookup for the Bluebook contractor
        if not emails_found and discovery_agent and meta_title and len(meta_title) >= 3 and not (is_cancelled and is_cancelled()):
            try:
                async with httpx.AsyncClient(headers=_rotated_headers(), timeout=5.5, follow_redirects=True, verify=False) as s_client:
                    clean_bb_title = " ".join(re.sub(r'[&"\(\)]+', " ", meta_title).split())
                    q_em = f"{clean_bb_title} {city} email contact".strip()
                    em_items = await discovery_agent.query_serper_search(
                        q_em, country or "United States", page=1, client=s_client, num=5, is_cancelled=is_cancelled
                    )
                    for it in em_items:
                        blob = f"{it.get('title', '')} {it.get('snippet', '')}"
                        for em in self._extract_valid_emails_from_text(blob, ""):
                            emails_found.add(em)
                        if not ext_website:
                            cu = SearchDiscoveryAgent.clean_candidate_url(it.get("link", ""), workspace_mode="google")
                            if cu and _domain_matches_company(meta_title, cu):
                                ext_website = cu
            except Exception as ex:
                logger.debug(f"[BLUEBOOK] Email snippet fallback warning for '{meta_title}': {ex}")

        if not emails_found:
            return None

        valid_emails = []
        for raw_em in emails_found:
            if self._is_junk_email(raw_em):
                continue
            em_dom = raw_em.split("@")[-1] if "@" in raw_em else "thebluebook.com"
            ok, cl_em, _ = LeadValidationFilter.sanitize_and_validate_email(raw_em, em_dom)
            if ok and cl_em:
                ok_role, _ = LeadValidationFilter.check_role_and_domain_blocker(cl_em, em_dom)
                if ok_role:
                    valid_emails.append(cl_em)
        if not valid_emails:
            return None

        ranked = PriorityEmailFinder.rank_emails(valid_emails, page_source=url)
        prim = PriorityEmailFinder.pick_primary_email(ranked) or ranked[0]
        target_site = ext_website or url
        target_dom = urlparse(target_site).netloc.replace("www.", "").lower()
        clean_city = city if (city or "").strip().lower() != (country or "United States").strip().lower() else ""
        return Lead(
            company_name=meta_title or LeadValidationFilter.extract_brand_name_from_domain(target_dom),
            domain=target_dom,
            website_url=target_site,
            target_country=country or "United States",
            target_city=clean_city,
            industry_niche=niche,
            primary_email=prim.email,
            primary_email_tier=prim.tier,
            priority_score=max(65, prim.priority_score),
            all_emails=ranked[:3],
            phone_numbers=_dedupe_phones(phones),
            workspace_mode="bluebook",
            quality_tag="TIER-1-ESTIMATING",
            metadata={"bluebook_url": url},
        )

    async def _scrape_linkedin_candidate(
        self,
        url: str,
        discovery_agent: Optional[SearchDiscoveryAgent] = None,
        country: str = "United States",
        city: str = "",
        niche: str = "",
        is_cancelled: Optional[Any] = None,
        known_metadata: Optional[Dict[str, Any]] = None,
        linkedin_target_type: str = "",
    ) -> Optional[Lead]:
        """Resolves accurate organization/domain/contact details from LinkedIn while preserving canonical LinkedIn URLs."""
        if is_cancelled and is_cancelled():
            return None
        # Support direct B2B company website URLs from LinkedIn fallback waves cleanly
        if "linkedin.com" not in (url or "").lower():
            site_lead = await self.scrape_url(
                url=url,
                country=country or "United States",
                city=city,
                niche=niche,
                is_cancelled=is_cancelled,
                known_metadata=known_metadata,
                discovery_agent=discovery_agent,
            )
            if site_lead:
                site_lead.workspace_mode = "linkedin"
            return site_lead
        canon_li_url = SearchDiscoveryAgent.clean_candidate_url(
            url, workspace_mode="linkedin", linkedin_target_type=linkedin_target_type
        )
        if not canon_li_url:
            return None
        url = canon_li_url

        meta = known_metadata or {}
        raw_title = (meta.get("title") or "").strip()
        snippet = (meta.get("snippet") or "").strip()
        combined_text = f"{raw_title} {snippet}"

        clean_country = (country or "United States").strip()
        clean_city = (city or "").strip()
        if clean_city.lower() == clean_country.lower():
            clean_city = ""

        clean_t = re.sub(r'\s*\|\s*LinkedIn.*$', '', raw_title, flags=re.IGNORECASE).strip()
        clean_t = re.sub(r'\s*-\s*LinkedIn.*$', '', clean_t, flags=re.IGNORECASE).strip()
        parts = [p.strip() for p in re.split(r'\s+[-–—]\s+', clean_t) if p.strip()]
        is_person_profile = "/company/" not in url.lower()
        person_name = parts[0] if (is_person_profile and parts) else ""
        _role_words = (
            "estimator", "manager", "director", "engineer", "recruiter", "founder", "ceo", "vp",
            "president", "consultant", "specialist", "contractor", "superintendent", "coordinator",
            "architect", "developer", "owner", "partner", "broker", "agent", "lead", "head of", "officer"
        )
        company_name = ""
        if not is_person_profile:
            company_name = parts[0] if parts else clean_t
        else:
            at_match = re.search(r'\b(?:at|with)\s+([A-Z][A-Za-z0-9&.,\'\s-]{2,60})', clean_t)
            snip_at = re.search(r'(?:Experience:|Company:|Works\s+at|Employed\s+at|\bat)\s+([A-Z][A-Za-z0-9&.,\'\s-]{2,55})', snippet)
            if len(parts) >= 3 and not any(k in parts[-1].lower() for k in _role_words):
                company_name = parts[-1]
            elif at_match:
                company_name = at_match.group(1).strip()
            elif snip_at:
                company_name = snip_at.group(1).strip()
            elif len(parts) == 2 and not any(k in parts[1].lower() for k in _role_words):
                company_name = parts[1]
            if not company_name and snippet:
                corp_m = re.search(
                    r'(?:at|@|·|\||-\s+)\s*([A-Z][A-Za-z0-9&.,\'\s-]{2,48}?\s+(?:LLC|Inc\.?|Corp\.?|Co\.?|Group|Construction|Contractors?|Builders?|Roofing|Plumbing|Mechanical|Electric(?:al)?|Engineering|Services|Solutions|Partners|Enterprises))\b',
                    snippet,
                )
                if corp_m:
                    company_name = corp_m.group(1).strip()
            if company_name and person_name and company_name.strip().lower() == person_name.strip().lower():
                company_name = ""
            if company_name:
                company_name = re.split(r'\s*[|\·•]\s*', company_name)[0].strip()

        phones: List[str] = []
        if meta.get("phone"):
            phones.append(meta["phone"].strip())
        for pm in re.findall(r'(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)[\s.-]?|\d{3}[\s.-])\d{3,4}[\s.-]\d{4}\b', combined_text):
            phones.append(pm.strip())
        phones = _dedupe_phones(phones)

        snippet_emails: List[str] = self._extract_valid_emails_from_text(combined_text, "")

        company_site = ""
        li_site_snippets: List[str] = []
        lookup_label = company_name if (company_name and len(company_name) >= 3) else (
            f"{person_name} {niche}".strip() if (is_person_profile and person_name and len(person_name) >= 3) else ""
        )
        if discovery_agent and lookup_label and not (is_cancelled and is_cancelled()):
            try:
                async with httpx.AsyncClient(headers=_rotated_headers(), timeout=8.0, follow_redirects=True, verify=False) as client:
                    clean_co = " ".join(re.sub(r'[&"\(\)]+', " ", lookup_label).split())
                    q = (
                        f"{clean_co} {clean_city} official website".strip()
                        if company_name
                        else f"{clean_co} {clean_city} company website contact".strip()
                    )
                    res_items = await discovery_agent.query_serper_search(
                        q, clean_country, page=1, client=client, num=6, is_cancelled=is_cancelled
                    )
                    fallback_site = ""
                    for it in res_items:
                        blob = f"{it.get('title', '')} {it.get('snippet', '')}".strip()
                        if blob:
                            li_site_snippets.append(blob)
                            for em in self._extract_valid_emails_from_text(blob, ""):
                                if em not in snippet_emails:
                                    snippet_emails.append(em)
                        c_url = SearchDiscoveryAgent.clean_candidate_url(it.get("link", ""), workspace_mode="google")
                        if not c_url:
                            continue
                        if company_name and _domain_matches_company(company_name, c_url):
                            if not company_site:
                                company_site = c_url
                        elif not fallback_site and not any(b in c_url.lower() for b in _LINKEDIN_NON_COMPANY_DOMAINS):
                            fallback_site = c_url
                    if not company_site and fallback_site:
                        company_site = fallback_site
                        if not company_name:
                            cand_dom = urlparse(company_site).netloc.replace("www.", "").lower()
                            company_name = LeadValidationFilter.extract_brand_name_from_domain(cand_dom)
            except Exception as ex:
                logger.debug(f"[LINKEDIN] Domain lookup warning for '{lookup_label}': {ex}")

        if company_site and not (is_cancelled and is_cancelled()):
            site_lead = await self.scrape_url(
                url=company_site, country=clean_country, city=clean_city, niche=niche,
                is_cancelled=is_cancelled,
                known_metadata={
                    "title": company_name,
                    "phone": phones[0] if phones else "",
                    "snippet": " ".join([snippet] + li_site_snippets).strip(),
                },
                discovery_agent=discovery_agent,
            )
            if site_lead:
                site_lead.workspace_mode = "linkedin"
                site_lead.website_url = url
                site_lead.target_country = clean_country
                site_lead.target_city = clean_city
                site_lead.metadata["linkedin_url"] = url
                site_lead.metadata["company_website"] = company_site
                site_lead.phone_numbers = _dedupe_phones(phones + list(site_lead.phone_numbers))
                if snippet_emails:
                    existing_em = {e.email.lower() for e in site_lead.all_emails}
                    for se in snippet_emails:
                        if se.lower() not in existing_em:
                            ranked_se = PriorityEmailFinder.rank_emails([se], page_source=url)
                            if ranked_se:
                                site_lead.all_emails.insert(0, ranked_se[0])
                                site_lead.primary_email = ranked_se[0].email
                                site_lead.primary_email_tier = ranked_se[0].tier
                return site_lead

        # Last-chance public email snippet lookup for the LinkedIn organization/contact
        if not snippet_emails and discovery_agent and lookup_label and not (is_cancelled and is_cancelled()):
            try:
                async with httpx.AsyncClient(headers=_rotated_headers(), timeout=5.5, follow_redirects=True, verify=False) as s_client:
                    clean_li_lbl = " ".join(re.sub(r'[&"\(\)]+', " ", company_name or lookup_label).split())
                    q_li_em = f"{clean_li_lbl} {clean_city} email contact".strip()
                    em_items = await discovery_agent.query_serper_search(
                        q_li_em, clean_country, page=1, client=s_client, num=5, is_cancelled=is_cancelled
                    )
                    for it in em_items:
                        blob = f"{it.get('title', '')} {it.get('snippet', '')}"
                        for em in self._extract_valid_emails_from_text(blob, ""):
                            if em not in snippet_emails:
                                snippet_emails.append(em)
            except Exception as ex:
                logger.debug(f"[LINKEDIN] Email snippet fallback warning for '{lookup_label}': {ex}")

        if not snippet_emails:
            return None

        valid_em = []
        for se in snippet_emails:
            if self._is_junk_email(se):
                continue
            dom = se.split("@")[-1]
            ok, cl, _ = LeadValidationFilter.sanitize_and_validate_email(se, dom)
            if ok and cl:
                ok_role, _ = LeadValidationFilter.check_role_and_domain_blocker(cl, dom)
                if ok_role:
                    valid_em.append(cl)
        if not valid_em:
            return None

        ranked = PriorityEmailFinder.rank_emails(valid_em, page_source=url)
        prim = PriorityEmailFinder.pick_primary_email(ranked) or ranked[0]
        dom_fallback = prim.email.split("@")[-1]
        _pub_webmail = {"gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "icloud.com", "aol.com", "proton.me", "protonmail.com"}
        resolved_org = re.sub(r'^(?:contact\s+us\s*[:\-–—]?\s*|contact\s+)', '', str(company_name or ""), flags=re.IGNORECASE).strip()
        if (not resolved_org) or (person_name and resolved_org.strip().lower() == person_name.strip().lower()):
            if dom_fallback and dom_fallback.lower() not in _pub_webmail:
                resolved_org = LeadValidationFilter.extract_brand_name_from_domain(dom_fallback)
            else:
                resolved_org = "Commercial Partner"
        resolved_org = LeadValidationFilter.clean_company_name(resolved_org, dom_fallback)
        return Lead(
            company_name=resolved_org,
            domain=dom_fallback,
            website_url=url,
            target_country=clean_country,
            target_city=clean_city,
            industry_niche=niche or "B2B",
            primary_email=prim.email,
            primary_email_tier=prim.tier,
            priority_score=max(65, prim.priority_score),
            all_emails=ranked[:4],
            phone_numbers=_dedupe_phones(phones),
            workspace_mode="linkedin",
            quality_tag=prim.tier.value.replace("_", "-"),
            metadata={"linkedin_url": url, "company_website": company_site},
        )
