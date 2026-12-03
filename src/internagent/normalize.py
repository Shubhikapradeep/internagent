"""URL canonicalization, text normalization, fingerprints."""
from __future__ import annotations

import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING_PARAMS = re.compile(r"^(utm_.*|refid|trackingid|trk|trkemail|lipi|midtoken|midsig|eid|otptoken|ref|source|src|gh_src|lever-source|fbclid|gclid)$", re.I)
LINKEDIN_JOB = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(?:[^/?#]*-)?(\d{6,})")
INTERNSHALA_JOB = re.compile(r"internshala\.com/(?:internship|job)/detail/([a-z0-9\-]+?)(?:[/?#]|$)", re.I)

COMPANY_SUFFIX = re.compile(r"\b(pvt\.?|private|ltd\.?|limited|inc\.?|llc|llp|technologies|technology|labs?|solutions|india|corp\.?|co\.?)\b", re.I)


def canonical_url(url: str | None) -> str:
    if not url:
        return ""
    url = url.strip()
    m = LINKEDIN_JOB.search(url)
    if m:
        return f"https://www.linkedin.com/jobs/view/{m.group(1)}"
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False) if not TRACKING_PARAMS.match(k)]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower() or "https", parts.netloc.lower().removeprefix("www."), path, urlencode(query), ""))


def source_id_from_url(url: str | None) -> tuple[str, str] | None:
    """Return (source, id) when a URL identifies a platform job."""
    if not url:
        return None
    if m := LINKEDIN_JOB.search(url):
        return "linkedin", m.group(1)
    if m := INTERNSHALA_JOB.search(url):
        return "internshala", m.group(1).lower()
    return None


def norm_text(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9+#]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def norm_company(s: str) -> str:
    return re.sub(r"\s+", " ", COMPANY_SUFFIX.sub(" ", norm_text(s))).strip()


def norm_title(s: str) -> str:
    s = norm_text(s)
    s = re.sub(r"\b(summer|winter|2026|2027|2028|remote|hybrid|onsite|in office|work from home|wfh)\b", " ", s)
    s = re.sub(r"\binternship\b", "intern", s)
    return re.sub(r"\s+", " ", s).strip()


def primary_city(location: str) -> str:
    loc = norm_text(location)
    for city in ("bengaluru", "bangalore", "hyderabad", "pune", "chennai", "mumbai", "delhi", "gurgaon", "gurugram", "noida", "kolkata"):
        if city in loc:
            return "bengaluru" if city == "bangalore" else ("gurugram" if city == "gurgaon" else city)
    if "remote" in loc or "work from home" in loc:
        return "remote"
    return loc.split(" ")[0] if loc else ""


def fingerprint(company: str, title: str, location: str) -> str:
    key = f"{norm_company(company)}|{norm_title(title)}|{primary_city(location)}"
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def normalize_ws(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip().lower()
