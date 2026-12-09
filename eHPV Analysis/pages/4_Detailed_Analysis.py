import math
import os
import re
import time
import unicodedata
from difflib import SequenceMatcher
from typing import Dict, List, Optional, Tuple

import pandas as pd
import requests
import streamlit as st
from openai import AzureOpenAI

# --- Streamlit page setup ---
st.set_page_config(page_title="Detailed EHPV Analysis", layout="wide")
st.title("Step 4 | Detailed EHPV Analysis")

BASE_URL = os.environ.get(
    "VIRTUAL_FACTORY_TWIN_BASE_URL",
    "https://development.gorillas.app.corpintra.net/virtual_factory_twin",
)


def _coerce_text(value: object) -> str:
    if value is None or pd.isna(value):
        return ""
    return str(value).strip()


def _get_virtual_factory_twin_api_key() -> Optional[str]:
    env_key = os.environ.get("VIRTUAL_FACTORY_TWIN_API_KEY")
    if env_key:
        return env_key

    try:
        secret_key = st.secrets["virtual_factory_twin"]["api_key"]
        if secret_key:
            return secret_key
    except Exception:
        pass

    return None


def _get_virtual_factory_twin_tag_id() -> Optional[str]:
    env_tag_id = os.environ.get("VIRTUAL_FACTORY_TWIN_TAG_ID")
    if env_tag_id:
        return env_tag_id

    try:
        secret_tag_id = st.secrets["virtual_factory_twin"]["tag_id"]
        if secret_tag_id:
            return secret_tag_id
    except Exception:
        pass

    return "050_H56_V223_MOPF"


def _deduplicate_strings(values: List[str]) -> List[str]:
    seen = set()
    deduped: List[str] = []
    for value in values:
        normalized = normalize_text(value)
        if normalized and normalized not in seen:
            seen.add(normalized)
            deduped.append(_coerce_text(value))
    return deduped


def _parse_prod_partname_map(value: object) -> Tuple[List[str], List[str], List[str]]:
    """Deterministically parse the Virtual Factory Twin prod_partname_map structure.

    The API uses a nested dictionary of the form:
    {
        "<product-position-or-group>": {
            "<mercedes-part-number>": "<part-name>",
            ...
        }
    }

    This function extracts:
    - outer keys as product-position/group candidates
    - inner keys as Mercedes part-number candidates
    - inner values as part-name candidates
    """
    product_positions: List[str] = []
    part_numbers: List[str] = []
    part_names: List[str] = []

    if isinstance(value, dict):
        for outer_key, inner_value in value.items():
            outer_text = _coerce_text(outer_key)
            if outer_text:
                product_positions.append(outer_text)

            if isinstance(inner_value, dict):
                for inner_key, inner_name in inner_value.items():
                    if isinstance(inner_key, (str, int, float)):
                        inner_key_text = _coerce_text(inner_key)
                        if inner_key_text:
                            part_numbers.append(inner_key_text)
                    if isinstance(inner_name, (str, int, float)):
                        inner_name_text = _coerce_text(inner_name)
                        if inner_name_text:
                            part_names.append(inner_name_text)
            elif isinstance(inner_value, (str, int, float)):
                inner_value_text = _coerce_text(inner_value)
                if inner_value_text:
                    part_names.append(inner_value_text)
    elif isinstance(value, (str, int, float)):
        value_text = _coerce_text(value)
        if value_text:
            part_names.append(value_text)

    return (
        _deduplicate_strings(product_positions),
        _deduplicate_strings(part_numbers),
        _deduplicate_strings(part_names),
    )


def _request_json_with_retries(url: str, api_key: str) -> object:
    """Request JSON from the Virtual Factory Twin API with SSL fallback for self-signed certificates."""
    last_error: Optional[Exception] = None
    # The service is internal and must be contacted directly.  In some local
    # environments HTTP(S)_PROXY points to an unavailable local proxy, which
    # would otherwise prevent this request from reaching the service at all.
    session = requests.Session()
    session.trust_env = False

    for attempt in range(3):
        for verify in (True, False):
            try:
                response = session.get(
                    url,
                    headers={"x-api-key": api_key},
                    timeout=20,
                    verify=verify,
                )
                response.raise_for_status()
                payload = response.json()
                return payload

            except requests.exceptions.SSLError as exc:
                last_error = exc
                if verify:
                    continue
                break
            except requests.Timeout as exc:
                last_error = exc
                break
            except requests.RequestException as exc:
                last_error = exc
                break
            except ValueError as exc:
                last_error = exc
                break

        time.sleep(1)

    raise last_error or RuntimeError(f"Unable to load data from {url}")


@st.cache_data(show_spinner=False, ttl=3600)
def load_proplan_data(tag_id: str) -> Optional[dict]:
    """Load a single Proplan JSON payload from the Virtual Factory Twin API."""
    if not tag_id:
        return None

    api_key = _get_virtual_factory_twin_api_key()
    if not api_key:
        raise ValueError("Virtual Factory Twin API key not configured in environment or secrets")

    url = f"{BASE_URL}/downloadProplanJSON/{tag_id}"
    payload = _request_json_with_retries(url, api_key)

    if not isinstance(payload, dict):
        raise ValueError("Unexpected JSON payload structure from the Virtual Factory Twin API")

    return payload


def get_available_tags_debug() -> Tuple[int, object]:
    """Return the unmodified getAvailableTags response for endpoint verification."""
    api_key = _get_virtual_factory_twin_api_key()
    if not api_key:
        raise ValueError("Virtual Factory Twin API key not configured in environment or secrets")

    session = requests.Session()
    session.trust_env = False
    url = f"{BASE_URL}/getAvailableTags"
    last_error: Optional[Exception] = None

    for _ in range(3):
        for verify in (True, False):
            try:
                response = session.get(
                    url,
                    headers={"x-api-key": api_key},
                    timeout=20,
                    verify=verify,
                )
                response.raise_for_status()
                return response.status_code, response.json()
            except requests.exceptions.SSLError as exc:
                last_error = exc
                if verify:
                    continue
                break
            except requests.exceptions.ReadTimeout as exc:
                last_error = exc
                break
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                break

        time.sleep(1)

    raise RuntimeError(
        f"Unable to load data from {url}. Verify that the endpoint is reachable and the configured base URL is valid. Last error: {last_error}"
    )


@st.cache_data(show_spinner=False, ttl=3600)
def get_available_tags() -> List[str]:
    """Return the available_tags list exactly as supplied by the API, cached for the session lifetime."""
    _, payload = get_available_tags_debug()
    available_tags = payload.get("available_tags") if isinstance(payload, dict) else None
    if not isinstance(available_tags, list):
        raise ValueError("getAvailableTags response does not contain an available_tags array")
    return available_tags


def select_vehicle_tag_id(vehicle: object, available_tags: List[str]) -> Tuple[Optional[str], bool]:
    """Select a tag only when its C-code and 050 H-variant identify one unique API tag."""
    vehicle_text = _coerce_text(vehicle).upper()
    vehicle_codes = re.findall(r"\b[A-GI-Z]\d{3}\b", vehicle_text)
    variants = re.findall(r"\b\d{3}\s*H\s*\d+(?:\.\d+)?\b", vehicle_text)
    required_tokens = [normalize_text(value) for value in [*vehicle_codes, *variants]]

    if len(vehicle_codes) != 1 or len(variants) != 1:
        return None, False

    matching_tags = [
        tag_id
        for tag_id in available_tags
        if isinstance(tag_id, str)
        and all(token in normalize_text(tag_id) for token in required_tokens)
    ]
    return (matching_tags[0], True) if len(matching_tags) == 1 else (None, False)


def get_vehicle_tag_debug_info(vehicle: object) -> Dict[str, str]:
    """Expose the vehicle-token extraction used before tag selection for diagnostics."""
    vehicle_text = _coerce_text(vehicle)
    upper_vehicle_text = vehicle_text.upper()
    vehicle_codes = re.findall(r"\b[A-GI-Z]\d{3}\b", upper_vehicle_text)
    variants = re.findall(r"\b\d{3}\s*H\s*\d+(?:\.\d+)?\b", upper_vehicle_text)
    normalized_tokens = [
        normalize_text(value) for value in [*vehicle_codes, *variants]
    ]
    return {
        "original vehicle string": vehicle_text,
        "extracted vehicle code": ", ".join(vehicle_codes),
        "extracted variant": ", ".join(variants),
        "normalized search tokens": ", ".join(normalized_tokens),
    }


def get_tag_search_comparison_debug(vehicle: object, available_tags: List[str]) -> Tuple[Dict[str, str], pd.DataFrame]:
    """Show the unchanged token comparison against every available tag for debugging."""
    vehicle_text = _coerce_text(vehicle)
    upper_vehicle_text = vehicle_text.upper()
    vehicle_codes = re.findall(r"\b[A-GI-Z]\d{3}\b", upper_vehicle_text)
    variants = re.findall(r"\b\d{3}\s*H\s*\d+(?:\.\d+)?\b", upper_vehicle_text)
    normalized_tokens = [
        normalize_text(value) for value in [*vehicle_codes, *variants]
    ]

    comparisons = []
    for tag_id in available_tags:
        normalized_tag_id = normalize_text(tag_id)
        matched_tokens = [
            token for token in normalized_tokens if token in normalized_tag_id
        ]
        unmatched_tokens = [
            token for token in normalized_tokens if token not in normalized_tag_id
        ]
        comparisons.append(
            {
                "original tag_id": tag_id,
                "normalized tag_id": normalized_tag_id,
                "matched search tokens": ", ".join(matched_tokens),
                "unmatched search tokens": ", ".join(unmatched_tokens),
            }
        )

    return (
        {
            "extracted vehicle code": ", ".join(vehicle_codes),
            "extracted variant": ", ".join(variants),
            "normalized search tokens": ", ".join(normalized_tokens),
        },
        pd.DataFrame(comparisons),
    )

def normalize_text(value: object) -> str:
    if pd.isna(value):
        return ""

    text = str(value).strip()
    replacements = {
        "Ä": "AE",
        "Ö": "OE",
        "Ü": "UE",
        "ä": "AE",
        "ö": "OE",
        "ü": "UE",
        "ß": "SS",
    }
    for source, target in replacements.items():
        text = text.replace(source, target)

    text = text.upper()
    text = unicodedata.normalize("NFKD", text)
    text = text.encode("ASCII", "ignore").decode("ASCII")
    text = re.sub(r"[^A-Z0-9]", "", text)
    return text


def build_unmatched_parts_debug_export(df: pd.DataFrame, df_avo: pd.DataFrame, match_status: pd.Series) -> pd.DataFrame:
    """Build a diagnostic-only view of unmatched Excel rows without affecting matching."""
    api_part_names: List[Tuple[str, str]] = []
    seen_normalized_names = set()

    for values in df_avo.get("part_names", pd.Series(dtype=object)):
        for value in values if isinstance(values, (list, tuple)) else []:
            part_name = _coerce_text(value)
            normalized_part_name = normalize_text(part_name)
            if normalized_part_name and normalized_part_name not in seen_normalized_names:
                seen_normalized_names.add(normalized_part_name)
                api_part_names.append((part_name, normalized_part_name))

    debug_rows = []
    for _, row in df.loc[~match_status].head(100).iterrows():
        bauteil = row.get("Bauteil", pd.NA)
        english_part_name = row.get("Bauteil (Englisch)", pd.NA)
        normalized_bauteil = normalize_text(bauteil)
        normalized_english_part_name = normalize_text(english_part_name)
        targets = [value for value in [normalized_bauteil, normalized_english_part_name] if value]

        closest_api_part_names = sorted(
            api_part_names,
            key=lambda item: max(
                (SequenceMatcher(None, target, item[1]).ratio() for target in targets),
                default=0.0,
            ),
            reverse=True,
        )[:3] if targets else []

        debug_row = {
            "Fahrzeug": row.get("Fahrzeug", pd.NA),
            "Bauteil": bauteil,
            "Bauteil (Englisch)": english_part_name,
            "normalized_Bauteil": normalized_bauteil,
            "normalized_English_part_name": normalized_english_part_name,
        }
        for position in range(3):
            debug_row[f"closest_API_part_name_{position + 1}"] = (
                closest_api_part_names[position][0]
                if position < len(closest_api_part_names)
                else pd.NA
            )
        debug_rows.append(debug_row)

    return pd.DataFrame(debug_rows)


def load_avo_data(tag_id: Optional[str] = None):
    """Load AVO data for a configured Virtual Factory Twin tag."""
    if not tag_id:
        tag_id = _get_virtual_factory_twin_tag_id()

    if not tag_id:
        st.warning("Virtual Factory Twin tag_id not configured. Please set VIRTUAL_FACTORY_TWIN_TAG_ID or Streamlit secrets.")
        return None

    api_key = _get_virtual_factory_twin_api_key()
    if not api_key:
        st.warning("Virtual Factory Twin API key not configured. Please set VIRTUAL_FACTORY_TWIN_API_KEY or Streamlit secrets.")
        return None

    try:
        payload = load_proplan_data(tag_id)
    except Exception as exc:
        st.warning(f"Could not load AVO data for tag {tag_id}: {exc}")
        return None

    payload_data = payload.get("data", []) if isinstance(payload, dict) else []
    if isinstance(payload_data, dict):
        payload_data = [payload_data]

    records: List[Dict[str, object]] = []

    for station in payload_data:
        if not isinstance(station, dict):
            continue

        station_name = _coerce_text(
            station.get("stationName")
            or station.get("StationName")
            or station.get("name")
        )

        work_areas = station.get("WorkArea") or station.get("workArea") or station.get("workarea") or {}
        if not isinstance(work_areas, dict):
            work_areas = {}

        for work_area_key, work_area in work_areas.items():
            if not isinstance(work_area, dict):
                continue

            work_area_name = _coerce_text(
                work_area.get("name")
                or work_area.get("WorkAreaName")
                or work_area.get("workAreaName")
                or str(work_area_key)
            )

            avo_list = (
                work_area.get("AVOList")
                or work_area.get("avoList")
                or work_area.get("avolist")
                or []
            )
            if isinstance(avo_list, dict):
                avo_list = [avo_list]

            for avo in avo_list:
                if not isinstance(avo, dict):
                    continue
                prod_partname_map = avo.get("prod_partname_map")
                product_position_candidates, part_numbers, part_names = _parse_prod_partname_map(prod_partname_map)
                product_position = _coerce_text(avo.get("productPosition"))
                benennung = _coerce_text(avo.get("benennung"))

                primary_candidates = [
                    normalize_text(value)
                    for value in [*part_numbers, *product_position_candidates, product_position]
                    if normalize_text(value)
                ]
                secondary_candidates = [
                    normalize_text(value)
                    for value in part_names + [benennung]
                    if normalize_text(value)
                ]
                match_candidates = primary_candidates + secondary_candidates

                records.append(
                    {
                        "tag_id": tag_id,
                        "station_name": station_name,
                        "work_area_name": work_area_name,
                        "benennung": benennung,
                        "avoArt": _coerce_text(avo.get("avoArt")),
                        "planNr": _coerce_text(avo.get("planNr")),
                        "productPosition": product_position,
                        "prod_partname_map": prod_partname_map if isinstance(prod_partname_map, dict) else {},
                        "product_position_candidates": product_position_candidates,
                        "part_numbers": part_numbers,
                        "part_names": part_names,
                        "primary_match_candidates": primary_candidates,
                        "match_candidates": match_candidates,
                        "karosserieansprache": _coerce_text(avo.get("karosserieansprache")),
                        "sortierfolge": _coerce_text(avo.get("sortierfolge")),
                        "raw_avo": avo,
                    }
                )

    if not records:
        return pd.DataFrame()

    df_avo = pd.DataFrame(records)
    df_avo["PART_NAME"] = df_avo["part_names"].apply(lambda values: values[0] if values else "")
    df_avo["PART_NAME"] = df_avo["PART_NAME"].where(
        df_avo["PART_NAME"].astype(str).str.strip() != "",
        df_avo["benennung"].where(df_avo["benennung"].astype(str).str.strip() != "", pd.NA),
    )
    df_avo["PART_NUMBER"] = df_avo["part_numbers"].apply(lambda values: values[0] if values else "")
    df_avo["RASTER"] = df_avo["tag_id"].fillna("")

    return df_avo


def load_selected_vehicle_avo_data(tag_ids: List[str]) -> pd.DataFrame:
    """Load and concatenate the AVO payloads for the currently selected vehicle tags."""
    unique_tag_ids = list(dict.fromkeys(tag_id for tag_id in tag_ids if tag_id))
    frames: List[pd.DataFrame] = []

    for tag_id in unique_tag_ids:
        loaded = load_avo_data(tag_id)
        if loaded is not None and not loaded.empty:
            frames.append(loaded)

    if not frames:
        return pd.DataFrame()

    return pd.concat(frames, ignore_index=True, sort=False)


def merge_with_avo(df, df_avo):
    """Merge Excel data with AVO data using the selected vehicle tag as scope and then the part context inside that scope."""
    if df_avo is None or df_avo.empty:
        return df

    try:
        if "Bauteil" not in df.columns:
            st.warning("Excel file missing 'Bauteil' column - AVO data cannot be merged")
            return df

        df = df.copy()
        df["_norm_bauteil"] = df["Bauteil"].apply(normalize_text)

        df_avo = df_avo.copy()
        if "match_candidates" not in df_avo.columns:
            df_avo["match_candidates"] = [[] for _ in range(len(df_avo))]

        avo_columns = [
            "AVO_BENENNUNG",
            "AVO_AVO_ART",
            "AVO_PLAN_NR",
            "AVO_PRODUCT_POSITION",
            "AVO_PROD_PARTNAME_MAP",
            "AVO_KAROSSERIEANSPRACHE",
            "AVO_TAG_ID",
        ]

        for col in avo_columns:
            df[col] = None

        available_tags = st.session_state.get("available_tag_ids", [])

        for idx, row in df.iterrows():
            vehicle_text = _coerce_text(row.get("Fahrzeug"))
            selected_tag_id, _ = select_vehicle_tag_id(vehicle_text, available_tags)

            scope_df = df_avo
            if selected_tag_id:
                scope_df = df_avo[df_avo["tag_id"] == selected_tag_id]

            if scope_df.empty:
                continue

            target_candidates = []
            for col in ["Bauteil", "Bauteil (Englisch)"]:
                if col in df.columns:
                    candidate = normalize_text(row.get(col))
                    if candidate:
                        target_candidates.append(candidate)

            best_score = -1
            matched_row = None

            for _, avo_row in scope_df.iterrows():
                candidate_tokens = [
                    normalize_text(value)
                    for value in [
                        *list(avo_row.get("part_numbers", []) or []),
                        *list(avo_row.get("part_names", []) or []),
                        *list(avo_row.get("product_position_candidates", []) or []),
                        _coerce_text(avo_row.get("productPosition")),
                        _coerce_text(avo_row.get("benennung")),
                    ]
                    if normalize_text(value)
                ]

                score = 0
                for target in target_candidates:
                    if target in candidate_tokens:
                        score += 120
                    elif any(target in token for token in candidate_tokens if token):
                        score += 50
                    elif any(token in target for token in candidate_tokens if token):
                        score += 40

                for match_candidate in avo_row.get("match_candidates", []) or []:
                    for target in target_candidates:
                        if target == match_candidate:
                            score += 80
                        elif target in match_candidate:
                            score += 50
                        elif match_candidate in target:
                            score += 40

                if score > best_score:
                    best_score = score
                    matched_row = avo_row

            if matched_row is None:
                continue

            df.at[idx, "AVO_BENENNUNG"] = matched_row.get("benennung")
            df.at[idx, "AVO_AVO_ART"] = matched_row.get("avoArt")
            df.at[idx, "AVO_PLAN_NR"] = matched_row.get("planNr")
            df.at[idx, "AVO_PRODUCT_POSITION"] = matched_row.get("productPosition")
            df.at[idx, "AVO_PROD_PARTNAME_MAP"] = matched_row.get("prod_partname_map")
            df.at[idx, "AVO_KAROSSERIEANSPRACHE"] = matched_row.get("karosserieansprache")
            df.at[idx, "AVO_TAG_ID"] = matched_row.get("tag_id")

        df.drop(columns=["_norm_bauteil"], inplace=True)
        return df
    except Exception as e:
        st.warning(f"Error merging AVO data: {e}")
        return df

# --- Azure OpenAI Client ---
def get_azure_client():
    """Initialize Azure OpenAI client from Streamlit secrets"""
    try:
        client = AzureOpenAI(
            azure_endpoint=st.secrets["azure_openai"]["endpoint"],
            api_key=st.secrets["azure_openai"]["api_key"],
            api_version="2024-10-21"
        )
        return client
    except Exception as e:
        st.error(f"Failed to initialize Azure OpenAI client: {e}")
        return None

# --- Full AI Analysis Function ---
def generate_ai_analysis(m1: str, m2: str, part: str, modulgruppe: str, 
                        delta_minutes: float, language: str, context: dict, avo_data: dict = None) -> str:
    """Generate detailed AI analysis with AVO data comparison"""
    client = get_azure_client()
    if not client:
        return "Error: Azure OpenAI client not available."
    
    model1_data = context.get("model_1", {})
    model2_data = context.get("model_2", {})
    
    prompt_parts = [
        f"You are a manufacturing engineering expert specializing in automotive assembly processes and time analysis.",
        f"Explain why Δ IEW eHPV = {delta_minutes:+.2f} minutes between {m1} and {m2} for part: {part}",
        f"Modulgruppe: {modulgruppe}",
        "",
        "PRIMARY ANALYSIS FOCUS:",
        "- Bauteil design and specifications",
        "- Bauteilkonzept (component concept)",
        "- Ausprägung (variant/version characteristics)",
        "",
        "SECONDARY DATA (may be outdated - use with caution):",
        "- Hauptbauteile, Schrauben, Muttern, Kontaktiert, Clipse",
        "- Sonstiges, Erklärung Sonstiges, Betriebsmittel",
        "- Beinhaltete Einzelbauteile, Beinhaltete Prozessschritte, Montageprozess",
        "",
        "MODEL DATA:",
        f"{m1} IEW eHPV: {model1_data.get('iew_ehpv', 0):.2f} min",
        f"{m2} IEW eHPV: {model2_data.get('iew_ehpv', 0):.2f} min",
        ""
    ]
    
    # Add available context data with priority on new fields
    bauteilkonzept_1 = model1_data.get('attributes', {}).get('Bauteilkonzept', '')
    bauteilkonzept_2 = model2_data.get('attributes', {}).get('Bauteilkonzept', '')
    auspraegung_1 = model1_data.get('attributes', {}).get('Ausprägung', '')
    auspraegung_2 = model2_data.get('attributes', {}).get('Ausprägung', '')
    
    if bauteilkonzept_1 or bauteilkonzept_2:
        prompt_parts.extend(["BAUTEILKONZEPT:", f"{m1}: {bauteilkonzept_1}", f"{m2}: {bauteilkonzept_2}", ""])
    
    if auspraegung_1 or auspraegung_2:
        prompt_parts.extend(["AUSPRÄGUNG:", f"{m1}: {auspraegung_1}", f"{m2}: {auspraegung_2}", ""])
    
    # Add secondary data with caution note
    assembly_1 = model1_data.get('attributes', {}).get('Montageprozess', '')
    assembly_2 = model2_data.get('attributes', {}).get('Montageprozess', '')
    
    if assembly_1 or assembly_2:
        prompt_parts.extend(["MONTAGEPROZESS (may be outdated):", f"{m1}: {assembly_1}", f"{m2}: {assembly_2}", ""])
    
    tools_1 = model1_data.get('attributes', {}).get('Betriebsmittel', '')
    tools_2 = model2_data.get('attributes', {}).get('Betriebsmittel', '')
    
    if tools_1 or tools_2:
        prompt_parts.extend(["BETRIEBSMITTEL (may be outdated):", f"{m1}: {tools_1}", f"{m2}: {tools_2}", ""])
    
    # Add AVO data if available
    if avo_data:
        prompt_parts.extend([
            "",
            "AVO DATA FROM VIRTUAL FACTORY TWIN API (Planning Scope):",
            "This is current production/planning data from the Virtual Factory Twin API:",
            ""
        ])
        for key, value in avo_data.items():
            if value:
                prompt_parts.append(f"- {key}: {value}")
    
    prompt_parts.extend([
        "",
        "ANALYSIS REQUIREMENTS:",
        "1. Start with a clear summary table showing key differences",
        "2. Focus analysis on Bauteilkonzept and Ausprägung as primary factors",
        "3. If AVO data is provided, include it in your analysis as current planning data",
        "4. Note that historical assembly process data may be outdated",
        "5. Provide detailed reasoning based on available data",
        "6. Include manufacturing engineering insights",
        "",
        f"Respond in {language} with clear sections."
    ])
    
    prompt = "\n".join(prompt_parts)
    
    try:
        response = client.chat.completions.create(
            model=st.secrets["azure_openai"]["deployment_name"],
            messages=[
                {
                    "role": "system", 
                    "content": """You are a manufacturing engineering expert. Analyze EHPV differences with focus on 
                    Bauteilkonzept and Ausprägung. Include current planning/AVO data in analysis. Always include a disclaimer about potentially outdated assembly process data. 
                    Provide structured analysis with summary table first, then detailed explanation."""
                },
                {
                    "role": "user",
                    "content": prompt
                }
            ],
            temperature=0.1,
            max_completion_tokens=4000
        )
        
        # Add disclaimer to the response
        analysis_result = response.choices[0].message.content
        disclaimer = "\n\n---\n**Disclaimer**: Analysis of assembly processes, tooling, and fastener data is based on potentially outdated information. Primary focus should be on Bauteilkonzept and Ausprägung differences. AVO data represents current planning/production information from the Virtual Factory Twin API."
        
        return analysis_result + disclaimer
        
    except Exception as e:
        return f"Error generating AI analysis: {str(e)}"

# --- Data checks ---
if "ehpv_df" not in st.session_state:
    st.error("No dataset found - please upload your file in Step 1.")
    st.stop()
if "model1" not in st.session_state or "model2" not in st.session_state:
    st.error("Please select two Fahrzeug models in Step 2.")
    st.stop()

df = st.session_state["ehpv_df"].copy()
m1 = st.session_state["model1"]
m2 = st.session_state["model2"]

# -----------------------------
# AVO Loading (on demand)
# -----------------------------

if "avo_df" not in st.session_state:
    st.session_state["avo_df"] = None

st.markdown("### AVO Data")

selected_vehicles = (m1, m2)
st.write("Vehicle tag-selection debug:")
st.dataframe(
    pd.DataFrame([get_vehicle_tag_debug_info(vehicle) for vehicle in selected_vehicles]),
    hide_index=True,
)

if (
    st.session_state.get("available_tag_selection_vehicles") != selected_vehicles
    or "available_tag_ids" not in st.session_state
):
    with st.spinner("Determining tag IDs for the selected vehicles..."):
        try:
            available_tags = get_available_tags()
        except Exception as exc:
            st.session_state["available_tag_selection_error"] = str(exc)
            st.session_state["available_tag_selection_results"] = []
            st.session_state["available_tag_ids"] = []
        else:
            st.session_state["available_tag_selection_error"] = None
            st.session_state["available_tag_ids"] = available_tags
            st.session_state["available_tag_selection_results"] = [
                {
                    "Selected vehicle": vehicle,
                    "Selected tag_id": selected_tag_id or "",
                    "Unique matching tag found": unique_match_found,
                }
                for vehicle in selected_vehicles
                for selected_tag_id, unique_match_found in [
                    select_vehicle_tag_id(vehicle, available_tags)
                ]
            ]

            selected_tag_ids = [
                result["Selected tag_id"]
                for result in st.session_state["available_tag_selection_results"]
                if result.get("Selected tag_id")
            ]
            unique_selected_tag_ids = list(dict.fromkeys(selected_tag_ids))
            st.session_state["avo_df"] = load_selected_vehicle_avo_data(unique_selected_tag_ids)
            st.session_state["avo_df_scope_tag_ids"] = unique_selected_tag_ids
        st.session_state["available_tag_selection_vehicles"] = selected_vehicles

if st.session_state.get("available_tag_selection_error"):
    st.error(
        "Could not determine tag IDs for the selected vehicles: "
        f"{st.session_state['available_tag_selection_error']}"
    )
else:
    st.dataframe(
        pd.DataFrame(st.session_state.get("available_tag_selection_results", [])),
        hide_index=True,
    )

    st.markdown("#### Tag search comparison debug")
    for vehicle in selected_vehicles:
        vehicle_debug, tag_comparisons = get_tag_search_comparison_debug(
            vehicle,
            st.session_state["available_tag_ids"],
        )
        st.write(f"Selected vehicle: {vehicle}")
        st.write(f"Extracted vehicle code: {vehicle_debug['extracted vehicle code']}")
        st.write(f"Extracted variant: {vehicle_debug['extracted variant']}")
        st.write(f"Normalized search tokens: {vehicle_debug['normalized search tokens']}")
        st.dataframe(tag_comparisons, hide_index=True)

df_avo = st.session_state["avo_df"]

if df_avo is not None:

    st.markdown("### AVO Debug")

    st.write("AVO columns:")

    st.write(df_avo.columns.tolist())

    st.write("Sample data:")

    st.dataframe(df_avo.head())

# --- Merge with AVO data ---
if df_avo is not None:
    df = merge_with_avo(df, df_avo)

    # Validation output only: matching is performed unchanged in merge_with_avo.
    match_status = df["AVO_TAG_ID"].notna()
    total_excel_rows = len(df)
    matched_rows = int(match_status.sum())
    unmatched_rows = total_excel_rows - matched_rows
    match_percentage = (matched_rows / total_excel_rows * 100) if total_excel_rows else 0.0

    st.markdown("### AVO Matching Validation")
    st.write(f"Total Excel rows: {total_excel_rows}")
    st.write(f"Matched rows: {matched_rows}")
    st.write(f"Unmatched rows: {unmatched_rows}")
    st.write(f"Match percentage: {match_percentage:.2f}%")

    unmatched_parts = df.loc[
        ~match_status,
        [col for col in ["Fahrzeug", "Bauteil", "Bauteil (Englisch)"] if col in df.columns],
    ].copy()
    for col in ["Fahrzeug", "Bauteil", "Bauteil (Englisch)"]:
        if col not in unmatched_parts.columns:
            unmatched_parts[col] = pd.NA
    unmatched_parts = unmatched_parts[["Fahrzeug", "Bauteil", "Bauteil (Englisch)"]]

    st.download_button(
        "Download unmatched parts CSV",
        data=unmatched_parts.to_csv(index=False).encode("utf-8"),
        file_name="unmatched_parts.csv",
        mime="text/csv",
    )

    unmatched_parts_debug = build_unmatched_parts_debug_export(df, df_avo, match_status)
    st.download_button(
        "Download unmatched parts debug CSV (first 100)",
        data=unmatched_parts_debug.to_csv(index=False).encode("utf-8"),
        file_name="unmatched_parts_debug.csv",
        mime="text/csv",
    )

# --- Data processing ---
if "Berichtstyp/SA" in df.columns:
    df = df[df["Berichtstyp/SA"].astype(str).str.strip().str.upper() != "SA"]

required_cols = ["Fahrzeug", "Modulgruppe", "Bauteil", "Aktuelle IEW eHPV"]
missing = [col for col in required_cols if col not in df.columns]
if missing:
    st.error(f"Missing required columns: {missing}")
    st.stop()

if "Bauteil (Englisch)" not in df.columns:
    df["Bauteil (Englisch)"] = df["Bauteil"]

df1 = df[df["Fahrzeug"] == m1].copy()
df2 = df[df["Fahrzeug"] == m2].copy()

df1["Aktuelle IEW eHPV"] = pd.to_numeric(df1["Aktuelle IEW eHPV"], errors="coerce").fillna(0.0)
df2["Aktuelle IEW eHPV"] = pd.to_numeric(df2["Aktuelle IEW eHPV"], errors="coerce").fillna(0.0)

value_cols = ["Modulgruppe", "Bauteil", "Bauteil (Englisch)", "Aktuelle IEW eHPV"]
merged = pd.merge(
    df1[value_cols],
    df2[value_cols],
    on=["Modulgruppe", "Bauteil", "Bauteil (Englisch)"],
    how="outer",
    suffixes=(f"_{m1}", f"_{m2}"),
)

for col in (f"Aktuelle IEW eHPV_{m1}", f"Aktuelle IEW eHPV_{m2}"):
    merged[col] = pd.to_numeric(merged[col], errors="coerce").fillna(0.0)

delta_col = "Delta IEW eHPV"
merged[delta_col] = merged[f"Aktuelle IEW eHPV_{m2}"] - merged[f"Aktuelle IEW eHPV_{m1}"]

def derive_mg_family(value: object) -> str:
    if pd.isna(value):
        return "Other"
    match = re.match(r"(\d+)", str(value))
    if not match:
        return "Other"
    first_digit = match.group(1)[0]
    return f"MG{first_digit}x" if first_digit in "12345" else "Other"

merged["MG_Family"] = merged["Modulgruppe"].apply(derive_mg_family)

# --- Interactive filters ---
st.markdown("### Filters")
filtered = merged.copy()

all_families = sorted(filtered["MG_Family"].dropna().unique().tolist())
sel_families = st.multiselect("MG family:", all_families, default=all_families)
if sel_families:
    filtered = filtered[filtered["MG_Family"].isin(sel_families)]

available_modgroups = sorted(filtered["Modulgruppe"].dropna().unique().tolist())
sel_modgroups = st.multiselect("Modulgruppe:", available_modgroups)
if sel_modgroups:
    filtered = filtered[filtered["Modulgruppe"].isin(sel_modgroups)]

available_parts = sorted(filtered["Bauteil"].dropna().unique().tolist())
sel_parts = st.multiselect("Bauteil (German):", available_parts)
if sel_parts:
    filtered = filtered[filtered["Bauteil"].isin(sel_parts)]

# --- Detailed table with clickable selection ---
st.markdown("### Detailed IEW eHPV per Bauteil")
st.markdown("💡 **Click on any row to select it for AI analysis**")

detail = (
    filtered.groupby(
        ["MG_Family", "Modulgruppe", "Bauteil", "Bauteil (Englisch)"],
        as_index=False,
    )
    .agg(
        {
            f"Aktuelle IEW eHPV_{m1}": "sum",
            f"Aktuelle IEW eHPV_{m2}": "sum",
            delta_col: "sum",
        }
    )
)

def classify_scenario(row: pd.Series) -> str:
    has1 = row[f"Aktuelle IEW eHPV_{m1}"] > 0
    has2 = row[f"Aktuelle IEW eHPV_{m2}"] > 0
    if has1 and has2:
        return "Both models have this Bauteil"
    if has1:
        return f"{m1} only"
    if has2:
        return f"{m2} only"
    return "No IEW data"

detail["Scenario"] = detail.apply(classify_scenario, axis=1)
detail = detail.sort_values(["MG_Family", "Modulgruppe", delta_col], ascending=[True, True, False])

# Add row selection functionality
detail["_selected"] = False

# Initialize selected row in session state
if "selected_bauteil_detail" not in st.session_state:
    st.session_state.selected_bauteil_detail = None

# Display the table with selection
edited_df = st.data_editor(
    detail[
        ["MG_Family", "Modulgruppe", "Bauteil", "Bauteil (Englisch)", 
         f"Aktuelle IEW eHPV_{m1}", f"Aktuelle IEW eHPV_{m2}", 
         delta_col, "Scenario", "_selected"]
    ],
    column_config={
        "_selected": st.column_config.CheckboxColumn(
            "Select",
            help="Select row for AI analysis",
            default=False,
        ),
        "MG_Family": st.column_config.TextColumn("MG Family"),
        "Modulgruppe": st.column_config.TextColumn("Modulgruppe"),
        "Bauteil": st.column_config.TextColumn("Bauteil (German)"),
        "Bauteil (Englisch)": st.column_config.TextColumn("Bauteil (English)"),
        f"Aktuelle IEW eHPV_{m1}": st.column_config.NumberColumn(f"{m1} IEW", format="%.2f"),
        f"Aktuelle IEW eHPV_{m2}": st.column_config.NumberColumn(f"{m2} IEW", format="%.2f"),
        delta_col: st.column_config.NumberColumn("Delta", format="%+.2f"),
        "Scenario": st.column_config.TextColumn("Scenario"),
    },
    hide_index=True,
    use_container_width=True,
    height=400,
    disabled=["MG_Family", "Modulgruppe", "Bauteil", "Bauteil (Englisch)", 
              f"Aktuelle IEW eHPV_{m1}", f"Aktuelle IEW eHPV_{m2}", 
              delta_col, "Scenario"],
    key="detailed_table_selector"
)

# Find which row is selected and store it
selected_rows = edited_df[edited_df["_selected"]]
if not selected_rows.empty:
    selected_row = selected_rows.iloc[0]
    # Find the original row in detail dataframe
    original_row = detail[
        (detail["MG_Family"] == selected_row["MG_Family"]) &
        (detail["Modulgruppe"] == selected_row["Modulgruppe"]) &
        (detail["Bauteil"] == selected_row["Bauteil"])
    ].iloc[0]
    
    st.session_state.selected_bauteil_detail = {
        "key": f"{original_row['MG_Family']}|{original_row['Modulgruppe']}|{original_row['Bauteil']}",
        "mg_family": original_row["MG_Family"],
        "modulgruppe": original_row["Modulgruppe"],
        "bauteil": original_row["Bauteil"],
        "bauteil_en": original_row["Bauteil (Englisch)"],
        "iew_m1": original_row[f"Aktuelle IEW eHPV_{m1}"],
        "iew_m2": original_row[f"Aktuelle IEW eHPV_{m2}"],
        "delta": original_row[delta_col],
        "scenario": original_row["Scenario"],
    }
    st.success(f"Selected: {original_row['Bauteil']}")

# --- Detailed AI Analysis ---
st.markdown("---")
st.markdown("### Detailed AI Analysis")

# Context columns for AI
context_column_candidates = [
    "Bauteilkonzept", "Ausprägung",  # Primary fields
    "Hauptbauteile", "Schrauben", "Muttern", "Kontaktiert", "Clipse",
    "Sonstiges", "Erklärung Sonstiges", "Erklaerung Sonstiges",
    "Betriebsmittel", "Beinhaltete Einzelbauteile", "Beinhaltete Prozessschritte", "Montageprozess"
]
available_context_cols = [col for col in context_column_candidates if col in df.columns]

summary_state = st.session_state.setdefault("detailed_ai_summary", {"key": None, "content": None})

if detail.empty:
    st.info("No Bauteile available after applying filters.")
else:
    # Helper functions
    def safe_label(value: object, fallback: str) -> str:
        if pd.isna(value):
            return fallback
        text = str(value).strip()
        return text if text else fallback

    def to_float(value: object) -> float:
        try:
            return float(pd.to_numeric(value, errors="coerce"))
        except (TypeError, ValueError):
            return 0.0

    def collect_attribute_values(vehicle: str, selection: Dict[str, object]):
        mask = df["Fahrzeug"] == vehicle
        modul_value = selection.get("modulgruppe")
        part_value = selection.get("bauteil")
        if not pd.isna(modul_value):
            mask &= df["Modulgruppe"] == modul_value
        if not pd.isna(part_value):
            mask &= df["Bauteil"] == part_value
        subset = df.loc[mask, available_context_cols]
        textual = {}
        for col in available_context_cols:
            if col not in subset.columns:
                continue
            series = subset[col].dropna()
            if series.empty:
                continue
            as_strings = series.astype(str).str.strip()
            clean_values = [val for val in as_strings if val]
            if clean_values:
                textual[col] = clean_values[:10]
        return textual

    def flatten_attribute_values(values: Dict[str, List[str]]) -> Dict[str, str]:
        return {col: "; ".join(items) for col, items in values.items()}

    # Check if we have a selected row from the table
    selected_from_table = st.session_state.get("selected_bauteil_detail")
    
    # Build options for dropdown (fallback)
    options = [None]
    for _, row in detail.iterrows():
        options.append({
            "key": f"{row['MG_Family']}|{row['Modulgruppe']}|{row['Bauteil']}",
            "mg_family": row["MG_Family"],
            "modulgruppe": row["Modulgruppe"],
            "bauteil": row["Bauteil"],
            "bauteil_en": row["Bauteil (Englisch)"],
            "iew_m1": row[f"Aktuelle IEW eHPV_{m1}"],
            "iew_m2": row[f"Aktuelle IEW eHPV_{m2}"],
            "delta": row[delta_col],
            "scenario": row["Scenario"],
        })

    def format_option(option):
        if option is None:
            return "Select a Bauteil for detailed analysis"
        return f"{option['mg_family']} | {option['bauteil']}"

    # Auto-select from table selection or use dropdown
    default_index = 0
    if selected_from_table:
        # Find the matching option
        for i, option in enumerate(options):
            if option and option["key"] == selected_from_table["key"]:
                default_index = i
                break

    selected_option = st.selectbox(
        "Bauteil for AI analysis (or select from table above):",
        options,
        format_func=format_option,
        index=default_index
    )

    # Clear the table selection after using it
    if selected_from_table and "selected_bauteil_detail" in st.session_state:
        del st.session_state["selected_bauteil_detail"]

    if selected_option:
        # Display metrics
        value_m1 = to_float(selected_option["iew_m1"])
        value_m2 = to_float(selected_option["iew_m2"])
        delta_minutes = to_float(selected_option["delta"])

        cols = st.columns(3)
        cols[0].metric(f"{m1} IEW eHPV", f"{value_m1:.2f} min")
        cols[1].metric(f"{m2} IEW eHPV", f"{value_m2:.2f} min")
        cols[2].metric("Delta IEW eHPV", f"{delta_minutes:+.2f} min")

        # Language selection
        language_choice = st.radio("AI response language:", ["Deutsch", "English"], horizontal=True)

        # Collect context and generate analysis
        attrs_m1 = collect_attribute_values(m1, selected_option)
        attrs_m2 = collect_attribute_values(m2, selected_option)

        # Fetch AVO data for the selected part if available
        avo_data_dict = {}
        # Filter merged data by Modulgruppe and Bauteil to get AVO columns
        merged_subset = df[
            (df["Modulgruppe"] == selected_option["modulgruppe"]) &
            (df["Bauteil"] == selected_option["bauteil"])
        ]
        
        if not merged_subset.empty and df_avo is not None:
            avo_columns_to_include = [
                "AVO_BENENNUNG",
                "AVO_AVO_ART",
                "AVO_PLAN_NR",
                "AVO_PRODUCT_POSITION",
                "AVO_PROD_PARTNAME_MAP",
                "AVO_KAROSSERIEANSPRACHE",
                "AVO_TAG_ID",
            ]
            for col in avo_columns_to_include:
                if col not in merged_subset.columns:
                    continue
                values = merged_subset[col].dropna().astype(str).str.strip()
                values = values[values != ""].unique()
                if len(values) > 0:
                    avo_data_dict[col] = "; ".join([str(v) for v in values[:5]])

        context_payload = {
            "part": selected_option["bauteil"],
            "modulgruppe": selected_option["modulgruppe"],
            "delta_minutes": delta_minutes,
            "model_1": {
                "name": m1,
                "iew_ehpv": value_m1,
                "attributes": flatten_attribute_values(attrs_m1),
            },
            "model_2": {
                "name": m2,
                "iew_ehpv": value_m2,
                "attributes": flatten_attribute_values(attrs_m2),
            },
        }

        current_key = (selected_option["key"], language_choice)
        if summary_state.get("key") != current_key:
            summary_state["key"] = current_key
            summary_state["content"] = None

        if st.button("Generate Detailed AI Analysis"):
            with st.spinner("Generating detailed analysis..."):
                summary_state["content"] = generate_ai_analysis(
                    m1=m1, m2=m2,
                    part=selected_option["bauteil"],
                    modulgruppe=selected_option["modulgruppe"],
                    delta_minutes=delta_minutes,
                    language=language_choice,
                    context=context_payload,
                    avo_data=avo_data_dict if avo_data_dict else None
                )

        if summary_state.get("content"):
            st.markdown("#### Detailed Analysis Result")
            st.markdown(summary_state["content"])

        # Show source data
        with st.expander("View Source Data"):
            part_rows = df[
                (df["Fahrzeug"].isin([m1, m2]))
                & (df["Modulgruppe"] == selected_option["modulgruppe"])
                & (df["Bauteil"] == selected_option["bauteil"])
            ]
            if not part_rows.empty:
                st.dataframe(part_rows, use_container_width=True)

# Navigation back
st.markdown("---")
if st.button("Back to Summary"):
    st.switch_page("pages/3_General_Summary.py")
