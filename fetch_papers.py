#!/usr/bin/env python3
"""
📚 Research Paper Tracker - Daily Auto-Fetch Script (v2)
Fetches papers from arXiv, Semantic Scholar, and Papers with Code,
filters for quality (top venues + big tech), and pushes to Notion.

v2 Improvements:
- Better venue detection: distinguishes "accepted at" vs "submitted to"
- Broader time window: searches past 30 days, not just yesterday
- Relevance scoring: multi-keyword matching to filter out tangential papers
- Claude AI relevance check when API key is available

Designed to run as a GitHub Actions cron job.
"""

import os
import json
import re
import time
import logging
from datetime import datetime, timedelta
from typing import Optional

import requests

# ──────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────

NOTION_API_KEY = os.environ["NOTION_API_KEY"]
NOTION_DATABASE_ID = os.environ["NOTION_DATABASE_ID"]
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

# How many days back to search (broader window catches more papers)
SEARCH_WINDOW_DAYS = 30

# Your topic sub-libraries with TIGHT keyword sets for relevance filtering
TOPICS = {
    "Human Motion Generation": {
        "arxiv_queries": [
            "human motion generation",
            "human motion synthesis",
            "text to motion generation",
            "motion diffusion model",
            "text-driven human animation",
            "motion latent diffusion",
        ],
        "arxiv_categories": ["cs.CV", "cs.GR", "cs.AI"],
        "semantic_scholar_queries": [
            "human motion generation deep learning",
            "text-driven motion synthesis diffusion",
        ],
        # Papers must match AT LEAST relevance_threshold of these keyword groups
        # Each group is OR-ed internally, groups are AND-ed with threshold
        "relevance_keywords": [
            ["motion generation", "motion synthesis", "motion prediction",
             "motion diffusion", "text-to-motion", "text to motion",
             "human motion", "body motion", "character motion",
             "motion prior", "motion model"],
            ["human", "body", "character", "skeleton", "pose",
             "avatar", "pedestrian", "person"],
        ],
        "relevance_threshold": 2,  # must match all 2 groups
        # Negative keywords: if title contains these, likely not relevant
        "negative_keywords": [
            "motion planning robot", "autonomous driving", "motion estimation optical flow",
            "camera motion", "object motion", "motion detection surveillance",
            "emotion", "promotion", "motivation",
        ],
    },
    "Rigging / Skinning": {
        "arxiv_queries": [
            "automatic character rigging",
            "neural skinning weights",
            "skeleton extraction mesh",
            "neural blend shapes skinning",
            "learning mesh deformation skeleton",
            "automatic skeleton rigging 3D",
        ],
        "arxiv_categories": ["cs.CV", "cs.GR"],
        "semantic_scholar_queries": [
            "automatic character rigging neural network",
            "neural skinning weights mesh deformation",
        ],
        "relevance_keywords": [
            ["rigging", "skinning", "skeleton", "blend shapes", "blend weights",
             "skin weights", "bone", "joint", "deformation",
             "mesh deformation", "linear blend", "dual quaternion"],
            ["character", "mesh", "3d model", "body", "avatar",
             "animation", "articulated"],
        ],
        "relevance_threshold": 2,
        "negative_keywords": [
            "election rigging", "price rigging",
            "skinning attack", "adversarial",
        ],
    },
}

# ── Venue detection ──────────────────────────

# These patterns indicate a paper IS accepted/published at a venue
ACCEPTED_PATTERNS = [
    r"accepted\s+(at|to|by|in)\s+",
    r"published\s+(at|in|by)\s+",
    r"appear(s|ing|ed)?\s+(at|in)\s+",
    r"to appear\s+(at|in)\s+",
    r"presented\s+at\s+",
    r"proceedings\s+of\s+",
    r"oral\s+(at|presentation\s+at)\s+",
    r"spotlight\s+(at|presentation\s+at)\s+",
    r"poster\s+at\s+",
    r"(best\s+paper|award)\s+(at|from)\s+",
]

# These patterns indicate NOT YET accepted (submitted / under review)
SUBMITTED_PATTERNS = [
    r"submitted\s+to\s+",
    r"under\s+review\s+(at|for)\s+",
    r"in\s+review\s+(at|for)\s+",
    r"in\s+submission\s+to\s+",
    r"preprint",
    r"work\s+in\s+progress",
    r"under\s+consideration",
]

TOP_VENUES_REGEX = {
    "CVPR":           r"\bcvpr\b",
    "ICCV":           r"\biccv\b",
    "ECCV":           r"\beccv\b",
    "SIGGRAPH":       r"\bsiggraph\b(?!\s*asia)",
    "SIGGRAPH Asia":  r"\bsiggraph\s*asia\b",
    "NeurIPS":        r"\b(neurips|nips)\b",
    "ICLR":           r"\biclr\b",
    "ICML":           r"\bicml\b",
    "3DV":            r"\b3dv\b",
    "AAAI":           r"\baaai\b",
}

# Journal refs that definitively mean published
JOURNAL_VENUES = {
    "tog": "SIGGRAPH",
    "transactions on graphics": "SIGGRAPH",
    "ieee transactions on pattern analysis": "CVPR",  # TPAMI, close enough
}

BIG_TECH_KEYWORDS = {
    "meta": "Meta", "facebook": "Meta", "fair": "Meta",
    "google": "Google", "deepmind": "Google",
    "nvidia": "NVIDIA", "tencent": "Tencent",
    "microsoft": "Microsoft", "apple": "Apple",
    "adobe": "Adobe", "bytedance": "ByteDance",
    "baidu": "Other", "amazon": "Other", "openai": "Other",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)


# ──────────────────────────────────────────────
# Relevance Scoring
# ──────────────────────────────────────────────

def check_relevance(paper: dict, topic_config: dict) -> bool:
    """
    Check if a paper is actually relevant to the topic.
    Uses keyword group matching + negative keyword filtering.
    """
    text = (
        paper.get("title", "") + " " + paper.get("abstract", "")
    ).lower()

    # Check negative keywords first (fast rejection)
    for neg in topic_config.get("negative_keywords", []):
        if neg.lower() in text:
            return False

    # Check keyword groups
    groups = topic_config.get("relevance_keywords", [])
    threshold = topic_config.get("relevance_threshold", 1)

    matched_groups = 0
    for group in groups:
        if any(kw.lower() in text for kw in group):
            matched_groups += 1

    return matched_groups >= threshold


# ──────────────────────────────────────────────
# Venue Detection (v2 - much more careful)
# ──────────────────────────────────────────────

def detect_venue_v2(paper: dict) -> dict:
    """
    Carefully detect venue, distinguishing accepted vs submitted.
    Returns: {"venue": str|None, "venue_status": "accepted"|"submitted"|"journal"|None}
    """
    comment = paper.get("comment", "")
    journal_ref = paper.get("journal_ref", "")
    venue_raw = paper.get("venue_raw", "")

    # Combine all venue-related text
    all_text = f"{comment} {journal_ref} {venue_raw}".lower()

    if not all_text.strip():
        return {"venue": None, "venue_status": None}

    # Step 1: Check journal_ref — this is definitive (already published)
    for journal_key, venue_name in JOURNAL_VENUES.items():
        if journal_key in journal_ref.lower():
            return {"venue": venue_name, "venue_status": "journal"}

    # Step 2: Find which venue is mentioned
    detected_venue = None
    for venue_name, pattern in TOP_VENUES_REGEX.items():
        if re.search(pattern, all_text):
            detected_venue = venue_name
            break

    if not detected_venue:
        return {"venue": None, "venue_status": None}

    # Step 3: Check if it's "submitted to" vs "accepted at"
    # Check submitted patterns FIRST (if submitted, NOT accepted)
    for pattern in SUBMITTED_PATTERNS:
        match = re.search(pattern + r".*" + re.escape(detected_venue.lower()), all_text)
        if match:
            return {"venue": detected_venue, "venue_status": "submitted"}
        # Also check if venue appears before the pattern context
        for vp in TOP_VENUES_REGEX.values():
            combined = re.search(vp + r".*" + pattern.rstrip(r"\s+"), all_text)
            if combined:
                return {"venue": detected_venue, "venue_status": "submitted"}

    # Check accepted patterns
    for pattern in ACCEPTED_PATTERNS:
        if re.search(pattern, all_text):
            return {"venue": detected_venue, "venue_status": "accepted"}

    # Step 4: Semantic Scholar venue field is usually reliable
    # (it only lists venue for published papers)
    if venue_raw and detected_venue:
        return {"venue": detected_venue, "venue_status": "accepted"}

    # Step 5: If venue is mentioned in comment but no accepted/submitted signal,
    # it's ambiguous. Be conservative and mark as submitted.
    if detected_venue and comment and not journal_ref:
        return {"venue": detected_venue, "venue_status": "submitted"}

    return {"venue": detected_venue, "venue_status": "accepted"}


def detect_company(paper: dict) -> Optional[str]:
    """Detect if authors are from a big tech company."""
    text = (
        paper.get("affiliations_raw", "") + " " +
        paper.get("authors_str", "")
    ).lower()

    for keyword, company in BIG_TECH_KEYWORDS.items():
        if keyword in text:
            return company
    return None


# ──────────────────────────────────────────────
# arXiv API
# ──────────────────────────────────────────────

def search_arxiv(query: str, categories: list[str], max_results: int = 50) -> list[dict]:
    """Search arXiv API for recent papers."""
    import xml.etree.ElementTree as ET

    cat_filter = " OR ".join(f"cat:{c}" for c in categories)
    full_query = f"all:{query} AND ({cat_filter})"

    params = {
        "search_query": full_query,
        "start": 0,
        "max_results": max_results,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
    }

    try:
        resp = requests.get("http://export.arxiv.org/api/query", params=params, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.warning(f"arXiv search failed for '{query}': {e}")
        return []

    ns = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
    root = ET.fromstring(resp.text)

    cutoff_date = (datetime.now() - timedelta(days=SEARCH_WINDOW_DAYS)).strftime("%Y-%m-%d")
    papers = []

    for entry in root.findall("atom:entry", ns):
        arxiv_id_raw = entry.find("atom:id", ns).text.strip()
        arxiv_id = arxiv_id_raw.split("/abs/")[-1]

        # Remove version suffix for cleaner ID
        arxiv_id_clean = re.sub(r"v\d+$", "", arxiv_id)

        title = entry.find("atom:title", ns).text.strip().replace("\n", " ")
        title = re.sub(r"\s+", " ", title)  # collapse whitespace
        summary = entry.find("atom:summary", ns).text.strip().replace("\n", " ")
        summary = re.sub(r"\s+", " ", summary)
        published = entry.find("atom:published", ns).text.strip()[:10]

        # Skip papers older than our window
        if published < cutoff_date:
            continue

        authors = []
        affiliations = []
        for author in entry.findall("atom:author", ns):
            name_el = author.find("atom:name", ns)
            if name_el is not None:
                authors.append(name_el.text.strip())
            affil_el = author.find("arxiv:affiliation", ns)
            if affil_el is not None:
                affiliations.append(affil_el.text.strip())

        comment_el = entry.find("arxiv:comment", ns)
        comment = comment_el.text.strip() if comment_el is not None else ""
        journal_el = entry.find("arxiv:journal_ref", ns)
        journal_ref = journal_el.text.strip() if journal_el is not None else ""

        papers.append({
            "arxiv_id": arxiv_id_clean,
            "title": title,
            "authors": authors,
            "abstract": summary[:600],
            "published": published,
            "arxiv_url": f"https://arxiv.org/abs/{arxiv_id_clean}",
            "comment": comment,
            "journal_ref": journal_ref,
            "authors_str": ", ".join(authors[:5])
                          + (" et al." if len(authors) > 5 else ""),
            "affiliations_raw": " ".join(affiliations),
        })

    return papers


# ──────────────────────────────────────────────
# Semantic Scholar API
# ──────────────────────────────────────────────

def search_semantic_scholar(query: str, max_results: int = 30) -> list[dict]:
    """Search Semantic Scholar for recent papers with venue info."""
    url = "https://api.semanticscholar.org/graph/v1/paper/search"
    current_year = datetime.now().year
    params = {
        "query": query,
        "limit": max_results,
        "fields": "title,authors,venue,year,externalIds,abstract,url,openAccessPdf",
        "year": f"{current_year - 1}-{current_year}",
    }
    headers = {}
    s2_key = os.environ.get("SEMANTIC_SCHOLAR_API_KEY")
    if s2_key:
        headers["x-api-key"] = s2_key

    try:
        resp = requests.get(url, params=params, headers=headers, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        log.warning(f"Semantic Scholar search failed: {e}")
        return []

    papers = []
    for p in data.get("data", []):
        ext_ids = p.get("externalIds") or {}
        arxiv_id = ext_ids.get("ArXiv", "")

        author_names = [a["name"] for a in (p.get("authors") or [])]
        papers.append({
            "arxiv_id": arxiv_id,
            "title": p.get("title", ""),
            "authors": author_names,
            "authors_str": ", ".join(author_names[:5])
                          + (" et al." if len(author_names) > 5 else ""),
            "abstract": (p.get("abstract") or "")[:600],
            "published": f"{p.get('year', '')}-01-01" if p.get("year") else "",
            "arxiv_url": f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else p.get("url", ""),
            "venue_raw": p.get("venue", ""),
            "affiliations_raw": "",
            "comment": "",
            "journal_ref": "",
        })

    return papers


# ──────────────────────────────────────────────
# Papers with Code - GitHub repo lookup
# ──────────────────────────────────────────────

def get_github_repo(arxiv_id: str) -> Optional[dict]:
    """Look up the code repo for a paper on Papers with Code."""
    if not arxiv_id:
        return None
    url = f"https://paperswithcode.com/api/v1/papers/{arxiv_id}/repositories/"
    try:
        resp = requests.get(url, timeout=15)
        if resp.status_code != 200:
            return None
        repos = resp.json().get("results", [])
        if not repos:
            return None
        best = max(repos, key=lambda r: r.get("stars", 0))
        return {
            "github_url": best.get("url", ""),
            "stars": best.get("stars", 0),
            "is_official": best.get("is_official", False),
        }
    except Exception:
        return None


# ──────────────────────────────────────────────
# Claude AI - Relevance & Quality Check (optional)
# ──────────────────────────────────────────────

def claude_classify(paper: dict, topic: str) -> Optional[dict]:
    """
    Use Claude API to verify relevance and classify quality.
    Returns None if API key not set or call fails.
    """
    if not ANTHROPIC_API_KEY:
        return None

    try:
        from anthropic import Anthropic
        client = Anthropic(api_key=ANTHROPIC_API_KEY)
    except Exception:
        return None

    prompt = f"""You are a research paper classifier. Analyze this paper for a literature tracker focused on "{topic}".

Title: {paper['title']}
Authors: {paper['authors_str']}
Abstract: {paper['abstract'][:500]}
arXiv comment: {paper.get('comment', 'N/A')}
Journal ref: {paper.get('journal_ref', 'N/A')}

Answer these questions:
1. Is this paper DIRECTLY relevant to "{topic}"? Be strict — the paper's main contribution must be about this topic, not just mentioning it in passing.
2. Is it CONFIRMED accepted/published at a top venue (CVPR, ICCV, ECCV, SIGGRAPH, SIGGRAPH Asia, NeurIPS, ICLR, ICML, 3DV, AAAI, TOG)? Only say yes if the comment/journal clearly says "accepted" or "published". "Submitted to" does NOT count.
3. Are authors from a major tech company (Meta/FAIR, Google/DeepMind, NVIDIA, Tencent, Microsoft, Apple, Adobe, ByteDance)?

Respond ONLY with this JSON, no other text:
{{"relevant": true/false, "venue": "VENUE_NAME or null", "venue_confirmed": true/false, "company": "COMPANY_NAME or null"}}"""

    try:
        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=200,
            messages=[{"role": "user", "content": prompt}],
        )
        text = response.content[0].text.strip()
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            result = json.loads(match.group())
            log.info(f"    🤖 Claude: relevant={result.get('relevant')}, "
                     f"venue={result.get('venue')}, confirmed={result.get('venue_confirmed')}, "
                     f"company={result.get('company')}")
            return result
    except Exception as e:
        log.warning(f"Claude classification failed: {e}")

    return None


# ──────────────────────────────────────────────
# Quality Classification Pipeline
# ──────────────────────────────────────────────

def classify_paper(paper: dict, topic_name: str, topic_config: dict) -> Optional[dict]:
    """
    Full classification pipeline. Returns quality dict or None if paper should be skipped.
    
    Logic:
    1. Check relevance via keyword matching
    2. Detect venue (accepted vs submitted)
    3. Detect company affiliation
    4. Optionally verify with Claude
    5. Only include if: accepted at top venue OR from big tech
    """

    # Step 1: Basic relevance check
    if not check_relevance(paper, topic_config):
        return None

    # Step 2: Venue detection
    venue_info = detect_venue_v2(paper)
    venue = venue_info["venue"]
    venue_status = venue_info["venue_status"]

    # Step 3: Company detection
    company = detect_company(paper)

    # Step 4: If we have Claude, use it for uncertain cases
    claude_result = None
    if ANTHROPIC_API_KEY:
        # Use Claude if: no clear quality signal, OR venue is "submitted" (need verification)
        needs_claude = (
            (not venue and not company) or
            (venue_status == "submitted")
        )
        if needs_claude:
            claude_result = claude_classify(paper, topic_name)
            if claude_result:
                if not claude_result.get("relevant", False):
                    return None
                if claude_result.get("venue") and claude_result.get("venue_confirmed"):
                    venue = claude_result["venue"]
                    venue_status = "accepted"
                if claude_result.get("company"):
                    company = claude_result["company"]

    # Step 5: Determine quality source
    # ONLY accept papers that are confirmed at top venues (not just submitted)
    venue_qualifies = venue and venue_status in ("accepted", "journal")

    if venue_qualifies and company:
        quality_source = "Both"
    elif venue_qualifies:
        quality_source = "Top Venue"
    elif company:
        quality_source = "Big Tech"
    else:
        return None  # Skip: no quality signal

    return {
        "venue": venue or "Tech Report",
        "venue_status": venue_status,
        "company": company,
        "quality_source": quality_source,
    }


# ──────────────────────────────────────────────
# Notion API
# ──────────────────────────────────────────────

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_API_KEY}",
    "Content-Type": "application/json",
    "Notion-Version": "2022-06-28",
}


def get_existing_titles() -> set[str]:
    """Fetch all existing paper titles to avoid duplicates."""
    titles = set()
    url = f"https://api.notion.com/v1/databases/{NOTION_DATABASE_ID}/query"
    has_more = True
    start_cursor = None

    while has_more:
        body = {"page_size": 100}
        if start_cursor:
            body["start_cursor"] = start_cursor

        try:
            resp = requests.post(url, headers=NOTION_HEADERS, json=body, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            log.error(f"Failed to query Notion: {e}")
            return titles

        for page in data.get("results", []):
            title_prop = page["properties"].get("Paper Title", {})
            title_parts = title_prop.get("title", [])
            if title_parts:
                titles.add(title_parts[0].get("text", {}).get("content", "").strip().lower())

        has_more = data.get("has_more", False)
        start_cursor = data.get("next_cursor")

    return titles


def add_paper_to_notion(paper: dict, topic: str, quality: dict, repo: Optional[dict]) -> bool:
    """Add a single paper to the Notion database."""
    url = "https://api.notion.com/v1/pages"

    properties = {
        "Paper Title": {"title": [{"text": {"content": paper["title"][:2000]}}]},
        "Authors": {"rich_text": [{"text": {"content": paper["authors_str"][:2000]}}]},
        "Topic": {"multi_select": [{"name": topic}]},
        "Reading Status": {"status": {"name": "Not started"}},
        "arXiv URL": {"url": paper.get("arxiv_url")},
        "Date Added": {"date": {"start": datetime.now().strftime("%Y-%m-%d")}},
        "Abstract": {"rich_text": [{"text": {"content": paper["abstract"][:2000]}}]},
    }

    # Venue (only if confirmed accepted/published)
    if quality.get("venue") and quality.get("venue") != "Tech Report":
        properties["Venue"] = {"select": {"name": quality["venue"]}}
    elif quality.get("company"):
        properties["Venue"] = {"select": {"name": "Tech Report"}}

    # Year
    year_str = paper.get("published", "")[:4]
    if year_str.isdigit():
        properties["Year"] = {"number": int(year_str)}

    # Paper Date
    if paper.get("published") and len(paper["published"]) >= 10:
        properties["Paper Date"] = {"date": {"start": paper["published"][:10]}}

    # Quality Source
    if quality.get("quality_source"):
        properties["Quality Source"] = {"select": {"name": quality["quality_source"]}}

    # Company
    if quality.get("company"):
        properties["Company"] = {"select": {"name": quality["company"]}}

    # GitHub info
    if repo:
        properties["GitHub URL"] = {"url": repo["github_url"]}
        properties["Stars"] = {"number": repo["stars"]}
        properties["Has Code"] = {"checkbox": True}
    else:
        properties["Has Code"] = {"checkbox": False}

    body = {
        "parent": {"database_id": NOTION_DATABASE_ID},
        "properties": properties,
    }

    try:
        resp = requests.post(url, headers=NOTION_HEADERS, json=body, timeout=30)
        resp.raise_for_status()
        return True
    except Exception as e:
        log.error(f"Failed to add paper '{paper['title'][:60]}': {e}")
        return False


# ──────────────────────────────────────────────
# Main Pipeline
# ──────────────────────────────────────────────

def run_pipeline():
    log.info("=" * 60)
    log.info("📚 Research Paper Tracker v2 - Daily Fetch")
    log.info(f"   Search window: {SEARCH_WINDOW_DAYS} days")
    log.info(f"   Claude AI: {'enabled' if ANTHROPIC_API_KEY else 'disabled'}")
    log.info("=" * 60)

    # Step 1: Get existing papers to avoid duplicates
    log.info("Fetching existing papers from Notion...")
    existing = get_existing_titles()
    log.info(f"Found {len(existing)} existing papers in database.")

    total_added = 0
    total_skipped_relevance = 0
    total_skipped_quality = 0

    for topic_name, topic_config in TOPICS.items():
        log.info(f"\n{'─' * 50}")
        log.info(f"📂 Topic: {topic_name}")
        log.info(f"{'─' * 50}")

        all_papers = []

        # Search arXiv (larger window, more results)
        for query in topic_config["arxiv_queries"]:
            log.info(f"  🔍 arXiv: '{query}'")
            papers = search_arxiv(query, topic_config["arxiv_categories"], max_results=50)
            log.info(f"     → {len(papers)} results")
            all_papers.extend(papers)
            time.sleep(3)  # arXiv rate limit

        # Search Semantic Scholar
        for query in topic_config.get("semantic_scholar_queries", []):
            log.info(f"  🔍 Semantic Scholar: '{query}'")
            papers = search_semantic_scholar(query, max_results=30)
            log.info(f"     → {len(papers)} results")
            all_papers.extend(papers)
            time.sleep(1)

        # Deduplicate by normalized title
        seen = set()
        unique_papers = []
        for p in all_papers:
            # Normalize: lowercase, strip whitespace, remove punctuation for matching
            norm_title = re.sub(r"[^\w\s]", "", p["title"].lower()).strip()
            norm_title = re.sub(r"\s+", " ", norm_title)
            if norm_title not in seen and norm_title not in existing:
                seen.add(norm_title)
                unique_papers.append(p)

        log.info(f"\n  📊 {len(unique_papers)} new unique papers (after dedup)")

        # Classify and add
        added = 0
        skipped_relevance = 0
        skipped_quality = 0

        for paper in unique_papers:
            quality = classify_paper(paper, topic_name, topic_config)

            if quality is None:
                # Determine skip reason for logging
                if not check_relevance(paper, topic_config):
                    skipped_relevance += 1
                else:
                    skipped_quality += 1
                continue

            log.info(f"\n  ✨ QUALIFIED: {paper['title'][:70]}...")
            log.info(f"     Venue: {quality['venue']} ({quality.get('venue_status', '?')})")
            log.info(f"     Company: {quality.get('company', 'N/A')}")
            log.info(f"     Quality: {quality['quality_source']}")

            # Look up code repo
            repo = get_github_repo(paper.get("arxiv_id", ""))
            if repo:
                log.info(f"     Code: {repo['github_url']} ({repo['stars']}⭐)")

            # Add to Notion
            success = add_paper_to_notion(paper, topic_name, quality, repo)
            if success:
                added += 1
                # Add normalized title to existing set
                norm = re.sub(r"[^\w\s]", "", paper["title"].lower()).strip()
                existing.add(re.sub(r"\s+", " ", norm))
                log.info(f"     ✅ Added to Notion!")

            time.sleep(0.5)  # Notion rate limit

        log.info(f"\n  {'─' * 40}")
        log.info(f"  📂 {topic_name} summary:")
        log.info(f"     Added: {added}")
        log.info(f"     Skipped (not relevant): {skipped_relevance}")
        log.info(f"     Skipped (no quality signal): {skipped_quality}")

        total_added += added
        total_skipped_relevance += skipped_relevance
        total_skipped_quality += skipped_quality

    log.info(f"\n{'=' * 60}")
    log.info(f"🎉 Done!")
    log.info(f"   Total added: {total_added}")
    log.info(f"   Total skipped (relevance): {total_skipped_relevance}")
    log.info(f"   Total skipped (quality): {total_skipped_quality}")
    log.info(f"{'=' * 60}")


if __name__ == "__main__":
    run_pipeline()
