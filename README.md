# 📚 Research Paper Tracker

Automated literature tracking system powered by Notion + GitHub Actions + Claude AI.

## Features

- **Daily auto-fetch**: Searches arXiv, Semantic Scholar, and Papers with Code
- **Quality filtering**: Only adds top-venue papers (CVPR, SIGGRAPH, NeurIPS, etc.) or big-tech reports
- **AI classification**: Uses Claude API as fallback for nuanced venue/affiliation detection
- **Code repo linking**: Automatically finds GitHub repos via Papers with Code
- **Topic sub-libraries**: Papers are tagged by topic for filtered views in Notion
- **Reading workflow**: Track Unread → Reading → Reviewed status with notes and review comments

## Setup

### 1. Notion Integration

1. Go to [Notion Integrations](https://www.notion.so/my-integrations)
2. Create a new integration (name: "Paper Tracker")
3. Copy the **Internal Integration Secret** → this is your `NOTION_API_KEY`
4. Open your "📚 Research Paper Tracker" database in Notion
5. Click the `•••` menu → **Connections** → add your integration
6. Copy the database ID from the URL:
   ```
   https://www.notion.so/YOUR_DATABASE_ID?v=...
                        ^^^^^^^^^^^^^^^^
   ```

### 2. GitHub Repository

1. Create a new GitHub repo (e.g., `paper-tracker`)
2. Copy all files from this project into the repo
3. Go to **Settings → Secrets and variables → Actions**
4. Add these secrets:

| Secret | Value |
|--------|-------|
| `NOTION_API_KEY` | Your Notion integration secret |
| `NOTION_DATABASE_ID` | `c1bcb5123d194555a31f0cc0412f4b3a` |
| `ANTHROPIC_API_KEY` | Your Anthropic API key (optional but recommended) |
| `SEMANTIC_SCHOLAR_API_KEY` | Your S2 API key (optional, increases rate limits) |

### 3. Run

- **Automatic**: The workflow runs daily at 08:00 UTC
- **Manual**: Go to Actions tab → "Daily Paper Fetch" → "Run workflow"
- **Local test**: 
  ```bash
  export NOTION_API_KEY="your-key"
  export NOTION_DATABASE_ID="your-db-id"
  export ANTHROPIC_API_KEY="your-key"
  pip install -r requirements.txt
  python fetch_papers.py
  ```

## Adding New Topics

Edit the `TOPICS` dictionary in `fetch_papers.py`:

```python
TOPICS = {
    "Your New Topic": {
        "arxiv_queries": [
            "search query 1",
            "search query 2",
        ],
        "arxiv_categories": ["cs.CV", "cs.AI"],
        "semantic_scholar_queries": [
            "semantic scholar query",
        ],
    },
}
```

Then add the topic as a multi-select option in your Notion database.

## Notion Database Views

The database comes with these pre-configured views:

| View | Purpose |
|------|---------|
| 📋 All Papers | Complete table sorted by date added |
| 🏃 Human Motion Generation | Filtered to motion gen topic |
| 🦴 Rigging / Skinning | Filtered to rigging topic |
| 📕 Unread Papers | Papers you haven't read yet |
| ✅ Reviewed Papers | Papers with your notes and reviews |
| 📊 Reading Board | Kanban board by reading status |

## Reading Workflow

1. New papers arrive daily as **Not started**
2. Open the **📕 Unread Papers** view to see what's new
3. When you start reading, change status to **In progress**
4. Fill in **My Notes** and **Review Comments** in the page
5. Mark as **Done** when finished
6. Check **✅ Reviewed Papers** to see all your annotated papers
