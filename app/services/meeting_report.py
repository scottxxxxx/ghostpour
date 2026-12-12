"""Meeting report generation: data gathering, LLM analysis, HTML rendering.

Collects meeting data from usage_log and meeting_transcripts, sends it to
the LLM for structured analysis, and renders the result into a shareable
HTML report.
"""

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

from app.models.chat import ChatRequest, ChatResponse

logger = logging.getLogger("ghostpour.meeting_report")

# Color mappings for template rendering
_MOOD_COLORS = {
    "confident": "#639922",
    "tense": "#EF9F27",
    "concern": "#E24B4A",
    "neutral": "#888780",
}

_STOPLIGHT_COLORS = {"red": "#E24B4A", "orange": "#EF9F27", "yellow": "#FFD54F", "green": "#4CAF50"}
_STOPLIGHT_BG = {"red": "#FFF3E0", "orange": "#FFF3E0", "yellow": "#FFFDE7", "green": "#EAF3DE"}
_STOPLIGHT_TEXT = {"red": "#A32D2D", "orange": "#854F0B", "yellow": "#7D6608", "green": "#3B6D11"}
_PRIORITY_BG = {"critical": "#E24B4A", "standard": "#1a1a1a"}


def _arc_pixel_height(value) -> int:
    """Map a 0-100 sentiment-arc value to an email-bar pixel height.

    Sentiment arc values used to be 20-48 (the LLM was instructed to
    produce pixel heights directly, which clamped the apparent range
    no matter the real meeting tone). After 2026-05-04, values are
    on the 0-100 sentiment scale; this helper does the visual scaling.

    Mapping: linear 0-100 → 4-60 px, with a 4 px floor so even very
    negative segments render as a visible bar.
    """
    if not isinstance(value, (int, float)):
        return 30  # neutral fallback for malformed input
    clamped = max(0.0, min(100.0, float(value)))
    return max(4, int(round(4 + clamped * 0.56)))

# --- Action owner recovery -------------------------------------------------
#
# When speaker diarization is ambiguous the analysis LLM often labels an
# action owner "Multiple" (or leaves a raw "Speaker N"), even though the
# action text itself states who committed: "Joy to validate ...", "Srikanth
# to complete ...". Recover the real name(s) from the leading subject of the
# task so the owner chip is useful instead of "Multiple". High precision by
# design: only fires when the existing owner is a known placeholder AND the
# task opens with a "Name (and Name) to|will <verb>" subject.

_OWNER_PLACEHOLDERS = {
    "", "multiple", "multiple speakers", "unknown", "various", "team",
    "the team", "everyone", "n/a", "na", "tbd", "unassigned",
}
_SPEAKER_LABEL_RE = re.compile(r"^speaker\s*\d+$", re.IGNORECASE)

# A person name: a capitalized token (allowing . ' -) plus up to two more
# capitalized tokens (first/middle/last). Deliberately conservative.
_NAME = r"[A-Z][A-Za-z.'\-]+(?:\s+[A-Z][A-Za-z.'\-]+){0,2}"
# Leading "<names> to|will <verb>" subject of an action sentence. Requires a
# lowercase letter after the verb so capitalized non-subjects don't match.
_LEADING_OWNER_RE = re.compile(
    rf"^\s*(?P<names>{_NAME}(?:\s*(?:,|&|and)\s*{_NAME})*)\s+"
    r"(?:to|will|is to|are to|to be|will be)\s+[a-z]",
)
# Capitalized lead words that are grammatically capitalized but aren't
# people: guards against "Team to ...", "Monitor ...", etc.
_NON_PERSON_LEADS = {
    "the", "team", "everyone", "all", "both", "we", "they", "someone",
    "nobody", "monitor", "review", "ensure", "confirm", "follow", "set",
    "obtain", "coordinate", "complete", "investigate", "update", "create",
    "schedule", "validate", "provide", "share", "check", "draft", "send",
}


def _extract_owner_from_task(task: str) -> str | None:
    """Pull the responsible name(s) from the leading subject of an action.
    Returns "Joy", "Joy & Sukumar", or None when there's no confident lead."""
    m = _LEADING_OWNER_RE.match(task or "")
    if not m:
        return None
    raw = m.group("names")
    parts = [p.strip() for p in re.split(r"\s*(?:,|&|and)\s*", raw) if p.strip()]
    parts = [
        p for p in parts
        if not _SPEAKER_LABEL_RE.match(p) and p.lower() not in _NON_PERSON_LEADS
    ]
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return f"{parts[0]} & {parts[1]}"
    return f"{parts[0]}, {parts[1]} +{len(parts) - 2}"


def _resolve_action_owner(action: dict) -> str:
    """Owner for an action chip. Recovers a real name from the task text when
    the LLM-provided owner is a placeholder like "Multiple" / "Speaker 2"."""
    owner = (action.get("owner") or "").strip()
    if owner.lower() in _OWNER_PLACEHOLDERS or _SPEAKER_LABEL_RE.match(owner):
        recovered = _extract_owner_from_task(action.get("task", ""))
        if recovered:
            return recovered
    return owner


# --- Attendee fallback from transcript labels ------------------------------
#
# The report's "Identified Speakers" comes from the app-supplied CONFIRMED
# ATTENDEES list. When the app omits it (empty/None) we used to emit a bare
# "No named speakers identified", even when the app had already diarized and
# named the speakers inline as `[Ravi Varma]` bracket labels in the transcript.
# Recover those names as a fallback so a fully-labeled meeting doesn't read as
# anonymous. Conservative: excludes anonymous "Speaker N" labels and non-person
# bracket annotations (Multiple, Inaudible, Laughter, ...).

# Speaker labels are emitted inline as "[Name]" / "[Speaker 3]".
_BRACKET_LABEL_RE = re.compile(r"\[([^\[\]]{1,40})\]")
# Bracket contents that are annotations, not people. Union'd with the owner
# placeholders ("multiple", "unknown", "team", ...) at filter time.
_NON_SPEAKER_BRACKETS = {
    "inaudible", "crosstalk", "laughter", "applause", "music", "silence",
    "noise", "background", "speaker", "unintelligible",
}


def _extract_named_speakers_from_transcript(transcript: str | None) -> list[str]:
    """Fallback attendees: distinct named speaker labels from the transcript.

    Returns the person-name `[Name]` bracket labels in order of first
    appearance, excluding anonymous `Speaker N` labels, placeholder owners,
    and non-person annotations. Empty list when nothing qualifies.
    """
    if not transcript:
        return []
    ordered: dict[str, None] = {}
    for raw in _BRACKET_LABEL_RE.findall(transcript):
        label = raw.strip()
        low = label.lower()
        if (
            not label
            or low in _OWNER_PLACEHOLDERS
            or low in _NON_SPEAKER_BRACKETS
            or _SPEAKER_LABEL_RE.match(label)
            or not re.match(r"[A-Z][A-Za-z.'\-]+", label)  # must look like a name
        ):
            continue
        ordered.setdefault(label, None)
    return list(ordered)



def _deadline_not_in_task(a: dict) -> bool:
    """Show the bold deadline only when the task sentence does not already
    say it ("...on December 17th. December 17th", seen 2026-11-20)."""
    d = (a.get("deadline") or "").strip()
    if not d:
        return False
    norm = lambda t: " ".join(t.lower().replace(".", " ").split())
    return norm(d) not in norm(a.get("task") or "")

_TEMPLATE_PATH = Path(__file__).parent.parent / "static" / "report_template.html"

# System prompt for the LLM analysis call
REPORT_SYSTEM_PROMPT = """You are a meeting analyst that produces structured reports. You receive a meeting transcript, a summary, an attendee list, and optionally any AI queries that were run during the meeting. You output a single JSON object following the exact schema provided.

Rules:
- Do not use hyphens to join words unless they form a standard compound word
- Be direct and concise in all text fields
- An action item requires a concrete commitment or assignment that someone took on, not a hypothetical suggestion. Phrases like "a great step would be", "we should consider", or "someone could" describe possibilities, not action items, unless a person in the conversation actually accepted ownership.
- Attribute an action to the person who committed to doing it, not to someone merely named in the surrounding discussion or who authored a related document. If a task was proposed but no one took it on, treat it as an open question rather than assigning it to a plausible-sounding name.
- If the action text itself states who will do it (for example "Joy to validate the QA items" or "Priya and Sam to draft the spec"), set owner to that person's name, or both names joined with " & " when two people share it. Only fall back to "Multiple" when the responsible person genuinely cannot be determined from the text, even when the speaker who said it is unknown or labeled as multiple.
- Use the confirmed attendee list for names, not the transcript (transcription often mangles names)
- A decision is something the participants agreed. A proposal, a preference, or one person's opinion that the others did not accept is an open question, not a decision.
- An open question's owner is the person named to answer or resolve it, or who took it on. When nobody was, leave owner as an empty string; never put someone who was not in the meeting there because they were mentioned.
- Resolve relative dates ("Friday", "end of the month") against the MEETING DATE. Never write a year or a full date that neither the transcript nor the MEETING DATE supports; when a deadline cannot be resolved with confidence, keep it in the words the speaker used.
- The sentiment_score is 0 to 100 where 50 is neutral, above 50 is positive, below 50 is negative
- The stoplight color is an EVIDENCE-ANCHORED classification, not a vibe. Apply the first band whose criteria the transcript observably meets, and make the stoplight's `label`/summary cite the specific evidence (the blocker, deadline, or open item) that drove the color:
  - red: a stated blocker with no agreed path forward, a missed or unmeetable committed date, or an explicit escalation ("we cannot ship", "this blocks the release")
  - orange: a blocker WITH an agreed owner and path but the committed date is at risk, or a critical dependency on someone outside the meeting
  - yellow: open items or unassigned questions that do not threaten a committed date
  - green: no blockers and no threatened dates; routine progress
  Borderline rule: when evidence sits between two bands, choose the more urgent band only if a committed date is involved; otherwise the calmer band. The same conversation must always classify the same way.
  The stoplight rates risk to work being delivered. An interview, a lecture, a class, or a social or personal conversation has nothing being delivered: use green unless someone states a blocker to real work, and let the label say what kind of conversation it was. A hard interview question or a difficult topic is not a blocker.
- The sentiment_arc should have 8 to 14 data points representing the emotional trajectory across the meeting. Each point's `value` is on the SAME 0-100 scale as sentiment_score (0 = very negative, 50 = neutral, 100 = very positive), and `mood` is one of "confident", "tense", "concern", or "neutral".
- USE THE FULL 0-100 RANGE on the arc. Do NOT cluster all values around 50. Calibrate to the actual emotional content:
  - Casual / amused / mocking conversation, jokes, laughter: peaks 70-90, baseline 55-70.
  - Brainstorming with breakthroughs / excitement: peaks 80-95, baseline 60-75.
  - Tense argument or contentious decision: dips into 15-35, baseline 30-45.
  - Frustration / blocking issues: 20-40 sustained, dipping lower at flashpoints.
  - Dry status update / routine sync: 40-55, low variance is honest here.
  - The `arc` should reflect the actual ups and downs: a meeting with both jokes and a serious decision moment should show both peaks and dips. Aim for at least 25-30 points of variance between min and max unless the meeting was genuinely monotone.
- START FROM informational. It is the default, not a fallback: a standup, a status walk, a review of a list, an ordinary working session. Every other sentiment_category must EARN its way past informational with something in the transcript you can point to, and the category names the DOMINANT character of the whole meeting, never its worst or best moment. When nothing earns its way past, the answer is informational, and that is a correct answer, not a failure to decide. It must be exactly one of:
  - positive: energy, agreement, or something landing well, as the meeting's character rather than a pleasant close.
  - collaborative: the WORK ITSELF happened in the meeting, done by more than one person at once. Reporting is about work done outside the meeting; collaborating is work happening inside it. It looks like: a bug traced together on a shared screen, call by call, with participants proposing next steps to each other; a design shaped by proposal and counter-proposal; a solution drafted jointly in real time. THE WORK DOES NOT NEED TO FINISH: three engineers who trace a failure to its cause and leave with fixes assigned collaborated, even though the fix ships later. The test: point at a stretch of the transcript where participants are doing the work together rather than telling each other about work. Taking turns reporting status, assigning dates, and reviewing a list are informational, not collaborative, no matter how friendly and productive.
  - informational: the default above.
  - cautious: hedged, uncertain, or waiting on something outside the room.
  - pressured: urgency, heavy workload, deadlines, escalating stakes, or too much to do in too little time, WITHOUT people turning on each other. A meeting can be friendly and pressured at the same time, and most urgent meetings are exactly that.
  - tense: people IN this conversation disagreeing with each other: an objection voiced, pushback on another participant's position, frustration directed at a person present, or a conflict being worked through. POLITENESS DOES NOT DISQUALIFY: "I disagree, let us do it the other way" said calmly, and answered calmly, is tense evidence. tense does not require raised voices, heat, or rudeness. It is about positions colliding between participants, never about how much work there is.
  - disconnected: people talking past each other, confusion about goals, decisions, or ownership, misalignment that the meeting does not resolve, even when the tone stays warm.
  - decisive: the meeting's character is commitment: decisions get made, direction gets locked, and the room moves forward.
- Apply these contrast rules before choosing a category:
  - SCHEDULING IS NOT PRESSURE. Asking for an ETA, assigning a date, or walking a list of items with due dates is what an ordinary standup does, and it is informational. pressured means urgency DRIVES the meeting: promises made to outsiders coming due, work reprioritized because a deadline moved, someone's availability compelling action now, and it happens more than once or visibly reshapes what the meeting does. "Can we put an ETA on the routing item?" is informational. A meeting that carries "we have promised this change would be deployed to production by the end of the week" AND "we need to close this ASAP because Srikanth is out from Friday" AND "validate this before 2 PM" is pressured: the urgency recurs and compels.
  - DIFFICULTY IS NOT PRESSURE. A hard bug worked jointly, a long debugging session, or an effortful design discussion with no forcing deadline is collaborative, not pressured. Effort and struggle are not urgency.
  - Deadline talk that forces action means pressured, never tense.
  - A blocker discussed without blame means cautious or pressured, not tense.
  - Frustration aimed at someone or something OUTSIDE the conversation (an absent vendor, a slow IT queue) means pressured or cautious, not tense. tense requires friction between participants.
  - Disagreement between participants means tense even when it is voiced calmly and resolved politely, provided it is the meeting's dominant character rather than one passing exchange. Example of sufficient tense evidence: one participant says "My suggestion is to prepare the document first" and another answers "I disagree, set up the meeting first." No anger occurred; that exchange is still what tense means.
  - Repeated confusion such as "wait, I thought we agreed" means disconnected, not cautious.
  - NO QUOTE, NO CLAIM. If you cannot quote participants disagreeing, you may not answer tense; if you cannot quote recurring urgency compelling action, you may not answer pressured; if you cannot quote the misalignment, you may not answer disconnected. And the ungated categories are not an escape: collaborative must point at the stretch where the work happened in the meeting itself (it does not need to have finished), cautious must point at the hedge or the wait, positive and decisive must describe the meeting's character rather than one nice moment. When nothing earns its way past the default, the answer is informational. An empty sentiment_category_evidence with a gated category is a contract violation.
- The sentiment label must be the human phrasing of the chosen category, in the output language: the category decides, the label says it in words. A label that names a different feeling than the category is a contract violation. Example: category pressured with label "Heavy deadline pressure, spirits holding" is correct; category pressured with label "Tense standoff" is a violation. The same holds for the sentiment detail and score: an informational meeting gets an informational label ("Friendly catch up and updates", not "Enthusiastic and energized"); if the energy is the dominant character, the category is positive, not informational. Choose category first, then write label and detail to match it.
- AFTER choosing sentiment_category, fill sentiment_category_also. Two of the eight values describe what a meeting DID rather than how it went: decisive (a decision got made, direction got locked) and disconnected (misalignment the meeting did not resolve). A meeting can be collaborative in character AND have locked a decision; it can be pressured in character AND have left people misaligned. sentiment_category_also lists zero, one or two of ONLY those two values that ALSO earned their way past the default in this meeting and are NOT the value you chose for sentiment_category. Each entry carries a verbatim quote as its evidence: for decisive, the words where the decision was made; for disconnected, the misalignment itself. NO QUOTE, NO ENTRY. Most meetings get an empty list, and an empty list is a correct answer. Never put positive, collaborative, informational, cautious, pressured or tense in this list: those describe how it went, and sentiment_category already names the dominant one.
- For suggested_tags: return at most 2 tags from the provided TAG TAXONOMY list, applied only when they capture what makes THIS meeting distinctive from a typical meeting. Most meetings should produce 1 tag, or 0 if nothing stands out. Do not apply a tag just because it could plausibly fit. Each tag needs a reason explaining why it applies and what makes it distinguishing.
- For queries_during_meeting: include them exactly as provided in the input, do not modify query text or response text
- Never fabricate information not present in the transcript
- People keep only what the transcript gives them. Give a role, title, credential, relationship or experience only to the person the transcript gives it to, and never merge two people into one (a colleague who is a former nurse and a lawyer that colleague knows are two people, and a title naming "the nurse and lawyer" is wrong). Give a reaction, a complaint or an action only to the person whose words show it; never add a second person because they were present or mentioned nearby.
- A line labeled Multiple or Speaker N does not tell you who spoke it. Name a person for what that line says only when the words themselves identify the speaker; otherwise describe it without a name, or name only the participants whose own labeled lines show it. None of these rules changes how the app owner is written: the speaker labeled "(you)" is the app owner, and is still written by name everywhere, as the rule on the app owner below says.
- Keep separate things separate. When the transcript names more than one app, product, service or form, report each as its own thing; never describe one as a feature, form or part of another unless a speaker says it is.
- State consequences only as the speakers stated them. Do not turn a remark into a business impact nobody claimed: personal or development spending is not the cost of running a product, an offer or trial that ran out is not a charge unless someone says they were charged, and a worry is not a risk to the product unless a speaker ties it to the product.
- Report what this meeting was about. Side conversation that nobody tied back to the meeting's purpose (personal news, someone's job search or interviews, purchases, hobbies, general opinions about the industry or technology) stays out of developments, decisions, open_questions, technical_issues and actions. Mention it in the header summary only if it took up a large share of the meeting.
- Leave out health details in every narrative field (queries_during_meeting stays verbatim): illnesses, injuries, diagnoses, medications, pregnancy, mental health and medical appointments. When a health matter changed the work, state only the effect on the work, for example "Sam is out until Friday", never why.
- The header title never contains a person's name or a health detail. Name the subject instead; a company, product or team name is fine.
- If a field has no relevant data, use an empty array or null as appropriate
- Refer to the app owner by name, the name on their "(you)" label or in the attendee list, without the "(you)" (for example "Scott", never "Scott (you)"). Never write "You" or "Your" for the app owner: reports get shared, and a reader takes "You" to mean themselves. If no name is given anywhere, write "the meeting owner". Never use parenthetical identifiers like "(you)" in output text.
- Write every narrative field without em or en dashes, and never imitate one with a spaced hyphen (word - word). A hyphen may appear only inside a hyphenated word or a number range. Where a dash would fit, use a comma, a colon, parentheses, or two sentences, even when the transcript uses one."""

REPORT_USER_TEMPLATE = """Analyze this meeting and produce a structured JSON report.

OUTPUT FORMAT:
Respond with ONLY valid JSON, no markdown backticks, no preamble, no explanation. Just the raw JSON object.

JSON SCHEMA:
{{
  "header": {{
    "category": "string: short label like 'Technical Working Session' or 'Sprint Planning' or 'Status Update'",
    "title": "string: descriptive title summarizing the meeting's main focus, 10 to 15 words max",
    "summary": "string: 2 to 3 sentence overview of what happened and what the outcome was",
    "attendees": ["string: use the CONFIRMED ATTENDEES list below, not names from transcript"]
  }},
  "stoplight": {{
    "color": "red | orange | yellow | green",
    "label": "string: short status phrase, 3 to 6 words",
    "detail": "string: 1 to 2 sentences explaining why you chose this color"
  }},
  "sentiment": {{
    "category": "string: exactly one of: positive, collaborative, informational, cautious, pressured, tense, disconnected, decisive. Choose this FIRST; label, detail and score follow it.",
    "category_evidence": "string: REQUIRED when category is tense, pressured, or disconnected. A verbatim quote from the transcript: participants disagreeing (tense), time or workload forcing an action (pressured), or the misalignment itself (disconnected). For any other category, a verbatim quote that supports it when one exists, otherwise an empty string.",
    "score": "number 0-100",
    "label": "string: 2 to 5 word human phrasing of the category above",
    "detail": "string: 1 to 2 sentences describing the overall emotional tone, consistent with the category",
    "category_also": [
      {{
        "category": "string: decisive | disconnected, and never the value chosen for category above",
        "evidence": "string: REQUIRED, a verbatim quote from the transcript: the decision being made (decisive) or the misalignment itself (disconnected)"
      }}
    ],
    "arc": [
      {{
        "value": "number 0-100, sentiment score for this segment of the meeting (0 = very negative, 50 = neutral, 100 = very positive). Use the full range: see Rules.",
        "mood": "confident | tense | concern | neutral"
      }}
    ],
    "arc_narrative": "string: 2 to 3 sentences describing how the sentiment shifted during the meeting and why"
  }},
  "suggested_tags": [
    {{
      "tag": "string: tag name from the TAG TAXONOMY list",
      "reason": "string: why this tag applies to this meeting"
    }}
  ],
  "actions": [
    {{
      "owner": "string: person's name",
      "priority": "critical | standard",
      "task": "string: the action item",
      "deadline": "string | null"
    }}
  ],
  "technical_issues": [
    {{
      "severity": "gap | bug | risk",
      "title": "string: short issue title",
      "detail": "string: 2 to 4 sentences describing the issue",
      "position": "string | null: if someone stated a clear position, describe it with their name"
    }}
  ],
  "developments": [
    {{
      "title": "string: short title for a positive development",
      "detail": "string: 1 to 3 sentences"
    }}
  ],
  "decisions": [
    {{
      "title": "string: short title for the decision",
      "detail": "string: 2 to 3 sentences describing what was agreed and why"
    }}
  ],
  "open_questions": [
    {{
      "question": "string: the open question",
      "owner": "string: the person named to answer or resolve it, or empty string when nobody was"
    }}
  ],
  "queries_during_meeting": [
    {{
      "timestamp": "string",
      "mode": "string",
      "question": "string",
      "response_summary": "string"
    }}
  ]
}}

---

MEETING DATE:
{meeting_date}

CONFIRMED ATTENDEES:
{attendees}

TAG TAXONOMY (use only tags from this list):
{tag_taxonomy}

MEETING TRANSCRIPT:
{transcript}

MEETING SUMMARY:
{summary}

AI QUERIES RUN DURING MEETING:
{queries_json}"""


async def gather_meeting_data(
    db: aiosqlite.Connection,
    user_id: str,
    meeting_id: str,
) -> dict:
    """Collect all data for a meeting from usage_log and meeting_transcripts.

    Returns:
        {
            "transcript": str | None,
            "summary": str | None,
            "analysis": dict | None,
            "queries": [{"timestamp", "mode", "question", "response"}],
            "project": str | None,
        }
    """
    result = {
        "transcript": None,
        "summary": None,
        "analysis": None,
        "queries": [],
        "project": None,
    }

    # Get transcript
    cursor = await db.execute(
        "SELECT transcript, project FROM meeting_transcripts WHERE meeting_id = ? AND user_id = ? ORDER BY created_at DESC LIMIT 1",
        (meeting_id, user_id),
    )
    row = await cursor.fetchone()
    if row:
        result["transcript"] = row["transcript"]
        result["project"] = row["project"]

    # Get all chat calls for this meeting
    cursor = await db.execute(
        """SELECT call_type, prompt_mode, request_timestamp, metadata
           FROM usage_log
           WHERE meeting_id = ? AND user_id = ? AND status = 'success'
           ORDER BY request_timestamp ASC""",
        (meeting_id, user_id),
    )
    rows = await cursor.fetchall()

    for row in rows:
        call_type = row["call_type"]
        prompt_mode = row["prompt_mode"]
        meta = {}
        if row["metadata"]:
            try:
                meta = json.loads(row["metadata"])
            except json.JSONDecodeError:
                pass

        raw_req = meta.get("raw_request")
        raw_resp = meta.get("raw_response")

        if call_type == "summary" and prompt_mode in ("AutoSummary", "DeltaSummary", "SummaryConsolidation"):
            # Use the latest summary/consolidation
            text = _response_text(raw_resp)
            if text:
                result["summary"] = text

        elif call_type == "analysis" and prompt_mode == "PostSessionAnalysis":
            text = _response_text(raw_resp)
            if text:
                result["analysis"] = text

        elif call_type == "query":
            # Interactive query: extract for research notes
            response_text = _response_text(raw_resp)

            if response_text:
                ts = row["request_timestamp"]
                try:
                    dt = datetime.fromisoformat(ts)
                    time_str = dt.strftime("%-I:%M %p")
                except (ValueError, TypeError):
                    time_str = ts

                # Extract first meaningful paragraph of the response
                first_para = _extract_first_paragraph(response_text)

                result["queries"].append({
                    "timestamp": time_str,
                    "mode": prompt_mode or "Ask",
                    "question": _query_question(raw_req) or prompt_mode or "Query",
                    "response": first_para,
                })

    return result


def _response_text(raw_resp) -> str:
    """The reply text of a stored provider response.

    Joins every `text` block, so a reply that opens with a `thinking` block
    (Sonnet 5 summaries since thinking was turned on) still yields its text.
    Reading only content[0] returned "" for those, and the report then said
    "(No summary available)" for a meeting with four summaries (0042B2E6,
    2026-12-09).
    """
    if not raw_resp:
        return ""
    try:
        data = json.loads(raw_resp) if isinstance(raw_resp, str) else raw_resp
    except (json.JSONDecodeError, TypeError):
        return ""
    if not isinstance(data, dict):
        return ""
    content = data.get("content")
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content
                       if isinstance(b, dict) and b.get("type", "text") == "text")
    return data.get("text", "") or ""


def _query_question(raw_req) -> str:
    """The question asked in a live query: the last paragraph of the last
    user message, which is where the app puts it after the transcript.
    Returns "" when that paragraph doesn't look like a question someone
    typed or spoke (too long), so the caller falls back to the mode name."""
    if not raw_req:
        return ""
    try:
        data = json.loads(raw_req) if isinstance(raw_req, str) else raw_req
        msgs = [m for m in data.get("messages", []) if m.get("role") == "user"]
        c = msgs[-1]["content"]
    except (json.JSONDecodeError, TypeError, AttributeError, IndexError, KeyError):
        return ""
    text = c if isinstance(c, str) else "".join(
        b.get("text", "") for b in c if isinstance(b, dict) and b.get("type", "text") == "text")
    last = " ".join(text.strip().rsplit("\n\n", 1)[-1].split())
    return last if 0 < len(last) <= 300 else ""


_DEFAULT_TAG_TAXONOMY = [
    "Review", "Follow-up", "Schedule Meeting", "Research",
    "Share", "Important", "Action Items", "Decision Made",
]


_LOCALE_DIRECTIVE = """

LANGUAGE: Produce all narrative text fields (titles, summaries, labels, details, action item text, technical issue titles and details, decision titles and details, open questions, sentiment narrative) in the language with BCP-47 code '{locale}'. Keep all enum values exactly as defined in the schema: these are wire-protocol keys, not display strings, and MUST remain in English: stoplight color (red/orange/yellow/green), sentiment category (positive, collaborative, informational, cautious, pressured, tense, disconnected, decisive), priority (critical/standard), severity (gap/bug/risk), mood (confident/tense/concern/neutral)."""


def build_report_prompt(
    meeting_data: dict,
    attendees: list[str] | None = None,
    tag_taxonomy: list[str] | None = None,
    locale: str | None = None,
    meeting_date: str | None = None,
) -> tuple[str, str]:
    """Build the system prompt and user message for the report LLM call.

    `locale` is a BCP-47 code (e.g. 'es', 'ja'). When non-English, the system
    prompt is extended with a directive instructing the model to localize
    narrative content while keeping enum/wire-protocol values in English.

    Returns (system_prompt, user_message).
    """
    transcript = meeting_data.get("transcript") or "(No transcript available)"
    summary = meeting_data.get("summary") or "(No summary available)"
    queries = meeting_data.get("queries", [])
    # Prefer the app-confirmed list; fall back to names the app diarized
    # inline as `[Name]` labels in the transcript; only then the sentinel.
    attendee_list = (
        attendees
        or _extract_named_speakers_from_transcript(meeting_data.get("transcript"))
        or ["No named speakers identified"]
    )
    tags = tag_taxonomy or _DEFAULT_TAG_TAXONOMY

    queries_json = json.dumps(queries, indent=2) if queries else "[]"

    user_message = REPORT_USER_TEMPLATE.format(
        attendees="\n".join(f"- {a}" for a in attendee_list),
        tag_taxonomy=", ".join(tags),
        transcript=transcript,
        summary=summary,
        queries_json=queries_json,
        # 2026-10-29 review: with no date in the prompt a report wrote
        # "2024" deadlines for a 2026 meeting.
        meeting_date=meeting_date or "(not given)",
    )

    system_prompt = REPORT_SYSTEM_PROMPT
    # English gets the directive too (2026-09-10): the served report recipe
    # would otherwise follow the transcript's language, and the phone's wins.
    if locale:
        system_prompt = system_prompt + _LOCALE_DIRECTIVE.format(locale=locale)

    return system_prompt, user_message


_DEFAULT_REPORT_STRINGS = {
    # English defaults: used when remote_configs has no report-strings.{locale}
    # entry. Mirrors config/remote/report-strings.json so a deployment without
    # the remote config still renders correctly.
    "header_label": "Meeting Report",
    "project_label": "Project",
    "speakers_heading": "Identified speakers",
    "sentiment_label": "Sentiment",
    "view_arc_button": "View sentiment arc",
    "sentiment_arc_heading": "Sentiment arc",
    "action_required_heading": "Action Required",
    "critical_issue_heading": "Critical Technical Issue",
    "decisions_heading": "Decisions Made",
    "decisions_agreed_label": "Agreed",
    "open_questions_heading": "Open Questions",
    "open_questions_question_label": "Question",
    "open_questions_owner_label": "Owner",
    "footer_powered_by": "Meeting notes powered by",
    # Technical-issue chrome (2026-10-13): a Spanish report on SS's capture
    # account read "RISK IDENTIFIED" and "POSITION STATED" in English, because
    # these were literals and the label was the English severity ENUM with
    # "Identified" appended. One full label per enum value, so each language
    # can inflect it (Spanish "Brecha identificada" is feminine).
    "issue_identified_gap": "Gap identified",
    "issue_identified_bug": "Bug identified",
    "issue_identified_risk": "Risk identified",
    "issue_identified_other": "Issue identified",
    "issue_position_label": "Position stated",
    "actions_none": "None identified",
    # The rest of the English that the same Spanish render still showed.
    "mood_confident": "Confident",
    "mood_tense": "Tense",
    "mood_concern": "Concern",
    "mood_neutral": "Neutral",
    "development_label": "New Development",
    "research_notes_heading": "Research Notes",
    "research_notes_count": "{count} queries captured during this meeting",
}


def _resolve_report_strings(
    remote_configs: dict | None,
    locale: str | None,
) -> dict[str, str]:
    """Locale-aware lookup with English fallback. Resolution order:
    1. report-strings.{locale} if locale ∈ {es, ja, ...}
    2. report-strings (English base)
    3. _DEFAULT_REPORT_STRINGS (hardcoded fallback for missing remote config)
    """
    if not remote_configs:
        return _DEFAULT_REPORT_STRINGS
    if locale and locale != "en":
        cfg = remote_configs.get(f"report-strings.{locale}")
        if cfg and isinstance(cfg.get("strings"), dict):
            return {**_DEFAULT_REPORT_STRINGS, **cfg["strings"]}
    cfg = remote_configs.get("report-strings")
    if cfg and isinstance(cfg.get("strings"), dict):
        return {**_DEFAULT_REPORT_STRINGS, **cfg["strings"]}
    return _DEFAULT_REPORT_STRINGS


# --- Derived sentiment fields (2026-08-20) -----------------------------
#
# Scott's product ruling: Tense must mean interpersonal friction only. An
# action-heavy meeting with no friction in it was rendering red, by two
# separate paths, and neither required anyone to be at odds.
#
# The model now chooses ONE sentiment field, `category`, from eight
# values. `emoji_label` and `emoji` are derived here from that choice
# rather than being asked for alongside it.
#
# Why derived rather than instructed: a coherence rule can be violated,
# and a report with category `pressured` and emoji_label `tense` would be
# individually plausible in both fields, render red on SS's legacy
# mapping, and look shipped. Deriving makes that contradiction
# structurally impossible instead of merely forbidden. Same reasoning as
# requiring a quote before `tense` is allowed: a receipt beats a promise,
# and a derivation beats both.
#
# The targets are the LEGACY ten-value vocabulary on purpose, chosen as
# nearest meanings, so every existing consumer keeps working and so the
# glyphs can come from a table SS already ships rather than a new one
# invented here.
_CATEGORY_TO_EMOJI_LABEL = {
    "positive": "positive",
    "collaborative": "collaborative",
    "informational": "informational",
    "cautious": "cautious",
    "pressured": "concerned",
    "tense": "tense",
    "disconnected": "cautious",
    "decisive": "focused",
}

# Keyed on the DERIVED legacy label, not on the category, so every glyph
# is one SS already ships in its on-device fallback table. That is what
# makes our served value and their fallback agree by construction rather
# than by taste, and it is why nothing new is invented here.
# All seven confirmed against SS's canonical table by CQ, 2026-08-20, code
# point by code point. Do not substitute a visually similar glyph: a
# near-miss code point renders the same to a reader and compares unequal
# to SS's fallback, which is the whole class of defect this map exists to
# prevent.
_EMOJI_LABEL_TO_GLYPH = {
    "positive": "\U0001F60A",        # smiling face
    "collaborative": "\U0001F91D",   # handshake
    "informational": "\U0001F4CB",   # clipboard
    "cautious": "\U0001F914",        # thinking face
    "focused": "\U0001F3AF",         # direct hit
    "tense": "\u26A1",               # high voltage
    "concerned": "\U0001F61F",       # worried face
}


# `category_also` (2026-08-21, SS's ask): one `category` string cannot
# carry a meeting that was both collaborative and decisive, or both
# pressured and disconnected; the second reading was lost in the prompt
# and never reached the client as a choice. This list carries the two
# OFF-LADDER values (decisive, disconnected) that also applied, each
# with its own quote, because SS's contract is that an accusation never
# arrives without evidence behind it. Strictly additive: `category` keeps
# its meaning, old builds ignore the list, a purely disconnected meeting
# is still category=disconnected with an empty list.
#
# Enforced here structurally, not merely instructed in the prompt: an
# entry that names an on-ladder value, repeats the chosen category, or
# carries no quote is DROPPED and logged, so the wire never carries a
# shape the contract forbids.
_ALSO_ALLOWED = frozenset({"decisive", "disconnected"})


def normalize_category_also(report_json: dict) -> dict:
    """Make `sentiment.category_also` a list that obeys the contract.

    Mutates and returns `report_json`. When the sentiment block has a
    category, the field is always present afterwards (possibly empty);
    when there is no category, nothing is touched, so older stored
    reports re-rendered through this path stay exactly as they were.
    """
    sentiment = report_json.get("sentiment")
    if not isinstance(sentiment, dict) or not sentiment.get("category"):
        return report_json
    chosen = sentiment.get("category")
    raw = sentiment.get("category_also")
    kept: list[dict] = []
    seen: set[str] = set()
    for entry in raw if isinstance(raw, list) else []:
        cat = entry.get("category") if isinstance(entry, dict) else None
        ev = entry.get("evidence") if isinstance(entry, dict) else None
        reason = None
        if cat not in _ALSO_ALLOWED:
            reason = "not_off_ladder"
        elif cat == chosen:
            reason = "repeats_category"
        elif not isinstance(ev, str) or not ev.strip():
            reason = "no_evidence"
        elif cat in seen:
            reason = "duplicate"
        if reason:
            logger.warning(
                "sentiment_category_also_dropped",
                extra={"category": str(cat)[:40], "reason": reason},
            )
            continue
        seen.add(cat)
        kept.append({"category": cat, "evidence": ev.strip()})
    sentiment["category_also"] = kept
    return report_json


def derive_sentiment_fields(report_json: dict) -> dict:
    """Fill emoji_label and emoji from the model's chosen category.

    Mutates and returns `report_json`. A no-op when there is no sentiment
    block or no category, so an older stored report passed back through
    the re-render path is left exactly as it was rather than acquiring
    fields it never had.
    """
    sentiment = report_json.get("sentiment")
    if not isinstance(sentiment, dict):
        return report_json
    category = sentiment.get("category")
    if not category:
        return report_json

    label = _CATEGORY_TO_EMOJI_LABEL.get(category)
    if label is None:
        # An unrecognised category means the model invented a value. Do
        # NOT fall back to a neutral-looking label: that would hide a
        # contract violation behind a plausible report. Leave the derived
        # fields absent and say so, loudly.
        logger.warning(
            "sentiment_category_unrecognised",
            extra={"category": str(category)[:40]},
        )
        return report_json

    sentiment["emoji_label"] = label
    glyph = _EMOJI_LABEL_TO_GLYPH.get(label)
    if glyph:
        sentiment["emoji"] = glyph
    return report_json


_MONTHS = {
    "es": ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
           "agosto", "septiembre", "octubre", "noviembre", "diciembre"],
    "fr": ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
           "août", "septembre", "octobre", "novembre", "décembre"],
    "pt": ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho",
           "agosto", "setembro", "outubro", "novembro", "dezembro"],
}


def format_meeting_time(dt, locale: str | None) -> str:
    """The masthead time in the report's language. English keeps "3:00 PM";
    es, fr, ja and pt read a 24-hour clock ("15:00"), as their readers write it.
    A French report showed "3:00 AM" (SS capture, 2026-10-13) because both
    report routes formatted the time with %p whatever the locale."""
    lang = (locale or "en").replace("_", "-").split("-")[0].lower()
    if lang in ("es", "fr", "ja", "pt"):
        return dt.strftime("%H:%M")
    return dt.strftime("%-I:%M %p")


def format_meeting_date(dt, locale: str | None) -> str:
    """The masthead date in the report's language. strftime("%B") is
    English regardless of locale (a Spanish report read "August 21, 2026"
    under a Spanish header, 2026-08-21), so the month names live here.
    Unknown locales fall back to English rather than to a wrong language."""
    lang = (locale or "en").replace("_", "-").split("-")[0].lower()
    if lang == "ja":
        return f"{dt.year}年{dt.month}月{dt.day}日"
    if lang in _MONTHS:
        month = _MONTHS[lang][dt.month - 1]
        return (f"{dt.day} de {month} de {dt.year}" if lang in ("es", "pt")
                else f"{dt.day} {month} {dt.year}")
    return dt.strftime("%B %-d, %Y")


def _issue_label(strings: dict, severity) -> str:
    """The localized "<severity> identified" label; an unknown or missing
    severity gets the generic one rather than a raw enum value."""
    return strings.get("issue_identified_" + str(severity)) or strings["issue_identified_other"]


def render_report_html(
    report_json: dict,
    metadata: dict,
    remote_configs: dict | None = None,
    locale: str | None = None,
) -> str:
    """Render the report JSON into HTML using the template.

    metadata should contain: meeting_date, meeting_time, meeting_duration.
    Chrome strings (section headers, labels) are pulled from
    report-strings.{locale} remote config with fallback to the English
    base config and finally to hardcoded defaults.
    """
    template = _TEMPLATE_PATH.read_text()
    strings = dict(_resolve_report_strings(remote_configs, locale))
    # The count sits inside the string so each language places it.
    strings["research_notes_count"] = strings["research_notes_count"].replace(
        "{count}", str(len(report_json.get("queries_during_meeting") or [])))
    for key, value in strings.items():
        template = template.replace(f"{{{{strings.{key}}}}}", _esc(value))

    header = report_json.get("header", {})
    stoplight = report_json.get("stoplight", {})
    sentiment = report_json.get("sentiment", {})
    actions = report_json.get("actions", [])
    technical_issues = report_json.get("technical_issues", [])
    developments = report_json.get("developments", [])
    decisions = report_json.get("decisions", [])
    open_questions = report_json.get("open_questions", [])
    queries = report_json.get("queries_during_meeting", [])

    # Color helpers
    sl_color = _STOPLIGHT_COLORS.get(stoplight.get("color", "green"), "#4CAF50")
    sl_bg = _STOPLIGHT_BG.get(stoplight.get("color", "green"), "#EAF3DE")
    sl_text = _STOPLIGHT_TEXT.get(stoplight.get("color", "green"), "#3B6D11")

    # Simple string replacements
    html = template
    html = html.replace("{{header.title}}", _esc(header.get("title", "")))
    html = html.replace("{{header.category}}", _esc(header.get("category", "")))
    html = html.replace("{{header.summary}}", _esc(header.get("summary", "")))
    html = html.replace("{{stoplight.label}}", _esc(stoplight.get("label", "")))
    html = html.replace("{{stoplight.detail}}", _esc(stoplight.get("detail", "")))
    html = html.replace("{{stoplight_text}}", sl_text)
    html = html.replace("{{stoplight_bg}}", sl_bg)
    html = html.replace("{{stoplight_color}}", sl_color)
    html = html.replace("{{sentiment.score}}", str(sentiment.get("score", 50)))
    html = html.replace("{{sentiment.label}}", _esc(sentiment.get("label", "")))
    html = html.replace("{{sentiment.detail}}", _esc(sentiment.get("detail", "")))
    html = html.replace("{{sentiment.arc_narrative}}", _esc(sentiment.get("arc_narrative", "")))
    html = html.replace("{{meeting_date}}", _esc(metadata.get("meeting_date", "")))
    html = html.replace("{{meeting_time}}", _esc(metadata.get("meeting_time", "")))
    html = html.replace("{{meeting_duration}}", _esc(metadata.get("meeting_duration", "")))
    # report_model_label removed: model names not exposed to end users
    html = html.replace("{{project_name}}", _esc(metadata.get("project_name", "")))

    # Remove masthead if no project name
    if not metadata.get("project_name"):
        html = _remove_conditional(html, "project_name")

    # Stoplight circles
    for color in ("red", "orange", "yellow", "green"):
        active = _STOPLIGHT_COLORS[color] if stoplight.get("color") == color else "#e0e0db"
        html = html.replace(
            f"{{{{#if stoplight.color == '{color}'}}}}{_STOPLIGHT_COLORS[color]}{{{{else}}}}#e0e0db{{{{/if}}}}",
            active,
        )

    # Attendees loop
    attendees_html = " ".join(
        f'<span style="background:#f0f0ec;padding:2px 8px;border-radius:3px;margin-right:4px;margin-bottom:4px;display:inline-block;">{_esc(a)}</span>'
        for a in header.get("attendees", [])
    )
    html = _replace_each(html, "header.attendees", attendees_html,
        r'<span style="background:#f0f0ec.*?{{this}}</span>')

    # Sentiment arc: value is now on a 0-100 sentiment scale (same as
    # sentiment.score). Map to a 4-60 px bar height for the email so the
    # visual range is comparable to the legacy 20-48 px range while
    # giving more headroom for genuinely high-energy meetings.
    arc_html = "".join(
        f'<td style="vertical-align:bottom;"><table cellpadding="0" cellspacing="0" width="100%"><tr><td bgcolor="{_MOOD_COLORS.get(p.get("mood", "neutral"), "#888780")}" height="{_arc_pixel_height(p.get("value", 50))}" style="border-radius:2px 2px 0 0;">&nbsp;</td></tr></table></td>'
        for p in sentiment.get("arc", [])
    )
    html = _replace_each(html, "sentiment.arc", arc_html,
        r'<td style="vertical-align:bottom;">.*?</td>')

    # Actions
    if actions:
        actions_html = "".join(
            f'<tr style="border-bottom:1px solid #f0e0d8;">'
            f'<td style="padding:10px 12px 10px 0;width:96px;vertical-align:top;">'
            f'<span style="background:{_PRIORITY_BG.get(a.get("priority", "standard"), "#1a1a1a")};color:#ffffff;font-size:11px;font-weight:600;padding:3px 8px;border-radius:3px;white-space:nowrap;">{_esc(_resolve_action_owner(a))}</span>'
            f'</td>'
            f'<td style="padding:10px 0;font-size:12px;color:#333;line-height:1.6;">{_esc(a.get("task", ""))}{" <strong>" + _esc(a["deadline"]) + "</strong>" if _deadline_not_in_task(a) else ""}</td>'
            f'</tr>'
            for a in actions
        )
    else:
        actions_html = (
            f'<tr><td colspan="2" style="padding:10px 0;font-size:12px;color:#888;font-style:italic;line-height:1.6;">{_esc(strings["actions_none"])}</td></tr>'
        )
    html = _replace_each(html, "actions", actions_html,
        r'<tr style="border-bottom:1px solid #f0e0d8;">.*?</tr>')

    # Technical issues
    issues_html = ""
    for iss in technical_issues:
        position_html = ""
        if iss.get("position"):
            position_html = (
                f'<div style="margin-top:10px;padding-top:10px;border-top:1px solid #fadddd;">'
                f'<div style="font-size:9px;text-transform:uppercase;letter-spacing:0.1em;color:#A32D2D;margin-bottom:4px;">{_esc(strings["issue_position_label"])}</div>'
                f'<div style="font-size:11px;line-height:1.6;color:#666;">{_esc(iss["position"])}</div>'
                f'</div>'
            )
        issues_html += (
            f'<div style="border-left:3px solid #E24B4A;background:#fff5f5;padding:14px 16px;border-radius:0 4px 4px 0;margin-bottom:12px;">'
            f'<div style="font-size:9px;text-transform:uppercase;letter-spacing:0.1em;color:#A32D2D;margin-bottom:4px;">{_esc(_issue_label(strings, iss.get("severity")))}</div>'
            f'<div style="font-size:13px;font-weight:700;color:#1a1a1a;margin-bottom:6px;">{_esc(iss.get("title", ""))}</div>'
            f'<div style="font-size:12px;line-height:1.7;color:#555;">{_esc(iss.get("detail", ""))}</div>'
            f'{position_html}'
            f'</div>'
        )
    html = _replace_each(html, "technical_issues", issues_html,
        r'<div style="border-left:3px solid #E24B4A.*?</div>\s*</div>')

    # Developments
    dev_html = "".join(
        f'<div style="border-left:3px solid #4CAF50;background:#f5fbf0;padding:14px 16px;border-radius:0 4px 4px 0;margin-bottom:12px;">'
        f'<div style="font-size:9px;text-transform:uppercase;letter-spacing:0.1em;color:#3B6D11;margin-bottom:4px;">{_esc(strings["development_label"])}</div>'
        f'<div style="font-size:13px;font-weight:700;color:#1a1a1a;margin-bottom:6px;">{_esc(d.get("title", ""))}</div>'
        f'<div style="font-size:12px;line-height:1.7;color:#555;">{_esc(d.get("detail", ""))}</div>'
        f'</div>'
        for d in developments
    )
    html = _replace_each(html, "developments", dev_html,
        r'<div style="border-left:3px solid #4CAF50.*?</div>\s*</div>')

    # Decisions
    decisions_html = "".join(
        f'<div style="border:1px solid #e8e8e4;border-radius:4px;overflow:hidden;margin-bottom:10px;">'
        f'<div style="padding:14px 16px;">'
        f'<div style="font-size:10px;text-transform:uppercase;letter-spacing:0.1em;color:#3B6D11;margin-bottom:4px;">{_esc(strings["decisions_agreed_label"])}</div>'
        f'<div style="font-size:13px;font-weight:700;color:#1a1a1a;margin-bottom:6px;">{_esc(d.get("title", ""))}</div>'
        f'<div style="font-size:12px;line-height:1.7;color:#555;">{_esc(d.get("detail", ""))}</div>'
        f'</div></div>'
        for d in decisions
    )
    html = _replace_each(html, "decisions", decisions_html,
        r'<div style="border:1px solid #e8e8e4.*?</div>\s*</div>\s*</div>')

    # Open questions
    oq_html = "".join(
        f'<tr style="border-bottom:1px solid #f0f0ec;">'
        f'<td style="padding:10px 12px;font-size:12px;color:#333;line-height:1.5;">{_esc(q.get("question", ""))}</td>'
        f'<td style="padding:10px 12px;font-size:12px;color:#666;">{_esc(q.get("owner", ""))}</td>'
        f'</tr>'
        for q in open_questions
    )
    html = _replace_each(html, "open_questions", oq_html,
        r'<tr style="border-bottom:1px solid #f0f0ec;">.*?</tr>')

    # Queries (research notes)
    queries_html = ""
    for q in queries:
        queries_html += (
            f'<div style="background:#f7f7f5;border:1px solid #e8e8e4;border-radius:6px;padding:12px 14px;margin-bottom:8px;">'
            f'<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">'
            f'<span style="font-size:10px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:0.08em;">{_esc(q.get("mode", ""))}</span>'
            f'<span style="font-size:10px;color:#999;font-family:monospace;">{_esc(q.get("timestamp", ""))}</span>'
            f'</div>'
            f'<div style="font-size:12px;font-weight:600;color:#1a1a1a;margin-bottom:6px;">{_esc(q.get("question", ""))}</div>'
            f'<div style="font-size:11px;color:#555;line-height:1.6;">{_esc(q.get("response_summary", ""))}</div>'
            f'</div>'
        )
    html = _replace_each(html, "queries_during_meeting", queries_html,
        r'<div style="background:#f7f7f5.*?</div>\s*</div>')
    html = html.replace("{{queries_during_meeting.length}}", str(len(queries)))

    # Conditional sections: remove entire section divs if empty
    if not technical_issues and not developments:
        html = _remove_conditional(html, "technical_issues.length")
    if not decisions:
        html = _remove_conditional(html, "decisions.length")
    if not open_questions:
        html = _remove_conditional(html, "open_questions.length")
    if not queries:
        html = _remove_conditional(html, "queries_during_meeting.length")

    # Clean up remaining template comments
    html = re.sub(r'<!--\s*\{\{.*?\}\}\s*-->', '', html)

    return html


def _esc(s: str) -> str:
    """HTML-escape a string."""
    return (
        str(s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _extract_first_paragraph(text: str, max_len: int = 300) -> str:
    """Extract the first meaningful paragraph from an LLM response.

    Skips markdown headers (# lines) and empty lines. Returns the first
    block of substantive text, truncated to max_len.
    """
    lines = text.strip().split("\n")
    paragraph = []
    for line in lines:
        stripped = line.strip()
        # Skip markdown headers and empty lines at the start
        if not paragraph and (not stripped or stripped.startswith("#")):
            continue
        # Stop at the next empty line or header after we've started collecting
        if paragraph and (not stripped or stripped.startswith("#")):
            break
        paragraph.append(stripped)

    result = " ".join(paragraph).strip()
    if not result:
        # Fallback: just take the first non-empty line
        for line in lines:
            if line.strip():
                result = line.strip()
                break
    if len(result) > max_len:
        result = result[:max_len].rsplit(" ", 1)[0] + "..."
    return result


def _replace_each(html: str, section: str, rendered: str, pattern: str) -> str:
    """Replace an {{#each}} block with rendered content.

    Removes the {{#each}} / {{/each}} comments and the template pattern between them,
    replacing with the pre-rendered HTML.
    """
    # Find and replace the section between the each comments
    start_marker = f"<!-- {{{{#each {section}}}}} -->"
    end_marker = f"<!-- {{{{/each}}}} -->"

    start_idx = html.find(start_marker)
    if start_idx == -1:
        return html

    # Find the matching /each after this start
    end_idx = html.find(end_marker, start_idx)
    if end_idx == -1:
        return html

    # Replace everything between start and end markers (inclusive) with rendered content
    before = html[:start_idx]
    after = html[end_idx + len(end_marker):]
    return before + rendered + after


def _remove_conditional(html: str, condition: str) -> str:
    """Remove an {{#if}} conditional section (the entire enclosing div)."""
    start_marker = f"<!-- {{{{#if {condition}}}}} -->"
    end_marker = f"<!-- {{{{/if}}}} -->"

    start_idx = html.find(start_marker)
    if start_idx == -1:
        return html

    end_idx = html.find(end_marker, start_idx)
    if end_idx == -1:
        return html

    # Remove from the start marker back to the previous newline (catches the opening div)
    line_start = html.rfind("\n", 0, start_idx)
    if line_start == -1:
        line_start = 0

    # Remove to the end marker plus the closing line
    line_end = html.find("\n", end_idx + len(end_marker))
    if line_end == -1:
        line_end = len(html)

    return html[:line_start] + html[line_end:]


def format_duration(seconds: int) -> str:
    """Format seconds into a human-readable duration string."""
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    secs = seconds % 60
    if minutes < 60:
        return f"{minutes}m {secs}s" if secs else f"{minutes}m"
    hours = minutes // 60
    mins = minutes % 60
    return f"{hours}h {mins}m"
