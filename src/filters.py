"""내 조건에 맞는 공고만 남긴다."""
from __future__ import annotations

import logging
import re
from datetime import date

from .models import Listing, pick

log = logging.getLogger(__name__)


def _haystack(item: Listing) -> str:
    return f"{item.title} {item.region} {item.status} {item.category}"


def _kind(item: Listing) -> str:
    """임대 유형·주택 형태. 제목에 안 적히고 원본 응답에만 있는 경우가 많다."""
    return f"{pick(item.raw, 'suplyTyNm', 'AIS_TP_CD_NM')} {pick(item.raw, 'houseTyNm')}"


def _for_youth(title: str) -> bool:
    # '청년안심주택'은 신혼부부만 모집해도 붙는 사업 이름이라 대상으로 치지 않는다.
    title = title.replace("청년안심주택", "")
    return "청년" in title or "대학생" in title


def _affordable(item: Listing, cfg: dict) -> bool:
    """보증금·월세가 둘 다 상한 이하인가. 0 이나 빈 값은 '안 적힘'이라 통과시킨다."""
    def ok(row: dict) -> bool:
        for limit, key in (("max_deposit", "rentGtn"), ("max_rent", "mtRntchrg")):
            amount = pick(row, key)
            if cfg.get(limit) and amount.isdigit() and int(amount) > cfg[limit]:
                return False
        return True
    return any(ok(row) for row in item.raw.get("_rows") or [item.raw])


def title_key(title: str) -> str:
    """'[정정공고]서울번동3 행복주택' 과 '서울번동3 행복주택' 을 같은 공고로 본다."""
    return re.sub(r"\[[^\]]*\]|\s+", "", title)


def matches(item: Listing, cfg: dict, twins: dict[str, list[Listing]] | None = None) -> bool:
    """내 조건에 맞는가. 마감 여부는 보지 않는다 — 호출자가 판단한다.

    twins: 제목(title_key)별 마이홈 공고. LH 목록에는 자치구와 금액이 없어서,
    같은 공고가 마이홈에 있으면 그쪽이 하나라도 통과해야 LH 공고도 통과시킨다.
    """
    if item.source == "lh_notice" and twins:
        same = twins.get(title_key(item.title))
        if same and not any(matches(t, cfg) for t in same):
            return False

    # 유형은 단어가 아니라 카테고리로 거른다. '분양'을 제외어로 넣으면
    # '분양전환공공임대' 같은 임대 공고까지 같이 날아간다.
    if item.category in (cfg.get("exclude_categories") or []):
        return False

    haystack = _haystack(item)
    checked = f"{haystack} {_kind(item)}"
    for phrase in cfg.get("keep_phrases") or []:
        checked = checked.replace(phrase, " ")
    exclude = [s for s in (cfg.get("exclude_keywords") or []) if s]
    if any(word in checked for word in exclude):
        return False

    unless_youth = cfg.get("exclude_unless_youth") or []
    if any(word in item.title for word in unless_youth) and not _for_youth(item.title):
        return False

    if not _affordable(item, cfg):
        return False

    # 지역 정보가 아예 없는 공고는 지역 필터로 버리지 않는다. 청년전세임대처럼
    # 전국 단위로 뜨는 공고가 여기 해당하는데, 오히려 가장 놓치면 안 되는 것들이다.
    region_include = [s for s in (cfg.get("region_include") or []) if s]
    if region_include and item.region and not any(word in haystack for word in region_include):
        return False

    # 자치구까지 적힌 공고만 구 목록으로 거른다. 시·도만 있는 공고(전국 전세임대,
    # LH 목록)는 어느 구인지 알 수 없으므로 통과시킨다 — 위 region 규칙과 같은 사상.
    districts = [s for s in (cfg.get("district_include") or []) if s]
    if districts and _DISTRICT.search(item.region) and not any(d in item.region for d in districts):
        return False
    return True


_DISTRICT = re.compile(r"\S+구\b")


def is_highlight(item: Listing, cfg: dict) -> bool:
    highlight = [s for s in (cfg.get("highlight_keywords") or []) if s]
    return any(word in _haystack(item) for word in highlight)


def apply_filters(changes: list[tuple[Listing, str]], cfg: dict,
                  twins: dict[str, list[Listing]] | None = None) -> list[tuple[Listing, str]]:
    skip_closed = bool(cfg.get("skip_closed", True))
    notify_on_update = bool(cfg.get("notify_on_update", True))
    today = date.today().isoformat()

    kept: list[tuple[Listing, str]] = []
    for item, change in changes:
        if change == "updated" and not notify_on_update:
            continue

        if not matches(item, cfg, twins):
            continue

        # 마감일을 못 읽은 공고는 버리지 않는다 (놓치는 것보다 낫다).
        if skip_closed and item.apply_end and item.apply_end < today:
            continue

        item.highlight = is_highlight(item, cfg)
        kept.append((item, change))

    log.info("필터: %s건 중 %s건 통과", len(changes), len(kept))
    return kept
