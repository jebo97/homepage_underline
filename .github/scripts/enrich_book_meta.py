#!/usr/bin/env python3
"""bestsellers 의 고유 제목마다 네이버 책 정보를 찾아 book_meta 테이블에 적재한다.

기존 book/[id] 페이지의 실시간 네이버 매칭 로직을 그대로 포팅한 것으로,
정적 프론트엔드가 네이버를 직접 호출하지 않고 book_meta 만 읽도록 만들기 위함이다.
(NAVER 시크릿은 이 스크립트에서만 사용되고 클라이언트에는 노출되지 않는다.)

사용법:
    python scripts/enrich_book_meta.py            # 미처리 제목만 (신규 채우기)
    python scripts/enrich_book_meta.py --force    # 전체 재적재 (미매칭은 matched=false 로 덮어씀)
    python scripts/enrich_book_meta.py --refresh  # 전체 재조회, 단 매칭 성공 시에만 갱신
                                                  # (개정판·리커버 반영용. 일시적 실패 시 기존 정보 보존)

준비:
    - .env.local 에 SUPABASE_SERVICE_ROLE_KEY, ALADIN_TTB_KEY (알라딘 상품 API 키)
    - Supabase 에 book_meta 테이블 생성 (scripts/create_book_meta.sql)
    - pip install supabase
"""

import datetime
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from supabase import create_client, Client
except ImportError:
    sys.exit("supabase 라이브러리가 없습니다: pip install supabase")

SUPABASE_URL = "https://xvizopylegaghrcecjgl.supabase.co"
# 네이버 책 검색 API 종료(2026-07-31, 대체 없음)로 알라딘 상품 API(ItemSearch)로 이관.
ALADIN_SEARCH = "https://www.aladin.co.kr/ttb/api/ItemSearch.aspx"
THROTTLE = 0.12  # 초당 ~8건 (알라딘 한도 보호; 무료 일 5,000건)

# 자동 매칭 불가 제목의 수동 매핑 (book/[id]/page.tsx 와 동일)
NAVER_TITLE_OVERRIDES = {
    "지적 대화를 위한 넓고 얕은 지식: 현실너머 편": "지적 대화를 위한 넓고 얕은 지식 2",
}

# 특정 제목은 매칭 로직과 무관하게 지정한 네이버 카탈로그로 강제 고정한다(값=카탈로그 ID).
# 자동 매칭이 못 잡거나 잘못 잡는 '예외'만 둔다. 새 항목은 아래 사유 그룹에 맞춰 추가.
NAVER_FORCE_CATALOG = {
    # ── 전문서점 원판 우선 (일반몰 전용 신판·굿즈판이 최신이라 먼저 잡히는 것 교정) ──
    "1Q84 1": "32485940318",                    # 신판 대신 전문서점판(문학동네 2009 원판)
    "82년생 김지영": "32467074651",              # 워터프루프북 대신 원판(민음사 2016)
    "서랍에 저녁을 넣어 두었다": "32463129802",   # 일반몰 신판 대신 전문서점판(문학과지성사 2013)
    "설민석의 삼국지 1": "32455467972",           # 라이트 에디션 대신 원판(세계사 2019)
    "세이노의 가르침": "37313533623",             # 보급판 대신 원판(데이원 2023)
    "소년이 온다": "32491401626",                # 일반몰 신판 대신 전문서점판(창비 2014 원판)

    # ── 현재 판매판/개정판 우선 (절판 구판이 먼저 잡히는 것 교정) ──
    "구해줘": "32436136952",                     # 절판 2010판 대신 현재판(밝은세상 2022)
    "나의 한국현대사": "32487158133",             # 절판 원판 대신 개정증보판(돌베개, 1959-2020)
    "녹나무의 파수꾼": "49023649618",             # 2020 원판 대신 2024 무선제본특별판
    "여행의 이유": "46931760625",                # 문학동네 구판 대신 현재 출판사판(복복서가 2024)
    "위험한 비너스": "49366169643",              # 제목·출판사 바뀐 개정판(하빌리스, '아름답고 위험한 이름, 비너스')

    # ── 오매칭 방지 (각색·성인판 등 다른 책이 잡히는 것 교정) ──
    "마시멜로 이야기(어린이를 위한)": "32493599085",   # 성인판 대신 어린이판(깊은책속옹달샘)
    "베르나르 베르베르의 상상력 사전": "32484721809",  # 만화/아동 각색판 대신 텍스트 원서(열린책들)

    # ── 권번호 파싱 불가 → 직접 지정 ──
    "원피스 110: 시대의 일렁임": "52466229260",   # 카탈로그 제목 '원피스 ONE PIECE 110'

    # ── 개정마다 제목이 바뀐 시리즈 → 현재판으로 통합 (제목 자체는 TITLE_OVERRIDES 로 통일) ──
    "해커스 토익 기출 VOCA(보카)": "32436333110",
    "해커스 토익 RC Reading(리딩) 기본서": "36347622619",
    "해커스 토익 LC Listening(리스닝) 기본서": "36350329619",
    "해커스 토익 스타트 RC Reading (리딩) 입문서": "32467685597",
}

# 제목은 같지만 저자가 다른 책으로 오매칭되는 제목들 — 네이버 조회를 건너뛰고 강제로 비운다.
# (예: 법정 스님 책이 동명의 다른 저자 책으로 잡히는 경우. 잘못된 표지/설명 노출 방지)
NAVER_SKIP_TITLES = {
    "무소유",
    "산에는 꽃이 피네",
    "숫타니파타",
    "아름다운 마무리",
    "인연 이야기",
    "보다",  # 김영하 산문(절판, 현재 중고만) — 동명의 다른 저자 책으로 오매칭되어 비움
}


def load_env_local() -> None:
    env_path = Path(__file__).resolve().parent.parent / ".env.local"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# ---------- 매칭 로직 (book/[id]/page.tsx 포팅) ----------
_KEEP = re.compile(r"[^0-9a-z가-힣]")
_TAGS = re.compile(r"<[^>]+>")
_PARENS = re.compile(r"\([^)]*\)")
_VOL = re.compile(r"[가-힣]\s+(\d{1,3})\s*(?:$|[:\-–—])")  # 끝 또는 부제 구분자(:,-) 앞의 권번호(1~3자리; 원피스 100+ 등)
_VOL_KWON = re.compile(r"(\d{1,3})\s*권")  # 'N권' 형태 권번호(예: '원피스 ONE PIECE 102권')
_EDITION = re.compile(r"큰글자|큰글씨|세트|합본|박스|특별판|한정판|영문판")


def strip_tags(s: str) -> str:
    return _TAGS.sub("", s or "")


def normalize_for_match(s) -> str:
    return _KEEP.sub("", _TAGS.sub("", (s or "")).lower())


def parse_title(s):
    cleaned = _PARENS.sub("", _TAGS.sub("", s or "")).strip()
    # 네이버 제목에 권번호가 중복되는 경우('흔한남매 5 5', '… 6 6') 하나로 보정해 권 매칭이 깨지지 않게 한다.
    cleaned = re.sub(r"(\d+)\s+\1(?=\s|$)", r"\1", cleaned)
    vol = 1
    text = cleaned
    m = _VOL.search(cleaned)
    if m:
        vol = int(m.group(1))
        text = cleaned[: m.start() + 1]  # 한글 글자까지 포함
    else:
        m2 = _VOL_KWON.search(cleaned)  # 'N권' 형태(중간에 영문이 껴도 인식)
        if m2:
            vol = int(m2.group(1))
            text = cleaned[: m2.start()]
    return {"core": _KEEP.sub("", text.lower()), "vol": vol}


def pick_best_match(items, title, author, publisher):
    if not items:
        return None
    db_title = parse_title(title)
    db_author = normalize_for_match(author)
    db_publisher = normalize_for_match(publisher)

    def title_score(it):
        t = parse_title(it.get("title", ""))
        if t["core"] == "" or db_title["core"] == "":
            return 0
        overlaps = (
            t["core"] == db_title["core"]
            or db_title["core"] in t["core"]
            or t["core"] in db_title["core"]
        )
        if not overlaps:
            return 0
        if t["vol"] != db_title["vol"]:
            return 0
        return 3 if t["core"] == db_title["core"] else 1

    def author_score(it):
        if db_author == "":
            return 0
        authors = [normalize_for_match(a) for a in it.get("author", "").split("^")]
        authors = [a for a in authors if a]
        if not authors:
            return 0
        def matches(a):
            return db_author in a or a in db_author
        if matches(authors[0]):
            return 3
        if any(matches(a) for a in authors):
            return 1
        return 0

    def publisher_matches(it):
        p = normalize_for_match(it.get("publisher", ""))
        return db_publisher != "" and p != "" and (db_publisher in p or p in db_publisher)

    def edition_penalty(it):
        return 1 if _EDITION.search(normalize_for_match(it.get("title", ""))) else 0

    best, best_score, best_title, best_author = None, -1, 0, 0
    for it in items:
        t = title_score(it)
        a = author_score(it)
        score = t + a + (1 if publisher_matches(it) else 0) - edition_penalty(it)
        if score > best_score:
            best_score, best_title, best_author, best = score, t, a, it

    confident = best_title >= 3 or (best_title >= 1 and best_author >= 1)
    return best if confident else None


def _aladin_to_item(it):
    """알라딘 검색 결과를 기존 매칭 로직이 기대하는(네이버 형태) 아이템으로 변환.
    key: title/author('^'구분)/publisher/isbn/link/pubdate(YYYYMMDD)/discount/image/description"""
    names = []
    for part in (it.get("author") or "").split(","):
        name = re.sub(r"\([^)]*\)", "", part).strip()  # '홍길동 (지은이)' → '홍길동'
        if name:
            names.append(name)
    return {
        "title": strip_tags(it.get("title") or ""),
        "author": "^".join(names),  # 네이버처럼 저자 ^ 구분(대표저자 먼저)
        "publisher": it.get("publisher") or "",
        "isbn": it.get("isbn13") or it.get("isbn") or "",
        "link": it.get("link") or "",
        "pubdate": (it.get("pubDate") or "").replace("-", ""),  # 2024-03-15 → 20240315
        "discount": str(it.get("priceSales") or it.get("priceStandard") or ""),  # 판매중 판별
        "image": it.get("cover") or "",
        "description": strip_tags(it.get("description") or ""),
    }


def fetch_naver_items(query, ttbkey, _unused=None):
    """알라딘 상품 검색(ItemSearch) → 네이버 형태 아이템 리스트.
    (함수명·시그니처는 호출부 호환을 위해 유지; 세 번째 인자는 미사용)"""
    url = ALADIN_SEARCH + "?" + urllib.parse.urlencode({
        "ttbkey": ttbkey, "Query": query, "QueryType": "Keyword",
        "SearchTarget": "Book", "MaxResults": 50, "start": 1,
        "Cover": "Big", "output": "js", "Version": "20131101",
    })
    req = urllib.request.Request(url, headers={"User-Agent": "mjgg-archive/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", "replace")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = json.loads(re.sub(r"[\x00-\x1f]", " ", raw))  # 설명 내 제어문자 방어
        if data.get("errorCode"):
            print(f"    [알라딘 오류] {query!r}: {data.get('errorMessage')}")
            return []
        return [_aladin_to_item(it) for it in (data.get("item") or [])]
    except Exception as e:  # noqa: BLE001
        print(f"    [알라딘 호출 실패] {query!r}: {e}")
        return []


# 본책이 아닌 형태(묶음·큰글자판·부가상품)는 '현재 읽을 판본' 선택에서 제외한다.
_EXCLUDE_FORM = re.compile(r"세트|합본|박스|전집|큰글자|큰글씨|필사집|필사노트|워크북|문제집|가이드북|컬러링")
# 외국어판(번역 역수입 등)은 한국어 원서 선택에서 제외한다. 한자/가나 스크립트는
# 한국어 책 제목(예: 마법천자문)에도 흔히 섞여 오판하므로, 네이버가 붙이는 명시적
# 언어·지역 '○○판' 표기로만 판별한다.
_FOREIGN_EDITION = re.compile(
    r"대만판|중문판|중국어판|영문판|영어판|영국판|미국판|일본어판|일어판"
    r"|불어판|프랑스어판|독일어판|독어판|이탈리아어판|스페인어판|러시아어판"
    r"|베트남어판|태국어판|아랍어판|포르투갈어판|네덜란드어판"
)


def _author_matches(item, author):
    """후보의 저자가 DB 저자와 일치하는지(동명이서 다른 책 오선택 방지). 저자 정보 없으면 통과."""
    db = normalize_for_match(author)
    if not db:
        return True
    authors = [normalize_for_match(a) for a in (item.get("author") or "").split("^")]
    return any(a and (db in a or a in db) for a in authors)


def get_naver_book(title, author, publisher, ttbkey, _unused=None, force_catalog=None):
    no_parens = re.sub(r"\s+", " ", _PARENS.sub("", title)).strip()
    compact = re.sub(r"\s+", "", title)
    # 부제 제거('원피스 106: 천재의 꿈' → '원피스 106'): 네이버 카탈로그에 부제가 없어 검색 0건인 경우 대비
    no_subtitle = re.split(r"[:\-–—]", no_parens, 1)[0].strip()
    candidates = [
        no_parens,
        title,
        no_subtitle if no_subtitle != no_parens else None,
        compact,
        f"{title} {author}" if author else None,
        author,
    ]
    seen, queries = set(), []
    for q in candidates:
        if not q or not q.strip():
            continue
        k = q.strip()
        if k in seen:
            continue
        seen.add(k)
        queries.append(k)

    # 1) 후보 수집. 유효 매칭이면서 저자까지 맞는 후보가 나오는 질의에서 멈춘다
    #    (호출 절약 + 동명이서 책에서의 조기 종료 방지).
    pool = {}
    for query in queries:
        items = fetch_naver_items(query, ttbkey)
        time.sleep(THROTTLE)
        for it in items:
            if force_catalog and force_catalog in (it.get("link") or ""):
                return it  # 수동 지정 카탈로그는 항상 최우선(드문 예외 처리용)
            key = it.get("isbn") or it.get("link")
            if key and key not in pool:
                pool[key] = it
        if any(pick_best_match([it], title, author, publisher) and _author_matches(it, author)
               for it in pool.values()):
            break
    items_all = list(pool.values())
    if not items_all:
        return None

    # 2) 이 책이 맞는 후보만(제목·권차·저자 신뢰) 추리고, 묶음/큰글자판/부가상품 제외
    valid = [it for it in items_all if pick_best_match([it], title, author, publisher)]
    preferred = [it for it in valid
                 if not _EXCLUDE_FORM.search(normalize_for_match(it.get("title", "")))
                 and not _FOREIGN_EDITION.search(it.get("title", ""))]

    # 3) 현재 판본 우선(스크래핑 없이 API 정보만):
    #    제목 정확일치 → 저자 일치 → 판매중(가격 있음) → 최신 출간일
    pool_pref = preferred or valid
    if pool_pref:
        db_core = parse_title(title)["core"]
        exact = [it for it in pool_pref if parse_title(it.get("title", ""))["core"] == db_core]
        pool_pref = exact or pool_pref
        author_ok = [it for it in pool_pref if _author_matches(it, author)]
        pool_pref = author_ok or pool_pref
        in_print = [it for it in pool_pref if (it.get("discount") or "0") not in ("", "0")]
        pool_pref = in_print or pool_pref
        return sorted(pool_pref, key=lambda it: (it.get("pubdate") or ""), reverse=True)[0]

    # 4) 폴백: 기존 best-match 로직(묶음/판본 포함)
    return pick_best_match(items_all, title, author, publisher)


# ---------- 데이터 수집 ----------
def fetch_representatives(supabase: Client):
    """제목별 대표 author/publisher (최초 등재행 기준) 를 모은다.

    book/[id] 의 getBookData 처럼 (year asc, week asc) 첫 행을 대표로 쓴다.
    """
    PAGE = 1000
    reps = {}
    start = 0
    while True:
        resp = (
            supabase.table("bestsellers")
            .select("title, author, publisher, year, week")
            # year,week 는 고유하지 않아 페이징 시 중복/누락 → id 로 총정렬을 보장
            .order("year", desc=False)
            .order("week", desc=False)
            .order("id", desc=False)
            .range(start, start + PAGE - 1)
            .execute()
        )
        batch = resp.data or []
        for r in batch:
            t = r["title"]
            if t not in reps:  # 정렬상 먼저 온 행 = 최초 등재행
                reps[t] = {"author": r.get("author"), "publisher": r.get("publisher")}
        if len(batch) < PAGE:
            break
        start += PAGE
    return reps


def existing_titles(supabase: Client):
    PAGE = 1000
    titles, start = set(), 0
    while True:
        resp = supabase.table("book_meta").select("title").range(start, start + PAGE - 1).execute()
        batch = resp.data or []
        titles.update(r["title"] for r in batch)
        if len(batch) < PAGE:
            break
        start += PAGE
    return titles


def latest_years(supabase: Client):
    """제목별 최근 차트인 연도 {title: max_year}. 주간 가중 갱신에서 '최근 책' 판별용."""
    PAGE = 1000
    ly, start = {}, 0
    while True:
        resp = supabase.table("bestsellers").select("title, year").order("id").range(start, start + PAGE - 1).execute()
        batch = resp.data or []
        for r in batch:
            t, y = r.get("title"), r.get("year") or 0
            if t and y > ly.get(t, 0):
                ly[t] = y
        if len(batch) < PAGE:
            break
        start += PAGE
    return ly


def _argval(name, default=None):
    """`--name value` 형태 인자값 파싱(표준 라이브러리만 사용)."""
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


def main():
    force = "--force" in sys.argv
    refresh = "--refresh" in sys.argv  # 전체 재조회 + 매칭 성공 시에만 갱신(다운그레이드 안 함)
    process_all = force or refresh
    # 주간 가중 갱신(알라딘 일 한도 대응): 최근 R년 책은 매주 전부, 오래된 책은 K/N 순환.
    parts = int(_argval("--parts", 0) or 0)
    part = int(_argval("--part", 0) or 0)
    recent_years = int(_argval("--recent-years", 2) or 2)
    load_env_local()
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    ttbkey = os.environ.get("ALADIN_TTB_KEY")
    if not key:
        sys.exit("SUPABASE_SERVICE_ROLE_KEY 가 필요합니다.")
    if not ttbkey:
        sys.exit("ALADIN_TTB_KEY 가 필요합니다. (알라딘 상품 API TTBKey)")

    supabase = create_client(SUPABASE_URL, key)

    # 교정 규칙을 DB(book_overrides)에서 읽어 하드코딩 기본값 위에 덮어쓴다.
    # (읽기 실패/빈 테이블이면 하드코딩 폴백 유지 → CI 안전)
    try:
        import overrides as _ov
        _o = _ov.load_overrides(supabase)
        if _o:
            if _o["force_catalog"]:
                globals()["NAVER_FORCE_CATALOG"] = _o["force_catalog"]
            if _o["naver_query"]:
                globals()["NAVER_TITLE_OVERRIDES"] = _o["naver_query"]
            if _o["skip"]:
                globals()["NAVER_SKIP_TITLES"] = _o["skip"]
            print(f"교정 규칙(DB) 적용: force={len(NAVER_FORCE_CATALOG)} "
                  f"skip={len(NAVER_SKIP_TITLES)} naver_query={len(NAVER_TITLE_OVERRIDES)}")
    except Exception as _e:  # noqa: BLE001
        print(f"[경고] book_overrides 읽기 실패, 코드 기본값 사용: {_e}")

    print("고유 제목·대표정보 수집 중…")
    reps = fetch_representatives(supabase)
    titles = sorted(reps.keys())
    print(f"고유 제목: {len(titles)}개")

    done = set() if process_all else existing_titles(supabase)
    if done:
        print(f"이미 적재됨(건너뜀): {len(done)}개")
    todo = [t for t in titles if t not in done]
    mode = "refresh(매칭 성공 시에만 갱신)" if refresh else ("force(전체 덮어쓰기)" if force else "신규만")

    # 주간 가중 순환: 최근 recent_years년 책은 이번 주에 전부, 나머지는 part/parts 슬라이스만.
    if parts > 0 and refresh:
        ly = latest_years(supabase)
        maxy = max(ly.values()) if ly else 0
        cutoff = maxy - (recent_years - 1)          # 예: max 2026, recent 2년 → 2025 이상
        recent = [t for t in todo if ly.get(t, 0) >= cutoff]
        old = [t for t in todo if ly.get(t, 0) < cutoff]
        k = part % parts
        old_slice = old[k::parts]                    # 오래된 책을 parts 등분해 이번 주 몫만
        todo = recent + old_slice
        print(f"주간 가중 갱신: 최근 {recent_years}년(≥{cutoff}) {len(recent)}권 전부 "
              f"+ 오래된 책 순환 {len(old_slice)}권 (part {k}/{parts})")
    print(f"모드: {mode} / 이번에 처리할 제목: {len(todo)}개\n")

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    matched_cnt, batch, BATCH = 0, [], 100
    for i, title in enumerate(todo, 1):
        # 오매칭 방지 스킵 목록: 네이버 조회 없이 강제로 비운다(기존 잘못된 값도 덮어씀).
        if title in NAVER_SKIP_TITLES:
            batch.append({
                "title": title, "matched": False, "updated_at": now_iso,
                "naver_title": None, "naver_author": None, "naver_publisher": None,
                "pubdate": None, "image": None, "link": None, "description": None,
            })
            continue
        rep = reps[title]
        search_title = NAVER_TITLE_OVERRIDES.get(title, title)
        nv = get_naver_book(search_title, rep["author"], rep["publisher"], ttbkey,
                            force_catalog=NAVER_FORCE_CATALOG.get(title))
        # refresh 모드: 매칭 실패 시 기존 정보를 덮어쓰지 않고 보존(다운그레이드 방지)
        if not nv and refresh:
            if i % 50 == 0 or i == len(todo):
                print(f"  {i}/{len(todo)} 처리 (매칭 {matched_cnt})")
            continue
        row = {"title": title, "matched": bool(nv), "updated_at": now_iso}
        if nv:
            matched_cnt += 1
            row.update({
                "naver_title": nv.get("title"),
                "naver_author": nv.get("author"),
                "naver_publisher": nv.get("publisher"),
                "pubdate": nv.get("pubdate"),
                "image": nv.get("image"),
                "link": nv.get("link"),
                "description": nv.get("description"),
            })
        batch.append(row)
        if i % 50 == 0 or i == len(todo):
            print(f"  {i}/{len(todo)} 처리 (매칭 {matched_cnt})")
        if len(batch) >= BATCH:
            supabase.table("book_meta").upsert(batch, on_conflict="title").execute()
            batch = []
    if batch:
        supabase.table("book_meta").upsert(batch, on_conflict="title").execute()

    print(f"\n완료: {len(todo)}개 처리, {matched_cnt}개 네이버 매칭 성공")


if __name__ == "__main__":
    main()
