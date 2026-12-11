import base64
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import re
import urllib.request
import pandas as pd
from PIL import Image
import streamlit as st
from streamlit_gsheets import GSheetsConnection

try:
  from google import genai
except ImportError:
  genai = None

st.set_page_config(
    page_title="일본 신(新) 면세 사후환급 트래커 PRO",
    page_icon="🧾",
    layout="centered",
    initial_sidebar_state="collapsed",
)

conn = st.connection("gsheets", type=GSheetsConnection)
JST = timezone(timedelta(hours=9))

USER_COLS = [
    "code",
    "plan_name",
    "max_scans",
    "used_scans",
    "expire_date",
    "memo",
]
RECORD_COLS = [
    "code",
    "date",
    "store",
    "total_yen",
    "tax_yen",
    "rate_type",
    "eligible",
    "checked_out",
    "refunded",
    "memo",
    "img_hash",
    "img_thumb",
]


def load_users_df():
  try:
    u_df = conn.read(worksheet="pro_users", ttl=0)
    if u_df.empty:
      return pd.DataFrame(columns=USER_COLS)
    for col in USER_COLS:
      if col not in u_df.columns:
        u_df[col] = ""
    u_df["code"] = u_df["code"].astype(str).str.strip().str.upper()
    u_df["max_scans"] = (
        pd.to_numeric(u_df["max_scans"], errors="coerce").fillna(0).astype(int)
    )
    u_df["used_scans"] = (
        pd.to_numeric(u_df["used_scans"], errors="coerce").fillna(0).astype(int)
    )
    return u_df
  except Exception:
    return pd.DataFrame(columns=USER_COLS)


def load_all_records_df():
  try:
    r_df = conn.read(worksheet="pro_records", ttl=0)
    if r_df.empty:
      return pd.DataFrame(columns=RECORD_COLS)
    for col in RECORD_COLS:
      if col not in r_df.columns:
        r_df[col] = ""
    r_df["code"] = r_df["code"].astype(str).str.strip().str.upper()
    r_df["img_hash"] = r_df["img_hash"].fillna("").astype(str).str.strip()
    r_df["img_thumb"] = r_df["img_thumb"].fillna("").astype(str).str.strip()
    for col in ["total_yen", "tax_yen"]:
      r_df[col] = (
          pd.to_numeric(r_df[col], errors="coerce").fillna(0).astype(int)
      )
    for col in ["eligible", "checked_out", "refunded"]:
      r_df[col] = r_df[col].fillna(False).astype(bool)
    return r_df
  except Exception:
    return pd.DataFrame(columns=RECORD_COLS)


def safe_update_users(df_users: pd.DataFrame):
  try:
    conn.update(worksheet="pro_users", data=df_users[USER_COLS])
    return True
  except Exception:
    st.error(
        "⚠️ 일시적인 통신 지연으로 이용권 정보 저장에 실패했습니다. 3초 후 다시 시도해 주세요."
    )
    return False


def safe_update_records(df_to_save: pd.DataFrame):
  try:
    if df_to_save.empty:
      empty_with_cols = pd.DataFrame(columns=RECORD_COLS)
      conn.update(worksheet="pro_records", data=empty_with_cols)
    else:
      conn.update(worksheet="pro_records", data=df_to_save[RECORD_COLS])
    return True
  except Exception:
    st.error(
        "⚠️ 일시적인 통신 지연으로 장부 저장에 실패했습니다. 3초 후 다시 시도해 주세요."
    )
    return False


@st.cache_data(ttl=3600)
def get_live_jpy_rate():
  try:
    api_url = "https://open." + "er-api.com" + "/v6/latest/JPY"
    req = urllib.request.urlopen(api_url, timeout=3)
    data = json.loads(req.read().decode("utf-8"))
    krw_per_1jpy = float(data["rates"]["KRW"])
    return int(round(krw_per_1jpy * 100))
  except Exception:
    return 930


def optimize_image_for_ai(image_file, max_width: int = 1024):
  img = Image.open(image_file)
  if img.mode in ("RGBA", "P"):
    img = img.convert("RGB")
  w, h = img.size
  if w > max_width:
    new_h = int(h * (max_width / float(w)))
    img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)
  buf = io.BytesIO()
  img.save(buf, format="JPEG", quality=85)
  buf.seek(0)
  return Image.open(buf)


def create_sheet_thumbnail_b64(image_file, max_width: int = 300):
  try:
    img = Image.open(image_file)
    if img.mode in ("RGBA", "P"):
      img = img.convert("RGB")
    w, h = img.size
    if w > max_width:
      new_h = int(h * (max_width / float(w)))
      img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=40)
    b64_str = base64.b64encode(buf.getvalue()).decode("utf-8")
    return b64_str if len(b64_str) < 48000 else ""
  except Exception:
    return ""


def analyze_receipt_with_gemini(image_file):
  api_key = st.secrets.get("GEMINI_API_KEY", "")
  if not api_key or genai is None:
    return (
        None,
        "AI 서버 키가 설정되지 않았습니다. 아래 수기 입력을 이용해 주세요.",
    )

  client = genai.Client(api_key=api_key)
  opt_img = optimize_image_for_ai(image_file)
  prompt = """
    이 일본 쇼핑 영수증 이미지를 분석해서 아래 JSON 형식으로만 정확히 답해줘. 다른 말은 절대 쓰지 마.
    {
      "store": "매장명 (한국어 또는 영어/일본어)",
      "total_yen": 세금포함 총 결제금액(숫자만, 예: 11000),
      "tax_yen": 소비세 금액(숫자만, 영수증에 없으면 total_yen의 약 9.09%로 계산),
      "rate_type": "10%(일반/잡화)" 또는 "8%(식품/의약품)" 또는 "혼합(8%+10%)",
      "has_tax_free_mark": 영수증에 Tax-Free, 免税, 輸出物品販売場, 税関確認後免税 등의 표기가 있으면 true, 없으면 false,
      "is_service_or_dining": 일반 식당 식사, 카페 음료, 숙박, 교통비, 입장권 영수증이면 true, 일반 쇼핑 물품이면 false,
      "memo": "주요 구매 품목 1줄 요약"
    }
    """
  for m_name in [
      "gemini-3.5-flash-lite",
      "gemini-2.5-flash-lite",
      "gemini-3.5-flash",
  ]:
    try:
      response = client.models.generate_content(
          model=m_name, contents=[opt_img, prompt]
      )
      raw_text = response.text.strip()
      match = re.search(r"\{.*\}", raw_text, re.DOTALL)
      if match:
        return json.loads(match.group(0)), None
    except Exception:
      continue
  return (
      None,
      "❌ 일시적인 서버 혼잡으로 판독에 실패했습니다. (스캔 횟수는 차감되지 않았습니다. 3초 후 다시 눌러주세요!)",
  )


# ==========================================
# 0단계: 전용 코드(PIN) 인증 및 자동 로그인 유지
# ==========================================
url_code = st.query_params.get("code", "").strip().upper()
if url_code:
  st.session_state.auth_code = url_code
elif "auth_code" not in st.session_state:
  st.session_state.auth_code = ""

if not st.session_state.auth_code:
  st.title("🧾 일본 신(新) 면세 트래커 PRO")
  st.caption("2026.11 개정 '선결제·공항 세관확인·사후환급' 공식 기준 대응")
  with st.container(border=True):
    st.subheader("🔑 전용 여행 코드 입력")
    st.markdown(
        "발급받으신 **전용 접속 코드**를 입력하시면 고객님만의 독립된 면세 장부가 열립니다."
    )
    input_code = (
        st.text_input("전용 접속 코드", placeholder="예: JP26-XXXX")
        .strip()
        .upper()
    )
    if st.button("🚀 내 면세 장부 열기", use_container_width=True, type="primary"):
      if not input_code:
        st.warning("접속 코드를 입력해 주세요.")
      else:
        users_df = load_users_df()
        matched = users_df[users_df["code"] == input_code]
        if matched.empty:
          st.error(
              "❌ 유효하지 않은 접속 코드입니다. 오타가 없는지 다시 확인해 주세요."
          )
        else:
          exp_str = str(matched.iloc[0]["expire_date"]).strip()
          today_str = datetime.now(JST).strftime("%Y-%m-%d")
          if exp_str and exp_str != "nan" and today_str > exp_str:
            st.error(
                f"⏰ 이용 기간이 만료된 코드입니다. (만료일: {exp_str})"
            )
          else:
            st.session_state.auth_code = input_code
            st.query_params["code"] = input_code
            st.rerun()
  st.caption(
      "※ 본 서비스는 여행자의 편의를 돕는 계산·기록 보조 도구이며, 최종 면세 승인 여부는 일본 세관 및 면세점 규정에 따릅니다."
  )
  st.stop()
# ==========================================
# 인증 통과 후 메인 화면 로드
# ==========================================
active_code = st.session_state.auth_code
users_df = load_users_df()
user_row_idx = users_df[users_df["code"] == active_code].index

if len(user_row_idx) == 0:
  st.session_state.auth_code = ""
  st.query_params.clear()
  st.rerun()

u_idx = user_row_idx[0]
exp_check = str(users_df.at[u_idx, "expire_date"]).strip()
if (
    exp_check
    and exp_check != "nan"
    and datetime.now(JST).strftime("%Y-%m-%d") > exp_check
):
  st.session_state.auth_code = ""
  st.query_params.clear()
  st.rerun()

plan_name = str(users_df.at[u_idx, "plan_name"])
max_scans = int(users_df.at[u_idx, "max_scans"])
used_scans = int(users_df.at[u_idx, "used_scans"])
remain_scans = max(0, max_scans - used_scans)
exp_badge = (
    f" · 만료일: `{exp_check}`" if exp_check and exp_check != "nan" else ""
)

all_records_df = load_all_records_df()
my_df = all_records_df[all_records_df["code"] == active_code].reset_index(
    drop=True
)

top_c1, top_c2 = st.columns([0.75, 0.25])
top_c1.title("🧾 일본 신(新) 면세 트래커")
if top_c2.button("🔒 로그아웃", use_container_width=True):
  st.session_state.auth_code = ""
  st.query_params.clear()
  st.session_state.pop("scanned_hashes", None)
  st.session_state.pop("last_auto_result", None)
  st.rerun()

st.caption(
    "📱 **이용 팁:** 카카오톡으로 여셨다면 우측 메뉴에서 **'다른 브라우저(사파리·크롬)로 열기'** 후 **'홈 화면에 추가'**를 해두시면 여행 내내 앱처럼 쓰실 수 있습니다."
)

bar_c1, bar_c2 = st.columns([0.7, 0.3])
bar_c1.info(
    f"🎟️ **이용권:** `{plan_name}` (`{active_code}`{exp_badge})\n\n"
    f"🤖 **잔여 AI 스캔:** **{remain_scans} / {max_scans}회**"
)
live_rate = get_live_jpy_rate()
fx_rate = bar_c2.number_input(
    "실시간 환율(100엔당 원)",
    min_value=500,
    max_value=2000,
    value=live_rate,
    step=5,
)

valid_df = my_df[my_df["eligible"] == True]
excluded_df = my_df[my_df["eligible"] == False]
tot_spent = int(valid_df["total_yen"].sum())
tot_refund = int(valid_df["tax_yen"].sum())
refunded_df = valid_df[valid_df["refunded"] == True]
done_refund = int(refunded_df["tax_yen"].sum())

c1, c2, c3, c4 = st.columns(4)
c1.metric(
    "면세 대상 구매",
    f"¥{tot_spent:,}",
    f"{len(valid_df)}건 인정 (제외 {len(excluded_df)}건)",
)
c2.metric(
    "예상 환급 소비세",
    f"¥{tot_refund:,}",
    f"약 {int(tot_refund * (fx_rate / 100)):,}원",
)
c3.metric(
    "공항 세관 스캔",
    f"{int(valid_df['checked_out'].sum())} / {len(valid_df)}건",
    "위탁 전 필수",
)
c4.metric(
    "실제 환급 완료",
    f"¥{done_refund:,}",
    f"{len(refunded_df)}건 입금됨",
)
st.caption(
    "※ 예상 환급 소비세는 세금 전액 기준이며, 실제 입금액은 백화점·환급대행사 수수료(약 1.5~3.3%) 및 카드사 매입 환율에 따라 일부 차이가 날 수 있습니다."
)

tab1, tab2, tab3 = st.tabs([
    "📸 원클릭 자동 판독 & 등록",
    "💰 내 장부 & 필터·출국 체크",
    "🗺️ 그림으로 보는 면세 가이드",
])

with tab1:
  if "scanned_hashes" not in st.session_state:
    st.session_state.scanned_hashes = {}

  last_res = st.session_state.get("last_auto_result")
  if last_res:
    if last_res["status"] == "registered":
      st.toast(
          f"면세 인정 & 자동 등록 완료! (잔여: {remain_scans}회)", icon="🎉"
      )
      st.success(
          f"🎉 **면세 환급 대상 영수증으로 판정되어 내 장부에 자동 등록되었습니다!**\n"
          f"- **매장:** {last_res['store']} | **결제총액:** ¥{last_res['total_yen']:,} | **예상환급:** ¥{last_res['tax_yen']:,} *(AI 스캔 1회 차감됨)*"
      )
    elif last_res["status"] == "rejected":
      st.toast(f"면세 불가 판정 (장부 미등록 / 잔여: {remain_scans}회)", icon="🚫")
      st.error(
          f"🚫 **면세 환급 불가 영수증으로 판정되어 기본 장부에 등록되지 않았습니다.** *(AI 스캔 1회 차감됨)*\n"
          f"- **판정 사유:** {last_res['reason']}\n"
          f"- **판독 내역:** {last_res['store']} / 총액 ¥{last_res['total_yen']:,} (세금 ¥{last_res['tax_yen']:,})"
      )
      if not last_res.get("force_saved", False):
        if st.button(
            "➕ 면세 제외(일반 지출) 항목으로 장부에 남기기 (가계부 기록용)",
            use_container_width=True,
        ):
          new_row = pd.DataFrame([{
              "code": active_code,
              "date": datetime.now(JST).strftime("%Y-%m-%d"),
              "store": last_res["store"],
              "total_yen": last_res["total_yen"],
              "tax_yen": last_res["tax_yen"],
              "rate_type": last_res.get("rate_type", "10%(일반/잡화)"),
              "eligible": False,
              "checked_out": False,
              "refunded": False,
              "memo": f"[면세제외] {last_res.get('memo', '')}".strip(),
              "img_hash": last_res.get("img_hash", ""),
              "img_thumb": last_res.get("img_thumb", ""),
          }])
          latest_all = load_all_records_df()
          if safe_update_records(
              pd.concat([latest_all, new_row], ignore_index=True)
          ):
            st.session_state.last_auto_result["force_saved"] = True
            st.toast(
                "면세 제외(일반 지출) 항목으로 장부에 추가되었습니다!", icon="🧾"
            )
            st.rerun()

  st.subheader("1️⃣ 영수증 사진 업로드 → 원클릭 자동 판독 & 장부 등록")
  if remain_scans <= 0:
    st.warning(
        "⚠️ **제공된 AI 자동 스캔 횟수를 모두 사용하셨습니다.** 아래 2번 수기 입력 칸으로는 여행 내내 무제한 무료 등록이 가능합니다!"
    )
  else:
    uploaded_img = st.file_uploader(
        "영수증 촬영 또는 앨범에서 선택 (자동으로 면세 여부를 판정해 면세 대상만 장부에 등록합니다)",
        type=["jpg", "jpeg", "png", "webp"],
    )
    if uploaded_img:
      img_bytes = uploaded_img.getvalue()
      img_hash = hashlib.md5(img_bytes).hexdigest()
      saved_hashes = (
          set(my_df["img_hash"].tolist()) if not my_df.empty else set()
      )
      col_img, col_btn = st.columns([0.45, 0.55])
      col_img.image(
          uploaded_img, caption="업로드된 영수증 원본", use_container_width=True
      )
      with col_btn:
        if (
            img_hash in st.session_state.scanned_hashes
            or img_hash in saved_hashes
        ):
          prev_info = st.session_state.scanned_hashes.get(img_hash)
          if prev_info:
            st.info(
                f"✅ **이미 판독이 완료된 영수증입니다.** *(추가 차감 및 중복 등록 없음)*\n\n"
                f"- **판정 결과:** {prev_info['badge']}\n"
                f"- **매장 / 금액:** {prev_info['store']} (¥{prev_info['total_yen']:,})"
            )
          else:
            st.info(
                "✅ **이미 내 장부에 등록 완료된 영수증입니다.** *(새로고침/재접속 시에도 중복 차감 및 중복 등록이 차단됩니다)*"
            )
        else:
          st.info(
              f"아래 버튼을 누르면 AI가 영수증을 판독하고, **면세 가능 영수증만 자동으로 장부에 등록**합니다. (잔여: {remain_scans}회)"
          )
          if st.button(
              "🤖 영수증 자동 판독 및 등록 실행 (1회 차감)",
              use_container_width=True,
              type="primary",
          ):
            with st.spinner("AI가 영수증을 정밀 판독 중입니다..."):
              parsed, err = analyze_receipt_with_gemini(uploaded_img)
              if err:
                st.error(err)
              elif parsed:
                users_df.at[u_idx, "used_scans"] = used_scans + 1
                if safe_update_users(users_df):
                  thumb_b64 = create_sheet_thumbnail_b64(uploaded_img)
                  store_nm = str(parsed.get("store", "미확인 매장")).strip()
                  tot_y = int(parsed.get("total_yen", 0))
                  tax_y = int(parsed.get("tax_yen", 0))
                  r_type = str(parsed.get("rate_type", "10%(일반/잡화)"))
                  has_tf = bool(parsed.get("has_tax_free_mark", False))
                  is_srv = bool(parsed.get("is_service_or_dining", False))
                  memo_tx = str(parsed.get("memo", "")).strip()

                  supply_price = tot_y - tax_y
                  reasons = []
                  if not has_tf:
                    reasons.append("영수증 내 'Tax-Free / 免税' 공식 표기 없음")
                  if is_srv:
                    reasons.append("식당·카페·교통·숙박 등 현지 소비 서비스 영수증")
                  if supply_price < 5000:
                    reasons.append(
                        f"세전 공급가액(¥{supply_price:,})이 면세 기준(¥5,000) 미만"
                    )

                  is_valid_tf = len(reasons) == 0

                  if is_valid_tf:
                    new_row = pd.DataFrame([{
                        "code": active_code,
                        "date": datetime.now(JST).strftime("%Y-%m-%d"),
                        "store": store_nm,
                        "total_yen": tot_y,
                        "tax_yen": tax_y,
                        "rate_type": r_type,
                        "eligible": True,
                        "checked_out": False,
                        "refunded": False,
                        "memo": memo_tx,
                        "img_hash": img_hash,
                        "img_thumb": thumb_b64,
                    }])
                    latest_all = load_all_records_df()
                    safe_update_records(
                        pd.concat([latest_all, new_row], ignore_index=True)
                    )
                    res_obj = {
                        "status": "registered",
                        "badge": "⭕ 면세 인정 (자동 등록 완료)",
                        "store": store_nm,
                        "total_yen": tot_y,
                        "tax_yen": tax_y,
                    }
                  else:
                    res_obj = {
                        "status": "rejected",
                        "badge": "🚫 면세 불가 (미등록)",
                        "reason": " / ".join(reasons),
                        "store": store_nm,
                        "total_yen": tot_y,
                        "tax_yen": tax_y,
                        "rate_type": r_type,
                        "memo": memo_tx,
                        "img_hash": img_hash,
                        "img_thumb": thumb_b64,
                        "force_saved": False,
                    }

                  st.session_state.scanned_hashes[img_hash] = res_obj
                  st.session_state.last_auto_result = res_obj
                  st.rerun()

  with st.expander("✍️ 수기 영수증 등록 (AI 미인식 / 당일·동일 매장 합산 건)"):
    with st.form("manual_entry_form"):
      f1, f2 = st.columns(2)
      m_date = f1.text_input(
          "구매 날짜", value=datetime.now(JST).strftime("%Y-%m-%d")
      )
      m_store = f2.text_input("매장명", placeholder="예: 돈키호테 도톤보리점")
      f3, f4, f5 = st.columns(3)
      m_total = f3.number_input("세금포함 결제총액(¥)", min_value=0, step=100)
      m_tax = f4.number_input(
          "환급받을 소비세(¥) (0 입력 시 10% 자동계산)", min_value=0, step=10
      )
      m_rate = f5.selectbox(
          "세율 구분", ["10%(일반/잡화)", "8%(식품/의약품)", "혼합(8%+10%)"]
      )
      m_combined = st.checkbox(
          "🛍️ 같은 날·동일 매장(백화점·쇼핑몰) 합산 세전 5,000엔 이상 충족 영수증입니다"
      )
      m_memo = st.text_input(
          "구매 품목 메모", placeholder="예: 동전파스, 과자, 의류 2벌"
      )
      if st.form_submit_button("✅ 수기 내역 장부에 추가", use_container_width=True):
        if not m_store.strip() or m_total <= 0:
          st.error("매장명과 결제총액을 입력해 주세요.")
        else:
          final_tax = (
              m_tax
              if m_tax > 0
              else int(round(m_total - (m_total / 1.10)))
          )
          supply_val = m_total - final_tax
          if supply_val < 5000 and not m_combined:
            st.error(
                f"🚫 세전 공급가액(¥{supply_val:,})이 ¥5,000 미만입니다. 만약 같은 날·같은 매장의 다른 영수증과 합산해 5,000엔이 넘는다면 위 '합산 충족' 체크박스를 선택해 주세요!"
            )
          else:
            memo_final = m_memo.strip()
            if m_combined and "[당일합산]" not in memo_final:
              memo_final = f"[당일합산] {memo_final}".strip()
            new_row = pd.DataFrame([{
                "code": active_code,
                "date": m_date,
                "store": m_store.strip(),
                "total_yen": m_total,
                "tax_yen": final_tax,
                "rate_type": m_rate,
                "eligible": True,
                "checked_out": False,
                "refunded": False,
                "memo": memo_final,
                "img_hash": "",
                "img_thumb": "",
            }])
            latest_all = load_all_records_df()
            if safe_update_records(
                pd.concat([latest_all, new_row], ignore_index=True)
            ):
              st.toast("수기 입력 내역이 장부에 등록되었습니다!", icon="✅")
              st.rerun()
with tab2:
  head_c1, head_c2 = st.columns([0.65, 0.35])
  head_c1.subheader("📋 내 장부 & 공항 출국 체크")
  if not my_df.empty:
    export_df = my_df[[
        "date",
        "store",
        "total_yen",
        "tax_yen",
        "rate_type",
        "eligible",
        "checked_out",
        "refunded",
        "memo",
    ]].copy()
    export_df.columns = [
        "구매날짜",
        "매장명",
        "결제총액(엔)",
        "예상환급액(엔)",
        "세율구분",
        "면세인정여부",
        "공항세관스캔",
        "환급입금완료",
        "구매품목메모",
    ]
    csv_bytes = export_df.to_csv(index=False).encode("utf-8-sig")
    head_c2.download_button(
        "📥 엑셀(CSV) 내보내기",
        data=csv_bytes,
        file_name=f"japan_taxfree_{active_code}.csv",
        mime="text/csv",
        use_container_width=True,
    )

  st.warning(
      "🧾 **중요 보관 안내:** 앱에 저장된 영수증 썸네일은 대조 확인용입니다. 출국장 세관 확인 및 카드사 환급 입금이 최종 완료될 때까지 **종이 영수증 원본은 절대 버리지 마세요!**"
  )

  if my_df.empty:
    st.info(
        "아직 등록된 영수증이 없습니다. 왼쪽 탭에서 영수증 사진을 올려 자동 등록해 보세요!"
    )
  else:
    filter_opt = st.radio(
        "🔍 장부 필터 보기",
        [
            f"전체 ({len(my_df)}건)",
            f"✅ 면세 인정만 ({len(valid_df)}건)",
            f"🧾 면세 제외만 ({len(excluded_df)}건)",
            f"🛫 공항 미스캔만 ({len(valid_df[valid_df['checked_out'] == False])}건)",
        ],
        horizontal=True,
    )

    updated_my_rows = []
    state_changed = False
    rate_opts = ["10%(일반/잡화)", "8%(식품/의약품)", "혼합(8%+10%)"]
    displayed_count = 0

    for idx, row in my_df.iterrows():
      is_el = bool(row["eligible"])
      prev_out = bool(row["checked_out"])
      prev_ref = bool(row["refunded"])

      row_dict = row.to_dict()
      updated_my_rows.append(row_dict)

      if filter_opt.startswith("✅") and not is_el:
        continue
      if filter_opt.startswith("🧾") and is_el:
        continue
      if filter_opt.startswith("🛫") and (not is_el or prev_out):
        continue

      displayed_count += 1
      with st.container(border=True):
        c_top1, c_top2 = st.columns([0.75, 0.25])
        if is_el:
          c_top1.markdown(f"#### {row['store']}  `✅ 면세인정`")
        else:
          c_top1.markdown(f"#### {row['store']}  `🧾 면세제외(일반지출)`")
        c_top1.caption(f"📅 {row['date']} · 🏷️ {row['rate_type']}")

        if c_top2.button("🗑️ 삭제", key=f"del_pro_{idx}"):
          updated_my_rows.pop()
          state_changed = True
          continue

        m1, m2 = st.columns(2)
        m1.metric("결제 총액", f"¥{int(row['total_yen']):,}")
        if is_el:
          m2.metric("예상 환급액", f"¥{int(row['tax_yen']):,}")
        else:
          m2.metric("예상 환급액", "¥0 (면세 제외)", f"소비세 ¥{int(row['tax_yen']):,}")

        if str(row["memo"]).strip():
          st.info(f"📦 품목: {row['memo']}")

        thumb_data = str(row.get("img_thumb", "")).strip()
        if thumb_data and thumb_data != "nan":
          with st.expander("🖼️ 영수증 원본 썸네일 보기"):
            try:
              st.image(
                  base64.b64decode(thumb_data),
                  caption="촬영된 영수증 대조용 이미지",
                  use_container_width=True,
              )
            except Exception:
              st.caption("이미지를 불러올 수 없습니다.")

        if is_el:
          chk1, chk2 = st.columns(2)
          c_out = chk1.checkbox(
              "🛫 공항 세관 여권스캔 완료", value=prev_out, key=f"pco_{idx}"
          )
          c_ref = chk2.checkbox(
              "💸 실제 환급금 입금 완료", value=prev_ref, key=f"prf_{idx}"
          )
          if c_out != prev_out or c_ref != prev_ref:
            row_dict["checked_out"] = c_out
            row_dict["refunded"] = c_ref
            state_changed = True

        with st.expander("✏️ 금액·세율·면세여부·품목 수정 (횟수 차감 없음)"):
          with st.form(f"edit_form_{idx}"):
            ef1, ef2 = st.columns(2)
            e_store = ef1.text_input("매장명", value=str(row["store"]))
            e_date = ef2.text_input("날짜", value=str(row["date"]))
            ef3, ef4, ef5 = st.columns(3)
            e_tot = ef3.number_input(
                "결제 총액(¥)",
                min_value=0,
                step=100,
                value=int(row["total_yen"]),
            )
            e_tax = ef4.number_input(
                "소비세(¥)",
                min_value=0,
                step=10,
                value=int(row["tax_yen"]),
            )
            cur_r = str(row["rate_type"])
            r_idx = rate_opts.index(cur_r) if cur_r in rate_opts else 0
            e_rate = ef5.selectbox("세율 구분", rate_opts, index=r_idx)
            e_el = st.checkbox(
                "✅ 면세 환급 대상(면세 인정)으로 포함 (체크 해제 시 일반 지출로 분리)",
                value=is_el,
            )
            e_memo = st.text_input("구매 품목 메모", value=str(row["memo"]))
            if st.form_submit_button("💾 수정 내용 저장", use_container_width=True):
              row_dict["store"] = e_store.strip()
              row_dict["date"] = e_date.strip()
              row_dict["total_yen"] = int(e_tot)
              row_dict["tax_yen"] = int(e_tax)
              row_dict["rate_type"] = e_rate
              row_dict["eligible"] = bool(e_el)
              row_dict["memo"] = e_memo.strip()

              all_updated = []
              for j in range(len(my_df)):
                if j == idx:
                  all_updated.append(row_dict)
                else:
                  r_copy = my_df.iloc[j].to_dict()
                  if bool(r_copy["eligible"]):
                    r_copy["checked_out"] = st.session_state.get(
                        f"pco_{j}", bool(r_copy["checked_out"])
                    )
                    r_copy["refunded"] = st.session_state.get(
                        f"prf_{j}", bool(r_copy["refunded"])
                    )
                  all_updated.append(r_copy)

              latest_all = load_all_records_df()
              others_df = latest_all[latest_all["code"] != active_code]
              new_my_df = pd.DataFrame(all_updated, columns=RECORD_COLS)
              if safe_update_records(
                  pd.concat([others_df, new_my_df], ignore_index=True)
              ):
                st.toast("수정 내용이 저장되었습니다!", icon="✅")
                st.rerun()

    if displayed_count == 0:
      st.info("선택하신 필터 조건에 해당하는 영수증이 없습니다.")

    if state_changed:
      latest_all = load_all_records_df()
      others_df = latest_all[latest_all["code"] != active_code]
      new_my_df = pd.DataFrame(updated_my_rows, columns=RECORD_COLS)
      if safe_update_records(
          pd.concat([others_df, new_my_df], ignore_index=True)
      ):
        st.toast("변경사항이 자동 저장되었습니다!", icon="✅")
        st.rerun()

with tab3:
  st.subheader("🗺️ 한눈에 보는 2026 신(新) 일본 면세 4단계")
  st.info(
      "💡 **핵심 요약:** 이제 매장에서 10%를 즉시 깎아주지 않습니다! **정가로 결제 → 영수증 QR로 환급 수단 등록 → 공항 세관에서 여권 스캔 → 출국 후 카드/계좌로 돌려받는** 사후 환급 방식입니다."
  )

  g1, g2, g3, g4 = st.columns(4)
  with g1:
    with st.container(border=True):
      st.markdown("#### 🛍️ 1. 매장 결제")
      st.markdown(
          "- 세전 **5,000엔↑** 구매\n"
          "- **실물 여권** 필수 제시\n"
          "- **세금포함 정가** 결제\n"
          "- 📲 **영수증 QR**로 환급 카드/계좌 등록 *(기한 내 필수)*\n"
          "- *(특수 밀봉봉투 폐지됨)*"
      )
  with g2:
    with st.container(border=True):
      st.markdown("#### 🧳 2. 공항 스캔")
      st.markdown(
          "- ⚠️ **캐리어 위탁 전** 필수!\n"
          "- 출국장 **세관 단말기**에 여권 먼저 스캔\n"
          "- 100ml↑ 액체류는 스캔 후 캐리어에 위탁\n"
          "- **100만엔↑ 고가품**은 기내 휴대 후 제시"
      )
  with g3:
    with st.container(border=True):
      st.markdown("#### 🛂 3. 세관 판정")
      st.markdown(
          "- 🟢 **초록불:** 즉시 통과! 카운터에서 짐 부치기\n"
          "- 🔴 **빨간불:** 세관 직원에게 실물 물품 보여준 뒤 반출 승인\n"
          "- *(금·백금 귀금속은 유인 검사 대상)*"
      )
  with g4:
    with st.container(border=True):
      st.markdown("#### 💸 4. 사후 환급")
      st.markdown(
          "- 세관 반출 승인 및 출국 심사 통과 완료 후\n"
          "- 사전 등록한 **신용카드·계좌**로 소비세 자동 입금\n"
          "- *(카드사별 며칠~수주 소요)*"
      )

  st.markdown("### 🧾 면세 가능 영수증 vs 불가능 영수증 공식 구분 기준")
  col_ok, col_no = st.columns(2)
  with col_ok:
    with st.container(border=True):
      st.markdown("#### ⭕ 환급 가능한 영수증")
      st.markdown("""
* **공식 면세 표기:** 영수증 상·하단에 **`Tax-Free`**, **`免税`**, **`輸出物品販売場`**, **`税関確認後免税`** 문구 또는 환급 등록용 **QR코드**가 출력되어 있음
* **금액 조건:** 같은 매장·같은 날 합산 **세전 5,000엔 이상** (세후 8% 기준 5,400엔↑ / 10% 기준 5,500엔↑)
* **품목 합산 허용:** 2026년 11월 개정으로 **일반물품(의류·잡화)과 소모품(과자·화장품)을 합산해 세전 5,000엔**만 넘어도 면세 인정 (소모품 50만 엔 상한 및 특수 밀봉 포장 폐지)
* **원형 유지:** 출국 시 세관 확인 전까지 일본 현지에서 개봉·취식하지 않고 그대로 소지
""")

  with col_no:
    with st.container(border=True):
      st.markdown("#### ❌ 환급 불가능한 영수증")
      st.markdown("""
* **현지 소비 서비스:** 일반 식당·카페·이자카야 식사비, 호텔 숙박비, 대중교통·택시 요금, 테마파크·수족관 입장권
* **여권 미제시 일반 결제:** 면세 계산대에서 실물 여권을 제시하지 않고 일반 결제한 영수증 (**구매 후 사후 소급 등록 절대 불가**)
* **세전 금액 미달:** 결제 총액(세후)이 5,200엔이더라도 소비세를 뺀 공급가액이 4,727엔으로 **세전 5,000엔 미만**인 영수증
* **현지 개봉·사용:** 면세 구매한 과자·음료·화장품을 출국 전 일본에서 뜯어 사용하거나 먹은 경우 (세관 적발 시 전액 환급 거절)
* **수하물 선(先) 위탁:** 공항 세관 단말기 여권 스캔 전에 항공사 카운터에 캐리어를 먼저 부쳐 실물 확인이 불가능해진 경우
""")

  st.error(
      "🚨 **일본 공항 출국장 필수 행동 수칙 3가지**\n"
      "1. **환급 수단 사전 등록:** 쇼핑 후 영수증의 **QR코드**를 스캔해 환급받을 해외 겸용 신용·체크카드를 기한 내(영수증 표기일 기준) 반드시 등록하세요.\n"
      "2. **세관 스캔 → 수하물 위탁 순서 엄수:** 100ml 초과 액체류(화장품·사케 등)나 일반 쇼핑품은 **항공사에 짐을 부치기 전 세관 단말기에서 여권을 먼저 스캔**한 뒤 캐리어에 넣어 위탁하세요.\n"
      "3. **고가품(세전 100만 엔 이상) 기내 반입:** 세전 100만 엔 이상 단일 고가품은 위탁 수하물로 부칠 수 없으며, 반드시 **기내에 휴대해 보안검색 통과 후 출국장 세관 카운터에 실물을 직접 제시**해야 합니다."
  )

st.divider()
st.caption(
    "⚖️ **면책 고지:** 본 앱은 여행자의 쇼핑 정산과 공항 출국 체크를 돕는 보조 도구입니다. AI 판독 결과는 반드시 영수증 원본과 대조해 주시기 바라며, 최종 면세 승인 및 환급 여부는 일본 세관·면세점·환급사업자의 공식 규정에 따릅니다."
)
