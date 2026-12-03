"""Manual capture: a URL plus JD text you copied yourself (always-on fallback)."""
from __future__ import annotations

from pathlib import Path

from ..models import RawJob
from ..normalize import source_id_from_url


def from_paste(url: str, jd_text: str, title: str = "", company: str = "", location: str = "") -> RawJob:
    parsed = source_id_from_url(url)
    source = parsed[0] if parsed else "paste"
    sid = parsed[1] if parsed else None
    return RawJob(source=source, channel="paste", source_job_id=sid, url=url, title=title, company=company,
                  location=location, jd_text=jd_text.strip(), raw_ref=url)


def from_inbox(folder: Path) -> list[tuple[Path, RawJob]]:
    """Drop files into inbox/: first line = URL, rest = JD text. Processed files are moved by the caller."""
    out = []
    for p in sorted(folder.glob("*.txt")):
        text = p.read_text(encoding="utf-8", errors="ignore").strip()
        if not text:
            continue
        first, _, rest = text.partition("\n")
        url = first.strip() if first.strip().startswith("http") else ""
        jd = rest if url else text
        out.append((p, from_paste(url, jd)))
    return out
