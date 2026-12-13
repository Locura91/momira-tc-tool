"""
sync_transfer.py — Sync transfers (datasheets) with translations.
"""

import json
import re
import time
from typing import Dict, Any, List, Optional

from state_store import StateStore, compute_hash
from translator import get_translator, translate_in_batches
from sync_shared import (
    strip_html_and_compress,
    compress_translatable_fields,
    build_updated_datasheets as _shared_build_updated_datasheets,
    get_existing_content_for_language as _shared_get_existing_content_for_language,
    verify_and_filter_needed as _shared_verify_and_filter_needed,
)

# ---- Configuration ----
BATCH_SIZE = 10
DELAY_BETWEEN_BATCHES = 2

# ---- Translatable fields inside datasheets ----
TEXT_FIELDS = ("name", "description", "pickupInformation")

# strip_html_and_compress and compress_translatable_fields moved to sync_shared.py (2026-10-02
# duplicate-code audit) - byte-identical across every sync_*.py module, imported above instead
# of redefined here.

# Key prefixes used to pack additionalService/property names into the flat translation dict.
_ADDL_SVC_PREFIX = "addl_svc_"
_PROP_PREFIX = "prop_"


def _extract_addl_svc_fields(transfer_entry: Dict[str, Any]) -> Dict[str, str]:
    """Return flat dict of addl_svc_0, addl_svc_1, ... → EN name for each additionalService."""
    out = {}
    for i, svc in enumerate(transfer_entry.get("additionalServices") or []):
        translations = svc.get("translations") or {}
        en_name = (translations.get("EN") or translations.get("EN_US") or {}).get("name", "")
        if not en_name:
            # Fall back to any EN-prefixed key
            for k, v in translations.items():
                if k.upper().startswith("EN"):
                    en_name = (v or {}).get("name", "")
                    break
        if en_name and en_name.strip():
            out[f"{_ADDL_SVC_PREFIX}{i}"] = en_name.strip()
    return out


def _extract_prop_fields(transfer_entry: Dict[str, Any]) -> Dict[str, str]:
    """Return flat dict of prop_0, prop_1, ... → EN description for each property (characteristic)."""
    out = {}
    for i, prop in enumerate(transfer_entry.get("properties") or []):
        translations = prop.get("translations") or {}
        en_desc = (translations.get("EN") or translations.get("EN_US") or {}).get("description", "")
        if not en_desc:
            for k, v in translations.items():
                if k.upper().startswith("EN"):
                    en_desc = (v or {}).get("description", "")
                    break
        if en_desc and en_desc.strip():
            out[f"{_PROP_PREFIX}{i}"] = en_desc.strip()
    return out


def _apply_addl_svc_translations(transfer_entry: Dict[str, Any],
                                  translations_by_lang: Dict[str, Dict[str, str]]) -> None:
    """Write translated additionalService names back into transfer_entry in-place."""
    svcs = transfer_entry.get("additionalServices") or []
    for i, svc in enumerate(svcs):
        key = f"{_ADDL_SVC_PREFIX}{i}"
        for lang, trans in translations_by_lang.items():
            if key in trans:
                lang_code = lang.upper()
                if "translations" not in svc or svc["translations"] is None:
                    svc["translations"] = {}
                if lang_code not in svc["translations"]:
                    svc["translations"][lang_code] = {}
                svc["translations"][lang_code]["name"] = trans[key]


def _apply_prop_translations(transfer_entry: Dict[str, Any],
                               translations_by_lang: Dict[str, Dict[str, str]]) -> None:
    """Write translated property descriptions back into transfer_entry in-place."""
    props = transfer_entry.get("properties") or []
    for i, prop in enumerate(props):
        key = f"{_PROP_PREFIX}{i}"
        for lang, trans in translations_by_lang.items():
            if key in trans:
                lang_code = lang.upper()
                if "translations" not in prop or prop["translations"] is None:
                    prop["translations"] = {}
                if lang_code not in prop["translations"]:
                    prop["translations"][lang_code] = {}
                prop["translations"][lang_code]["description"] = trans[key]


def extract_translatable_fields_from_transfer(transfer_entry: Dict[str, Any]) -> Dict[str, str]:
    """
    Extract translatable fields from the EN datasheet plus additionalService names
    and property descriptions. Returns a flat dict sent to the translator.
    """
    datasheets = transfer_entry.get("datasheets")
    if not datasheets:
        return {}

    # Find EN entry (prefer EN, then EN_US)
    en_entry = None
    for key in ("EN", "EN_US"):
        if key in datasheets:
            en_entry = datasheets[key]
            break
    if en_entry is None:
        # Fallback: first key starting with "EN"
        for key in datasheets:
            if key.upper().startswith("EN"):
                en_entry = datasheets[key]
                break
    if not en_entry:
        return {}

    fields = {}
    for f in TEXT_FIELDS:
        val = en_entry.get(f)
        if isinstance(val, str) and val.strip():
            fields[f] = val

    # Additional service names and property descriptions (per-language in TC API)
    fields.update(_extract_addl_svc_fields(transfer_entry))
    fields.update(_extract_prop_fields(transfer_entry))
    return fields


def get_existing_content_for_language(transfer_entry: Dict[str, Any], lang: str) -> Dict[str, str]:
    base = _shared_get_existing_content_for_language(transfer_entry, lang, TEXT_FIELDS)
    # Existing additionalService translations for this language
    for i, svc in enumerate((transfer_entry.get("additionalServices") or [])):
        t = ((svc.get("translations") or {}).get(lang.upper()) or {})
        if t.get("name"):
            base[f"{_ADDL_SVC_PREFIX}{i}"] = t["name"]
    # Existing property translations for this language
    for i, prop in enumerate((transfer_entry.get("properties") or [])):
        t = ((prop.get("translations") or {}).get(lang.upper()) or {})
        if t.get("description"):
            base[f"{_PROP_PREFIX}{i}"] = t["description"]
    return base


def verify_and_filter_needed(
    store: StateStore,
    entity_type: str,
    supplier_id: str,
    entity_id: str,
    source_hash: str,
    target_languages: List[str],
    current_transfer: Dict[str, Any],
    source_fields: Dict[str, str],
) -> List[str]:
    """
    Check state and verify existing content. Returns languages that need translation.
    Transfers have no "option" sub-entity, so this never needs an option_code or a different
    existing-content checker - see sync_shared.verify_and_filter_needed for the shared core.
    """
    return _shared_verify_and_filter_needed(
        store, entity_type, supplier_id, entity_id, source_hash, target_languages,
        current_transfer, source_fields, get_existing_content_for_language,
    )


def build_updated_datasheets(
    original_datasheets: Dict[str, Any],
    translations_by_lang: Dict[str, Dict[str, str]],
    en_entry: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Merge translations back into the datasheets map.
    """
    return _shared_build_updated_datasheets(original_datasheets, translations_by_lang, en_entry)


def sync_transfer_from_data(
    api,
    translator,
    store: StateStore,
    supplier_id: str,
    transfer_entry: Dict[str, Any],
    target_languages: List[str],
    dry_run: bool = True,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Sync one transfer using an already fetched entry.
    """
    start_time = time.time()
    transfer_id = transfer_entry.get("id")
    if not transfer_id:
        return {"status": "skipped", "reason": "no 'id' field"}

    datasheets = transfer_entry.get("datasheets")
    if not datasheets:
        return {"status": "skipped", "transfer_id": transfer_id, "reason": "no datasheets"}

    translatable = extract_translatable_fields_from_transfer(transfer_entry)
    if not translatable:
        return {"status": "skipped", "transfer_id": transfer_id, "reason": "no translatable fields"}

    source_hash = compute_hash(translatable)

    t0 = time.time()
    if force:
        needed = list(target_languages)
    else:
        needed = verify_and_filter_needed(
            store, "transfer", supplier_id, transfer_id, source_hash,
            target_languages, transfer_entry, translatable
        )
    verify_time = time.time() - t0

    if not needed:
        return {"status": "up_to_date", "transfer_id": transfer_id}

    compressed_translatable = compress_translatable_fields(translatable)

    # Translate in batches, run concurrently instead of one-after-another
    translation_start = time.time()
    combined_translations, failed_languages, fallback_fields = translate_in_batches(translator, compressed_translatable, needed, batch_size=BATCH_SIZE)
    translation_time = time.time() - translation_start

    # NOTE: this used to filter out any language whose translated text was
    # identical to the source, on the assumption that meant the call had
    # silently failed. That's wrong for short/common words that legitimately
    # translate to themselves (or a near-identical spelling) in several
    # languages (e.g. a pickup point name) — it would silently and
    # permanently drop a correct result. Now we only exclude languages
    # translate_in_batches itself reports as having failed (see its
    # docstring in translator.py); everything else is trusted as real.
    successful = {}
    for lang, trans in combined_translations.items():
        if lang in failed_languages:
            print(f"⚠️  Translation batch for {lang} failed; skipping.")
        else:
            successful[lang] = trans

    if not successful:
        return {"status": "skipped", "transfer_id": transfer_id, "reason": "no successful translations"}

    # See translator.translate_in_batches' own docstring (2026-09-30) - a field missing from the
    # model's response for a language silently falls back to the English source, still counted
    # as a successful translation. Surfaced here rather than only reaching a server log.
    fields_fallback_to_english = {lang: fields for lang, fields in fallback_fields.items()
                                   if lang in successful and fields}

    en_entry = datasheets.get("EN") or datasheets.get("EN_US") or {}
    new_datasheets = build_updated_datasheets(datasheets, successful, en_entry)

    if dry_run:
        preview = {lang: {k: v for k, v in trans.items()}
                   for lang, trans in successful.items()}
        return {"status": "dry_run_preview", "transfer_id": transfer_id,
                "languages": list(successful.keys()), "preview": preview,
                "fields_fallback_to_english": fields_fallback_to_english}

    # Write
    write_start = time.time()
    payload = dict(transfer_entry)
    payload["datasheets"] = new_datasheets
    # Apply additionalService name and property description translations
    _apply_addl_svc_translations(payload, successful)
    _apply_prop_translations(payload, successful)
    result = api.update_transfer(supplier_id, payload)
    write_time = time.time() - write_start
    if isinstance(result, dict) and "error" in result:
        return {"status": "put_failed", "transfer_id": transfer_id, "detail": result}

    written_langs = list(successful.keys())
    prior_state = store.get_state("transfer", supplier_id, transfer_id)
    prior_langs = prior_state["translated_languages"] if prior_state and prior_state["source_hash"] == source_hash else []
    all_langs = sorted(set(prior_langs) | set(written_langs))
    store.upsert_state("transfer", supplier_id, transfer_id, source_hash, all_langs)

    total_time = time.time() - start_time
    print(f"✅ Transfer {transfer_id} done in {total_time:.1f}s "
          f"(verify: {verify_time:.1f}s, translate: {translation_time:.1f}s, write: {write_time:.1f}s)")
    return {"status": "updated", "transfer_id": transfer_id, "languages_written": written_langs,
            "fields_fallback_to_english": fields_fallback_to_english}


def sync_transfer(api, translator, store: StateStore,
                  supplier_id: str, transfer_id: str,
                  target_languages: List[str],
                  dry_run: bool = True, force: bool = False) -> Dict[str, Any]:
    """
    Sync a single transfer by ID (fetches it first).
    """
    transfer = api.get_transfer(supplier_id, transfer_id)
    if isinstance(transfer, dict) and "error" in transfer:
        return {"status": "fetch_failed", "transfer_id": transfer_id, "detail": transfer}
    return sync_transfer_from_data(api, translator, store, supplier_id, transfer,
                                   target_languages, dry_run=dry_run, force=force)


def fetch_all_transfers(api, supplier_id: str, limit: int = None) -> List[Dict[str, Any]]:
    """
    Fetch all transfers for a supplier using GET /transfer/{supplierId}.
    """
    data = api.get_transfers(supplier_id)
    transfers = data.get("transfer", []) if isinstance(data, dict) else []
    if limit:
        transfers = transfers[:limit]
    return transfers


def sync_all_transfers_for_supplier(
    api,
    translator,
    store: StateStore,
    supplier_id: str,
    target_languages: List[str],
    dry_run: bool = True,
    limit: int = None,
    force: bool = False,
) -> List[Dict[str, Any]]:
    """
    Sync all transfers for a supplier.
    """
    transfers = fetch_all_transfers(api, supplier_id, limit=limit)
    print(f"📋 Found {len(transfers)} transfer(s) for supplier {supplier_id}.")

    results = []
    for t in transfers:
        # The transfer list entries already contain the full data (including datasheets)
        # so we can use sync_transfer_from_data directly.
        result = sync_transfer_from_data(
            api, translator, store, supplier_id, t, target_languages,
            dry_run=dry_run, force=force
        )
        results.append(result)
    return results
