"""API 키 없이 핵심 로직(저장 → 변경판정 → 중복방지 → 필터)을 검증한다.

사용: python scripts/selftest.py
임시 DB(data/selftest.db)를 쓰고 끝나면 지운다. 실제 DB는 건드리지 않는다.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import store  # noqa: E402
from src.collectors.myhome_api import _merge_areas, _to_listing  # noqa: E402
from src import config  # noqa: E402
from src.filters import apply_filters, matches, title_key  # noqa: E402
from src.models import Listing, norm_date  # noqa: E402
from src.notify import send  # noqa: E402

failures: list[str] = []


def check(label: str, actual, expected) -> None:
    if actual == expected:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label}: {actual!r} != {expected!r}")
        failures.append(label)


def make(source_id: str, title: str, **kw) -> Listing:
    base = dict(region="서울특별시", category="임대", apply_end="2099-12-31", url="https://example.com/x")
    base.update(kw)
    return Listing(source="test", source_id=source_id, title=title, **base)


def main() -> int:
    store.DB_PATH = Path(__file__).resolve().parent.parent / "data" / "selftest.db"
    store.DB_PATH.unlink(missing_ok=True)
    con = store.connect()

    print("날짜 정규화")
    check("20250103", norm_date("20250103"), "2025-01-03")
    check("2025.01.03", norm_date("2025.01.03"), "2025-01-03")
    check("빈 값", norm_date(None), "")
    check("이상한 값", norm_date("추후공지"), "")

    # 대기열의 기준은 '저장했는가'가 아니라 '알림을 보냈는가'다.
    # mark_notified 를 호출해야만 대기열에서 빠진다.
    print("\n신규 판정")
    a = make("A1", "행복주택 청년 입주자 모집")
    changes = store.upsert_many(con, [a])
    check("처음 보면 new", [c for _, c in changes], ["new"])

    print("\n전송 실패 시 재시도")
    changes = store.upsert_many(con, [a])
    check("아직 안 보냈으면 계속 대기열에 남음", [c for _, c in changes], ["new"])

    print("\n중복 방지")
    store.mark_notified(con, [a])
    changes = store.upsert_many(con, [a])
    check("알림 후 같은 내용은 무시", changes, [])

    print("\n변경 판정")
    changed = make("A1", "행복주택 청년 입주자 모집", apply_end="2100-01-31")
    changes = store.upsert_many(con, [changed])
    check("마감일이 바뀌면 updated", [c for _, c in changes], ["updated"])

    changes = store.upsert_many(con, [changed])
    check("변경분 전송 실패도 다시 잡힘", [c for _, c in changes], ["updated"])

    store.mark_notified(con, [changed])
    changes = store.upsert_many(con, [changed])
    check("변경분 알림 후에는 안 잡힘", changes, [])

    print("\n필터")
    cfg = {
        "region_include": ["서울"],
        "exclude_keywords": ["상가"],
        "highlight_keywords": ["청년"],
        "skip_closed": True,
        "notify_on_update": True,
    }
    pool = [
        (make("B1", "청년 매입임대 모집"), "new"),
        (make("B2", "부산 신혼부부 임대", region="부산광역시"), "new"),
        (make("B3", "근린생활시설 상가 공급"), "new"),
        (make("B4", "마감된 공고", apply_end="2000-01-01"), "new"),
        (make("B5", "마감일 미상 공고", apply_end=""), "new"),
    ]
    kept = apply_filters(pool, cfg)
    check("통과한 공고", sorted(i.source_id for i, _ in kept), ["B1", "B5"])
    check("청년 공고는 강조", next(i.highlight for i, _ in kept if i.source_id == "B1"), True)
    check("강조어 없으면 일반", next(i.highlight for i, _ in kept if i.source_id == "B5"), False)

    # 마이홈은 전국 공고를 시·도마다 같은 키로 1행씩 준다. 덮어쓰면 서울 행이 사라진다.
    print("\n마이홈 지역 병합")
    rows = [{"pblancId": "19631", "houseSn": 0, "pblancNm": "2026년 청년 전세임대 1순위", "brtcNm": b,
             "endDe": "20991231"} for b in ("인천광역시", "서울특별시", "부산광역시")]
    merged = _merge_areas([_to_listing(r) for r in rows])
    check("한 건으로 합침", len(merged), 1)
    check("모든 지역 보존", merged[0].region, "인천광역시, 서울특별시, 부산광역시")
    check("원본 행 전부 보관", len(merged[0].raw["_rows"]), 3)
    check("서울 조건 통과", len(apply_filters([(merged[0], "new")], cfg)), 1)

    print("\n자치구 필터")
    dcfg = {**cfg, "district_include": ["동작구", "관악구"]}
    pool = [
        (make("D1", "행복주택", region="서울특별시 동작구"), "new"),
        (make("D2", "행복주택", region="서울특별시 노원구"), "new"),
        (make("D3", "매입임대", region="서울특별시 노원구, 서울특별시 관악구"), "new"),
        (make("D4", "LH 공고", region="서울특별시"), "new"),
        (merged[0], "new"),
    ]
    kept = apply_filters(pool, dcfg)
    check("목록 밖 구만 탈락, 구 없는 공고는 통과",
          sorted(i.source_id for i, _ in kept), ["19631-0", "D1", "D3", "D4"])

    print("\n내 조건 (실제 filters.yaml)")
    def mine(title: str, twins=None, source="test", **kw) -> bool:
        item = make("M", title, **kw)
        item.source = source
        return matches(item, config.FILTERS, twins)
    for title, want in [
        ("26년 4차 청년 매입임대주택 예비입주자 모집공고", True),
        ("2026년 3차 청년안심주택(공공임대) 입주자 모집공고", True),
        ("강서염창 통합공공임대주택 최초 입주자 모집공고", True),
        ("청년·신혼부부 매입임대주택 모집공고", True),
        ("2026년 하반기 신혼·신생아 매입임대주택Ⅱ 모집공고", False),
        ("청년안심주택 신혼부부형 추가모집공고", False),
        ("2026 다자녀 전세임대 입주자 모집 공고", False),
        ("자립준비청년 청년 매입임대주택 우선공급 모집공고", False),
        ("청년예술인주택 잔여세대 모집 공고", False),
        ("2027년 희망돌보미 모집공고문", False),
        ("제52차 장기전세주택 입주자 모집공고", False),
        ("2026년 청년 전세임대 1순위 입주자 수시모집", False),
        ("50년 공공임대주택 예비입주자 모집", False),
    ]:
        check(title, mine(title), want)
    check("유형이 원본에만 있어도 제외", mine("예비입주자 모집", raw={"suplyTyNm": "국민임대"}), False)
    check("보증금 1,000만/월 40만은 통과", mine("행복주택", raw={"rentGtn": 10000000, "mtRntchrg": 400000}), True)
    check("월세만 맞으면 제외", mine("행복주택", raw={"rentGtn": 46500000, "mtRntchrg": 225000}), False)
    check("보증금만 맞으면 제외", mine("행복주택", raw={"rentGtn": 5000000, "mtRntchrg": 500000}), False)
    check("금액이 0이면 통과", mine("행복주택", raw={"rentGtn": 0, "mtRntchrg": 0}), True)
    twin = {title_key("서울공릉 행복주택"): [make("T", "서울공릉 행복주택", region="서울특별시 노원구")]}
    check("LH 공고는 마이홈 쪽 구로 판정", mine("[정정공고]서울공릉 행복주택", twin, "lh_notice"), False)

    print("\n알림 출력(dry-run)")
    check("웹훅 없이도 안전하게 처리", send("", kept, dry_run=True), True)

    con.close()
    store.DB_PATH.unlink(missing_ok=True)

    print()
    if failures:
        print(f"실패 {len(failures)}건: {', '.join(failures)}")
        return 1
    print("전부 통과")
    return 0


if __name__ == "__main__":
    sys.exit(main())
