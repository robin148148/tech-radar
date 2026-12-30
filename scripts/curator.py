"""
Tech Radar - AI Curator Module.

Sử dụng Gemini API (google-genai, model gemini-2.5-flash) với structured JSON
để lọc rác, chấm điểm (1-10), chỉ giữ mục >= 7, phân loại 4 nhóm và tóm tắt
tiếng Việt thực chiến. Có chế độ fallback an toàn khi thiếu GEMINI_API_KEY.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from collections import defaultdict
from typing import Any

logger = logging.getLogger("tech_radar.curator")

VALID_CATEGORIES = (
    "Thiết kế Xây dựng & CAD",
    "Repo/Code",
    "Phần mềm miễn phí",
    "AI Skills",
    "Mẹo & Thủ thuật",
)

VALID_SOURCES = ("GitHub", "Reddit", "HN", "Dev.to", "RSS")

CATEGORY_ALIASES = {
    "thiết kế xây dựng & cad": "Thiết kế Xây dựng & CAD",
    "thiet ke xay dung & cad": "Thiết kế Xây dựng & CAD",
    "xây dựng": "Thiết kế Xây dựng & CAD",
    "cad": "Thiết kế Xây dựng & CAD",
    "bim": "Thiết kế Xây dựng & CAD",
    "cad/bim": "Thiết kế Xây dựng & CAD",
    "aec": "Thiết kế Xây dựng & CAD",
    "repo/code": "Repo/Code",
    "repo": "Repo/Code",
    "code": "Repo/Code",
    "phần mềm miễn phí": "Phần mềm miễn phí",
    "phan mem mien phi": "Phần mềm miễn phí",
    "foss": "Phần mềm miễn phí",
    "free software": "Phần mềm miễn phí",
    "ai skills": "AI Skills",
    "ai skill": "AI Skills",
    "ai": "AI Skills",
    "mẹo & thủ thuật": "Mẹo & Thủ thuật",
    "meo & thu thuat": "Mẹo & Thủ thuật",
    "tips": "Mẹo & Thủ thuật",
    "thủ thuật": "Mẹo & Thủ thuật",
}

CAD_AEC_KEYWORDS = (
    "zwcad",
    "autocad",
    "adscivil",
    "civil 3d",
    "civil3d",
    "autolisp",
    "visual lisp",
    "ezdxf",
    "dxf",
    "dwg",
    "revit",
    "bricscad",
    "freecad",
    "openbim",
    "ifcopenshell",
    "qgis",
    "cad-xay-dung",
    "civil engineering",
    "civilengineering",
    "bim ",
    " bim",
    "cad ",
    " cad",
    "autodesk",
    "keanw",
    "road design",
    "highway",
    "structural engineering",
)

AI_KEYWORDS = (
    "mcp",
    "agent",
    "skill",
    "llm",
    "prompt",
    "claude",
    "gemini",
    "openai",
    "ollama",
    "rag",
    "copilot",
    "ai-",
    "chatgpt",
    "localllama",
)
FOSS_KEYWORDS = (
    "self-hosted",
    "selfhosted",
    "open-source",
    "opensource",
    "free-software",
    "foss",
    "alternative to",
    "desktop app",
    "cross-platform",
    "docker",
)
TIPS_KEYWORDS = (
    "tip",
    "trick",
    "guide",
    "how to",
    "tutorial",
    "productivity",
    "workflow",
    "cheatsheet",
    "cheat sheet",
    "lesson",
    "best practice",
    "handbook",
)


def _is_cad_aec_item(item: dict[str, Any]) -> bool:
    """Nhận diện ứng viên thuộc chủ đề ưu tiên Thiết kế Xây dựng, CAD/BIM, MCP kết nối CAD."""
    if item.get("priority_topic"):
        return True
    text = f" {item.get('title', '')} {item.get('description', '')} {' '.join(item.get('tags', []))} ".lower()
    return any(k in text for k in CAD_AEC_KEYWORDS)


def _priority_score(item: dict[str, Any]) -> float:
    """Tính điểm ưu tiên thô để chọn tối đa ứng viên tốt nhất trước khi gọi AI."""
    votes = max(0, int(item.get("stars_or_votes") or 0))
    source = item.get("source", "RSS")

    # Chuẩn hóa theo nguồn để GitHub nghìn sao không đè bẹp HN/Dev.to/RSS
    if source == "GitHub":
        base = math.log10(votes + 10) * 2.2
    elif source == "HN":
        base = math.log10(votes + 10) * 2.8
    elif source == "Reddit":
        base = math.log10(votes + 10) * 2.5
    elif source == "Dev.to":
        base = math.log10(votes + 10) * 2.7
    else:
        base = 3.5 + math.log10(votes + 10) * 0.8

    text = f" {item.get('title', '')} {item.get('description', '')} {' '.join(item.get('tags', []))} ".lower()
    bonus = 0.0
    is_cad = _is_cad_aec_item(item)
    if is_cad:
        bonus += 4.0
        if any(k in text for k in ("mcp", "agent", "llm", "ai", "claude", "gemini")):
            bonus += 2.0
    if any(k in text for k in AI_KEYWORDS):
        bonus += 1.2
    if any(k in text for k in FOSS_KEYWORDS):
        bonus += 0.9
    if any(k in text for k in TIPS_KEYWORDS):
        bonus += 0.7
    if len(item.get("description") or "") >= 40:
        bonus += 0.5
    return base + bonus


def select_top_candidates(candidates: list[dict[str, Any]], max_candidates: int = 45) -> list[dict[str, Any]]:
    """Lọc thô tối đa max_candidates ứng viên tiềm năng nhất, luôn ưu tiên nhóm Thiết kế Xây dựng & CAD."""
    if len(candidates) <= max_candidates:
        return sorted(candidates, key=_priority_score, reverse=True)

    selected: list[dict[str, Any]] = []
    selected_ids: set[str] = set()

    # Dành tối đa 18 suất ưu tiên hàng đầu cho chủ đề Thiết kế Xây dựng / CAD / BIM / MCP kết nối CAD
    cad_items = [c for c in candidates if _is_cad_aec_item(c)]
    cad_items.sort(key=_priority_score, reverse=True)
    cad_quota = min(18, max_candidates // 2)
    for item in cad_items[:cad_quota]:
        if item["id"] not in selected_ids and len(selected) < max_candidates:
            selected.append(item)
            selected_ids.add(item["id"])

    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in candidates:
        if item["id"] not in selected_ids:
            by_source[item.get("source", "RSS")].append(item)

    for src in by_source:
        by_source[src].sort(key=_priority_score, reverse=True)

    # Round-robin giai đoạn đầu để đảm bảo đa dạng nguồn
    active_sources = list(by_source.keys())
    remaining_slots = max(0, max_candidates - len(selected))
    per_source_quota = max(3, remaining_slots // max(1, len(active_sources)))
    for src in active_sources:
        for item in by_source[src][:per_source_quota]:
            if item["id"] not in selected_ids and len(selected) < max_candidates:
                selected.append(item)
                selected_ids.add(item["id"])

    # Lấp đầy các slot còn lại bằng ứng viên điểm cao nhất toàn cục
    if len(selected) < max_candidates:
        remaining = [c for c in candidates if c["id"] not in selected_ids]
        remaining.sort(key=_priority_score, reverse=True)
        for item in remaining:
            if len(selected) >= max_candidates:
                break
            selected.append(item)
            selected_ids.add(item["id"])

    return selected


def _normalize_category(raw_cat: str | None, fallback_item: dict[str, Any]) -> str:
    """Chuẩn hóa danh mục về đúng 1 trong 4 nhóm bắt buộc."""
    if raw_cat:
        cleaned = raw_cat.strip()
        if cleaned in VALID_CATEGORIES:
            return cleaned
        mapped = CATEGORY_ALIASES.get(cleaned.lower())
        if mapped:
            return mapped
    return _infer_category_heuristic(fallback_item)


def _infer_category_heuristic(item: dict[str, Any]) -> str:
    """Phân loại dự phòng dựa trên từ khóa và nguồn."""
    if _is_cad_aec_item(item):
        return "Thiết kế Xây dựng & CAD"
    text = f"{item.get('title', '')} {item.get('description', '')} {' '.join(item.get('tags', []))}".lower()
    source = item.get("source", "")

    if any(k in text for k in AI_KEYWORDS):
        return "AI Skills"
    if any(k in text for k in TIPS_KEYWORDS) or source == "Dev.to":
        return "Mẹo & Thủ thuật"
    if any(k in text for k in FOSS_KEYWORDS):
        return "Phần mềm miễn phí"
    if source == "GitHub":
        return "Repo/Code"
    return "Mẹo & Thủ thuật"


def _clean_tags(raw_tags: Any, fallback_tags: list[str]) -> list[str]:
    """Chuẩn hóa mảng tags (tối đa 3 từ khóa ngắn gọn)."""
    tags_list: list[str] = []
    if isinstance(raw_tags, list):
        tags_list = [str(t).strip() for t in raw_tags if str(t).strip()]
    elif isinstance(raw_tags, str):
        tags_list = [t.strip() for t in raw_tags.split(",") if t.strip()]

    if not tags_list:
        tags_list = [str(t).strip() for t in fallback_tags if str(t).strip()]

    deduped: list[str] = []
    seen_lower: set[str] = set()
    for t in tags_list:
        clean = re.sub(r"^#+", "", t).strip()[:24]
        if clean and clean.lower() not in seen_lower:
            seen_lower.add(clean.lower())
            deduped.append(clean)
        if len(deduped) >= 3:
            break
    return deduped


def _build_gemini_prompt(candidates: list[dict[str, Any]], min_score: int) -> str:
    """Xây dựng prompt chấm điểm và biên tập tiếng Việt chuẩn JSON."""
    compact_candidates = [
        {
            "id": c["id"],
            "title": c["title"],
            "url": c["url"],
            "source": c["source"],
            "stars_or_votes": c["stars_or_votes"],
            "tags": c.get("tags", [])[:4],
            "description": (c.get("description") or "")[:360],
        }
        for c in candidates
    ]

    return f"""Bạn là Biên tập viên Công nghệ cấp cao cho hệ thống "Tech Radar" dành cho kỹ sư thiết kế xây dựng công trình, hạ tầng giao thông, lập trình viên và người ứng dụng AI tại Việt Nam.

Nhiệm vụ của bạn là thẩm định danh sách ứng viên JSON bên dưới:
1. LOẠI BỎ toàn bộ tin rác, quảng cáo trá hình, tin drama/chính trị, bài than phiền thiếu giải pháp, hoặc nội dung quá sơ sài không có giá trị thực hành.
2. CHẤM ĐIỂM `score` (số nguyên từ 1 đến 10) dựa trên: tính hữu ích thực tế, độ mới/độc đáo, chất lượng kỹ thuật, và khả năng áp dụng ngay.
   - ĐẶC BIỆT ƯU TIÊN (+1 đến +2 điểm thực tiễn, miễn là có giá trị kỹ thuật thật) cho các dự án/công cụ về **Thiết kế xây dựng công trình, cầu đường, BIM, GIS và MCP Server / AI tự động hóa kết nối ZWCAD, AutoCAD, ADSCivil, Civil 3D, Revit, FreeCAD, BricsCAD, QGIS, AutoLISP, DXF/DWG**.
3. CHỈ GIỮ LẠI các mục đạt `score >= {min_score}`.
4. PHÂN LOẠI CHÍNH XÁC mỗi mục được giữ lại vào ĐÚNG 1 trong 5 nhóm sau:
   - "Thiết kế Xây dựng & CAD" (MCP kết nối AutoCAD/ZWCAD/Revit/FreeCAD/QGIS, tự động hóa bản vẽ DWG/DXF/AutoLISP, phần mềm/công cụ thiết kế công trình, cầu đường, ADSCivil, Civil 3D, BIM/IFC)
   - "Repo/Code" (thư viện, framework, mã nguồn, CLI tool, boilerplate cho lập trình viên)
   - "Phần mềm miễn phí" (ứng dụng FOSS, công cụ self-hosted, phần mềm desktop/web miễn phí dùng ngay)
   - "AI Skills" (AI agent skills, MCP server tổng quát, prompt/workflow AI, công cụ LLM/local AI)
   - "Mẹo & Thủ thuật" (bài hướng dẫn thực chiến, mẹo tăng năng suất, kinh nghiệm tối ưu hệ thống)
5. VIẾT TIẾNG VIỆT tự nhiên, sắc bén, chuyên nghiệp:
   - `summary_vi`: 2-3 câu súc tích giải thích công cụ/bài viết làm gì và giải quyết bài toán cụ thể nào.
   - `use_case_vi`: 1 câu gợi ý tình huống ứng dụng thực tế ngay trong công việc thiết kế công trình / CAD / dự án kỹ thuật.
   - `tags`: mảng tối đa 3 từ khóa ngắn gọn, không dấu `#`.

ĐỊNH DẠNG ĐẦU RA BẮT BUỘC (chỉ trả về JSON hợp lệ theo cấu trúc này):
{{
  "items": [
    {{
      "id": "giữ nguyên id từ ứng viên đầu vào",
      "title": "tên gọn gàng, rõ ràng",
      "category": "Thiết kế Xây dựng & CAD | Repo/Code | Phần mềm miễn phí | AI Skills | Mẹo & Thủ thuật",
      "score": 8,
      "summary_vi": "2-3 câu tiếng Việt súc tích...",
      "use_case_vi": "1 câu gợi ý ứng dụng thực tế...",
      "tags": ["tag1", "tag2", "tag3"]
    }}
  ]
}}

DANH SÁCH ỨNG VIÊN ĐẦU VÀO ({len(compact_candidates)} mục):
{json.dumps(compact_candidates, ensure_ascii=False)}
"""


def _parse_json_response(raw_text: str) -> list[dict[str, Any]]:
    """Phân tích JSON từ phản hồi AI, hỗ trợ cả mảng hoặc object có khóa items."""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            data = json.loads(text[start : end + 1])
        else:
            raise
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("items", "results", "data", "curated"):
            if isinstance(data.get(key), list):
                return [x for x in data[key] if isinstance(x, dict)]
    return []


DEFAULT_OPENROUTER_MODELS = (
    # Tầng 2A: Miễn phí ($0) — ưu tiên gọi trước
    "openrouter/free",
    "google/gemma-4-31b-it:free",
    # Tầng 2B: Dự phòng trả phí siêu rẻ (~$0.0005-$0.001/lần) — đảm bảo 100% uptime
    "google/gemini-2.5-flash-lite",
    "openai/gpt-4o-mini",
)


def _call_openrouter_fallback(
    prompt: str,
    api_key: str,
    models: list[str] | tuple[str, ...] = DEFAULT_OPENROUTER_MODELS,
    app_title: str = "Tech Radar",
    app_referer: str = "https://github.com/robin148148/tech-radar",
) -> tuple[str, str]:
    """Gọi OpenRouter (chuẩn OpenAI) làm tầng dự phòng khi toàn bộ model Gemini lỗi."""
    import requests

    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": app_referer,
        "X-Title": app_title,
    }
    last_exc: Exception | None = None

    for m_name in models:
        for attempt in range(1, 3):
            payload: dict[str, Any] = {
                "model": m_name,
                "messages": [
                    {
                        "role": "system",
                        "content": "Bạn là biên tập viên AI. Luôn trả về đúng một đối tượng JSON hợp lệ, không kèm giải thích ngoài JSON.",
                    },
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.2,
            }
            if attempt == 1:
                payload["response_format"] = {"type": "json_object"}
            try:
                logger.info(
                    "Calling OpenRouter fallback (%s, attempt %d/2)...",
                    m_name,
                    attempt,
                )
                resp = requests.post(url, headers=headers, json=payload, timeout=120)
                if resp.status_code == 400 and attempt == 1 and "response_format" in payload:
                    logger.warning(
                        "OpenRouter model '%s' rejected response_format (400). Retrying without response_format...",
                        m_name,
                    )
                    continue
                if resp.status_code in (429, 500, 502, 503, 504):
                    err_msg = f"HTTP {resp.status_code}: {resp.text[:300]}"
                    last_exc = RuntimeError(err_msg)
                    if attempt < 2:
                        logger.warning("OpenRouter '%s' transient error (%s). Retrying in 10s...", m_name, err_msg)
                        time.sleep(10)
                        continue
                    logger.warning("OpenRouter '%s' failed (%s). Trying next model...", m_name, err_msg)
                    break
                resp.raise_for_status()
                body = resp.json()
                choices = body.get("choices") or []
                content = ""
                if choices and isinstance(choices[0], dict):
                    content = str((choices[0].get("message") or {}).get("content") or "").strip()
                if not content:
                    raise RuntimeError(f"Empty content from OpenRouter model '{m_name}'")
                served_model = str(body.get("model") or m_name)
                return content, served_model
            except Exception as exc:
                last_exc = exc
                if _is_transient_error(exc) and attempt < 2:
                    logger.warning("OpenRouter '%s' transient error (%s). Retrying in 10s...", m_name, exc)
                    time.sleep(10)
                    continue
                logger.warning("OpenRouter '%s' failed (%s). Trying next model...", m_name, exc)
                break

    raise last_exc or RuntimeError("All OpenRouter fallback models failed.")


def fallback_curate(
    candidates: list[dict[str, Any]],
    min_score: int = 7,
    max_items: int = 24,
) -> list[dict[str, Any]]:
    """Chế độ dự phòng an toàn khi thiếu GEMINI_API_KEY hoặc API gặp sự cố."""
    selected = select_top_candidates(candidates, max_candidates=max_items)
    curated: list[dict[str, Any]] = []

    use_case_templates = {
        "Thiết kế Xây dựng & CAD": "Kết nối AI/MCP hoặc tự động hóa thao tác bản vẽ trên ZWCAD, AutoCAD, ADSCivil, Civil 3D và quy trình thiết kế công trình.",
        "Repo/Code": "Tham khảo mã nguồn hoặc tích hợp trực tiếp vào dự án cá nhân để rút ngắn thời gian phát triển.",
        "Phần mềm miễn phí": "Cài đặt thử nghiệm hoặc tự triển khai (self-host) để thay thế các phần mềm trả phí hằng ngày.",
        "AI Skills": "Kết hợp vào quy trình làm việc với AI Agent hoặc MCP để tự động hóa các tác vụ lặp lại.",
        "Mẹo & Thủ thuật": "Áp dụng ngay các bước hướng dẫn trong bài để tối ưu quy trình làm việc và hiệu suất kỹ thuật.",
    }

    for idx, item in enumerate(selected):
        category = _infer_category_heuristic(item)
        # Chấm điểm heuristic ổn định từ min_score đến 9
        votes = int(item.get("stars_or_votes") or 0)
        if votes >= 500 or idx < 4:
            score = 9
        elif votes >= 100 or idx < 12:
            score = 8
        else:
            score = max(7, min_score)

        raw_desc = (item.get("description") or "").strip()
        if raw_desc:
            summary_vi = f"[Chế độ lọc thô - chưa qua Gemini AI] {raw_desc}"
        else:
            summary_vi = (
                f"[Chế độ lọc thô - chưa qua Gemini AI] Mục nổi bật từ {item.get('source', 'RSS')} "
                f"với tiêu đề '{item.get('title', '')}'."
            )

        curated.append(
            {
                "id": item["id"],
                "title": item["title"],
                "url": item["url"],
                "source": item["source"] if item["source"] in VALID_SOURCES else "RSS",
                "category": category,
                "score": score,
                "stars_or_votes": votes,
                "summary_vi": summary_vi,
                "use_case_vi": use_case_templates[category],
                "tags": _clean_tags(item.get("tags"), [category]),
                "published_at": item["published_at"],
                "fetched_at": item["fetched_at"],
                "is_curated": False,
            }
        )

    curated.sort(key=lambda x: (x["score"], x["stars_or_votes"]), reverse=True)
    return curated


def _is_transient_error(exc: Exception) -> bool:
    """Nhận diện lỗi tạm thời (503 quá tải, 429 rate-limit, timeout mạng) nên retry."""
    msg = str(exc).lower()
    transient_markers = (
        "503",
        "429",
        "500",
        "502",
        "504",
        "unavailable",
        "resource_exhausted",
        "deadline_exceeded",
        "overloaded",
        "high demand",
        "timeout",
        "timed out",
        "connection",
    )
    return any(marker in msg for marker in transient_markers)


def curate_items(
    candidates: list[dict[str, Any]],
    config: dict[str, Any],
    force_fallback: bool = False,
) -> tuple[list[dict[str, Any]] | None, bool]:
    """
    Điều phối lọc thô -> gọi Gemini AI (retry + fallback model) hoặc fallback cục bộ.
    Trả về:
      - (items, True): Gemini AI biên tập thành công.
      - (items, False): Chế độ fallback cục bộ (không có GEMINI_API_KEY hoặc --no-ai).
      - (None, False): Có GEMINI_API_KEY nhưng tất cả model Gemini đều lỗi (giữ nguyên data/ cũ, không ghi đè rác).
    """
    if not candidates:
        return [], True

    cur_cfg = config.get("curation", {})
    model_name = cur_cfg.get("model", "gemini-3.8-flash")
    fallback_models = cur_cfg.get("fallback_models", ["gemini-3.6-flash", "gemini-3.5-flash-lite"])
    models_to_try = list(dict.fromkeys([model_name] + list(fallback_models)))
    max_retries = max(1, int(cur_cfg.get("max_retries_per_model", 3)))
    max_candidates = int(cur_cfg.get("max_candidates", 45))
    min_score = int(cur_cfg.get("min_score", 7))

    shortlist = select_top_candidates(candidates, max_candidates=max_candidates)
    logger.info("Pre-filtered %d -> %d top candidates for curation.", len(candidates), len(shortlist))

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    openrouter_models = list(cur_cfg.get("openrouter_models", DEFAULT_OPENROUTER_MODELS))

    if force_fallback or (not api_key and not openrouter_key):
        reason = "--no-ai flag" if force_fallback else "missing GEMINI_API_KEY and OPENROUTER_API_KEY"
        logger.warning("Running in safe fallback mode (%s). Output items will have is_curated=false.", reason)
        return fallback_curate(shortlist, min_score=min_score), False

    try:
        prompt = _build_gemini_prompt(shortlist, min_score=min_score)
        raw_text = ""
        used_provider = ""
        gemini_exc: Exception | None = None

        if api_key:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=api_key)
            response = None
            used_model = model_name
            retry_delays = (5, 15, 30)

            for m_name in models_to_try:
                for attempt in range(1, max_retries + 1):
                    try:
                        logger.info(
                            "Calling Gemini API (%s, attempt %d/%d) with %d candidates...",
                            m_name,
                            attempt,
                            max_retries,
                            len(shortlist),
                        )
                        response = client.models.generate_content(
                            model=m_name,
                            contents=prompt,
                            config=types.GenerateContentConfig(
                                response_mime_type="application/json",
                                temperature=0.2,
                            ),
                        )
                        used_model = m_name
                        break
                    except Exception as model_exc:
                        gemini_exc = model_exc
                        if _is_transient_error(model_exc) and attempt < max_retries:
                            wait_s = retry_delays[min(attempt - 1, len(retry_delays) - 1)]
                            logger.warning(
                                "Model '%s' hit transient error (%s). Retrying in %ds...",
                                m_name,
                                model_exc,
                                wait_s,
                            )
                            time.sleep(wait_s)
                            continue
                        logger.warning(
                            "Model '%s' failed (%s). Trying next fallback model if available...",
                            m_name,
                            model_exc,
                        )
                        break
                if response is not None:
                    break

            if response is not None:
                raw_text = response.text or ""
                used_provider = f"Gemini ({used_model})"
                logger.info("Gemini API succeeded using model '%s'.", used_model)

        if not raw_text:
            if openrouter_key:
                logger.warning("Gemini unavailable (%s). Falling back to OpenRouter...", gemini_exc or "no GEMINI_API_KEY")
                raw_text, or_model = _call_openrouter_fallback(
                    prompt=prompt,
                    api_key=openrouter_key,
                    models=openrouter_models,
                    app_title="Tech Radar",
                    app_referer="https://github.com/robin148148/tech-radar",
                )
                used_provider = f"OpenRouter ({or_model})"
                logger.info("OpenRouter API succeeded using model '%s'.", or_model)
            else:
                raise gemini_exc or RuntimeError("All configured Gemini models failed and OPENROUTER_API_KEY is not set.")

        raw_ai_items = _parse_json_response(raw_text)
        by_id = {c["id"]: c for c in shortlist}
        by_url = {c["url"]: c for c in shortlist}

        curated: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        for ai_item in raw_ai_items:
            raw_id = str(ai_item.get("id") or "").strip()
            raw_url = str(ai_item.get("url") or "").strip()
            orig = by_id.get(raw_id) or by_url.get(raw_url)
            if not orig or orig["id"] in seen_ids:
                continue

            try:
                score = int(round(float(ai_item.get("score", 0))))
            except (TypeError, ValueError):
                score = 0

            if score < min_score:
                continue
            score = min(10, max(min_score, score))

            summary_vi = str(ai_item.get("summary_vi") or "").strip()
            use_case_vi = str(ai_item.get("use_case_vi") or "").strip()
            if not summary_vi:
                summary_vi = orig.get("description") or orig["title"]
            if not use_case_vi:
                use_case_vi = "Tham khảo và áp dụng trực tiếp vào công việc kỹ thuật hằng ngày."

            category = _normalize_category(ai_item.get("category"), orig)
            title = str(ai_item.get("title") or orig["title"]).strip()[:200]
            tags = _clean_tags(ai_item.get("tags"), orig.get("tags", []))

            curated.append(
                {
                    "id": orig["id"],
                    "title": title,
                    "url": orig["url"],
                    "source": orig["source"] if orig["source"] in VALID_SOURCES else "RSS",
                    "category": category,
                    "score": score,
                    "stars_or_votes": int(orig.get("stars_or_votes") or 0),
                    "summary_vi": summary_vi,
                    "use_case_vi": use_case_vi,
                    "tags": tags,
                    "published_at": orig["published_at"],
                    "fetched_at": orig["fetched_at"],
                    "is_curated": True,
                }
            )
            seen_ids.add(orig["id"])

        curated.sort(key=lambda x: (x["score"], x["stars_or_votes"]), reverse=True)
        logger.info("AI (%s) curated %d items with score >= %d.", used_provider, len(curated), min_score)
        return curated, True

    except Exception as exc:
        logger.error(
            "All AI providers (Gemini + OpenRouter) failed (%s). Preserving existing curated data without overwriting with raw fallback.",
            exc,
        )
        return None, False
