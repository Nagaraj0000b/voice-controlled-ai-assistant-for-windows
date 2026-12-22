"""Voice-first approval classifier backed by `gemini-3.5-flash-lite` + deterministic safety guard.

Design & Security:
- Accepts short live-mic utterances (16 kHz mono WAV or raw 16-bit LE PCM) captured directly
  from the frontend `LiveAudioEngine` while gating mic audio away from Gemini Live so the
  in-flight tool call is NEVER cancelled by `toolCallCancellation`.
- Strictly pinned to `gemini-3.5-flash-lite` (`api_version="v1"`, `ThinkingLevel.MINIMAL`,
  `temperature=0.0`, single attempt, bounded timeout) with sanitized `response_schema`.
- Deterministic Fail-Closed Guard (`validate_voice_approval_verdict`):
  - Any negation or hesitation token (`don't`, `do not`, `not`, `never`, `wait`, `maybe`,
    `hold on`, `later`, `no`, `cancel`, `deny`, `stop`) or `negated=True` STRICTLY forbids
    returning `"approve"`, regardless of what the model outputs.
  - Approving requires `decision == "approve"`, `negated == False`, `confidence >= 0.65`,
    and clear affirmative intent (or `confidence >= 0.85` for non-Latin multilingual speech
    with zero negation tokens).
  - Unclear/ambiguous/hesitant audio returns `"unclear"` so the frontend keeps listening
    in a continuous retry loop until resolved or timeout.
"""

from __future__ import annotations

import base64
import io
import json
import re
import struct
import time
import wave
from typing import Literal

from google import genai
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .gemini_schema import to_gemini_response_schema
from .outcomes import scrub_sensitive_text

VOICE_APPROVAL_MODEL = "gemini-3.5-flash-lite"

VoiceApprovalDecision = Literal["approve", "deny", "unclear"]

_MAX_AUDIO_BASE64_LEN = 600_000
_MIN_AUDIO_BASE64_LEN = 16
_MAX_AUDIO_BYTES = 450_000

_NEGATION_OR_HESITATION_RE = re.compile(
    r"\b(?:don['’]?t|do\s+not|not|never|never\s+mind|wait|hold\s+on|maybe|later|stop|stop\s+it|"
    r"cancel|deny|denied|block|skip|no|nope|nah|nay|no\s+thanks|no\s+way|reject|abort|refuse|"
    r"decline|pause|forget\s+it|leave\s+it|nahi|mat|ruk|ruko|non|nein)\b",
    re.IGNORECASE,
)

_EXPLICIT_DENY_RE = re.compile(
    r"\b(?:no|nope|nah|nay|no\s+thanks|no\s+way|deny|denied|cancel|stop|stop\s+it|block|skip|"
    r"don['’]?t|do\s+not|don['’]?t\s+do\s+(?:it|that)|reject|abort|refuse|decline|"
    r"never\s+mind|forget\s+it|leave\s+it|nahi|mat\s+karo)\b",
    re.IGNORECASE,
)

_AFFIRMATIVE_RE = re.compile(
    r"\b(?:approve|approved|allow|allowed|yes|yeah|yep|yup|ya|okay|ok|okey|okie|sure|fine|"
    r"alright|all\s+right|sounds\s+good|looks\s+good|cool|great|good|of\s+course|absolutely|"
    r"definitely|agreed|please|yes\s+please|please\s+do|go\s+ahead|go\s+for\s+it|go|proceed|"
    r"confirm|confirmed|continue|resume|grant|accept|permit|do\s+it|do\s+that|run\s+it|"
    r"make\s+it\s+so|let['’]?s\s+go|okay\s+go\s+ahead|ok\s+go\s+ahead|ok\s+approve|"
    r"okay\s+approve|haan|ha|ji|theek\s+hai|kar\s+do|oui|si|ja)\b",
    re.IGNORECASE,
)

_NON_LATIN_RE = re.compile(r"[^\x00-\x7F]")

_SYSTEM_INSTRUCTION = (
    "You classify a user's brief spoken answer to a Windows desktop confirmation prompt.\n"
    "Output strict JSON with keys: transcript, decision, confidence, negated.\n"
    "Rules:\n"
    "- `transcript`: concise verbatim transcription of what the user actually said (empty if silence/noise).\n"
    "- `decision`: 'approve' for clear positive permission including natural replies "
    "(e.g. 'approve', 'okay', 'ok', 'yes', 'yeah', 'sure', 'fine', 'alright', 'sounds good', "
    "'go ahead', 'allow', 'do it', 'proceed', 'confirm', 'run it'). "
    "'deny' for clear refusal/cancel including natural replies "
    "(e.g. 'no', 'deny', 'nope', 'nah', 'cancel', 'stop', \"don't\", 'never mind', 'forget it', 'skip', 'abort'). "
    "'unclear' for silence, background noise, coughs, filler, hesitation ('wait', 'hmm', 'maybe', 'hold on'), "
    "questions, or unrelated speech.\n"
    "- `negated`: true if the utterance contains any negation or refusal ('no', 'not', \"don't\", 'never', 'wait').\n"
    "- `confidence`: float 0.0 to 1.0 reflecting how unmistakably clear the decision is.\n"
    "- If there is any doubt at all, choose 'unclear' with low confidence."
)


class VoiceApprovalClassifyRequest(BaseModel):
    """Zero-trust payload for classifying a spoken confirmation utterance."""

    model_config = ConfigDict(extra="forbid")

    audio_base64: str = Field(min_length=_MIN_AUDIO_BASE64_LEN, max_length=_MAX_AUDIO_BASE64_LEN)
    mime_type: Literal["audio/wav", "audio/pcm;rate=16000"] = "audio/wav"
    action_summary: str = Field(default="", max_length=300)
    language_hint: str | None = Field(default=None, max_length=32)


class VoiceApprovalModelOutput(BaseModel):
    """Structured response produced by `gemini-3.5-flash-lite`."""

    model_config = ConfigDict(extra="ignore")

    transcript: str = Field(default="", max_length=240)
    decision: VoiceApprovalDecision = "unclear"
    confidence: float = Field(default=0.0)
    negated: bool = False

    @field_validator("transcript", mode="before")
    @classmethod
    def _cap_transcript(cls, v: object) -> str:
        return str(v or "").strip()[:240]

    @field_validator("confidence", mode="before")
    @classmethod
    def _clamp_confidence(cls, v: object) -> float:
        try:
            num = float(v)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.0
        if num != num:  # NaN guard
            return 0.0
        return max(0.0, min(1.0, num))


class VoiceApprovalClassifyResponse(BaseModel):
    """Sanitized verdict returned to the floating Pill UI."""

    decision: VoiceApprovalDecision
    transcript: str
    confidence: float
    reason: str
    latency_ms: float


def pcm16_to_wav_bytes(pcm_bytes: bytes, *, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """Wrap raw 16-bit signed little-endian PCM bytes in a standard 44-byte RIFF/WAVE header.

    Parameters
    ----------
    pcm_bytes:
        Raw 16-bit signed LE PCM audio sample bytes.
    sample_rate:
        Audio sample rate in Hz (default 16000).
    channels:
        Channel count (default 1 = mono).

    Returns
    -------
    bytes
        Complete WAV container bytes suitable for Gemini `audio/wav` inline input.
    """
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def normalize_pcm16_wav_bytes(wav_bytes: bytes) -> bytes:
    """Gently normalize quiet mono 16-bit PCM WAV speech up to roughly -6 dBFS.

    Why:
        Laptop and headset microphones often deliver conversational speech at
        0.02-0.12 peak amplitude, which can reduce ASR accuracy on short
        one-word replies like "Yes" or "No". Pure silence/room noise
        (`peak < 0.015`) is left untouched to avoid amplifying hiss into fake words.

    Parameters
    ----------
    wav_bytes:
        Input WAV container bytes.

    Returns
    -------
    bytes
        Gain-normalized WAV bytes when input is quiet mono PCM16, otherwise
        the original `wav_bytes` unchanged.
    """
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
                return wav_bytes
            framerate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
    except Exception:
        return wav_bytes

    if not frames or len(frames) % 2 != 0:
        return wav_bytes

    sample_count = len(frames) // 2
    samples = struct.unpack(f"<{sample_count}h", frames)
    peak = max(abs(s) for s in samples) / 32768.0
    if peak < 0.015 or peak >= 0.35:
        return wav_bytes

    gain = min(8.0, 0.5 / peak)
    scaled = [max(-32768, min(32767, int(round(s * gain)))) for s in samples]
    return pcm16_to_wav_bytes(
        struct.pack(f"<{sample_count}h", *scaled),
        sample_rate=framerate,
        channels=1,
    )


def _strip_json_fences(raw: str) -> str:
    """Strip optional leading/trailing markdown code fences around JSON output.

    Parameters
    ----------
    raw:
        Raw text payload returned by the Gemini model.

    Returns
    -------
    str
        Trimmed text with surrounding triple-backtick fences removed if present.
    """
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def validate_voice_approval_verdict(
    output: VoiceApprovalModelOutput,
) -> tuple[VoiceApprovalDecision, str]:
    """Deterministically enforce fail-closed approval rules on a model verdict.

    Strategy
    --------
    - Negation and hesitation ALWAYS dominate: if `output.negated` is True or the transcript
      contains any negation/hesitation token, `"approve"` is strictly forbidden.
    - Explicit refusals/cancellations resolve to `"deny"` when confidence >= 0.50.
    - Approvals require `output.decision == "approve"`, `not output.negated`,
      `output.confidence >= 0.65`, and a non-empty transcript matching affirmative intent
      (or `output.confidence >= 0.85` for non-Latin multilingual replies with zero negations).
    - Everything else returns `"unclear"` so the listener keeps retrying safely.

    Parameters
    ----------
    output:
        Validated structured output from the Gemini classifier.

    Returns
    -------
    tuple[VoiceApprovalDecision, str]
        `(final_decision, reason_code)`.
    """
    transcript = (output.transcript or "").strip()
    conf = float(output.confidence)
    has_neg_or_hes = bool(output.negated) or bool(_NEGATION_OR_HESITATION_RE.search(transcript))

    if has_neg_or_hes:
        if transcript and _EXPLICIT_DENY_RE.search(transcript) and conf >= 0.50:
            return "deny", "explicit_deny"
        if output.decision == "deny" and conf >= 0.55:
            return "deny", "explicit_deny"
        return "unclear", "negated_or_hesitant"

    if output.decision == "deny":
        if conf >= 0.55:
            return "deny", "explicit_deny"
        return "unclear", "low_confidence_or_ambiguous"

    if output.decision == "approve":
        if not transcript:
            return "unclear", "empty_transcript"
        if conf < 0.65:
            return "unclear", "low_confidence_or_ambiguous"
        if _AFFIRMATIVE_RE.search(transcript):
            return "approve", "explicit_approve"
        if _NON_LATIN_RE.search(transcript) and conf >= 0.85:
            return "approve", "multilingual_approve"
        return "unclear", "ambiguous_affirmative"

    return "unclear", "low_confidence_or_ambiguous"


def classify_voice_approval(
    req: VoiceApprovalClassifyRequest,
    *,
    api_key: str,
    model: str = VOICE_APPROVAL_MODEL,
    timeout_ms: int = 10000,
    client: genai.Client | None = None,
) -> VoiceApprovalClassifyResponse:
    """Classify a single spoken approval utterance using `gemini-3.5-flash-lite`.

    Parameters
    ----------
    req:
        Validated request carrying Base64 WAV or 16 kHz PCM audio and optional action context.
    api_key:
        Gemini API key resolved in backend memory.
    model:
        Pinned model name (defaults to `gemini-3.5-flash-lite`).
    timeout_ms:
        HTTP request timeout in milliseconds.
    client:
        Optional injected `genai.Client` for offline unit tests.

    Returns
    -------
    VoiceApprovalClassifyResponse
        Fail-closed decision (`approve` | `deny` | `unclear`), scrubbed transcript, and latency.

    Raises
    ------
    ValueError
        If audio Base64 is invalid, empty, or exceeds size bounds.
    """
    t0 = time.perf_counter()
    try:
        raw_audio = base64.b64decode(req.audio_base64, validate=True)
    except Exception as exc:
        raise ValueError("Invalid Base64 audio payload.") from exc

    if not raw_audio or len(raw_audio) > _MAX_AUDIO_BYTES:
        raise ValueError("Audio payload must be between 1 and 450,000 bytes.")

    wav_bytes = normalize_pcm16_wav_bytes(
        raw_audio if req.mime_type == "audio/wav" else pcm16_to_wav_bytes(raw_audio, sample_rate=16000)
    )

    owns_client = client is None
    active = client or genai.Client(
        api_key=api_key.strip(),
        http_options=types.HttpOptions(
            api_version="v1",
            timeout=timeout_ms,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    try:
        summary = scrub_sensitive_text(req.action_summary, max_len=240)
        lang_note = f" Preferred language hint: {req.language_hint}." if req.language_hint else ""
        prompt = (
            f"Pending action awaiting confirmation: {summary or 'Windows action'}.{lang_note}\n"
            "Classify the attached user audio strictly as approve, deny, or unclear."
        )
        response_schema = to_gemini_response_schema(VoiceApprovalModelOutput)
        response_schema["required"] = ["transcript", "decision", "confidence", "negated"]
        cfg = types.GenerateContentConfig(
            system_instruction=_SYSTEM_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=response_schema,
            thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL),
            temperature=0.0,
        )
        reply = active.models.generate_content(
            model=model,
            contents=[
                types.Content(
                    role="user",
                    parts=[
                        types.Part.from_text(text=prompt),
                        types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                    ],
                )
            ],
            config=cfg,
        )
        raw_text = getattr(reply, "text", None) or ""
        if not raw_text and getattr(reply, "candidates", None):
            c_parts = getattr(reply.candidates[0].content, "parts", None) or []
            raw_text = "".join(
                p.text for p in c_parts if getattr(p, "text", None) and not getattr(p, "thought", False)
            )
        fenced_clean = _strip_json_fences(raw_text)
        if not fenced_clean:
            return VoiceApprovalClassifyResponse(
                decision="unclear",
                transcript="",
                confidence=0.0,
                reason="malformed_model_output",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        try:
            parsed = VoiceApprovalModelOutput.model_validate(json.loads(fenced_clean))
        except (ValueError, json.JSONDecodeError):
            return VoiceApprovalClassifyResponse(
                decision="unclear",
                transcript="",
                confidence=0.0,
                reason="malformed_model_output",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        decision, reason = validate_voice_approval_verdict(parsed)
        safe_transcript = scrub_sensitive_text(parsed.transcript, max_len=200)
        return VoiceApprovalClassifyResponse(
            decision=decision,
            transcript=safe_transcript,
            confidence=round(parsed.confidence, 3),
            reason=reason,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
    finally:
        if owns_client:
            try:
                active.close()
            except Exception:
                pass
