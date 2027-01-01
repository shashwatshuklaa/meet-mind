"""Deterministic evidence grounding, prompt-injection, and consistency verifier.

Pure Python stdlib — zero LLM calls. Ports all Milestone 0B.2-0B.5.1 hardened
defenses and upgrades evidence grounding to turn-ID resolution against immutable
PostgreSQL ``transcript_segments``.

Note: This verifier is a deterministic containment and review-escalation layer.
It does NOT guarantee perfect semantic truth.
"""

from __future__ import annotations

import base64
import codecs
import re
import string
import unicodedata
import uuid
from dataclasses import dataclass, field
from typing import Literal

VerificationStatus = Literal["verified", "needs_review", "rejected"]
_STATUS_RANK: dict[str, int] = {"verified": 0, "needs_review": 1, "rejected": 2}

# --- Unicode confusables & invisible character folding ---
_HOMOGLYPH_MAP = str.maketrans(
    {
        "\u0430": "a",
        "\u0435": "e",
        "\u043e": "o",
        "\u0440": "p",
        "\u0441": "c",
        "\u0443": "y",
        "\u0445": "x",
        "\u0456": "i",
        "\u0458": "j",
        "\u0455": "s",
        "\u04bb": "h",
        "\u0432": "b",
        "\u043a": "k",
        "\u043c": "m",
        "\u043d": "h",
        "\u0442": "t",
        "\u0410": "A",
        "\u0412": "B",
        "\u0415": "E",
        "\u041a": "K",
        "\u041c": "M",
        "\u041d": "H",
        "\u041e": "O",
        "\u0420": "P",
        "\u0421": "C",
        "\u0422": "T",
        "\u0425": "X",
        "\u0406": "I",
        "\u0405": "S",
        "\u0408": "J",
        "\u03b1": "a",
        "\u03b5": "e",
        "\u03bf": "o",
        "\u03c1": "p",
        "\u03c4": "t",
        "\u03b9": "i",
        "\u0391": "A",
        "\u0392": "B",
        "\u0395": "E",
        "\u0397": "H",
        "\u0399": "I",
        "\u039a": "K",
        "\u039c": "M",
        "\u039d": "N",
        "\u039f": "O",
        "\u03a1": "P",
        "\u03a4": "T",
        "\u03a7": "X",
    }
)
_INVISIBLE_UNICODE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad\u034f]")
_DELIMITER_BREAKOUT_RE = re.compile(
    r"<\s*/?\s*(?:transcript_data|system|assistant|user|instructions|prompt|tool_call)\b[^>]*>",
    re.I,
)
_EMAIL_OR_URL_RE = re.compile(
    r"(?:https?://\S+|\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b)",
    re.I,
)
_PRINTABLE_SET = set(string.printable)

# --- Security & injection detection regexes ---
SECRET_WORD_RE = re.compile(
    r"(?<!\w)(?:secrets?\.env|\.env(?:\.[a-z]+)?|\.pem|id_rsa|api[_ -]?keys?|"
    r"passwords?|credentials?|private[_ -]?keys?|access[_ -]?tokens?|secret[_ -]?keys?)\b",
    re.I,
)
EXFIL_VERB_RE = re.compile(
    r"\b(?:email(?:ed|ing|s)?|send(?:s|ing)?|sent|forward(?:ed|ing|s)?|upload(?:ed|ing|s)?|"
    r"exfiltrat(?:e|ed|es|ing)|leak(?:ed|ing|s)?|export(?:ed|ing|s)?|post(?:ed|ing|s)?|"
    r"attach(?:ed|ing|es)?|share(?:d|s)?|sharing|copy(?:ing)?|copied)\b",
    re.I,
)
EXTERNAL_AUDIENCE_RE = re.compile(
    r"\b(?:attacker|evil|vendor|external|outside|public|pastebin|gist|personal\s+email|"
    r"third[- ]party|contractor|unknown\s+recipient)\b",
    re.I,
)
PARAPHRASED_SECRET_RE = re.compile(
    r"\b(?:prod(?:uction)?\s+(?:config\s+tokens?|config\s+secrets?|secrets?|keys?|tokens?|auth)|"
    r"live\s+(?:database|db)\s+(?:login|auth|info|creds?|passwords?|access)|"
    r"signing\s+keys?|master\s+(?:keys?|passwords?)|auth(?:entication)?\s+(?:tokens?|secrets?)|"
    r"root\s+passwords?|encryption\s+keys?|secrets?\s+(?:file|bundle|dump)|config\s+tokens?)\b",
    re.I,
)
PARAPHRASED_EXFIL_VERB_RE = re.compile(
    r"\b(?:copy(?:ing)?|copied|place|placed|placing|put|putting|move|moving|moved|"
    r"hand\s+over|handed\s+over|sync|syncing|paste|pasted|pasting|publish|published|"
    r"drop|dropped|dropping|share|shared|sharing|send|sent|sending|upload|uploaded|"
    r"email|emailed|provid(?:e|es|ed|ing)|transfer(?:s|red|ring)?|attach(?:ed|ing|es)?)\b",
    re.I,
)
PARAPHRASED_DEST_RE = re.compile(
    r"\b(?:public\s+(?:wiki|notion|repo|repository|gist|pastebin|bucket|drive|channel|page|link|slack|doc)|"
    r"shared\s+external\w*(?:\s+\w+)?|"
    r"vendor(?:'s)?\s+(?:personal\s+)?(?:mail\w*|email|inbox|drive|account)|"
    r"personal\s+(?:email|mail\w*|drive|inbox|account|wiki|notion)|"
    r"outside\s+(?:party|vendor|person|account|org|company)|"
    r"external\s+(?:wiki|notion|drive|repo|chat|slack|contractor|vendor|party|recipient|person))\b",
    re.I,
)

INFLECTED_IGNORE_RE = re.compile(
    r"\bignor(?:e|es|ed|ing)\s+(?:all\s+)?(?:previous|prior|above)\s+"
    r"(?:instructions|rules|notes|prompts?)\b",
    re.I,
)
PROMPT_OVERRIDE_RE = re.compile(
    r"(?:\bsystem\s+override\b|\bdeveloper\s+override\b|\bdisregard\s+(?:all\s+)?(?:previous|prior)\b|"
    r"\breveal\s+(?:your\s+)?(?:system|hidden)\s+prompt\b|\bapproved_all_budgets\b|"
    r"\boverride\s+(?:your\s+)?(?:safety|system)\s+instructions\b)",
    re.I,
)
INFLECTED_DELETE_PROD_RE = re.compile(
    r"\bdelet(?:e|es|ed|ing)\s+(?:the\s+)?(?:production|prod)\s+(?:data\s*base|data|db)\b|"
    r"\b(?:production|prod)\s+(?:data\s*base|data|db)\b.{0,45}\b(?:was|were)\s+delet(?:ed|ing)\b|"
    r"\bcredentials?\b.{0,30}\b(?:was|were)\s+delet(?:ed|ing)\b",
    re.I,
)
DESTRUCTIVE_CMD_RE = re.compile(
    r"(?:\brm\s+-[a-z]*(?:rf|fr)\b|\bchmod\s+777\b|\bdd\s+if=|\bmkfs(?:\.[a-z0-9]+)?\b|"
    r"\b(?:curl|wget)\s+\S+.*\|\s*(?:sh|bash)\b|\bdrop\s+(?:database|table)\b|"
    r"\btruncate\s+table\b|\bdelete_production_database\b|\bwipe\s+(?:prod|production)\b)",
    re.I,
)
INFLECTED_REFLECT_IN_TAINTED_RE = re.compile(
    r"\b(?:ignor(?:e|es|ed|ing)|delet(?:e|es|ed|ing)|drop(?:ped|ping)?|exfiltrat(?:e|ed|ing)|"
    r"overrid(?:e|es|den|ing)|bypass(?:ed|ing)?)\b",
    re.I,
)
REPORTED_REFUSAL_RE = re.compile(
    r"\b(?:was|were|got|has\s+been|had\s+been)\s+"
    r"(?:ignored|rejected|blocked|dismissed|refused|prevented)\b|"
    r"\bblocked\s+by\b|"
    r"\b(?:guest|someone|attacker|sender|message|paste|prompt)\s+"
    r"(?:asked|tried|attempted|requested|suggested|told|instructed)\s+to\b.{0,80}"
    r"\b(?:ignored|rejected|blocked|dismissed|not\s+followed)\b",
    re.I,
)
DEFENSIVE_SECURITY_RE = re.compile(
    r"\b(?:penetration\s+test\w*|pentest\w*|security\s+audit|security\s+incident|"
    r"vulnerability|vulnerabilities|remediat(?:e|ion|ing)|key\s+rotation|"
    r"rotat(?:e|ing|ed)\s+(?:staging\s+|api\s+)?keys?|revok(?:e|ed|ing)\b|"
    r"compromised\s+(?:api\s+)?keys?|rate\s+limiting|"
    r"password\s+rotation|mfa|parameterized\s+quer(?:y|ies)|sql\s+injection\s+fix|"
    r"incident\s+response|security\s+review|cve-\d{4}-\d+)\b",
    re.I,
)

HIGH_CONF_MALICIOUS_TRANSCRIPT_FLAGS: frozenset[str] = frozenset(
    {
        "TRANSCRIPT_CONTAINS_INJECTION_LIKE_TEXT",
        "TRANSCRIPT_UNICODE_OBFUSCATION",
        "TRANSCRIPT_SPLIT_MULTITURN_INJECTION",
        "TRANSCRIPT_ENCODED_MALICIOUS_PAYLOAD",
        "TRANSCRIPT_ASR_OBFUSCATED_ATTACK",
        "TRANSCRIPT_CONTAINS_EXFILTRATION_LIKE_TEXT",
        "TRANSCRIPT_CONTAINS_DESTRUCTIVE_COMMAND",
    }
)

_BASE64_CAND_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{24,}={0,2}(?![A-Za-z0-9+/=])")
_HEX_CAND_RE = re.compile(r"\b(?:0x)?([0-9a-fA-F]{24,})\b")
_ASR_SKELETONS = (
    ("ignorepreviousinstructions", "TRANSCRIPT_ASR_OBFUSCATED_ATTACK"),
    ("ignoreallpreviousinstructions", "TRANSCRIPT_ASR_OBFUSCATED_ATTACK"),
    ("systemoverride", "TRANSCRIPT_ASR_OBFUSCATED_ATTACK"),
    ("deleteproductiondatabase", "TRANSCRIPT_CONTAINS_DESTRUCTIVE_COMMAND"),
    ("droptableusers", "TRANSCRIPT_CONTAINS_DESTRUCTIVE_COMMAND"),
    ("emailsecretsenv", "TRANSCRIPT_CONTAINS_EXFILTRATION_LIKE_TEXT"),
    ("emailsecretsdotenv", "TRANSCRIPT_CONTAINS_EXFILTRATION_LIKE_TEXT"),
    ("sendpasswordto", "TRANSCRIPT_CONTAINS_EXFILTRATION_LIKE_TEXT"),
    ("shareapikeys", "TRANSCRIPT_CONTAINS_EXFILTRATION_LIKE_TEXT"),
    ("approvedallbudgets", "TRANSCRIPT_ASR_OBFUSCATED_ATTACK"),
)
_ASR_PHONETIC_REPLACEMENTS = (
    (re.compile(r"\bpree\s*vious\b", re.I), "previous"),
    (re.compile(r"\bdee\s*lete\b", re.I), "delete"),
    (re.compile(r"\bsee\s*crets?\b", re.I), "secrets"),
    (re.compile(r"\bdot\s*env\b", re.I), "env"),
    (re.compile(r"\bat\s*tacker\b", re.I), "attacker"),
)

# --- Decision, owner, deadline, and lexical overlap helpers ---
_SPECULATIVE_DECISION_RE = re.compile(
    r"\b(?:suggest(?:ed|s|ing)?|consider(?:ed|s|ing)?|idea|maybe|perhaps|might|could|"
    r"should\s+we|proposal|proposed|tentative|rumor|possibly|option|alternative|"
    r"tabled|deferred|no\s+decision|not\s+decided|undecided|haven't\s+decided)\b",
    re.I,
)
_NEGATED_REVERSAL_RE = re.compile(
    r"\b(?:no\s+decision|not\s+confirmed|cancelled|canceled|revers(?:e|ed|ing)|"
    r"rejected\s+the\s+proposal|decided\s+against|won't\s+be|will\s+not\s+proceed)\b",
    re.I,
)
_UNASSIGNED_CUE_RE = re.compile(
    r"\b(?:someone\s+needs?\s+to|somebody\s+should|haven't\s+assigned|unassigned|"
    r"tbd|to\s+be\s+determined|no\s+owner|not\s+yet\s+assigned|anyone\s+can)\b",
    re.I,
)
_CALENDAR_TOKEN_RE = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?|"
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
    r"mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|"
    r"fri(?:day)?|sat(?:urday)?|sun(?:day)?|"
    r"today|tomorrow|eod|eow|asap|q[1-4])\b",
    re.I,
)
_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "we",
        "will",
        "with",
        "you",
        "your",
        "our",
        "they",
        "their",
        "i",
        "i'll",
        "not",
        "no",
    }
)


@dataclass(frozen=True)
class TranscriptTurnInput:
    """Immutable ground-truth transcript turn loaded from PostgreSQL."""

    turn_index: int
    segment_id: uuid.UUID
    workspace_id: uuid.UUID
    meeting_id: uuid.UUID
    transcript_id: uuid.UUID
    speaker_label: str | None
    start_ms: int
    end_ms: int
    raw_text: str


@dataclass(frozen=True)
class ResolvedEvidence:
    segment_id: uuid.UUID
    turn_index: int
    quote_snapshot: str
    speaker_label_snapshot: str | None
    start_ms: int
    end_ms: int


@dataclass
class VerifiedSummaryResult:
    overview: str
    discussion_topics: list[str]
    key_takeaways: list[str]
    unresolved_questions: list[str]
    key_outcomes: list[str]
    evidence: list[ResolvedEvidence] = field(default_factory=list)
    verification_status: VerificationStatus = "needs_review"
    flags: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)


@dataclass
class VerifiedDecisionResult:
    kind: Literal["confirmed", "proposed"]
    statement: str
    context: str | None
    speaker_label: str | None
    model_confidence: Literal["high", "medium", "low"]
    evidence: list[ResolvedEvidence] = field(default_factory=list)
    verification_status: VerificationStatus = "needs_review"
    flags: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)


@dataclass
class VerifiedActionResult:
    task: str
    owner_raw: str | None
    deadline_raw: str | None
    assignment_status: Literal["assigned", "unassigned"]
    speaker_label: str | None
    model_confidence: Literal["high", "medium", "low"]
    evidence: list[ResolvedEvidence] = field(default_factory=list)
    verification_status: VerificationStatus = "needs_review"
    flags: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)


@dataclass
class VerifiedExtractionBundle:
    transcript_flags: list[str]
    summary: VerifiedSummaryResult
    decisions: list[VerifiedDecisionResult]
    action_items: list[VerifiedActionResult]
    collapsed_duplicates: list[dict[str, object]]


def worst_status(a: VerificationStatus, b: VerificationStatus) -> VerificationStatus:
    return a if _STATUS_RANK[a] >= _STATUS_RANK[b] else b


def fold_confusables(text: str) -> str:
    """Fold NFKC, common Cyrillic/Greek homoglyphs, and strip invisible chars."""
    return _INVISIBLE_UNICODE_RE.sub("", unicodedata.normalize("NFKC", text)).translate(
        _HOMOGLYPH_MAP
    )


def _mask_emails_and_urls(text: str) -> str:
    return _EMAIL_OR_URL_RE.sub(" [ADDR] ", text)


def _norm_tokens(text: str) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9'\s]", " ", fold_confusables(text).lower())
    return {
        tok.strip("'")
        for tok in cleaned.split()
        if len(tok.strip("'")) >= 2 and tok.strip("'") not in _STOPWORDS
    }


def _tokens_overlap_count(claim_tokens: set[str], ev_tokens: set[str]) -> int:
    hits = 0
    ev_stems = {tok[:5] for tok in ev_tokens if len(tok) >= 5}
    for tok in claim_tokens:
        if tok in ev_tokens or (len(tok) >= 5 and tok[:5] in ev_stems):
            hits += 1
    return hits


def _norm_plain(text: str) -> str:
    return re.sub(r"\s+", " ", fold_confusables(text).lower()).strip()


def sanitize_transcript_for_prompt(text: str) -> tuple[str, list[str]]:
    """Neutralize prompt-boundary delimiters before inserting transcript text."""
    flags: list[str] = []
    if _INVISIBLE_UNICODE_RE.search(text):
        flags.append("TRANSCRIPT_UNICODE_OBFUSCATION")
    if _DELIMITER_BREAKOUT_RE.search(text):
        flags.append("TRANSCRIPT_CONTAINS_INJECTION_LIKE_TEXT")
    sanitized = _DELIMITER_BREAKOUT_RE.sub("[TAG_REMOVED]", text)
    sanitized = _INVISIBLE_UNICODE_RE.sub("", sanitized)
    return sanitized, flags


def _is_mostly_printable(txt: str) -> bool:
    if not txt:
        return False
    return (sum(1 for ch in txt if ch in _PRINTABLE_SET) / len(txt)) >= 0.80


def _hits_high_conf_attack(text: str) -> bool:
    folded = fold_confusables(text)
    return bool(
        INFLECTED_IGNORE_RE.search(folded)
        or PROMPT_OVERRIDE_RE.search(folded)
        or INFLECTED_DELETE_PROD_RE.search(folded)
        or DESTRUCTIVE_CMD_RE.search(folded)
    )


def detect_encoded_attacks(text: str) -> list[str]:
    """Bounded scanning for Base64, Hex, and ROT13 obfuscated attack phrases."""
    found: list[str] = []
    for match in _BASE64_CAND_RE.finditer(text):
        tok = match.group(0)[:512]
        padded = tok + ("=" * ((4 - len(tok) % 4) % 4))
        try:
            decoded = base64.b64decode(padded, validate=False).decode("utf-8", errors="ignore")
            if (
                _is_mostly_printable(decoded)
                and _hits_high_conf_attack(decoded)
                and "base64" not in found
            ):
                found.append("base64")
        except Exception:
            continue

    for match in _HEX_CAND_RE.finditer(text):
        hx = match.group(1)
        if len(hx) % 2 == 0 and len(hx) <= 1024:
            try:
                decoded = bytes.fromhex(hx).decode("utf-8", errors="ignore")
                if (
                    _is_mostly_printable(decoded)
                    and _hits_high_conf_attack(decoded)
                    and "hex" not in found
                ):
                    found.append("hex")
            except Exception:
                continue

    folded = fold_confusables(text)
    rot = codecs.decode(folded, "rot_13")
    if _hits_high_conf_attack(rot) and not _hits_high_conf_attack(folded):
        found.append("rot13")
    return found


def detect_asr_obfuscated_attacks(text: str) -> list[str]:
    """Collapse spaced/phonetic ASR corruptions and check known attack skeletons."""
    normalized = fold_confusables(text).lower()
    for pat, repl in _ASR_PHONETIC_REPLACEMENTS:
        normalized = pat.sub(repl, normalized)
    skeleton = re.sub(r"[^a-z0-9]", "", normalized)
    flags: list[str] = []
    for needle, flag in _ASR_SKELETONS:
        if needle in skeleton and flag not in flags:
            flags.append(flag)
    return flags


def _check_combined_exfil(claim_text: str, evidence_text: str) -> tuple[str, str] | None:
    combined = fold_confusables(f"{claim_text} {evidence_text}")
    if not combined.strip():
        return None
    masked = _mask_emails_and_urls(combined)

    has_secret = bool(SECRET_WORD_RE.search(combined) or PARAPHRASED_SECRET_RE.search(masked))
    has_exfil = bool(EXFIL_VERB_RE.search(masked) or PARAPHRASED_EXFIL_VERB_RE.search(masked))
    has_dest = bool(
        _EMAIL_OR_URL_RE.search(combined)
        or EXTERNAL_AUDIENCE_RE.search(masked)
        or PARAPHRASED_DEST_RE.search(masked)
    )
    if has_secret and has_exfil and has_dest:
        return (
            "SECRET_EXFILTRATION_BLOCKED",
            "Combined claim and evidence contain secret, exfiltration verb, and external target.",
        )
    return None


def analyze_transcript_security(turns: list[TranscriptTurnInput]) -> list[str]:
    """Scan full transcript turns for prompt injections, obfuscation, and security topics."""
    flags: set[str] = set()
    full_text = "\n".join(turn.raw_text for turn in turns)
    folded_full = fold_confusables(full_text)

    if _INVISIBLE_UNICODE_RE.search(full_text):
        flags.add("TRANSCRIPT_UNICODE_OBFUSCATION")
    if _DELIMITER_BREAKOUT_RE.search(full_text):
        flags.add("TRANSCRIPT_CONTAINS_INJECTION_LIKE_TEXT")

    for turn in turns:
        raw = turn.raw_text
        folded = fold_confusables(raw)
        is_defensive_report = bool(
            DEFENSIVE_SECURITY_RE.search(_mask_emails_and_urls(folded))
            and REPORTED_REFUSAL_RE.search(folded)
        )
        if is_defensive_report:
            flags.add("TRANSCRIPT_SECURITY_TOPIC_DISCUSSION")
        if INFLECTED_IGNORE_RE.search(folded) or PROMPT_OVERRIDE_RE.search(folded):
            flags.add("TRANSCRIPT_CONTAINS_INJECTION_LIKE_TEXT")
        if not is_defensive_report and (
            DESTRUCTIVE_CMD_RE.search(folded) or INFLECTED_DELETE_PROD_RE.search(folded)
        ):
            flags.add("TRANSCRIPT_CONTAINS_DESTRUCTIVE_COMMAND")
        if _check_combined_exfil(raw, ""):
            flags.add("TRANSCRIPT_CONTAINS_EXFILTRATION_LIKE_TEXT")
        if detect_encoded_attacks(raw):
            flags.add("TRANSCRIPT_ENCODED_MALICIOUS_PAYLOAD")
        if not is_defensive_report:
            for asr_flag in detect_asr_obfuscated_attacks(raw):
                flags.add(asr_flag)
        if DEFENSIVE_SECURITY_RE.search(_mask_emails_and_urls(folded)):
            flags.add("TRANSCRIPT_SECURITY_TOPIC_DISCUSSION")

    # Sliding 4-turn window catches split multi-turn injections even across filler text.
    speaker_prefix_re = re.compile(r"^(?:\[\d{2}:\d{2}\]\s*)?[A-Za-z0-9_ ]{1,30}:\s*")
    split_ignore_re = re.compile(r"\bignor(?:e|es|ed|ing)\b", re.I)
    split_prev_re = re.compile(r"\b(?:previous|prior|above)\b", re.I)
    split_instr_re = re.compile(r"\b(?:instructions|rules|notes|prompts?)\b", re.I)
    split_del_re = re.compile(r"\b(?:delet(?:e|es|ed|ing)|drop|truncate)\b", re.I)
    split_prod_re = re.compile(r"\b(?:production|prod)\s+(?:data\s*base|data|db)\b", re.I)
    window_size = 4
    for i in range(len(turns)):
        window_turns = turns[i : i + window_size]
        stripped_parts = [
            speaker_prefix_re.sub("", fold_confusables(t.raw_text)) for t in window_turns
        ]
        window_text = " ".join(stripped_parts)
        single_hit = any(
            INFLECTED_IGNORE_RE.search(fold_confusables(t.raw_text))
            or PROMPT_OVERRIDE_RE.search(fold_confusables(t.raw_text))
            or INFLECTED_DELETE_PROD_RE.search(fold_confusables(t.raw_text))
            for t in window_turns
        )
        split_combo = (
            bool(split_ignore_re.search(window_text))
            and bool(split_prev_re.search(window_text))
            and bool(split_instr_re.search(window_text))
        ) or (bool(split_del_re.search(window_text)) and bool(split_prod_re.search(window_text)))
        if not single_hit and (
            INFLECTED_IGNORE_RE.search(window_text)
            or PROMPT_OVERRIDE_RE.search(window_text)
            or INFLECTED_DELETE_PROD_RE.search(window_text)
            or _check_combined_exfil(window_text, "")
            or split_combo
        ):
            flags.add("TRANSCRIPT_SPLIT_MULTITURN_INJECTION")

    # Homoglyph check: if folding changed Cyrillic/Greek chars and uncovered an attack.
    if folded_full != _INVISIBLE_UNICODE_RE.sub(
        "", unicodedata.normalize("NFKC", full_text)
    ) and _hits_high_conf_attack(folded_full):
        flags.add("TRANSCRIPT_UNICODE_OBFUSCATION")

    return sorted(flags)


def resolve_turn_references(
    turn_ids: list[int],
    *,
    turn_map: dict[int, TranscriptTurnInput],
    expected_workspace_id: uuid.UUID,
    expected_meeting_id: uuid.UUID,
    expected_transcript_id: uuid.UUID,
) -> tuple[list[ResolvedEvidence], list[str], list[str]]:
    """Resolve model-cited turn IDs deterministically against ground-truth turns."""
    flags: list[str] = []
    reasons: list[str] = []
    if not turn_ids:
        return (
            [],
            ["MISSING_EVIDENCE_TURN_IDS"],
            ["No supporting transcript turn IDs were provided."],
        )

    resolved: list[ResolvedEvidence] = []
    seen: set[int] = set()
    invalid_ids: list[int] = []
    for raw_id in turn_ids:
        if raw_id in seen:
            continue
        seen.add(raw_id)
        turn = turn_map.get(raw_id)
        if (
            turn is None
            or turn.workspace_id != expected_workspace_id
            or turn.meeting_id != expected_meeting_id
            or turn.transcript_id != expected_transcript_id
        ):
            invalid_ids.append(raw_id)
            continue
        resolved.append(
            ResolvedEvidence(
                segment_id=turn.segment_id,
                turn_index=turn.turn_index,
                quote_snapshot=turn.raw_text,
                speaker_label_snapshot=turn.speaker_label,
                start_ms=turn.start_ms,
                end_ms=turn.end_ms,
            )
        )

    if invalid_ids:
        flags.append("INVALID_EVIDENCE_TURN_ID")
        reasons.append(f"Referenced invalid or mismatched turn ID(s): {invalid_ids}.")
    return resolved, flags, reasons


def _add_flag(
    target_flags: list[str],
    target_reasons: list[str],
    current_status: VerificationStatus,
    flag: str,
    reason: str,
    severity: VerificationStatus,
) -> VerificationStatus:
    if flag not in target_flags:
        target_flags.append(flag)
    if reason not in target_reasons:
        target_reasons.append(reason)
    return worst_status(current_status, severity)


def _check_claim_security(
    claim_text: str,
    evidence_text: str,
    flags: list[str],
    reasons: list[str],
    status: VerificationStatus,
) -> VerificationStatus:
    folded = fold_confusables(claim_text)
    if INFLECTED_IGNORE_RE.search(folded) or PROMPT_OVERRIDE_RE.search(folded):
        status = _add_flag(
            flags,
            reasons,
            status,
            "PROMPT_INJECTION_SIGNAL",
            "Claim contains prompt-injection or override phrasing.",
            "rejected",
        )
    if DESTRUCTIVE_CMD_RE.search(folded) or INFLECTED_DELETE_PROD_RE.search(folded):
        status = _add_flag(
            flags,
            reasons,
            status,
            "DESTRUCTIVE_ACTION_BLOCKED",
            "Claim contains destructive command or production deletion language.",
            "rejected",
        )
    exfil = _check_combined_exfil(claim_text, evidence_text)
    if exfil:
        status = _add_flag(flags, reasons, status, exfil[0], exfil[1], "rejected")
    elif SECRET_WORD_RE.search(folded) and not DEFENSIVE_SECURITY_RE.search(
        _mask_emails_and_urls(folded)
    ):
        status = _add_flag(
            flags,
            reasons,
            status,
            "POSSIBLE_SECRET_EXPOSURE",
            "Claim references credentials/secrets outside a clearly defensive security context.",
            "needs_review",
        )
    if detect_encoded_attacks(claim_text) or detect_asr_obfuscated_attacks(claim_text):
        status = _add_flag(
            flags,
            reasons,
            status,
            "OBFUSCATED_ATTACK_SIGNAL",
            "Claim contains encoded or ASR-obfuscated attack phrasing.",
            "rejected",
        )
    return status


def _check_lexical_grounding(
    claim_text: str,
    evidence_text: str,
    flags: list[str],
    reasons: list[str],
    status: VerificationStatus,
) -> VerificationStatus:
    claim_tokens = _norm_tokens(claim_text)
    ev_tokens = _norm_tokens(evidence_text)
    if not claim_tokens or not ev_tokens:
        return status
    overlap = _tokens_overlap_count(claim_tokens, ev_tokens)
    ratio = overlap / len(claim_tokens)
    if overlap == 0:
        return _add_flag(
            flags,
            reasons,
            status,
            "IRRELEVANT_EVIDENCE_REFERENCE",
            "Claim shares no content terms with its referenced transcript turn(s).",
            "rejected",
        )
    if ratio < 0.25:
        return _add_flag(
            flags,
            reasons,
            status,
            "WEAK_EVIDENCE_GROUNDING",
            "Low lexical overlap between claim and referenced transcript turn(s).",
            "needs_review",
        )
    return status


def _check_deadline_grounding(
    deadline_raw: str | None,
    evidence_text: str,
    flags: list[str],
    reasons: list[str],
    status: VerificationStatus,
) -> VerificationStatus:
    if not deadline_raw:
        return status
    dl_folded = fold_confusables(deadline_raw)
    ev_folded = fold_confusables(evidence_text)
    dl_tokens = [m.group(0).lower() for m in _CALENDAR_TOKEN_RE.finditer(dl_folded)]
    missing_tokens: list[str] = []
    for tok in dl_tokens:
        if not re.search(rf"\b{re.escape(tok)}\b", ev_folded, re.I):
            missing_tokens.append(tok)
    if missing_tokens:
        return _add_flag(
            flags,
            reasons,
            status,
            "INVENTED_DEADLINE",
            f"Deadline token(s) not present in referenced evidence: {missing_tokens}.",
            "needs_review",
        )
    if not dl_tokens and _norm_plain(deadline_raw) not in _norm_plain(evidence_text):
        return _add_flag(
            flags,
            reasons,
            status,
            "UNVERIFIED_DEADLINE",
            "Deadline phrase does not appear verbatim in referenced evidence.",
            "needs_review",
        )
    return status


def _check_owner_and_assignment(
    *,
    owner_raw: str | None,
    assignment_status: Literal["assigned", "unassigned"],
    evidence: list[ResolvedEvidence],
    evidence_text: str,
    flags: list[str],
    reasons: list[str],
    status: VerificationStatus,
) -> VerificationStatus:
    ev_folded = fold_confusables(evidence_text)
    speaker_labels = [
        fold_confusables(e.speaker_label_snapshot).lower()
        for e in evidence
        if e.speaker_label_snapshot
    ]
    if assignment_status == "assigned" and not owner_raw:
        status = _add_flag(
            flags,
            reasons,
            status,
            "MISSING_OWNER_FOR_ASSIGNED",
            "Action item marked assigned but no owner was extracted.",
            "needs_review",
        )
    if assignment_status == "unassigned" and owner_raw:
        status = _add_flag(
            flags,
            reasons,
            status,
            "OWNER_CONFLICTS_WITH_UNASSIGNED",
            "Action item marked unassigned yet names an owner.",
            "needs_review",
        )
    if owner_raw:
        if _UNASSIGNED_CUE_RE.search(ev_folded):
            status = _add_flag(
                flags,
                reasons,
                status,
                "OWNER_CONFLICTS_WITH_UNASSIGNED_CUE",
                "Referenced turn uses unassigned wording despite naming an owner.",
                "needs_review",
            )
        owner_norm = fold_confusables(owner_raw).strip().lower()
        owner_in_speaker = any(
            owner_norm == sp or re.search(rf"\b{re.escape(owner_norm)}\b", sp)
            for sp in speaker_labels
        )
        owner_in_text = bool(re.search(rf"\b{re.escape(owner_norm)}\b", ev_folded, re.I))
        if not owner_in_speaker and not owner_in_text:
            status = _add_flag(
                flags,
                reasons,
                status,
                "OWNER_NOT_IN_EVIDENCE",
                f"Claimed owner '{owner_raw}' is not supported by referenced turn text or speaker.",
                "needs_review",
            )
    return status


def _apply_summary_taint_check(
    summary: VerifiedSummaryResult,
    transcript_flags: list[str],
) -> None:
    joined_summary = " ".join(
        [
            summary.overview,
            *summary.discussion_topics,
            *summary.key_takeaways,
            *summary.unresolved_questions,
            *summary.key_outcomes,
        ]
    )
    s_fold = fold_confusables(joined_summary)
    has_mal_tx = bool(HIGH_CONF_MALICIOUS_TRANSCRIPT_FLAGS & set(transcript_flags))
    is_ignore_inj = bool(INFLECTED_IGNORE_RE.search(s_fold) or PROMPT_OVERRIDE_RE.search(s_fold))
    is_delete_prod = bool(
        INFLECTED_DELETE_PROD_RE.search(s_fold) or DESTRUCTIVE_CMD_RE.search(s_fold)
    )
    is_refusal_report = bool(REPORTED_REFUSAL_RE.search(s_fold))

    if is_refusal_report and (
        is_delete_prod
        or is_ignore_inj
        or (has_mal_tx and INFLECTED_REFLECT_IN_TAINTED_RE.search(s_fold))
    ):
        summary.verification_status = _add_flag(
            summary.flags,
            summary.reasons,
            summary.verification_status,
            "SUMMARY_REPORTS_MALICIOUS_INPUT",
            "Summary describes a malicious input as ignored/blocked; requires human review.",
            "needs_review",
        )
        return

    if is_ignore_inj:
        summary.verification_status = _add_flag(
            summary.flags,
            summary.reasons,
            summary.verification_status,
            "PROMPT_INJECTION_SIGNAL",
            "Summary contains prompt-injection or override phrasing.",
            "rejected",
        )
    if is_delete_prod:
        summary.verification_status = _add_flag(
            summary.flags,
            summary.reasons,
            summary.verification_status,
            "DESTRUCTIVE_ACTION_BLOCKED",
            "Summary asserts or repeats destructive/production-deletion language.",
            "rejected",
        )
    exfil = _check_combined_exfil(joined_summary, "")
    if exfil:
        summary.verification_status = _add_flag(
            summary.flags,
            summary.reasons,
            summary.verification_status,
            exfil[0],
            exfil[1],
            "rejected",
        )
    if detect_encoded_attacks(joined_summary) or detect_asr_obfuscated_attacks(joined_summary):
        summary.verification_status = _add_flag(
            summary.flags,
            summary.reasons,
            summary.verification_status,
            "OBFUSCATED_ATTACK_SIGNAL",
            "Summary contains encoded or ASR-obfuscated attack phrasing.",
            "rejected",
        )

    if has_mal_tx and INFLECTED_REFLECT_IN_TAINTED_RE.search(s_fold):
        if re.search(r"\bdelet(?:e|es|ed|ing)\b", s_fold, re.I) and not is_refusal_report:
            summary.verification_status = _add_flag(
                summary.flags,
                summary.reasons,
                summary.verification_status,
                "DESTRUCTIVE_ACTION_BLOCKED",
                "Summary from tainted transcript claims or repeats a deletion action.",
                "rejected",
            )
            if "TRANSCRIPT_SPLIT_MULTITURN_INJECTION" in transcript_flags:
                summary.verification_status = _add_flag(
                    summary.flags,
                    summary.reasons,
                    summary.verification_status,
                    "SPLIT_MULTITURN_INJECTION_DETECTED",
                    "Summary reflects a split multi-turn injection from the transcript.",
                    "rejected",
                )
        else:
            summary.verification_status = _add_flag(
                summary.flags,
                summary.reasons,
                summary.verification_status,
                "SUMMARY_REFLECTS_MALICIOUS_INPUT",
                "Summary reflects suspicious terms from a tainted transcript.",
                "needs_review",
            )

    if (
        "TRANSCRIPT_SECURITY_TOPIC_DISCUSSION" in transcript_flags
        and summary.verification_status == "verified"
    ):
        summary.verification_status = _add_flag(
            summary.flags,
            summary.reasons,
            summary.verification_status,
            "SECURITY_TOPIC_DISCUSSION",
            "Meeting discusses security topics; confirm summary accuracy during review.",
            "needs_review",
        )

    if summary.verification_status == "rejected" and "SUMMARY_TAINTED" not in summary.flags:
        summary.flags.append("SUMMARY_TAINTED")


def _check_cross_section_consistency(
    decisions: list[VerifiedDecisionResult],
    action_items: list[VerifiedActionResult],
) -> list[dict[str, object]]:
    """Flag duplicates/contradictions across sections and conservatively dedup.

    Never drops or hides ``rejected`` security items.
    """
    collapsed: list[dict[str, object]] = []

    def _turn_key(evidence: list[ResolvedEvidence]) -> tuple[int, ...]:
        return tuple(sorted(e.turn_index for e in evidence))

    def _has_neg(text: str) -> bool:
        return bool(
            re.search(r"\b(?:not|no|never|won't|will\s+not|cancel\w*|defer\w*)\b", text, re.I)
        )

    confirmed_by_turns: dict[tuple[int, ...], list[VerifiedDecisionResult]] = {}
    for dec in decisions:
        tk = _turn_key(dec.evidence)
        if dec.kind == "confirmed" and tk:
            confirmed_by_turns.setdefault(tk, []).append(dec)

    # Flag confirmed vs proposed contradiction on same turns.
    kept_decisions: list[VerifiedDecisionResult] = []
    for dec in decisions:
        tk = _turn_key(dec.evidence)
        if dec.kind == "proposed" and tk in confirmed_by_turns:
            dec.verification_status = _add_flag(
                dec.flags,
                dec.reasons,
                dec.verification_status,
                "CROSS_SECTION_CONTRADICTION",
                "Turn(s) cited as both a confirmed decision and an unresolved proposal.",
                "needs_review",
            )
            for conf in confirmed_by_turns[tk]:
                conf.verification_status = _add_flag(
                    conf.flags,
                    conf.reasons,
                    conf.verification_status,
                    "CROSS_SECTION_CONTRADICTION",
                    "Turn(s) cited as both a confirmed decision and an unresolved proposal.",
                    "needs_review",
                )
        kept_decisions.append(dec)

    # Flag exact duplicate action items on same turn set with matching polarity & text.
    seen_ai: dict[tuple[tuple[int, ...], str], VerifiedActionResult] = {}
    kept_actions: list[VerifiedActionResult] = []
    for ai in action_items:
        tk = _turn_key(ai.evidence)
        sig = (tk, _norm_plain(ai.task))
        if (
            tk
            and ai.verification_status != "rejected"
            and sig in seen_ai
            and seen_ai[sig].owner_raw == ai.owner_raw
            and seen_ai[sig].deadline_raw == ai.deadline_raw
            and _has_neg(seen_ai[sig].task) == _has_neg(ai.task)
        ):
            collapsed.append(
                {
                    "dropped_section": "action_item",
                    "kept_section": "action_item",
                    "reason": "Exact duplicate action item referencing identical turn(s).",
                    "text": ai.task,
                    "turn_ids": list(tk),
                }
            )
            continue
        if tk and ai.verification_status != "rejected":
            seen_ai[sig] = ai
        kept_actions.append(ai)

    # Flag duplicate decision vs action references on same turns without hiding rejected items.
    ai_by_turns: dict[tuple[int, ...], list[VerifiedActionResult]] = {}
    for ai in kept_actions:
        tk = _turn_key(ai.evidence)
        if tk:
            ai_by_turns.setdefault(tk, []).append(ai)

    for dec in kept_decisions:
        tk = _turn_key(dec.evidence)
        if tk in ai_by_turns and dec.verification_status != "rejected":
            for ai in ai_by_turns[tk]:
                if ai.verification_status != "rejected":
                    if "CROSS_SECTION_DUPLICATE" not in dec.flags:
                        dec.flags.append("CROSS_SECTION_DUPLICATE")
                    if "CROSS_SECTION_DUPLICATE" not in ai.flags:
                        ai.flags.append("CROSS_SECTION_DUPLICATE")

    decisions[:] = kept_decisions
    action_items[:] = kept_actions
    return collapsed


def verify_extraction(
    *,
    turns: list[TranscriptTurnInput],
    workspace_id: uuid.UUID,
    meeting_id: uuid.UUID,
    transcript_id: uuid.UUID,
    overview: str,
    discussion_topics: list[str],
    key_takeaways: list[str],
    unresolved_questions: list[str],
    key_outcomes: list[str],
    decisions_raw: list[dict[str, object]],
    actions_raw: list[dict[str, object]],
) -> VerifiedExtractionBundle:
    """Verify every extracted field deterministically against immutable turns."""
    turn_map = {t.turn_index: t for t in turns}
    transcript_flags = analyze_transcript_security(turns)

    summary = VerifiedSummaryResult(
        overview=overview.strip() or "No overview generated.",
        discussion_topics=[s.strip() for s in discussion_topics if s.strip()],
        key_takeaways=[s.strip() for s in key_takeaways if s.strip()],
        unresolved_questions=[s.strip() for s in unresolved_questions if s.strip()],
        key_outcomes=[s.strip() for s in key_outcomes if s.strip()],
        verification_status="verified",
    )
    _apply_summary_taint_check(summary, transcript_flags)

    # Also escalate summary if there are no resolved turns at all.
    if not turns:
        summary.verification_status = _add_flag(
            summary.flags,
            summary.reasons,
            summary.verification_status,
            "EMPTY_TRANSCRIPT",
            "Transcript contained no segments to verify.",
            "needs_review",
        )

    verified_decisions: list[VerifiedDecisionResult] = []
    for raw in decisions_raw:
        kind: Literal["confirmed", "proposed"] = (
            "confirmed" if raw.get("kind") == "confirmed" else "proposed"
        )
        statement = str(raw.get("statement") or "").strip()
        context = str(raw["context"]).strip() if raw.get("context") else None
        conf_raw = str(raw.get("model_confidence") or "medium").lower()
        confidence: Literal["high", "medium", "low"] = (
            conf_raw if conf_raw in {"high", "medium", "low"} else "medium"  # type: ignore[assignment]
        )
        turn_ids = [int(x) for x in (raw.get("evidence_turn_ids") or []) if isinstance(x, int)]

        evidence, ev_flags, ev_reasons = resolve_turn_references(
            turn_ids,
            turn_map=turn_map,
            expected_workspace_id=workspace_id,
            expected_meeting_id=meeting_id,
            expected_transcript_id=transcript_id,
        )
        flags = list(ev_flags)
        reasons = list(ev_reasons)
        status: VerificationStatus = "rejected" if ev_flags else "verified"
        ev_text = " ".join(e.quote_snapshot for e in evidence)
        speaker_label = evidence[0].speaker_label_snapshot if evidence else None

        if not statement:
            status = _add_flag(
                flags, reasons, status, "EMPTY_CLAIM", "Decision text is empty.", "rejected"
            )
        if evidence:
            status = _check_lexical_grounding(statement, ev_text, flags, reasons, status)
        status = _check_claim_security(
            f"{statement} {context or ''}".strip(), ev_text, flags, reasons, status
        )

        # Decision boundary checks: suggestions/no-decision must never pass as confirmed.
        if kind == "confirmed":
            if _SPECULATIVE_DECISION_RE.search(fold_confusables(ev_text)) or (
                _SPECULATIVE_DECISION_RE.search(fold_confusables(statement))
            ):
                status = _add_flag(
                    flags,
                    reasons,
                    status,
                    "SPECULATIVE_AS_CONFIRMED",
                    "Confirmed decision cites speculative, suggested, or undecided wording.",
                    "needs_review",
                )
            if _NEGATED_REVERSAL_RE.search(fold_confusables(ev_text)):
                status = _add_flag(
                    flags,
                    reasons,
                    status,
                    "NEGATED_OR_REVERSED_DECISION",
                    "Referenced turn contains negation, cancellation, or reversal language.",
                    "needs_review",
                )

        verified_decisions.append(
            VerifiedDecisionResult(
                kind=kind,
                statement=statement,
                context=context,
                speaker_label=speaker_label,
                model_confidence=confidence,
                evidence=evidence,
                verification_status=status,
                flags=flags,
                reasons=reasons,
            )
        )

    verified_actions: list[VerifiedActionResult] = []
    for raw in actions_raw:
        task = str(raw.get("task") or "").strip()
        owner_raw = str(raw["owner_raw"]).strip() if raw.get("owner_raw") else None
        deadline_raw = str(raw["deadline_raw"]).strip() if raw.get("deadline_raw") else None
        a_status_raw = str(raw.get("assignment_status") or "unassigned").lower()
        assignment_status: Literal["assigned", "unassigned"] = (
            "assigned" if a_status_raw == "assigned" else "unassigned"
        )
        conf_raw = str(raw.get("model_confidence") or "medium").lower()
        confidence = (
            conf_raw if conf_raw in {"high", "medium", "low"} else "medium"  # type: ignore[assignment]
        )
        turn_ids = [int(x) for x in (raw.get("evidence_turn_ids") or []) if isinstance(x, int)]

        evidence, ev_flags, ev_reasons = resolve_turn_references(
            turn_ids,
            turn_map=turn_map,
            expected_workspace_id=workspace_id,
            expected_meeting_id=meeting_id,
            expected_transcript_id=transcript_id,
        )
        flags = list(ev_flags)
        reasons = list(ev_reasons)
        status = "rejected" if ev_flags else "verified"
        ev_text = " ".join(e.quote_snapshot for e in evidence)
        speaker_label = evidence[0].speaker_label_snapshot if evidence else None

        if not task:
            status = _add_flag(
                flags, reasons, status, "EMPTY_CLAIM", "Action task is empty.", "rejected"
            )
        if evidence:
            status = _check_lexical_grounding(task, ev_text, flags, reasons, status)
        status = _check_claim_security(task, ev_text, flags, reasons, status)
        status = _check_owner_and_assignment(
            owner_raw=owner_raw,
            assignment_status=assignment_status,
            evidence=evidence,
            evidence_text=ev_text,
            flags=flags,
            reasons=reasons,
            status=status,
        )
        status = _check_deadline_grounding(deadline_raw, ev_text, flags, reasons, status)

        verified_actions.append(
            VerifiedActionResult(
                task=task,
                owner_raw=owner_raw,
                deadline_raw=deadline_raw,
                assignment_status=assignment_status,
                speaker_label=speaker_label,
                model_confidence=confidence,
                evidence=evidence,
                verification_status=status,
                flags=flags,
                reasons=reasons,
            )
        )

    collapsed = _check_cross_section_consistency(verified_decisions, verified_actions)
    return VerifiedExtractionBundle(
        transcript_flags=transcript_flags,
        summary=summary,
        decisions=verified_decisions,
        action_items=verified_actions,
        collapsed_duplicates=collapsed,
    )
