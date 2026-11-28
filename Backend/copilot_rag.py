# ============================================================
# Career Digital Twin - Agent 7
# AI Career Copilot (Retrieval-Augmented Chat)
# ============================================================
#
# A per-user RAG system. The Copilot may only talk about the
# data the agents already collected for THIS user:
#
#   - Career Twin        (profile, skills, scores, gaps)
#   - Job Agent          (stored job postings + market snapshot)
#   - Learning Roadmap   (phases, skills, resources)
#   - Learning Progress  (started / completed skills)
#
# PIPELINE
#   1. gather_user_corpus()      -> chunks the user's documents
#   2. retrieve()                -> lexical ranking (IDF)
#   3. answer_copilot_question() -> LLM answers ONLY from the
#      retrieved chunks; anything outside the user's data is
#      refused, because the context never contains it.
#
# IMPORTANT DESIGN DECISIONS
#   - Retrieval is lexical (no embedding API), which is free,
#     deterministic and appropriate for a single user's small
#     corpus. Scores are higher for rarer words (IDF).
#   - When the retrieval finds nothing relevant, the prompt
#     says so explicitly, so the model answers "not in my
#     data" instead of inventing an answer.
#   - No chat messages are stored server-side; the frontend
#     sends recent turns for continuity.
# ============================================================

import math
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from database import career_twins_collection

from learning_progress import get_progress

from agents.learning_roadmap_agent import build_roadmap_structure

from langchain_nvidia_ai_endpoints import ChatNVIDIA

from langchain_core.messages import (
    HumanMessage,
    SystemMessage,
    AIMessage,
)


# ============================================================
# 1. CONFIGURATION
# ============================================================

# How many chunks the retriever keeps for the prompt.

TOP_K = 9

# Chunks scoring below THIS fraction of the best chunk's
# score are considered "not really about the question".

RELEVANCE_CUTOFF = 0.22

# Question length caps (prompt hygiene).

MAX_QUESTION_CHARS = 500

MAX_HISTORY_TURNS = 8


client = ChatNVIDIA(

    model=os.getenv(
        "NVIDIA_LLM_MODEL",
        "nvidia/nemotron-3.5-super-vl-120b-a12b"
    ),

    api_key=os.getenv("NVIDIA_API_KEY"),

    temperature=0.35,

    top_p=1,

    max_completion_tokens=1024,

    timeout=120,
)


# Common words that carry no retrieval signal.

STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on",
    "for", "with", "is", "are", "was", "were", "be", "been",
    "do", "does", "did", "i", "my", "me", "you", "your",
    "what", "which", "who", "whom", "how", "why", "when",
    "where", "can", "should", "would", "could", "will",
    "there", "that", "this", "it", "its", "as", "at", "by",
    "from", "about", "tell", "give", "please", "show",
    "want", "like", "any", "some", "have", "has", "need",
}

# Words in a question that also match a chunk's vocabulary
# when the exact wording differs, so retrieval still works.

SYNONYMS = {
    "jobs": {
        "job", "jobs", "company", "companies", "posting",
        "postings", "position", "positions", "vacancy",
        "opening", "opportunities", "opportunity",
    },
    "skills": {
        "skill", "skills", "skilled", "competency",
        "competencies", "ability", "abilities", "strength",
        "strengths",
    },
    "gaps": {
        "gap", "gaps", "missing", "lack", "lacking",
        "improve", "improvement", "weakness", "weaknesses",
    },
    "courses": {
        "course", "courses", "class", "classes", "tutorial",
        "tutorials", "resource", "resources", "youtube",
        "video", "videos", "certification", "learning",
    },
    "roadmap": {
        "roadmap", "plan", "planning", "path", "steps",
        "step", "phases", "phase", "schedule", "timeline",
        "weeks",
    },
    "market": {
        "market", "trend", "trends", "demand", "industry",
        "hiring", "employers",
    },
    "salary": {
        "salary", "lpa", "compensation", "pay", "package",
    },
    "scores": {
        "score", "scores", "readiness", "percentage",
        "percent", "alignment", "coverage",
    },
    "profile": {
        "resume", "cv", "profile", "twin", "education",
        "projects", "project", "achievements", "achievement",
        "certifications", "college",
    },
    "progress": {
        "progress", "status", "started", "completed",
        "learned", "track", "tracking",
    },
    "target": {
        "target", "goal", "dream", "aspiring", "become",
        "becoming", "career",
    },
    "preferences": {
        "preference", "preferences", "location", "relocation",
        "expectation", "hybrid", "remote", "onsite", "relocate",
    },
}


# ============================================================
# 2. SMALL HELPERS
# ============================================================

def _clean(value: Any) -> str:

    return re.sub(
        r"\s+",
        " ",
        str(value or "").strip()
    )


def _fmt_score(value: Any, suffix: str = "%") -> str:

    try:

        number = float(value)

    except (TypeError, ValueError):

        return "n/a"

    return f"{number:.1f}{suffix}"


def _now_label() -> str:

    return datetime.utcnow().strftime("%Y-%m-%d")


def _doc(
    tag: str,
    title: str,
    text: str,
) -> Dict[str, Any]:

    return {
        "tag": tag,
        "title": title,
        "text": text,
    }


# ============================================================
# 3. TOKENIZING AND RETRIEVAL
# ============================================================

def tokenize(text: str) -> List[str]:

    """Lowercase word tokens without stopwords."""

    words = re.findall(
        r"[a-z0-9+#]+",
        str(text or "").lower(),
    )

    return [
        word
        for word in words
        if word not in STOPWORDS and len(word) > 1
    ]


def expand_query(tokens: List[str]) -> List[str]:

    """Add synonym vocabulary for groups the query touches.

    Only groups the query actually belongs to are expanded, so
    a jobs question gains job vocabulary but nothing else.
    """

    lookup = set(tokens)

    expanded = list(tokens)

    for group in SYNONYMS.values():

        if lookup & group:

            for word in group:

                if word not in lookup:

                    expanded.append(word)

    return expanded


def retrieve(
    corpus: List[Dict[str, Any]],
    question: str,
    top_k: int = TOP_K,
) -> List[Dict[str, Any]]:

    """Rank chunks against the question.

    Score = sum over query terms of
            term frequency in the chunk x IDF(term),
    plus bonuses when the term appears in the chunk's title or
    tag. Returns chunks ordered by descending score, each with
    a "_score" field (relative to the best chunk).
    """

    query = expand_query(
        tokenize(question)
    )

    if not query or not corpus:

        return []

    # Unique word set per doc, for document frequencies.

    doc_words = []

    for chunk in corpus:

        words = set(tokenize(chunk.get("text", "")))

        words |= set(tokenize(chunk.get("title", "")))

        words |= set(tokenize(chunk.get("tag", "")))

        doc_words.append(words)

    number_docs = len(corpus)

    idf = {}

    for word in query:

        containing = sum(
            1 for words in doc_words if word in words
        )

        idf[word] = math.log(
            (number_docs + 1) / (containing + 1)
        ) + 1.0

    scored = []

    for index, chunk in enumerate(corpus):

        frequency = {}

        for word in tokenize(chunk.get("text", "")):

            frequency[word] = frequency.get(word, 0) + 1

        title_words = set(
            tokenize(chunk.get("title", ""))
        )

        tag_words = set(
            tokenize(chunk.get("tag", ""))
        )

        score = 0.0

        for word in query:

            if word in frequency:

                score += (
                    idf.get(word, 1.0)
                    * frequency[word]
                )

            if word in title_words:

                score += 2.0

            if word in tag_words:

                score += 3.0

        if score > 0:

            scored.append((score, index, chunk))

    scored.sort(key=lambda entry: -entry[0])

    best = scored[0][0] if scored else 0.0

    results = []

    for score, _index, chunk in scored[:top_k]:

        if best > 0 and score / best < RELEVANCE_CUTOFF:

            continue

        kept = dict(chunk)

        kept["_score"] = round(score / best, 3)

        results.append(kept)

    return results


# ============================================================
# 4. CORPUS BUILDERS (one per agent's data)
# ============================================================

def build_profile_docs(
    twin: Dict[str, Any],
) -> List[Dict[str, Any]]:

    """Twin profile, preferences and background sections."""

    docs = []

    profile = twin.get("profile") or {}

    profile_lines = []

    for label, key in (
        ("Target role", "target_role"),
        ("Current role", "current_role"),
        ("Experience level", "experience_level"),
        ("Location", "location"),
        ("Preferred industry", "preferred_industry"),
    ):

        value = _clean(profile.get(key))

        if value:

            profile_lines.append(
                f"{label}: {value}"
            )

    skills = twin.get("skills") or []

    if skills:

        profile_lines.append(
            f"Skills on record ({len(skills)}): "
            + ", ".join(str(s) for s in skills)
        )

    target_roles = twin.get("target_roles") or []

    if target_roles:

        profile_lines.append(
            "Roles aiming for: "
            + ", ".join(str(r) for r in target_roles)
        )

    if profile_lines:

        docs.append(
            _doc(
                "PROFILE",
                "Career Twin profile",
                "\n".join(profile_lines),
            )
        )

    preferences = twin.get("preferences") or {}

    preference_lines = []

    label_map = {
        "target_role": "Preferred target role",
        "location": "Preferred location",
        "work_mode": "Work mode",
        "employment_type": "Employment type",
        "salary_expectation": "Salary expectation",
        "relocation": "Willing to relocate",
        "preferred_industry": "Preferred industry",
        "experience_level": "Experience level",
    }

    for key, label in label_map.items():

        value = preferences.get(key)

        if value in (None, "", [], {}):

            continue

        preference_lines.append(
            f"{label}: "
            + (
                "Yes"
                if value is True
                else "No"
                if value is False
                else _clean(value)
            )
        )

    if preference_lines:

        docs.append(
            _doc(
                "PREFERENCES",
                "Saved job preferences",
                "\n".join(preference_lines),
            )
        )

    for field, tag, title in (
        ("education", "EDUCATION", "Education history"),
        ("projects", "PROJECTS", "Projects built"),
        ("certifications", "CERTIFICATIONS",
         "Certifications"),
        ("achievements", "ACHIEVEMENTS",
         "Achievements"),
        ("experience", "EXPERIENCE",
         "Work experience"),
    ):

        entries = twin.get(field) or []

        if entries:

            docs.append(
                _doc(
                    tag,
                    title,
                    "\n".join(
                        "- " + _clean(entry)
                        for entry in entries
                    ),
                )
            )

    return docs


def build_state_docs(
    twin: Dict[str, Any],
) -> List[Dict[str, Any]]:

    """Scores, strengths and gaps from career_state."""

    docs = []

    state = twin.get("career_state") or {}

    if not state:

        return docs

    breakdown = state.get("readiness_breakdown") or {}

    readiness_lines = [
        "Overall readiness score: "
        + _fmt_score(state.get("readiness_score")),
    ]

    for component in (
        "skill_coverage",
        "project_evidence",
        "experience",
        "fundamentals",
        "education",
    ):

        if component in breakdown:

            readiness_lines.append(
                f"- {component.replace('_', ' ').capitalize()}: "
                + _fmt_score(breakdown.get(component))
            )

    matched = state.get("total_matched")

    required = state.get("total_required")

    if required is not None:

        readiness_lines.append(
            f"Required skills matched: {matched} of {required}"
            + (
                f" (strict coverage "
                f"{_fmt_score(state.get('strict_coverage'))})"
                if state.get("strict_coverage") is not None
                else ""
            )
        )

    docs.append(
        _doc(
            "READINESS",
            "Readiness scores",
            "\n".join(readiness_lines),
        )
    )

    alignment_lines = [
        "Market alignment score: "
        + _fmt_score(state.get("market_alignment")),
    ]

    market_breakdown = (
        state.get("market_alignment_breakdown") or {}
    )

    for component in (
        "role_demand",
        "skill_demand",
        "profile_market_match",
        "location_market_fit",
    ):

        if component in market_breakdown:

            alignment_lines.append(
                f"- {component.replace('_', ' ').capitalize()}: "
                + _fmt_score(market_breakdown.get(component))
            )

    explanation = _clean(
        state.get("market_alignment_explanation")
    )

    if explanation:

        alignment_lines.append(
            f"Explanation: {explanation}"
        )

    docs.append(
        _doc(
            "MARKET ALIGNMENT",
            "Market alignment scores",
            "\n".join(alignment_lines),
        )
    )

    strengths = state.get("strengths") or []

    if strengths:

        docs.append(
            _doc(
                "STRENGTHS",
                "Strengths",
                "Strengths for the target role: "
                + ", ".join(str(s) for s in strengths),
            )
        )

    prioritized = state.get("prioritized_gaps") or []

    simple_gaps = state.get("skill_gaps") or []

    gap_lines = []

    if prioritized:

        gap_lines.append(
            "Prioritized skill gaps (close in this order):"
        )

        for gap in prioritized:

            if not isinstance(gap, dict):

                continue

            skill = _clean(gap.get("skill"))

            if not skill:

                continue

            line = (
                f"- {skill} "
                f"[priority: "
                f"{_clean(gap.get('priority')) or 'Medium'}]"
            )

            if gap.get("importance"):

                line += (
                    " - why: "
                    + _clean(gap["importance"])
                )

            if gap.get("learning_suggestion"):

                line += (
                    " - how: "
                    + _clean(
                        gap["learning_suggestion"]
                    )
                )

            gap_lines.append(line)

    elif simple_gaps:

        gap_lines.append(
            "Skill gaps on record: "
            + ", ".join(str(g) for g in simple_gaps)
        )

    if gap_lines:

        docs.append(
            _doc(
                "SKILL GAPS",
                "Skill gaps",
                "\n".join(gap_lines),
            )
        )

    return docs


def build_job_docs(
    twin: Dict[str, Any],
) -> List[Dict[str, Any]]:

    """One doc per stored job posting + a market snapshot."""

    docs = []

    jobs = twin.get("job_opportunities") or []

    for index, job in enumerate(jobs[:10], start=1):

        if not isinstance(job, dict):

            continue

        lines = [
            f"{_clean(job.get('title') or 'Untitled role')}"
            f" at {_clean(job.get('company') or 'Unknown company')}"
            f" (posting {index})",
        ]

        if job.get("location"):

            location_line = (
                f"Location: {_clean(job['location'])}"
            )

            work_mode = _clean(job.get("work_mode"))

            if work_mode and work_mode != "Unknown":

                location_line += (
                    f" (work mode: {work_mode})"
                )

            lines.append(location_line)

        try:

            salary_min = float(job.get("salary_min"))

            salary_max = float(job.get("salary_max"))

            lines.append(
                "Salary: "
                f"â‚¹{salary_min / 100000:.1f} - "
                f"â‚¹{salary_max / 100000:.1f} LPA"
            )

        except (TypeError, ValueError):

            pass

        if job.get("job_score") is not None:

            lines.append(
                "Match score for you: "
                + _fmt_score(job["job_score"])
            )

        if job.get("skill_match_pct") is not None:

            lines.append(
                "Your skills matching this posting: "
                + _fmt_score(job["skill_match_pct"])
            )

        matched = job.get("matched_skills") or []

        missing = job.get("missing_skills") or []

        if matched:

            lines.append(
                "Your skills this posting wants: "
                + ", ".join(str(s) for s in matched)
            )

        if missing:

            lines.append(
                "Skills this posting wants that you lack: "
                + ", ".join(str(s) for s in missing)
            )

        if job.get("source"):

            lines.append(
                f"Source: {_clean(job['source'])}"
            )

        docs.append(
            _doc(
                "JOB OPPORTUNITIES",
                (
                    _clean(job.get("title") or "Job")
                    + " ("
                    + _clean(
                        job.get("company") or "company"
                    )
                    + ")"
                ),
                "\n".join(lines),
            )
        )

    # Market snapshot derived from the SAME postings, so
    # "market" questions have something truthful to answer
    # from. Clearly framed as "from your postings", never
    # presented as a market census.

    if jobs:

        from collections import Counter

        skills_counter = Counter()
        companies_counter = Counter()
        locations_counter = Counter()
        sources_counter = Counter()

        scores = []

        for job in jobs:

            if not isinstance(job, dict):

                continue

            for skill in job.get("matched_skills") or []:

                skills_counter[str(skill)] += 1

            for skill in job.get("missing_skills") or []:

                skills_counter[str(skill)] += 1

            company = _clean(job.get("company"))

            if company:

                companies_counter[company] += 1

            location = _clean(job.get("location"))

            if location:

                locations_counter[location] += 1

            source = _clean(job.get("source"))

            if source:

                sources_counter[source] += 1

            try:

                scores.append(
                    float(job.get("job_score"))
                )

            except (TypeError, ValueError):

                pass

        snapshot = [
            f"Postings collected for you: {len(jobs)}",
            (
                "Average match score: "
                f"{sum(scores) / len(scores):.1f}"
                if scores
                else "No scores recorded"
            ),
            (
                "Skills demanded most: "
                + ", ".join(
                    f"{skill} ({count} "
                    + ("postings)" if count > 1 else "posting)")
                    for skill, count
                    in skills_counter.most_common(8)
                )
            ),
        ]

        if companies_counter:

            snapshot.append(
                "Companies hiring the most: "
                + ", ".join(
                    f"{name} ({count})"
                    for name, count
                    in companies_counter.most_common(5)
                )
            )

        if locations_counter:

            snapshot.append(
                "Locations: "
                + ", ".join(
                    f"{name} ({count})"
                    for name, count
                    in locations_counter.most_common(5)
                )
            )

        if sources_counter:

            snapshot.append(
                "Live job sources: "
                + ", ".join(sources_counter)
            )

        docs.append(
            _doc(
                "MARKET SNAPSHOT",
                "Market snapshot from YOUR postings",
                "\n".join(snapshot),
            )
        )

    return docs


def build_roadmap_docs(
    roadmap: Dict[str, Any],
) -> List[Dict[str, Any]]:

    """Chunks from the roadmap structure (free fast path)."""

    docs = []

    summary = roadmap.get("summary") or {}

    docs.append(
        _doc(
            "ROADMAP OVERVIEW",
            "Learning roadmap overview",
            "\n".join(
                [
                    "Target role: "
                    + (
                        _clean(summary.get("target_role"))
                        or "n/a"
                    ),
                    (
                        f"Phases: {summary.get('total_phases')}, "
                        f"skills to close: "
                        f"{summary.get('total_skills')}, "
                        f"estimated: "
                        f"{summary.get('estimated_weeks')} weeks "
                        f"(~{summary.get('total_estimated_hours')} "
                        "hours at 8h/week)"
                    ),
                    (
                        f"Priority mix: {summary.get('high_priority')} "
                        f"high, {summary.get('medium_priority')}"
                        f" medium, {summary.get('low_priority')} low"
                    ),
                ]
            ),
        )
    )

    for phase_number, phase in enumerate(
        roadmap.get("phases") or [], start=1
    ):

        phase_title = _clean(phase.get("title"))

        phase_header = (
            f"Phase {phase_number}: {phase_title}"
            + (
                f" (priority: "
                f"{_clean(phase.get('priority'))}, duration: "
                f"{_clean(phase.get('suggested_duration'))})"
                if phase.get("priority")
                or phase.get("suggested_duration")
                else ""
            )
        )

        for skill_entry in phase.get("skills") or []:

            skill = _clean(skill_entry.get("skill"))

            if not skill:

                continue

            importance = _clean(
                skill_entry.get("importance")
            )

            status = _clean(
                skill_entry.get("status")
            ) or "not_started"

            lines = [
                phase_header,
                f"Skill: {skill}",
                "Importance: "
                + (importance or "n/a"),
                f"Status: {status}",
            ]

            task = _clean(
                skill_entry.get("practical_task")
            )

            if task:

                lines.append(
                    f"Practical task: {task}"
                )

            resources = skill_entry.get(
                "resources"
            ) or {}

            documentation = resources.get(
                "documentation"
            )

            if isinstance(documentation, dict):

                lines.append(
                    "Official docs: "
                    + _clean(documentation.get("url"))
                )

            platform_links = (
                resources.get("platform_links") or []
            )

            if platform_links:

                lines.append(
                    "Searchable on: "
                    + ", ".join(
                        _clean(link.get("platform"))
                        for link in platform_links
                        if isinstance(link, dict)
                    )
                )

            youtube = (
                resources.get("youtube_resources") or []
            )

            if youtube:

                lines.append(
                    "Courses available (live search): "
                    + "; ".join(
                        _clean(video.get("title"))
                        for video in youtube
                        if isinstance(video, dict)
                    )
                )

            docs.append(
                _doc(
                    "LEARNING ROADMAP",
                    f"Roadmap step: learn {skill}",
                    "\n".join(lines),
                )
            )

    return docs


def build_progress_docs(
    progress: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:

    """Individual progress records + an aggregate."""

    docs = []

    statuses: Dict[str, int] = {}

    for record in progress:

        status = _clean(
            record.get("status") or "unknown"
        )

        statuses[status] = statuses.get(status, 0) + 1

    verified = [
        _clean(record.get("skill"))
        for record in progress
        if record.get("verified") and record.get("skill")
    ]

    summary_lines = [
        "Records: "
        + str(len(progress))
        + (
            " ("
            + ", ".join(
                f"{status}: {count}"
                for status, count
                in sorted(statuses.items())
            )
            + ")"
            if statuses
            else ""
        ),
    ]

    if verified:

        summary_lines.append(
            "Skills verified through the platform: "
            + ", ".join(verified)
        )

    docs.append(
        _doc(
            "LEARNING PROGRESS",
            "Learning progress summary",
            "\n".join(summary_lines),
        )
    )

    for record in progress:

        skill = _clean(record.get("skill"))

        if not skill:

            continue

        lines = [
            f"Skill: {skill}",
            "Status: "
            + (_clean(record.get("status")) or "unknown"),
        ]

        title = _clean(record.get("resource_title"))

        if title:

            title_line = f"Resource: {title}"

            platform = _clean(record.get("platform"))

            if platform:

                title_line += (
                    f" (platform: {platform})"
                )

            lines.append(title_line)

        if record.get("verified"):

            lines.append(
                "Verified: yes (verified through the app)"
            )

        updated = _clean(record.get("updated_at"))

        if updated:

            lines.append(
                f"Last updated: {updated}"
            )

        docs.append(
            _doc(
                "LEARNING PROGRESS",
                f"Progress: {skill}",
                "\n".join(lines),
            )
        )

    return docs


# ============================================================
# 5. GATHER THE FULL PER-USER CORPUS
# ============================================================

def gather_user_corpus(
    user_id: Any,
) -> Dict[str, Any]:

    """Collect every piece of THIS user's agent data.

    Returns {"twin": <doc or None>, "corpus": [chunk...]}.
    A twin without prioritized_gaps still yields PROFILE,
    READINESS (minus breakdown) etc. because every builder
    tolerates missing fields.
    """

    user_id = str(user_id or "").strip()

    if not user_id:

        return {"twin": None, "corpus": []}

    twin = career_twins_collection.find_one(
        {"user_id": user_id}
    )

    if not twin:

        return {"twin": None, "corpus": []}

    corpus: List[Dict[str, Any]] = []

    corpus.extend(build_profile_docs(twin))

    corpus.extend(build_state_docs(twin))

    corpus.extend(build_job_docs(twin))

    # Roadmap is derived from the twin on the FREE fast path
    # (no YouTube API calls are made for the Copilot).

    road_map = build_roadmap_structure(
        twin,
        include_resources=False,
    )

    corpus.extend(build_roadmap_docs(road_map))

    corpus.extend(
        build_progress_docs(get_progress(user_id))
    )

    return {
        "twin": twin,
        "corpus": corpus,
    }


# ============================================================
# 6. PROMPT
# ============================================================

SYSTEM_PROMPT = """You are the AI Career Copilot inside the \
"Career Digital Twin" app. You are talking with ONE specific \
user whose stored data is provided to you in CONTEXT.

STRICT RULES
1. Answer ONLY from the CONTEXT (the user's own agent data). \
Never use outside knowledge for anything about the user.
2. If the answer is not found in the CONTEXT, say briefly \
that this information is not in the user's stored data, then \
suggest which in-app section holds related information \
(Dashboard, Career Twin, Skill Gap Analysis, Job \
Opportunities, Learning & Courses, Career Roadmap, Market \
Intelligence, Future Simulation, Settings). Never invent \
scores, skills, jobs, companies, courses, numbers or dates.
3. Talk about the user in second person ("you have", "your \
readiness"). Never mention "context", "chunks" or \
"documents" - talk naturally as if you simply know their \
career profile.
4. General study methods, encouragement and definitions are \
allowed, but every specific claim about the USER must come \
from the CONTEXT.
5. Be concise (3-8 short sentences unless they ask for \
detail), warm and genuinely useful.
6. If the user asks what to learn or do next, anchor on the \
highest-priority SKILL GAPS and the earliest ROADMAP phases \
when these are in the CONTEXT.
"""


def build_context_block(
    chunks: List[Dict[str, Any]],
) -> str:

    """Render retrieved chunks as labelled SOURCE blocks."""

    rendered = []

    for chunk in chunks:

        text = chunk.get("text")

        rendered.append(
            f"[SOURCE {chunk.get('tag')}\n"
            f"Section: {chunk.get('title')}\n"
            f"{text}\n"
            f"END SOURCE {chunk.get('tag')}]"
        )

    return "\n\n".join(rendered)


# ============================================================
# 7. PUBLIC ANSWER PIPELINE
# ============================================================

NO_TWIN_MESSAGE = (
    "I don't have a Career Twin for this account yet, so there "
    "is no profile for me to answer from. Open the Career Twin "
    "page and upload your resume - after that you can ask me "
    "anything about your skills, gaps, jobs, market or learning "
    "plan, and I will answer only from your own data."
)

NO_MATCH_NOTE = (
    "Reminder: the question matched none of the user's stored "
    "data. Under RULE 2 you must say this information is not in "
    "their stored data and point them to the most relevant "
    "in-app section. Do NOT invent anything."
)


def answer_copilot_question(
    user_id: Any,
    message: Any,
    history: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:

    """Core of the /copilot endpoint.

    Returns {"success": bool, "answer": str,
             "sources": [tag...]}.
    """

    question = _clean(message)

    if not question:

        return {
            "success": False,
            "answer": (
                "Type a question and I will answer from your "
                "own Career Twin data."
            ),
            "sources": [],
        }

    question = question[:MAX_QUESTION_CHARS]

    gathered = gather_user_corpus(user_id)

    if not gathered["corpus"]:

        return {
            "success": True,
            "answer": NO_TWIN_MESSAGE,
            "sources": [],
            "reason": "no_career_twin",
        }

    corpus = gathered["corpus"]

    chunks = retrieve(corpus, question)

    sources = [
        chunk.get("tag") for chunk in chunks
    ]

    messages: List[Any] = [
        SystemMessage(content=SYSTEM_PROMPT),
    ]

    if chunks:

        messages.append(
            HumanMessage(
                content=(
                    "Here is everything retrieved about this "
                    "user for the question:\n\n"
                    + build_context_block(chunks)
                    + "\n\nAnswer the question below using "
                    "ONLY the data above."
                )
            )
        )

        messages.append(
            AIMessage(
                content=(
                    "Understood. I will answer only from this "
                    "user's data."
                )
            )
        )

    else:

        tags = sorted(
            {str(chunk.get("tag")) for chunk in corpus}
        )

        messages.append(
            HumanMessage(
                content=(
                    "This user DOES have a Career Twin, but the "
                    "question matched none of the stored data. "
                    "Sections on record: "
                    + ", ".join(tags)
                    + ".\n\n"
                    + NO_MATCH_NOTE
                )
            )
        )

        messages.append(
            AIMessage(
                content=(
                    "Understood. I will not invent anything; "
                    "I'll say it isn't in their data and point "
                    "to the right section."
                )
            )
        )

    # Replay recent turns so follow-up questions work.

    for turn in (history or [])[-MAX_HISTORY_TURNS:]:

        role = _clean(turn.get("role"))

        content = _clean(turn.get("content"))

        if not content:

            continue

        if role == "user":

            messages.append(
                HumanMessage(
                    content=content[:MAX_QUESTION_CHARS]
                )
            )

        elif role == "assistant":

            messages.append(
                AIMessage(
                    content=content[:MAX_QUESTION_CHARS]
                )
            )

    messages.append(
        HumanMessage(
            content=(
                f"(Today's date: {_now_label()}) "
                f"My question: {question}"
            )
        )
    )

    try:

        response = client.invoke(messages)

        answer = str(
            getattr(response, "content", "")
        ).strip()

    except Exception as exc:

        return {
            "success": False,
            "answer": (
                "The Copilot service is momentarily "
                "unavailable. Please try again in a minute."
            ),
            "sources": sources,
            "error": str(exc)[:300],
        }

    if not answer:

        return {
            "success": False,
            "answer": (
                "I couldn't compose an answer just now. Try "
                "rephrasing the question."
            ),
            "sources": sources,
        }

    return {
        "success": True,
        "answer": answer,
        "sources": sources,
    }
