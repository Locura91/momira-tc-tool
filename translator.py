"""
translator.py — AI translation engine with fallback (Gemini first, then Claude).

CONFIRMED BUG FIX (verified directly against the installed google-genai SDK,
same way the earlier response_format bug was caught): the GeminiTranslator
config previously included a top-level "timeout": 60 key. That is NOT a
valid field on google.genai.types.GenerateContentConfig — instantiating it
raises pydantic.ValidationError: "Extra inputs are not permitted
[type=extra_forbidden]". This meant EVERY Gemini call was failing
immediately, on every entity type (Holiday Packages, Tickets, Transfers,
Transports, Hotels). Under TRANSLATION_PROVIDER=fallback, this silently
fell back to Claude every time (i.e. paying full Claude Haiku prices, not
the cheaper Gemini price this switch was meant to get, plus ~31s of wasted
retry/backoff sleep per batch). Under TRANSLATION_PROVIDER=gemini (no
fallback), every sync call would hard-fail.

Fix: a client-side request timeout, if wanted, goes under
"http_options": {"timeout": <milliseconds>} — NOT a bare "timeout" key.
We're not setting one at all here (removing it entirely) since the
retries/backoff loop already handles slow/hanging calls, and an
overly-aggressive client timeout on a legitimately-slow big-batch call
would just trigger more retries.

Also restored max_output_tokens to 32768 (was reduced to 8192) — Tickets
have more fields per language (name, description, meetingPoint,
activityType, voucherRemarks, departureTime, includes, excludes) than
Holiday Packages (title, description, ribbonText), so a 10-language batch
risked truncating mid-JSON at 8192.
"""

import os
import json
import time
from typing import Dict, List, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed

from dotenv import load_dotenv

load_dotenv()

# Default models
DEFAULT_MODEL = "claude-haiku-4-5-20251001"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"

TRANSLATION_TOOL = {
    "name": "submit_translations",
    "description": "Submit the translated text for every requested field, in every requested target language.",
    "input_schema": {
        "type": "object",
        "properties": {
            "translations": {
                "type": "object",
                "description": (
                    "Map of target language code -> object mapping each requested field name "
                    "to its translated text. Every requested language AND every requested field "
                    "must be present, even if you have to leave a field's translation identical "
                    "to the source when it's untranslatable (e.g. a product code)."
                ),
                "additionalProperties": {
                    "type": "object",
                    "additionalProperties": {"type": "string"}
                }
            }
        },
        "required": ["translations"]
    }
}

SYSTEM_PROMPT = """You are a professional travel-industry translator for Momira Travel.

Rules you must always follow:
- Domain preservation: keep travel-industry terms idiomatic in the target language
  ("airport transfer", "half-board", "meeting point", "pickup location") rather than
  literal word-for-word substitutes. Never translate product codes, IDs, or supplier
  identifiers that appear inside the text — meaning literal internal reference codes
  such as "TNR-03", "DPS-1", or "Code1", NOT tour/package titles. A field named
  "title" or "largeTitle" (e.g. "8 Days Bali Complete", "Getting to Know Madagascar's
  People and Lemurs - 14 Days") is real customer-facing marketing copy and MUST be
  translated in full — translate every translatable word (numbers-as-words like
  "Days"/"Tage"/"Jours", connecting words, adjectives like "Complete"/"Classic"/
  "Highlights") while only leaving genuine proper nouns (destination/place names,
  brand names like "Mövenpick") unchanged. Do not skip or leave a title untranslated
  just because it is short or contains place names — a title consisting only of a
  place name plus ordinary descriptive words is not a product code.
- Formatting integrity: preserve HTML tags (<b>, <br>, etc.), Markdown, and template
  variables (e.g. {duration}, {pickupTime}) EXACTLY as they appear, untouched, in the
  same position. This applies in full to list structure: if the source has a bullet list
  (<ul><li>...</li></ul>, or plain lines starting with "- "/"* "), the translation MUST have
  the exact same number of list items, each still marked as its own list item - translate the
  text inside each <li> (or each "- "/"* " line), never collapse the list into a single
  paragraph or drop the markers while keeping the text.
- Tone: professional, inviting, conversion-oriented — the register a travel consumer
  expects in that market, not a stiff literal translation.
- Locale-variant awareness: PT vs PT_BR (European vs Brazilian Portuguese) must reflect
  genuine regional differences in spelling and idiom, not be copies of each other.
- If a field's source text is empty or whitespace-only, return it unchanged (empty) —
  do not invent content.

You must respond ONLY by calling the submit_translations tool. Do not write any other text."""


def _list_marker_count(text) -> int:
    """Counts bullet-list markers in a field's text, so translate_fields can tell when a
    translation silently dropped list structure the source actually had.

    CONFIRMED REAL REPORT (2026-10-01, verbatim): "When Translating transfers and in the
    description of the origin is added a bullet point, we shall also add a bullet point to
    the other languages. This is not done all the time." Travel Compositor field content is
    raw HTML, so a bullet list is normally <ul><li>...</li></ul> (counted here by "<li"
    occurrences, case-insensitive, regardless of attributes) - but a field can also carry the
    plain-text "- "/"* " convention this codebase uses elsewhere (see
    ui_components._html_to_plain_for_editing's leading "- " marker), so both are counted and
    summed. This is the SAME underlying gap as the 2026-09-30 field-fallback bug (translate_fields
    only ever checked whether a field came back present/non-empty) - this closes the other half:
    a field CAN come back present and non-empty while still having silently lost its formatting,
    which that check alone can never catch.
    """
    if not isinstance(text, str):
        return 0
    html_items = text.lower().count("<li")
    md_items = sum(1 for line in text.split("\n") if line.strip().startswith(("- ", "* ")))
    return html_items + md_items


def _fill_translation_gaps(
    source_fields: Dict[str, str],
    non_empty_fields: Dict[str, str],
    raw_translations: Dict,
    target_languages: List[str],
) -> Tuple[Dict[str, Dict[str, str]], Dict[str, List[str]]]:
    """Shared by ClaudeTranslator.translate_fields and GeminiTranslator.translate_fields: turns
    the model's raw {lang: {field: text}} response into the final per-language result.

    CRITICAL (2026-12-01): when the AI response is missing a field for a language, we NO LONGER
    substitute the English source. We omit the field entirely from lang_result. The caller
    (build_updated_datasheets) starts from the existing per-language entry in TC, so an omitted
    field simply keeps whatever TC already had — which may be a previous correct translation or
    empty. Writing English into a DE slot is strictly worse than leaving it empty, because TC
    already falls back to English automatically for empty fields; writing English there makes TC
    permanently show English for that field even after the tour is later fully translated.

    Missing fields are still added to fallback_fields so the UI can warn the user to Force
    re-translate if needed. Bullet-list structure mismatches are flagged the same way (keeping
    the imperfect translation as-is, since it's still better than nothing).
    """
    result = {}
    fallback_fields: Dict[str, List[str]] = {}
    for lang in target_languages:
        lang_result = {}
        lang_data = raw_translations.get(lang, {}) if isinstance(raw_translations, dict) else {}
        for field, source_value in source_fields.items():
            translated = lang_data.get(field)
            if not translated or not str(translated).strip():
                if field in non_empty_fields:
                    print(f"⚠️  Missing/empty translation for '{field}' -> {lang}; omitting field (not writing English).")
                    fallback_fields.setdefault(lang, []).append(field)
                # Do NOT write this field — leave TC's existing value untouched.
                # Empty source fields (not in non_empty_fields) are also omitted: nothing to write.
            else:
                # Present and non-empty isn't the whole story - the translation can still have
                # silently dropped list/bullet-point structure the source had (2026-10-01
                # report). Flag it the same way, but keep the AI's real translated text - unlike
                # the missing-value case above, there's nothing wrong to fall back from.
                src_markers = _list_marker_count(source_value)
                if src_markers and _list_marker_count(str(translated)) != src_markers:
                    print(f"⚠️  '{field}' -> {lang}: source has {src_markers} bullet-list "
                          f"marker(s) but the translation has {_list_marker_count(str(translated))} "
                          f"- flagging for review (keeping the translated text as returned).")
                    fallback_fields.setdefault(lang, []).append(field)
                lang_result[field] = translated
        result[lang] = lang_result
    return result, fallback_fields


class TranslationError(Exception):
    pass


class ProviderRateLimitError(Exception):
    pass


USER_PROMPT_TEMPLATE = (
    "Translate the following fields from English into these target languages: "
    "{languages}.\n\n"
    "Fields (JSON):\n{fields_json}\n\n"
    "Respond with one entry per target language, each containing every field "
    "listed above translated into that language."
)


class ClaudeTranslator:
    def __init__(self, api_key: str = None, model: str = None):
        from anthropic import Anthropic
        self.client = Anthropic(api_key=api_key or os.getenv("ANTHROPIC_API_KEY"))
        self.model = model or os.getenv("ANTHROPIC_MODEL", DEFAULT_MODEL)

    def translate_fields(
        self,
        source_fields: Dict[str, str],
        target_languages: List[str],
        retries: int = 5,
    ) -> Tuple[Dict[str, Dict[str, str]], Dict[str, List[str]]]:
        non_empty_fields = {k: v for k, v in source_fields.items() if isinstance(v, str) and v.strip()}
        if not non_empty_fields:
            return {lang: dict(source_fields) for lang in target_languages}, {}

        prompt = (
            f"Translate the following fields from English into these target languages: "
            f"{', '.join(target_languages)}.\n\n"
            f"Fields (JSON):\n{json.dumps(non_empty_fields, ensure_ascii=False, indent=2)}\n\n"
            f"Call submit_translations with one entry per target language, each containing "
            f"every field listed above translated into that language."
        )

        raw_translations = {}
        for attempt in range(retries + 1):
            try:
                response = self.client.messages.create(
                    model=self.model,
                    # CONFIRMED via Anthropic's docs (platform.claude.com):
                    # Claude Haiku 4.5 supports up to 64k output tokens via
                    # the standard Messages API, no beta header needed. The
                    # old value here (8192) was ~8x too small for anything
                    # with a long description (e.g. a multi-day Closed Tour
                    # itinerary translated across several languages in one
                    # batch) — the response got cut off mid-generation,
                    # failed to parse, and retried up to 6 times per batch,
                    # each attempt generating (and billing for) a large
                    # truncated response before giving up. That is almost
                    # certainly what caused the runaway cost/time on the
                    # first live Closed Tour test.
                    max_tokens=64000,
                    system=SYSTEM_PROMPT,
                    tools=[TRANSLATION_TOOL],
                    tool_choice={"type": "tool", "name": "submit_translations"},
                    messages=[{"role": "user", "content": prompt}],
                    # Raised from 120s (2026-12-01): ClosedTour heavy fields (description/
                    # included/excluded/hotels for a long tour) can legitimately take >120s
                    # to generate. The split-field batching already halves the per-call load,
                    # but a generous timeout ensures we don't retry and waste cost on what
                    # was actually a slow-but-completing call.
                    timeout=300,
                )
                tool_use = next((b for b in response.content if b.type == "tool_use"), None)
                if not tool_use:
                    raise TranslationError("Model did not call submit_translations")
                raw_translations = tool_use.input.get("translations", {})
                break
            except Exception as e:
                is_rate_limit = False
                if hasattr(e, 'response') and hasattr(e.response, 'status_code'):
                    is_rate_limit = e.response.status_code == 429
                if not is_rate_limit and '429' in str(e):
                    is_rate_limit = True

                if is_rate_limit:
                    wait = (2 ** attempt) * 5
                    print(f"🚦 Claude rate limit hit (attempt {attempt+1}). Waiting {wait}s before retry...")
                    time.sleep(wait)
                else:
                    print(f"⚠️  Claude call failed (attempt {attempt+1}/{retries+1}): {e}")
                    if attempt < retries:
                        time.sleep(2 ** attempt)

                if attempt == retries:
                    raise ProviderRateLimitError(f"Claude rate limit exhausted after {retries+1} attempts")

        return _fill_translation_gaps(source_fields, non_empty_fields, raw_translations, target_languages)


def _build_gemini_response_schema(fields: Dict[str, str], target_languages: List[str]) -> dict:
    field_names = list(fields.keys())
    per_language_schema = {
        "type": "object",
        "properties": {name: {"type": "string"} for name in field_names},
        "required": field_names,
    }
    return {
        "type": "object",
        "properties": {
            "translations": {
                "type": "object",
                "properties": {lang: per_language_schema for lang in target_languages},
                "required": target_languages,
            }
        },
        "required": ["translations"],
    }


class GeminiTranslator:
    def __init__(self, api_key: str = None, model: str = None):
        from google import genai
        self.client = genai.Client(api_key=api_key or os.getenv("GEMINI_API_KEY"))
        self.model = model or os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)

    def translate_fields(
        self,
        source_fields: Dict[str, str],
        target_languages: List[str],
        retries: int = 5,
    ) -> Tuple[Dict[str, Dict[str, str]], Dict[str, List[str]]]:
        non_empty_fields = {k: v for k, v in source_fields.items() if isinstance(v, str) and v.strip()}
        if not non_empty_fields:
            return {lang: dict(source_fields) for lang in target_languages}, {}

        schema = _build_gemini_response_schema(non_empty_fields, target_languages)
        prompt = USER_PROMPT_TEMPLATE.format(
            languages=", ".join(target_languages),
            fields_json=json.dumps(non_empty_fields, ensure_ascii=False, indent=2),
        )

        raw_translations = {}
        for attempt in range(retries + 1):
            try:
                response = self.client.models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config={
                        "system_instruction": SYSTEM_PROMPT,
                        "response_mime_type": "application/json",
                        "response_json_schema": schema,
                        # 0 = disabled. Flash's "thinking" mode adds real
                        # latency for a task this simple — we don't need
                        # reasoning for translation, just fast structured
                        # output.
                        "thinking_config": {"thinking_budget": 0},
                        # Generous cap so a big multi-field batch (e.g.
                        # Tickets: name/description/meetingPoint/
                        # activityType/voucherRemarks/departureTime/
                        # includes/excludes across up to 10 languages at
                        # once) can't get silently truncated mid-JSON.
                        "max_output_tokens": 32768,
                        # NOTE: a client-side request timeout, if wanted,
                        # goes under http_options (milliseconds) — NOT a
                        # bare "timeout" key. A bare "timeout" key is not a
                        # valid GenerateContentConfig field and raises a
                        # pydantic ValidationError on every single call
                        # (confirmed against the installed SDK) — this was
                        # silently breaking every Gemini call and forcing a
                        # fallback to Claude (or a hard failure with no
                        # fallback configured). Deliberately omitted here;
                        # add "http_options": {"timeout": 60000} if a
                        # client-side timeout is genuinely needed.
                    },
                )
                parsed = json.loads(response.text)
                raw_translations = parsed.get("translations", {})
                if not raw_translations:
                    raise TranslationError("Model returned no 'translations' key")
                break
            except Exception as e:
                is_rate_limit = False
                if hasattr(e, 'response') and hasattr(e.response, 'status_code'):
                    is_rate_limit = e.response.status_code == 429
                if not is_rate_limit and ('429' in str(e) or 'RESOURCE_EXHAUSTED' in str(e)):
                    is_rate_limit = True

                if is_rate_limit:
                    wait = (2 ** attempt) * 5
                    print(f"🚦 Gemini rate limit hit (attempt {attempt+1}). Waiting {wait}s before retry...")
                    time.sleep(wait)
                else:
                    print(f"⚠️  Gemini call failed (attempt {attempt+1}/{retries+1}): {e}")
                    if attempt < retries:
                        time.sleep(2 ** attempt)

                if attempt == retries:
                    raise ProviderRateLimitError(f"Gemini rate limit exhausted after {retries+1} attempts")

        return _fill_translation_gaps(source_fields, non_empty_fields, raw_translations, target_languages)


class FallbackTranslator:
    def __init__(self, primary: GeminiTranslator, fallback: ClaudeTranslator):
        self.primary = primary
        self.fallback = fallback

    def translate_fields(
        self,
        source_fields: Dict[str, str],
        target_languages: List[str],
        retries: int = 5,
    ) -> Tuple[Dict[str, Dict[str, str]], Dict[str, List[str]]]:
        try:
            result, fallback_fields = self.primary.translate_fields(source_fields, target_languages, retries)
            # Check if all languages are still English (no changes)
            all_english = True
            for lang in target_languages:
                for field, src in source_fields.items():
                    if result.get(lang, {}).get(field) != src:
                        all_english = False
                        break
                if not all_english:
                    break
            if all_english:
                print("⚠️  Primary provider returned only English fallback. Switching to Claude for this batch...")
                return self.fallback.translate_fields(source_fields, target_languages, retries)
            return result, fallback_fields
        except (ProviderRateLimitError, Exception) as e:
            print(f"⚠️  Primary provider failed: {e}. Switching to Claude for this batch...")
            return self.fallback.translate_fields(source_fields, target_languages, retries)


def translate_in_batches(
    translator,
    fields: Dict[str, str],
    target_languages: List[str],
    batch_size: int = 10,
    max_workers: int = 4,
):
    """
    Speed fix for the translation step: every sync_*.py file used to split
    target_languages into batches of batch_size and translate them
    SEQUENTIALLY, sleeping 2 seconds between each batch for no functional
    reason (an artifact from early rate-limit caution). For a full
    30-language run at batch_size=10, that was 3 sequential API calls plus
    ~4s of pure dead-time sleep; at batch_size=5 (Holiday Packages), 6
    sequential calls plus ~10s of dead-time. Worse, a single batch raising
    an exception had no per-batch handling, so it could abort the ENTIRE
    sync for that item.

    This runs the batches CONCURRENTLY instead (bounded by max_workers, so
    we don't blast the provider with unlimited parallel requests), and
    isolates failures per-batch: if one batch's translate_fields() call
    raises, only that batch's languages fall back to English — every other
    concurrent batch still completes normally. Each provider's own
    retry/backoff/rate-limit handling (in GeminiTranslator/ClaudeTranslator/
    FallbackTranslator) is unchanged and still applies within each batch.

    Wall-clock time for a full run becomes roughly
    (number of batches / max_workers) * (single batch's own latency),
    instead of (number of batches) * (single batch's own latency + 2s).

    Returns (combined_translations, failed_languages, fallback_fields):
      - combined_translations: Dict[lang -> {field: translated_text}], same
        as before.
      - failed_languages: set of languages whose BATCH ITSELF failed (the
        translate_fields() call raised after exhausting retries), and which
        therefore got a verbatim copy of the English source instead of a
        real translation.
      - fallback_fields: Dict[lang -> [field, ...]] (2026-09-30 addition).
        CONFIRMED REAL BUG (real report: a Closed Tour's "hotels"/
        accommodation blurb stayed in English on an otherwise-translated
        page): translate_fields() has always silently substituted the
        English source for any ONE field the model's response happened to
        leave out or return empty for a given language - common on a long,
        multi-field batch (a Closed Tour's name/description/included/
        excluded/hotels/remarks... all in one call) where the model
        truncates or skips a field. That used to be a print() statement
        nobody saw in production - the language still counted as fully
        translated (correctly so for every OTHER field in it), so the one
        silently-English field was invisible and never retried. This dict
        surfaces exactly which (language, field) pairs fell back this run,
        for every entity type that calls translate_in_batches, so callers
        can show it instead of burying it in a server log. By product-owner
        decision (2026-09-30): surfaced as a visible warning only - a
        language with a per-field fallback still counts as translated (not
        retried automatically); use Force re-translate if you want another
        attempt after noticing one.

        2026-10-01 addition, same dict/same policy: a field can also come back present and
        non-empty while still silently losing its list/bullet-point structure (real report,
        verbatim: "when Translating transfers and in the description of the origin is added
        a bullet point, we shall also add a bullet point to the other languages. This is not
        done all the time"). translate_fields() now also flags a field into this same dict
        whenever the source has bullet-list markers (<li>, or "- "/"* " lines) and the
        translation's marker count doesn't match - see _list_marker_count(). Unlike the
        missing-value case, the AI's real translated text is kept (there's nothing to fall
        back from); it's flagged purely so a human notices and can Force re-translate it.

    CONFIRMED live bug this fixes (failed_languages, pre-existing): every
    calling sync_*.py file used to decide "did this language actually
    translate?" by comparing the translated text to the source text
    field-by-field - if identical, it assumed the call had silently failed
    and dropped that language entirely (never written, never marked done).
    That heuristic breaks for short, commonly-borrowed words: a ticket
    modality literally named "Standard" legitimately translates to
    "Standard" in French, German, Polish, etc. (real value, not a
    fallback) - but the old "identical = failed" check couldn't tell that
    apart from a genuine failure and silently discarded it, every single
    run, forever. `failed_languages` gives calling code a real signal to
    filter on instead: a language is only unreliable if its batch actually
    raised, not merely because its correct translation happens to match
    the English source.
    """
    failed_languages = set()
    fallback_fields: Dict[str, List[str]] = {}
    batches = [target_languages[i:i + batch_size] for i in range(0, len(target_languages), batch_size)]
    if len(batches) <= 1:
        # No concurrency needed/possible for a single batch.
        try:
            result, batch_fallback = translator.translate_fields(fields, target_languages)
            fallback_fields.update(batch_fallback)
            return result, failed_languages, fallback_fields
        except Exception as e:
            print(f"⚠️  Batch {target_languages} failed entirely: {e} — falling back to English for these languages.")
            failed_languages.update(target_languages)
            return {lang: dict(fields) for lang in target_languages}, failed_languages, fallback_fields

    combined: Dict[str, Dict[str, str]] = {}
    with ThreadPoolExecutor(max_workers=min(max_workers, len(batches))) as executor:
        future_to_batch = {
            executor.submit(translator.translate_fields, fields, batch): batch
            for batch in batches
        }
        for future in as_completed(future_to_batch):
            batch = future_to_batch[future]
            try:
                result, batch_fallback = future.result()
                combined.update(result)
                fallback_fields.update(batch_fallback)
            except Exception as e:
                print(f"⚠️  Batch {batch} failed entirely: {e} — falling back to English for these languages.")
                for lang in batch:
                    combined[lang] = dict(fields)
                    failed_languages.add(lang)
    return combined, failed_languages, fallback_fields


def required_api_key_env_var() -> str:
    provider = (os.getenv("TRANSLATION_PROVIDER") or "gemini").strip().lower()
    if provider == "fallback":
        return "GEMINI_API_KEY"
    return "GEMINI_API_KEY" if provider == "gemini" else "ANTHROPIC_API_KEY"


def get_translator(api_key: str = None, model: str = None):
    provider = (os.getenv("TRANSLATION_PROVIDER") or "gemini").strip().lower()
    if provider == "gemini":
        return GeminiTranslator(api_key=api_key, model=model)
    elif provider == "claude":
        return ClaudeTranslator(api_key=api_key, model=model)
    elif provider == "fallback":
        gemini = GeminiTranslator(api_key=os.getenv("GEMINI_API_KEY"), model=model)
        claude = ClaudeTranslator(api_key=os.getenv("ANTHROPIC_API_KEY"), model=model)
        return FallbackTranslator(gemini, claude)
    else:
        raise ValueError(
            f"Unknown TRANSLATION_PROVIDER '{provider}' — expected 'gemini', 'claude', or 'fallback'."
        )
