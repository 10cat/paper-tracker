#!/usr/bin/env python3
"""
📚 Research Paper Tracker - Daily Auto-Fetch Script
Fetches papers from arXiv, Semantic Scholar, and Papers with Code,
filters for quality (top venues + big tech), and pushes to Notion.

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
from anthropic import Anthropic

# ──────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────

NOTION_API_KEY = os.environ["NOTION_API_KEY"]
NOTION_DATABASE_ID = os.environ["NOTION_DATABASE_ID"]
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

# Your topic sub-libraries and their arXiv search queries
TOPICS = {
    "Human Motion Generation": {
        "arxiv_queries": [
            "human motion generation",
            "human motion synthesis",
            "text to motion",
            "motion diffusion model",
            "character animation generation",
        ],
        "arxiv_categories": ["cs.CV", "cs.GR", "cs.AI"],
        "semantic_scholar_queries": [
            "human motion generation deep learning",
            "text-driven motion synthesis",
        ],
    },
    "Rigging / Skinning": {
        "arxiv_queries": [
            "automatic rigging",
            "character rigging neural",
            "skinning weights prediction",
            "skeleton estimation mesh",
            "neural blend shapes",
        ],
        "arxiv_categories": ["cs.CV", "cs.GR"],
        "semantic_scholar_queries": [
            "automatic character rigging deep learning",
            "neural skinning weights",
        ],
    },
}

# Quality filter criteria
TOP_VENUES = {
    "cvpr", "iccv", "eccv", "siggraph", "siggraph asia",
    "neurips", "nips", "iclr", "icml", "3dv", "aaai",
    "tog",  # ACM Transactions on Graphics (SIGGRAPH journal)
}

BIG_TECH_KEYWORDS = {
    "meta", "facebook", "fair", "google", "deepmind", "nvidia",
    "tencent", "microsoft", "apple", "adobe", "bytedance",
    "baidu", "amazon", "openai",
}

VENUE_MAPPING = {
    "cvpr": "CVPR", "iccv": "ICCV", "eccv": "ECCV",
    "siggraph": "SIGGRAPH", "siggraph asia": "SIGGRAPH Asia",
    "neurips": "NeurIPS", "nips": "NeurIPS",
    "iclr": "ICLR", "icml": "ICML", "3dv": "3DV", "aaai": "AAAI",
    "tog": "SIGGRAPH",
}

COMPANY_MAPPING = {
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
# arXiv API
# ──────────────────────────────────────────────

def search_arxiv(query: str, categories: list[str], max_results: int = 30) -> list[dict]:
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

    resp = requests.get("http://export.arxiv.org/api/query", params=params, timeout=30)
    resp.raise_for_status()

    ns = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
    root = ET.fromstring(resp.text)

    papers = []
    for entry in root.findall("atom:entry", ns):
        arxiv_id = entry.find("atom:id", ns).text.strip().split("/abs/")[-1]
        title = entry.find("atom:title", ns).text.strip().replace("\n", " ")
        summary = entry.find("atom:summary", ns).text.strip().replace("\n", " ")
        published = entry.find("atom:published", ns).text.strip()[:10]

        authors = []
        for author in entry.findall("atom:author", ns):
            name = author.find("atom:name", ns)
            if name is not None:
                authors.append(name.text.strip())
            affil = author.find("arxiv:affiliation", ns)
            if affil is not None:
                authors[-1] += f" ({affil.text.strip()})"

        # Extract categories
        categories_found = []
        for cat in entry.findall("atom:category", ns):
            categories_found.append(cat.get("term", ""))

        # Check for journal/comment refs (venue hints)
        comment_el = entry.find("arxiv:comment", ns)
        comment = comment_el.text.strip() if comment_el is not None else ""
        journal_el = entry.find("arxiv:journal_ref", ns)
        journal_ref = journal_el.text.strip() if journal_el is not None else ""

        papers.append({
            "arxiv_id": arxiv_id,
            "title": title,
            "authors": authors,
            "abstract": summary[:500],
            "published": published,
            "arxiv_url": f"https://arxiv.org/abs/{arxiv_id}",
            "comment": comment,
            "journal_ref": journal_ref,
            "authors_str": ", ".join(a.split(" (")[0] for a in authors[:5])
                          + (" et al." if len(authors) > 5 else ""),
            "affiliations_raw": " ".join(authors),
        })

    return papers


# ──────────────────────────────────────────────
# Semantic Scholar API
# ──────────────────────────────────────────────

def search_semantic_scholar(query: str, max_results: int = 20) -> list[dict]:
    """Search Semantic Scholar for recent papers with venue info."""
    url = "https://api.semanticscholar.org/graph/v1/paper/search"
    params = {
        "query": query,
        "limit": max_results,
        "fields": "title,authors,venue,year,externalIds,abstract,url,openAccessPdf",
        "year": f"{datetime.now().year - 1}-{datetime.now().year}",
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
        arxiv_id = (p.get("externalIds") or {}).get("ArXiv", "")
        papers.append({
            "arxiv_id": arxiv_id,
            "title": p.get("title", ""),
            "authors_str": ", ".join(
                a["name"] for a in (p.get("authors") or [])[:5]
            ) + (" et al." if len(p.get("authors") or []) > 5 else ""),
            "abstract": (p.get("abstract") or "")[:500],
            "published": f"{p.get('year', '')}-01-01" if p.get("year") else "",
            "arxiv_url": f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else p.get("url", ""),
            "venue_raw": p.get("venue", ""),
            "affiliations_raw": "",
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
        # Pick the repo with most stars
        best = max(repos, key=lambda r: r.get("stars", 0))
        return {
            "github_url": best.get("url", ""),
            "stars": best.get("stars", 0),
            "is_official": best.get("is_official", False),
        }
    except Exception:
        return None


# ──────────────────────────────────────────────
# Quality Filtering
# ──────────────────────────────────────────────

def detect_venue(paper: dict) -> Optional[str]:
    """Detect if the paper is from a top venue."""
    text = " ".join([
        paper.get("comment", ""),
        paper.get("journal_ref", ""),
        paper.get("venue_raw", ""),
    ]).lower()

    for venue_key in TOP_VENUES:
        if venue_key in text:
            return VENUE_MAPPING.get(venue_key, "Tech Report")
    return None


def detect_company(paper: dict) -> Optional[str]:
    """Detect if authors are from a big tech company."""
    text = paper.get("affiliations_raw", "").lower() + " " + paper.get("authors_str", "").lower()
    for keyword in BIG_TECH_KEYWORDS:
        if keyword in text:
            return COMPANY_MAPPING.get(keyword, "Other")
    return None


def classify_quality(paper: dict) -> dict:
    """Returns quality classification: venue, company, quality_source."""
    venue = detect_venue(paper)
    company = detect_company(paper)

    if venue and company:
        quality_source = "Both"
    elif venue:
        quality_source = "Top Venue"
    elif company:
        quality_source = "Big Tech"
    else:
        quality_source = None

    return {
        "venue": venue or "Tech Report",
        "company": company,
        "quality_source": quality_source,
    }


def use_claude_for_classification(paper: dict, topic: str) -> dict:
    """Use Claude API as a fallback to classify paper quality and relevance."""
    if not ANTHROPIC_API_KEY:
        return {"relevant": False, "venue": None, "company": None}

    client = Anthropic(api_key=ANTHROPIC_API_KEY)

    prompt = f"""Analyze this research paper for a literature tracker.

Title: {paper['title']}
Authors: {paper['authors_str']}
Abstract: {paper['abstract'][:400]}
Comment/Venue info: {paper.get('comment', '')} {paper.get('journal_ref', '')} {paper.get('venue_raw', '')}

Questions:
1. Is this paper relevant to the topic "{topic}"? (yes/no)
2. Is it published at a top venue (CVPR, ICCV, ECCV, SIGGRAPH, NeurIPS, ICLR, ICML, 3DV, AAAI, or equivalent)? If yes, which one?
3. Are any authors affiliated with a major tech company (Meta/FAIR, Google/DeepMind, NVIDIA, Tencent, Microsoft, Apple, Adobe, ByteDance)? If yes, which company?

Respond ONLY in this JSON format:
{{"relevant": true/false, "venue": "VENUE_NAME or null", "company": "COMPANY_NAME or null"}}"""

    try:
        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=200,
            messages=[{"role": "user", "content": prompt}],
        )
        text = response.content[0].text.strip()
        # Extract JSON from response
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if match:
            return json.loads(match.group())
    except Exception as e:
        log.warning(f"Claude classification failed: {e}")

    return {"relevant": False, "venue": None, "company": None}


# ──────────────────────────────────────────────
# Notion API
# ──────────────────────────────────────────────

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_API_KEY}",
    "Content-Type": "application/json",
    "Notion-Version": "2022-06-28",
}


def get_existing_titles() -> set[str]:
    """Fetch all existing paper titles in the Notion database to avoid duplicates."""
    titles = set()
    url = f"https://api.notion.com/v1/databases/{NOTION_DATABASE_ID}/query"
    has_more = True
    start_cursor = None

    while has_more:
        body = {"page_size": 100}
        if start_cursor:
            body["start_cursor"] = start_cursor

        resp = requests.post(url, headers=NOTION_HEADERS, json=body, timeout=30)
        resp.raise_for_status()
        data = resp.json()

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

    # Venue
    if quality.get("venue"):
        properties["Venue"] = {"select": {"name": quality["venue"]}}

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
        log.error(f"Failed to add paper '{paper['title']}': {e}")
        return False


# ──────────────────────────────────────────────
# Main Pipeline
# ──────────────────────────────────────────────

def run_pipeline():
    log.info("=" * 60)
    log.info("📚 Research Paper Tracker - Daily Fetch")
    log.info("=" * 60)

    # Step 1: Get existing papers to avoid duplicates
    log.info("Fetching existing papers from Notion...")
    existing = get_existing_titles()
    log.info(f"Found {len(existing)} existing papers in database.")

    total_added = 0

    for topic_name, topic_config in TOPICS.items():
        log.info(f"\n{'─' * 40}")
        log.info(f"📂 Processing topic: {topic_name}")
        log.info(f"{'─' * 40}")

        all_papers = []

        # Step 2a: Search arXiv
        for query in topic_config["arxiv_queries"]:
            log.info(f"  🔍 arXiv: '{query}'")
            papers = search_arxiv(query, topic_config["arxiv_categories"], max_results=15)
            all_papers.extend(papers)
            time.sleep(3)  # Be polite to arXiv API

        # Step 2b: Search Semantic Scholar
        for query in topic_config.get("semantic_scholar_queries", []):
            log.info(f"  🔍 Semantic Scholar: '{query}'")
            papers = search_semantic_scholar(query, max_results=10)
            all_papers.extend(papers)
            time.sleep(1)

        # Deduplicate by title
        seen_titles = set()
        unique_papers = []
        for p in all_papers:
            t = p["title"].strip().lower()
            if t not in seen_titles and t not in existing:
                seen_titles.add(t)
                unique_papers.append(p)

        log.info(f"  Found {len(unique_papers)} new unique papers (after dedup).")

        # Step 3: Quality filter
        added_for_topic = 0
        for paper in unique_papers:
            quality = classify_quality(paper)

            # If basic heuristics don't detect quality, try Claude
            if not quality["quality_source"] and ANTHROPIC_API_KEY:
                claude_result = use_claude_for_classification(paper, topic_name)
                if not claude_result.get("relevant", False):
                    continue
                if claude_result.get("venue"):
                    quality["venue"] = claude_result["venue"]
                    quality["quality_source"] = "Top Venue"
                if claude_result.get("company"):
                    quality["company"] = claude_result["company"]
                    if quality["quality_source"] == "Top Venue":
                        quality["quality_source"] = "Both"
                    else:
                        quality["quality_source"] = "Big Tech"

            # Skip if still no quality signal
            if not quality["quality_source"]:
                continue

            # Step 4: Look up code repo
            repo = get_github_repo(paper.get("arxiv_id", ""))
            if repo:
                log.info(f"  💻 Found repo: {repo['github_url']} ({repo['stars']}⭐)")

            # Step 5: Add to Notion
            success = add_paper_to_notion(paper, topic_name, quality, repo)
            if success:
                added_for_topic += 1
                existing.add(paper["title"].strip().lower())
                log.info(f"  ✅ Added: {paper['title'][:80]}...")
            
            time.sleep(0.5)  # Rate limit for Notion API

        log.info(f"  📊 Added {added_for_topic} papers for '{topic_name}'")
        total_added += added_for_topic

    log.info(f"\n{'=' * 60}")
    log.info(f"🎉 Done! Total papers added: {total_added}")
    log.info(f"{'=' * 60}")


if __name__ == "__main__":
    run_pipeline()
