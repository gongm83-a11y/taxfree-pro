import base64
import hashlib
import io
import json
import re
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import streamlit as st
from PIL import Image, ImageOps
from streamlit_gsheets import GSheetsConnection

try:
    from google import genai
except ImportError:
    genai = None


# ============================================================
# 0. 기본 설정
# ============================================================
st.set_page_config(
    page_title="일본 면세 환급 트래커",
    page_icon="🧾",
    layout="centered",
    initial_sidebar_state="collapsed",
)

JST = timezone(timedelta(hours=9))

# 기존 Google Sheets 워크시트 이름과 열 이름을 유지합니다.
USER_COLS = ["code", "plan_name", "max_scans", "used_scans", "expire_date", "memo"]
RECORD_COLS = [
    "code", "date", "store", "total_yen", "tax_yen", "rate_type",
    "eligible", "checked_out", "refunded", "memo", "img_hash", "img_thumb",
    "tax_free_done", "export_goods",
]

RATE_OPTIONS = ["10%(일반/잡화)", "8%(식품/의약품)", "혼합(8%+10%)"]


# ============================================================
# 1. 공통 유틸리티
# ============================================================
def safe_int(value, default=0):
    try:
        if pd.isna(value):
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def parse_bool(value):
    """Google Sheets의 TRUE/FALSE, 문자열, 빈칸을 안전하게 변환합니다."""
    if isinstance(value, bool):
        return value
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return False
    text = str(value).strip().lower()
    return text in {"true", "1", "yes", "y", "t"}


def yen(value):
    return f"¥{safe_int(value):,}"


def normalize_code(value):
    return str(value or "").strip().upper()


def image_bytes_and_hash(uploaded_file):
    raw = uploaded_file.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


def image_for_ai(raw_bytes, max_width=1400):
    image = Image.open(io.BytesIO(raw_bytes))
    image = ImageOps.exif_transpose(image)
    if image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    elif image.mode == "L":
        image = image.convert("RGB")
    width, height = image.size
    if width > max_width:
        new_height = int(height * max_width / width)
        image = image.resize((max_width, new_height), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=88)
    return buffer.getvalue()


def thumbnail_base64(raw_bytes, max_width=320):
    try:
        image = Image.open(io.BytesIO(raw_bytes))
        image = ImageOps.exif_transpose(image)
        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")
        if image.mode == "L":
            image = image.convert("RGB")
        width, height = image.size
        if width > max_width:
            image = image.resize(
                (max_width, int(height * max_width / width)),
                Image.Resampling.LANCZOS,
            )
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=45, optimize=True)
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        # Google Sheets 셀 크기 제한 및 시트 용량을 고려한 보수적 제한
        return encoded if len(encoded) <= 40000 else ""
    except Exception:
        return ""


def tax_from_gross(gross, rate):
    """세금 포함 금액에서 세액을 계산합니다. 실제 영수증 세액이 우선입니다."""
    gross = safe_int(gross)
    if gross <= 0:
        return 0
    if rate == "10%(일반/잡화)":
        return round(gross * 10 / 110)
    if rate == "8%(식품/의약품)":
        return round(gross * 8 / 108)
    # 혼합 세율은 총액만으로 정확한 세액을 계산할 수 없습니다.
    return 0



def normalize_store_key(value):
    """공백·기호 차이만 정리합니다. 지점명은 사용자가 구분해 입력해야 합니다."""
    return re.sub(r"[^\w]", "", str(value or "").strip().casefold())


def pre_tax_amount(row):
    """영수증의 실제 세액이 확인된 경우에만 세전 금액을 계산합니다."""
    gross = safe_int(row.get("total_yen", 0))
    tax = safe_int(row.get("tax_yen", 0))
    if gross <= 0 or tax <= 0 or tax > gross:
        return None
    return gross - tax


def group_pre_tax_total(df, store, purchase_date):
    """동일 사용자·동일 매장 식별명·동일 날짜의 확인된 면세 구매만 합산."""
    if df is None or df.empty:
        return 0
    key = normalize_store_key(store)
    date_key = str(purchase_date)[:10]
    total = 0
    for _, item in df.iterrows():
        if normalize_store_key(item.get("store", "")) != key:
            continue
        if str(item.get("date", ""))[:10] != date_key:
            continue
        if not parse_bool(item.get("tax_free_done", False)):
            continue
        # 일본 밖으로 반출할 예정이라고 확인한 구매만 합산 대상에 포함합니다.
        if not parse_bool(item.get("export_goods", False)):
            continue
        amount = pre_tax_amount(item)
        if amount is not None:
            total += amount
    return total


def record_status(row, df):
    """신규 기록은 확인 항목과 그룹 세전 합계로 동적 판정합니다. 구형 행은 기존 판정을 보존."""
    # 기존 시트 행에는 새 확인 열이 비어 있을 수 있으므로 구형 데이터 호환 처리
    legacy_fields_blank = (
        str(row.get("tax_free_done", "")).strip() in {"", "nan", "None"}
        and str(row.get("export_goods", "")).strip() in {"", "nan", "None"}
    )
    if legacy_fields_blank or (
        not parse_bool(row.get("tax_free_done", False))
        and not parse_bool(row.get("export_goods", False))
        and parse_bool(row.get("eligible", False))
    ):
        return parse_bool(row.get("eligible", False))
    store = str(row.get("store", ""))
    purchase_date = str(row.get("date", ""))[:10]
    group_total = group_pre_tax_total(df, store, purchase_date)
    return (
        parse_bool(row.get("tax_free_done", False))
        and parse_bool(row.get("export_goods", False))
        and group_total >= 5000
        and safe_int(row.get("tax_yen", 0)) > 0
    )


def purchase_deadline(purchase_date):
    """구매일 다음 날부터 90일째를 계산합니다."""
    return purchase_date + timedelta(days=90)


# ============================================================
# 2. Google Sheets 읽기/쓰기
# ============================================================
# Google Sheets API는 기본적으로 사용자당 분당 읽기 요청 수가 제한됩니다.
# 화면이 다시 그려질 때마다 같은 시트를 재요청하지 않도록 60초 캐시를 적용합니다.
SHEETS_READ_CACHE_TTL = 60


@st.cache_resource
def get_connection():
    return st.connection("gsheets", type=GSheetsConnection)


@st.cache_data(ttl=SHEETS_READ_CACHE_TTL, max_entries=4, show_spinner=False)
def _read_sheet_cached(worksheet: str, columns: tuple):
    """성공한 Google Sheets 읽기 결과만 캐시합니다. 예외는 바깥 함수에서 처리합니다."""
    df = get_connection().read(worksheet=worksheet, ttl=0)
    if df is None or df.empty:
        return pd.DataFrame(columns=list(columns))
    df = df.copy()
    for column in columns:
        if column not in df.columns:
            df[column] = ""
    return df[list(columns)]


def read_sheet(worksheet, columns):
    try:
        # tuple로 전달해 캐시 키를 안정적으로 유지합니다.
        return _read_sheet_cached(worksheet, tuple(columns))
    except Exception as exc:
        error_text = str(exc).upper()
        is_rate_limit = (
            "429" in error_text
            or "RESOURCE_EXHAUSTED" in error_text
            or "RATE_LIMIT_EXCEEDED" in error_text
        )
        if is_rate_limit:
            st.error(
                f"Google Sheets API 읽기 한도 초과(429): '{worksheet}' 시트 요청이 잠시 제한됐습니다. "
                "시트 이름이나 공유 권한 문제가 아닙니다. 약 60초 후 다시 시도해 주세요."
            )
            st.info(
                "반복 요청을 줄이기 위해 시트 데이터를 60초간 캐시하도록 수정했습니다. "
                "앱을 여러 번 새로고침하거나 여러 사용자가 동시에 이용하면 제한이 다시 발생할 수 있습니다."
            )
        else:
            st.error(
                f"Google Sheets의 '{worksheet}' 시트를 읽지 못했습니다. "
                "시트 이름, 공유 권한, secrets 설정을 확인해 주세요."
            )
            st.caption(f"오류 정보: {exc}")
        return None


def load_users():
    df = read_sheet("pro_users", USER_COLS)
    if df is None:
        return None
    df["code"] = df["code"].astype(str).str.strip().str.upper()
    for column in ["max_scans", "used_scans"]:
        df[column] = pd.to_numeric(df[column], errors="coerce").fillna(0).astype(int)
    return df


def load_records():
    df = read_sheet("pro_records", RECORD_COLS)
    if df is None:
        return None
    df["code"] = df["code"].astype(str).str.strip().str.upper()
    for column in ["total_yen", "tax_yen"]:
        df[column] = pd.to_numeric(df[column], errors="coerce").fillna(0).astype(int)
    for column in ["eligible", "checked_out", "refunded", "tax_free_done", "export_goods"]:
        df[column] = df[column].apply(parse_bool)
    for column in ["img_hash", "img_thumb", "memo", "store", "date", "rate_type"]:
        df[column] = df[column].fillna("").astype(str)
    return df


def write_sheet(worksheet, df, columns):
    try:
        clean = df.copy()
        for column in columns:
            if column not in clean.columns:
                clean[column] = ""
        get_connection().update(worksheet=worksheet, data=clean[columns])
        # 저장 성공 후에만 캐시를 무효화하여 다음 조회에서 최신 값을 읽습니다.
        _read_sheet_cached.clear()
        return True
    except Exception as exc:
        st.error(
            f"'{worksheet}' 저장에 실패했습니다. 성공한 것으로 처리하지 않았습니다."
        )
        st.caption(f"오류 정보: {exc}")
        return False


def save_user_scan_count(users_df, user_index, new_count):
    updated = users_df.copy()
    updated.at[user_index, "used_scans"] = int(new_count)
    return write_sheet("pro_users", updated, USER_COLS)


def save_user_records(all_df, code, new_user_df):
    """
    기존 사용자의 행만 교체하고 다른 사용자의 행은 유지합니다.
    Google Sheets 전체 시트 갱신 방식이므로 동시 편집 시 완전한 트랜잭션은
    보장되지 않습니다. 여행 중에는 동일 장부를 여러 기기에서 동시에 수정하지 마세요.
    """
    others = all_df[all_df["code"] != code].copy()
    combined = pd.concat([others, new_user_df[RECORD_COLS]], ignore_index=True)
    return write_sheet("pro_records", combined, RECORD_COLS)


# ============================================================
# 3. Gemini 영수증 판독
# ============================================================
def analyze_receipt(raw_bytes):
    api_key = st.secrets.get("GEMINI_API_KEY", "")
    if not api_key:
        return None, "GEMINI_API_KEY가 설정되지 않았습니다."
    if genai is None:
        return None, "google-genai 패키지가 설치되지 않았습니다."

    prompt = """
너는 일본 쇼핑 영수증의 글자를 추출하는 OCR 보조자다.
면세 가능 여부를 확정하거나 법률 판단하지 말고, 영수증에 실제 보이는 정보만 추출한다.
JSON 객체만 반환한다. 알 수 없는 값은 null 또는 '불명'으로 둔다.
다음 스키마를 지켜라:
{
  "store": "매장명",
  "purchase_date": "YYYY-MM-DD 또는 불명",
  "total_yen": 정수 또는 null,
  "tax_yen": 정수 또는 null,
  "rate_type": "10%(일반/잡화)" 또는 "8%(식품/의약품)" 또는 "혼합(8%+10%)" 또는 "불명",
  "tax_free_evidence": "명확히 보임" 또는 "보이지 않음" 또는 "판독불가",
  "receipt_or_transaction_number": "번호 또는 불명",
  "memo": "품목 요약",
  "confidence_note": "판독이 불확실한 부분"
}
세금액을 추측해 만들어내지 마라. 영수증에 세액이 없으면 null로 둔다.
"""
    try:
        client = genai.Client(api_key=api_key)
        image_data = image_for_ai(raw_bytes)
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[
                {"mime_type": "image/jpeg", "data": image_data},
                prompt,
            ],
        )
        text = (response.text or "").strip()
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return None, "AI 응답에서 JSON을 찾지 못했습니다. 수기로 입력해 주세요."
        result = json.loads(match.group(0))
        return result, None
    except Exception as exc:
        return None, f"AI 판독에 실패했습니다. 수기 입력을 이용해 주세요. ({exc})"


# ============================================================
# 4. 로그인
# ============================================================
if "auth_code" not in st.session_state:
    st.session_state.auth_code = ""

if not st.session_state.auth_code:
    st.title("🧾 일본 면세 환급 트래커")
    st.caption("2026년 11월 1일 시행 리펀드 방식 기준 · 개인 기록 보조 도구")
    st.info("발급받은 전용 코드를 입력해 주세요.")
    entered_code = st.text_input(
        "전용 접속 코드", placeholder="예: JP26-XXXX", type="password"
    )
    if st.button("내 장부 열기", type="primary", use_container_width=True):
        if not entered_code.strip():
            st.warning("접속 코드를 입력해 주세요.")
        else:
            users = load_users()
            if users is not None:
                match = users[users["code"] == normalize_code(entered_code)]
                if match.empty:
                    st.error("유효하지 않은 접속 코드입니다.")
                else:
                    idx = match.index[0]
                    expiry = str(match.at[idx, "expire_date"]).strip()
                    today = datetime.now(JST).date()
                    try:
                        expiry_date = date.fromisoformat(expiry[:10]) if expiry and expiry != "nan" else None
                    except ValueError:
                        expiry_date = None
                    if expiry_date and today > expiry_date:
                        st.error(f"이용 기간이 만료되었습니다. 만료일: {expiry}")
                    else:
                        st.session_state.auth_code = normalize_code(entered_code)
                        st.rerun()
    st.caption(
        "주의: 이 앱은 개인 기록 도구입니다. 면세 자격, 면세 판매 처리 및 최종 환급 여부를 "
        "확정하지 않습니다. 최종 판단은 면세점·일본 세관·환급사업자에 따릅니다."
    )
    st.stop()


active_code = normalize_code(st.session_state.auth_code)
users_df = load_users()
records_df = load_records()

if users_df is None or records_df is None:
    st.stop()

user_matches = users_df[users_df["code"] == active_code]
if user_matches.empty:
    st.session_state.auth_code = ""
    st.rerun()

user_idx = user_matches.index[0]
expiry_text = str(users_df.at[user_idx, "expire_date"]).strip()
if expiry_text and expiry_text != "nan":
    try:
        if datetime.now(JST).date() > date.fromisoformat(expiry_text[:10]):
            st.session_state.auth_code = ""
            st.error("이용 기간이 만료되었습니다. 관리자에게 문의해 주세요.")
            st.stop()
    except ValueError:
        st.warning("이용권 만료일 형식이 올바르지 않습니다. 관리자 확인이 필요합니다.")

plan_name = str(users_df.at[user_idx, "plan_name"])
max_scans = safe_int(users_df.at[user_idx, "max_scans"])
used_scans = safe_int(users_df.at[user_idx, "used_scans"])
remaining_scans = max(0, max_scans - used_scans)

my_df = records_df[records_df["code"] == active_code].copy().reset_index(drop=True)

header1, header2 = st.columns([0.75, 0.25])
header1.title("🧾 일본 면세 환급 트래커")
if header2.button("로그아웃", use_container_width=True):
    st.session_state.auth_code = ""
    for key in ["pending_receipt", "pending_hash", "pending_ai", "pending_receipts"]:
        st.session_state.pop(key, None)
    st.rerun()

st.caption(f"이용권: {plan_name} · AI 잔여 스캔: {remaining_scans}/{max_scans}")
st.warning(
    "종이 영수증 원본은 출국 및 환급 확인이 끝날 때까지 보관하세요. "
    "AI 판독값은 반드시 원본과 대조하세요."
)


# ============================================================
# 5. 요약
# ============================================================
my_df["status_now"] = my_df.apply(lambda row: record_status(row, my_df), axis=1)
eligible_df = my_df[my_df["status_now"] == True]
excluded_df = my_df[my_df["status_now"] == False]
refund_done_df = eligible_df[eligible_df["refunded"] == True]

total_purchase = int(eligible_df["total_yen"].sum())
total_tax = int(eligible_df["tax_yen"].sum())
completed_tax = int(refund_done_df["tax_yen"].sum())

# 4개의 지표를 2개씩 두 줄로 배치합니다.
# st.columns(2)는 2개만 반환하므로 4개 변수에 한 번에 대입하면 ValueError가 발생합니다.
metric_row1 = st.columns(2)
metric_row2 = st.columns(2)
metric_row1[0].metric("기록상 조건 충족", yen(total_purchase), f"{len(eligible_df)}건")
metric_row1[1].metric("기록상 소비세", yen(total_tax))
metric_row2[0].metric("세관 확인 체크", f"{int(eligible_df['checked_out'].sum())}/{len(eligible_df)}건")
metric_row2[1].metric("환급 완료 기록", yen(completed_tax), f"{len(refund_done_df)}건")

st.caption(
    "기록상 소비세는 영수증에 기재된 세액을 합산한 값입니다. "
    "실제 환급액은 점포·환급사업자 수수료 및 환급 방식에 따라 달라질 수 있습니다."
)

tab_scan, tab_ledger, tab_guide = st.tabs(
    ["📸 영수증 등록", "📋 내 장부", "🗺️ 면세 가이드"]
)


# ============================================================
# 6. 영수증 등록 탭
# ============================================================
with tab_scan:
    st.subheader("영수증 사진 판독")
    st.write("여러 장을 한 번에 선택할 수 있습니다. AI 판독은 선택한 영수증마다 1회씩 차감됩니다.")

    if remaining_scans <= 0:
        st.info("AI 스캔 횟수를 모두 사용했습니다. 아래 수기 등록을 이용하세요.")
    else:
        pending_count = len(st.session_state.get("pending_receipts", []))
        available_scans = max(0, remaining_scans - pending_count)
        uploads = st.file_uploader(
            "영수증 사진 선택 (여러 장 선택 가능)",
            type=["jpg", "jpeg", "png", "webp"],
            accept_multiple_files=True,
            key="receipt_upload_multi",
        )
        if uploads:
            st.caption(f"선택한 파일: {len(uploads)}장 · 신규 판독 가능: {available_scans}회 · 판독 대기: {pending_count}장")
            if len(uploads) > available_scans:
                st.warning(f"대기 중인 파일을 포함하면 신규 판독 가능 횟수는 {available_scans}회입니다. 파일 수를 줄여 주세요.")
            if st.button("🤖 선택한 영수증 모두 판독", type="primary", use_container_width=True, disabled=(available_scans <= 0 or len(uploads) > available_scans)):
                pending = st.session_state.get("pending_receipts", [])
                known_hashes = set(my_df["img_hash"].astype(str).tolist())
                known_hashes.update(item.get("img_hash", "") for item in pending)
                progress = st.progress(0)
                processed = 0
                for i, uploaded in enumerate(uploads):
                    raw, digest = image_bytes_and_hash(uploaded)
                    if digest in known_hashes:
                        st.warning(f"{uploaded.name}: 이미 등록했거나 판독 대기 중인 이미지라 건너뛰었습니다.")
                    else:
                        with st.spinner(f"{uploaded.name} 판독 중... ({i+1}/{len(uploads)})"):
                            parsed, error = analyze_receipt(raw)
                        if error:
                            st.error(f"{uploaded.name}: {error}")
                        else:
                            pending.append({
                                "parsed": parsed,
                                "img_hash": digest,
                                "img_thumb": thumbnail_base64(raw),
                                "filename": uploaded.name,
                            })
                            known_hashes.add(digest)
                            processed += 1
                    progress.progress((i + 1) / len(uploads))
                st.session_state.pending_receipts = pending
                if processed:
                    st.success(f"{processed}장 판독 완료. 아래에서 영수증별 내용을 확인하고 저장해 주세요.")
                st.rerun()

    pending_list = st.session_state.get("pending_receipts", [])
    if pending_list:
        st.divider()
        st.subheader(f"판독 결과 확인 · {len(pending_list)}건 대기")
        st.warning("AI 추출값을 영수증 원본과 대조하세요. 매장명은 지점까지 동일하게 입력해야 자동 합산됩니다.")
        for pending_index, item in enumerate(list(pending_list)):
            parsed = item.get("parsed", {})
            digest = item.get("img_hash", "")
            with st.expander(f"{pending_index + 1}. {item.get('filename', '영수증')}", expanded=(pending_index == 0)):
                if item.get("img_thumb"):
                    try:
                        st.image(base64.b64decode(item["img_thumb"]), caption="판독 대기 영수증 미리보기", use_container_width=True)
                    except Exception:
                        st.caption("미리보기를 표시할 수 없습니다.")
                with st.form(f"confirm_ai_receipt_{digest[:12]}"):
                    c1, c2 = st.columns(2)
                    store = c1.text_input("매장명 (지점 포함)", value=str(parsed.get("store") or ""), key=f"store_{digest}")
                    purchase_date = c2.text_input("구매일 (YYYY-MM-DD)", value=str(parsed.get("purchase_date") or datetime.now(JST).strftime("%Y-%m-%d")), key=f"date_{digest}")
                    c3, c4 = st.columns(2)
                    total = c3.number_input("세금 포함 결제 총액(엔)", min_value=0, value=max(0, safe_int(parsed.get("total_yen"))), step=100, key=f"total_{digest}")
                    tax = c4.number_input("영수증에 표시된 소비세(엔, 모르면 0)", min_value=0, value=max(0, safe_int(parsed.get("tax_yen"))), step=10, key=f"tax_{digest}")
                    rate_default = str(parsed.get("rate_type") or "")
                    rate_index = RATE_OPTIONS.index(rate_default) if rate_default in RATE_OPTIONS else 0
                    rate = st.selectbox("세율 구분", RATE_OPTIONS, index=rate_index, key=f"rate_{digest}")
                    tax_free_done = st.checkbox("이 영수증 구매가 매장에서 실제 면세 판매 절차로 처리됨을 확인했습니다.", key=f"done_{digest}")
                    goods_to_export = st.checkbox("이 영수증의 구매 상품을 출국 시 직접 소지해 일본 밖으로 반출할 예정입니다.", key=f"export_{digest}")
                    memo = st.text_area("품목 및 판독 메모", value=str(parsed.get("memo") or ""), key=f"memo_{digest}")
                    st.caption("AI 면세 표기: " + str(parsed.get("tax_free_evidence", "정보 없음")) + " · 불확실성: " + str(parsed.get("confidence_note", "없음")))
                    submitted = st.form_submit_button("확인 후 장부에 등록", use_container_width=True)
                if submitted:
                    try:
                        parsed_date = date.fromisoformat(purchase_date.strip())
                    except ValueError:
                        st.error("구매일은 YYYY-MM-DD 형식으로 입력해 주세요.")
                        continue
                    if not store.strip() or total <= 0:
                        st.error("매장명과 결제 총액을 확인해 주세요.")
                        continue
                    if tax > total:
                        st.error("소비세가 결제 총액보다 클 수 없습니다.")
                        continue
                    if tax_free_done and tax <= 0:
                        st.error("면세 판매 절차를 완료했다고 확인한 영수증은 실제 소비세를 입력해야 자동 판정할 수 있습니다. 세액을 모르면 0으로 두고 나중에 수정해 주세요.")
                        continue
                    latest = load_records()
                    if latest is None:
                        st.error("장부를 다시 읽지 못해 저장을 중단했습니다.")
                        continue
                    user_latest = latest[latest["code"] == active_code].copy()
                    if digest and digest in set(user_latest["img_hash"].astype(str)):
                        st.warning("이미 등록된 이미지입니다. 중복 저장하지 않았습니다.")
                        st.session_state.pending_receipts = [x for x in st.session_state.pending_receipts if x.get("img_hash") != digest]
                        st.rerun()
                    row = {
                        "code": active_code, "date": parsed_date.isoformat(), "store": store.strip(),
                        "total_yen": int(total), "tax_yen": int(tax), "rate_type": rate,
                        "eligible": False, "checked_out": False, "refunded": False,
                        "memo": memo.strip(), "img_hash": digest, "img_thumb": item.get("img_thumb", ""),
                        "tax_free_done": bool(tax_free_done), "export_goods": bool(goods_to_export),
                    }
                    new_my = pd.concat([user_latest, pd.DataFrame([row])], ignore_index=True)
                    new_my["eligible"] = new_my.apply(lambda r: record_status(r, new_my), axis=1)
                    if save_user_records(latest, active_code, new_my):
                        # 상단에서 이미 읽은 사용자 데이터를 재사용해 불필요한 Sheets 읽기를 방지합니다.
                        current_used = safe_int(users_df.at[user_idx, "used_scans"])
                        save_user_scan_count(users_df, user_idx, current_used + 1)
                        st.session_state.pending_receipts = [x for x in st.session_state.pending_receipts if x.get("img_hash") != digest]
                        st.success("영수증을 저장했습니다. 같은 매장·날짜의 다른 영수증 합계도 다시 계산했습니다.")
                        st.rerun()

    with st.expander("✍️ 수기 등록"):
        with st.form("manual_entry"):
            a, b = st.columns(2)
            manual_date = a.date_input("구매일", value=datetime.now(JST).date())
            manual_store = b.text_input("매장명")
            c, d = st.columns(2)
            manual_total = c.number_input("세금 포함 결제 총액(엔)", min_value=0, step=100)
            manual_tax = d.number_input("영수증 표시 소비세(엔)", min_value=0, step=10)
            manual_rate = st.selectbox("세율", RATE_OPTIONS, key="manual_rate")
            procedure_done = st.checkbox("매장에서 여권 제시 및 면세 판매 절차를 완료함")
            export_goods = st.checkbox("구매 상품을 출국 시 직접 소지해 반출할 예정")
            manual_memo = st.text_input("품목 메모")
            manual_submit = st.form_submit_button("수기 내역 저장", use_container_width=True)

        if manual_submit:
            if not manual_store.strip() or manual_total <= 0:
                st.error("매장명과 결제 총액을 입력해 주세요.")
            elif manual_tax > manual_total:
                st.error("소비세가 총액보다 클 수 없습니다.")
            else:
                eligible = False  # 저장 후 같은 매장·같은 날짜의 전체 영수증 합계로 자동 판정
                memo_value = manual_memo.strip()

                latest = load_records()
                if latest is not None:
                    row = {
                        "code": active_code,
                        "date": manual_date.isoformat(),
                        "store": manual_store.strip(),
                        "total_yen": int(manual_total),
                        "tax_yen": int(manual_tax),
                        "rate_type": manual_rate,
                        "eligible": bool(eligible),
                        "checked_out": False,
                        "refunded": False,
                        "memo": memo_value,
                        "img_hash": "",
                        "img_thumb": "",
                        "tax_free_done": bool(procedure_done),
                        "export_goods": bool(export_goods),
                    }
                    new_my = pd.concat(
                        [latest[latest["code"] == active_code], pd.DataFrame([row])],
                        ignore_index=True,
                    )
                    new_my["eligible"] = new_my.apply(lambda r: record_status(r, new_my), axis=1)
                    if save_user_records(latest, active_code, new_my):
                        st.success("수기 내역을 저장했습니다. 동일 매장·날짜의 세전 합계를 자동 재계산했습니다.")
                        st.rerun()


# ============================================================
# 7. 장부 탭
# ============================================================
with tab_ledger:
    st.subheader("내 구매 장부")
    # 앱 상단에서 이미 읽은 records_df를 재사용합니다. 탭 전환/렌더링 때 추가 API 읽기를 하지 않습니다.
    latest_my = my_df.copy().reset_index(drop=True)

    if latest_my.empty:
        st.info("등록된 내역이 없습니다.")
    else:
        export = latest_my[
            ["date", "store", "total_yen", "tax_yen", "rate_type",
             "eligible", "checked_out", "refunded", "memo"]
        ].copy()
        export["eligible"] = latest_my.apply(lambda r: record_status(r, latest_my), axis=1).values
        export.columns = [
            "구매일", "매장", "결제총액(엔)", "영수증 세액(엔)", "세율",
            "면세 확인 기록", "세관 확인 기록", "환급 완료 기록", "메모",
        ]
        st.download_button(
            "📥 CSV 내보내기",
            data=export.to_csv(index=False).encode("utf-8-sig"),
            file_name=f"japan_taxfree_{active_code}.csv",
            mime="text/csv",
            use_container_width=True,
        )

        st.caption(
            "체크박스는 개인 기록용입니다. 체크했다고 세관 확인이나 환급이 실제 완료된 것은 아닙니다."
        )

        for idx, row in latest_my.iterrows():
            with st.container(border=True):
                st.markdown(f"**{row['store']}** · {row['date']}")
                status = "면세 확인 조건 충족(기록상)" if record_status(row, latest_my) else "확인 필요/조건 미충족"
                st.caption(f"{status} · {row['rate_type']}")
                left, right = st.columns(2)
                left.metric("결제 총액", yen(row["total_yen"]))
                right.metric("영수증 세액", yen(row["tax_yen"]))
                group_total = group_pre_tax_total(latest_my, row["store"], row["date"])
                st.caption(f"같은 매장·같은 날짜의 확인된 면세 구매 세전 합계: {yen(group_total)} / 기준 ¥5,000")
                if str(row["memo"]).strip():
                    st.write(str(row["memo"]))

                thumb = str(row.get("img_thumb", "")).strip()
                if thumb and thumb != "nan":
                    with st.expander("영수증 썸네일"):
                        try:
                            st.image(base64.b64decode(thumb), use_container_width=True)
                        except Exception:
                            st.caption("썸네일을 표시할 수 없습니다.")

                old_checked = parse_bool(row["checked_out"])
                old_refunded = parse_bool(row["refunded"])
                with st.form(f"status_form_{idx}"):
                    new_checked = st.checkbox(
                        "공항 세관 확인 완료(실제 확인 후 체크)",
                        value=old_checked,
                    )
                    new_refunded = st.checkbox(
                        "환급금 수령 완료(실제 입금 후 체크)",
                        value=old_refunded,
                    )
                    save_status = st.form_submit_button("상태 저장")
                if save_status:
                    latest_all = load_records()
                    if latest_all is not None:
                        target = latest_all[
                            (latest_all["code"] == active_code)
                        ].copy().reset_index(drop=True)
                        if idx < len(target):
                            target.at[idx, "checked_out"] = bool(new_checked)
                            target.at[idx, "refunded"] = bool(new_refunded)
                            if save_user_records(latest_all, active_code, target):
                                st.success("상태를 저장했습니다.")
                                st.rerun()

                if st.button("이 기록 삭제", key=f"delete_{idx}"):
                    latest_all = load_records()
                    if latest_all is not None:
                        target = latest_all[
                            latest_all["code"] == active_code
                        ].copy().reset_index(drop=True)
                        if idx < len(target):
                            target = target.drop(index=idx).reset_index(drop=True)
                            if save_user_records(latest_all, active_code, target):
                                st.success("기록을 삭제했습니다.")
                                st.rerun()


# ============================================================
# 8. 최신 일본 면세 제도 안내
# ============================================================
with tab_guide:
    st.subheader("2026년 11월 1일 이후 일본 면세 환급 안내")

    st.info(
        "리펀드 방식에서는 면세점에서 세금 포함 가격으로 결제하고, "
        "출국 시 세관이 상품의 국외 반출을 확인한 뒤 면세점 또는 환급사업자가 "
        "소비세 상당액을 환급합니다."
    )

    st.markdown("### 1. 매장에서 구매할 때")
    st.markdown(
        "- 면세 구매 대상자 자격과 여권 등 필요한 서류를 매장에 제시합니다.\n"
        "- 면세점에서 실제 면세 판매 절차를 완료해야 합니다.\n"
        "- 같은 면세점에서 같은 날 세전 합계 5,000엔 이상이어야 합니다.\n"
        "- 서로 다른 매장 구매는 원칙적으로 합산되지 않습니다. 단, 같은 승인 면세 절차 카운터 등 예외가 있을 수 있습니다.\n"
        "- 결제 시에는 소비세가 포함된 가격을 지불합니다.\n"
        "- 환급 등록 방법, 기한, 수수료 및 지급 수단은 매장 안내를 확인합니다."
    )

    st.markdown("### 2. 출국할 때")
    st.markdown(
        "- 구매일로부터 90일 이내 출국 시 공항·항만 세관의 확인 절차를 받아야 합니다.\n"
        "- 세관이 상품 확인을 요구할 수 있으므로 면세 구매품을 제시할 수 있도록 준비합니다.\n"
        "- 구매품을 다른 수하물과 함께 위탁하기 전에 공항 안내 및 항공사·세관 안내를 확인합니다.\n"
        "- 구매 상품을 일본에서 소비하거나 소지하지 않은 경우 환급 확인을 받을 수 없습니다."
    )

    st.markdown("### 3. 환급받을 때")
    st.markdown(
        "- 세관 확인 후 면세점 또는 환급사업자가 환급을 처리합니다.\n"
        "- 카드, 계좌, 앱, 현금 등 구체적인 지급 방식은 사업자별로 다를 수 있습니다.\n"
        "- 환급 수수료, 처리 기간, 등록 마감은 구매 매장의 안내를 따릅니다."
    )

    st.warning(
        "중요: 소모품의 특수 밀봉 포장이 폐지되더라도 일본 국내에서 먹거나 사용해도 된다는 뜻은 아닙니다. "
        "소모품을 일본에서 소비하면 해당 상품의 세관 확인 및 환급을 받을 수 없습니다."
    )

    st.markdown("### 4. 금액·세율 계산 참고")
    st.markdown(
        "- 10% 세율 상품의 세금 포함 금액에서 소비세 비중은 약 9.09%입니다.\n"
        "- 8% 세율 상품의 세금 포함 금액에서 소비세 비중은 약 7.41%입니다.\n"
        "- 혼합 세율 영수증은 총액만으로 정확한 세액을 계산할 수 없으므로 영수증의 실제 세액을 입력하세요.\n"
        "- 앱의 계산값은 참고용이며, 최종 환급액과 일치한다고 보장하지 않습니다."
    )

    st.markdown("### 공식 자료")
    st.markdown(
        "- [일본 세관: Tax Exemption (Refund) Program](https://www.customs.go.jp/kaigairyoko/taxrefund.htm)\n"
        "- [일본 관광청: 여행자용 리펀드 방식 안내](https://www.mlit.go.jp/kankocho/tax-free/page01_000001_00021.html)\n"
        "- [일본 관광청: 여행자용 자주 묻는 질문](https://www.mlit.go.jp/kankocho/tax-free/page01_000001_00023.html)\n"
        "- [일본 국세청: 리펀드 방식 제도 개요 PDF](https://www.nta.go.jp/publication/pamph/shohi/menzei/202506/pdf/0025006-106.pdf)"
    )


# ============================================================
# 9. 하단 고지
# ============================================================
st.divider()
st.caption(
    "본 앱은 영수증 OCR, 개인 지출 기록 및 출국 준비를 돕는 보조 도구입니다. "
    "AI 판독·체크박스·예상 세액은 면세 자격, 면세 판매 성립, 세관 확인 또는 환급을 보증하지 않습니다. "
    "실제 절차는 일본 세관, 면세점 및 환급사업자의 최신 안내를 따르세요."
)
