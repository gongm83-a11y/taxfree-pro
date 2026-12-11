from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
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
]


def load_users_df():
  try:
    u_df = conn.read(worksheet="pro_users", ttl=0)
    if u_df.empty:
      return pd.DataFrame(columns=USER_COLS)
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
    r_df["code"] = r_df["code"].astype(str).str.strip().str.upper()
    for col in ["total_yen", "tax_yen"]:
      r_df[col] = (
          pd.to_numeric(r_df[col], errors="coerce").fillna(0).astype(int)
      )
    for col in ["eligible", "checked_out", "refunded"]:
      r_df[col] = r_df[col].fillna(False).astype(bool)
    return r_df
  except Exception:
    return pd.DataFrame(columns=RECORD_COLS)


def safe_update_records(df_to_save: pd.DataFrame):
  if df_to_save.empty:
    empty_with_cols = pd.DataFrame(columns=RECORD_COLS)
    conn.update(worksheet="pro_records", data=empty_with_cols)
  else:
    conn.update(worksheet="pro_records", data=df_to_save[RECORD_COLS])


def analyze_receipt_with_gemini(image_file):
  api_key = st.secrets.get("GEMINI_API_KEY", "")
  if not api_key or genai is None:
    return (
        None,
        "AI 서버 키가 설정되지 않았습니다. 아래 수기 입력을 이용해 주세요.",
    )

  try:
    client = genai.Client(api_key=api_key)
    img = Image.open(image_file)
    prompt = """
        이 일본 쇼핑 영수증 이미지를 분석해서 아래 JSON 형식으로만 정확히 답해줘. 다른 말은 절대 쓰지 마.
        {
          "store": "매장명 (한국어 또는 영어/일본어)",
          "total_yen": 세금포함 총 결제금액(숫자만, 예: 11000),
          "tax_yen": 소비세 금액(숫자만, 영수증에 없으면 total_yen의 약 9.09%로 계산),
          "rate_type": "10%(일반/잡화)" 또는 "8%(식품/의약품)" 또는 "혼합(8%+10%)",
          "has_tax_free_mark": 영수증에 Tax-Free, 免税, 輸出物品販売場, 税関確認後免税 등의 표기가 있으면 true, 없으면 false,
          "memo": "주요 구매 품목 1줄 요약"
        }
        """
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite", contents=[img, prompt]
    )
    raw_text = response.text.strip()
    match = re.search(r"\{.*\}", raw_text, re.DOTALL)
    if match:
      return json.loads(match.group(0)), None
    return (
        None,
        "영수증 글씨를 명확히 읽지 못했습니다. 아래 칸에 직접 입력해 주세요.",
    )
  except Exception as e:
    return None, f"AI 분석 오류 (수기 입력으로 진행 가능): {e}"


if "auth_code" not in st.session_state:
  st.session_state.auth_code = ""

if not st.session_state.auth_code:
  st.title("🧾 일본 신(新) 면세 트래커 PRO")
  st.caption("2026.11 개정 '선결제·공항 세관확인·사후환급' 공식 기준 대응")
  with st.container(border=True):
    st.subheader("🔑 전용 여행 코드 입력")
    st.markdown(
        "발급받으신 **전용 접속 코드**를 입력하시면 고객님만의 독립된 면세 장부가 열립니다."
    )
    input_code = st.text_input(
        "접속 코드 (예: TEST10)", placeholder="코드를 입력하세요"
    ).strip().upper()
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
            st.rerun()
  st.caption(
      "※ 본 서비스는 여행자의 편의를 돕는 계산·기록 보조 도구이며, 최종 면세 승인 여부는 일본 세관 및 면세점 규정에 따릅니다."
  )
  st.stop()

active_code = st.session_state.auth_code
users_df = load_users_df()
user_row_idx = users_df[users_df["code"] == active_code].index

if len(user_row_idx) == 0:
  st.session_state.auth_code = ""
  st.rerun()

u_idx = user_row_idx[0]
plan_name = str(users_df.at[u_idx, "plan_name"])
max_scans = int(users_df.at[u_idx, "max_scans"])
used_scans = int(users_df.at[u_idx, "used_scans"])
remain_scans = max(0, max_scans - used_scans)

all_records_df = load_all_records_df()
my_df = all_records_df[all_records_df["code"] == active_code].reset_index(
    drop=True
)

top_c1, top_c2 = st.columns([0.75, 0.25])
top_c1.title("🧾 일본 신(新) 면세 트래커")
if top_c2.button("🔒 로그아웃", use_container_width=True):
  st.session_state.auth_code = ""
  st.session_state.pop("draft_receipt", None)
  st.session_state.pop("scanned_hashes", None)
  st.rerun()

bar_c1, bar_c2 = st.columns([0.7, 0.3])
bar_c1.info(
    f"🎟️ **이용권:** `{plan_name}` (`{active_code}`) | 🤖 **잔여 AI 스캔:** **{remain_scans} / {max_scans}회**"
)
fx_rate = bar_c2.number_input(
    "적용 환율(100엔당 원)", min_value=500, max_value=2000, value=930, step=5
)

valid_df = my_df[my_df["eligible"] == True]
tot_spent = int(valid_df["total_yen"].sum())
tot_refund = int(valid_df["tax_yen"].sum())

c1, c2, c3 = st.columns(3)
c1.metric("면세 대상 총 구매", f"¥{tot_spent:,}", f"{len(valid_df)}건 인정")
c2.metric(
    "예상 환급 소비세",
    f"¥{tot_refund:,}",
    f"약 {int(tot_refund * (fx_rate / 100)):,}원",
)
c3.metric(
    "공항 세관 확인",
    f"{int(valid_df['checked_out'].sum())} / {len(valid_df)}건",
    "위탁 전 스캔 필수",
)

tab1, tab2, tab3 = st.tabs([
    "📸 영수증 판별 & 등록",
    "💰 환급 내역 & 체크",
    "🗺️ 그림으로 보는 면세 가이드",
])
with tab1:
  st.subheader("1️⃣ 입력 전 3초 면세 가능 여부 판별")
  with st.container(border=True):
    st.markdown(
        "**아래 4가지를 먼저 체크해 보세요 (하나라도 '아니오'면 면세 불가!)**"
    )
    q1 = st.checkbox(
        "✅ 당일·동일 매장 합산 금액이 세전 5,000엔(세후 약 5,400~5,500엔) 이상인가요?",
        value=True,
    )
    q2 = st.checkbox(
        "✅ 결제 시 점원에게 실물 여권을 제시해 면세 등록을 완료했나요?",
        value=True,
    )
    q3 = st.checkbox(
        "✅ 일반 면세 가능 매장인가요? (식당 식사, 호텔 숙박, 교통비, 편의점 소액 결제 제외)",
        value=True,
    )
    q4 = st.checkbox(
        "✅ 출국 전까지 일본 현지에서 뜯거나 먹지 않고 그대로 한국에 가져갈 물건인가요?",
        value=True,
    )

    is_eligible = q1 and q2 and q3 and q4
    if is_eligible:
      st.success(
          "🎉 **면세 환급 대상 영수증입니다!** 아래에서 사진을 찍거나 금액을 등록해 주세요."
      )
    else:
      st.error(
          "🚫 **면세 환급 불가 영수증입니다!** (조건 미충족 시 공항 세관 스캔을 해도 환급되지 않습니다.)"
      )

  st.subheader("2️⃣ 영수증 사진 스캔 (또는 수기 입력)")
  if "scanned_hashes" not in st.session_state:
    st.session_state.scanned_hashes = {}

  if remain_scans <= 0:
    st.warning(
        "⚠️ **제공된 AI 자동 스캔 횟수를 모두 사용하셨습니다.** 아래 3번 수기 입력 칸으로는 여행 내내 무제한 무료 기록이 가능합니다!"
    )
  else:
    uploaded_img = st.file_uploader(
        "영수증 촬영 또는 앨범에서 선택", type=["jpg", "jpeg", "png", "webp"]
    )
    if uploaded_img:
      img_bytes = uploaded_img.getvalue()
      img_hash = hashlib.md5(img_bytes).hexdigest()
      col_img, col_btn = st.columns([0.45, 0.55])
      col_img.image(
          uploaded_img, caption="업로드된 영수증 원본", use_container_width=True
      )
      with col_btn:
        if img_hash in st.session_state.scanned_hashes:
          st.success("✅ 이미 판독된 사진입니다! (추가 차감 없음)")
          if st.button("🔄 판독 결과 다시 불러오기", use_container_width=True):
            st.session_state.draft_receipt = st.session_state.scanned_hashes[
                img_hash
            ]
            st.rerun()
        else:
          st.info(
              f"버튼을 누르면 AI 스캔 1회가 차감됩니다. (잔여: {remain_scans}회)"
          )
          if st.button(
              "🤖 AI 영수증 자동 분석하기 (1회 차감)",
              use_container_width=True,
              type="primary",
          ):
            with st.spinner("영수증 숫자를 판독 중입니다..."):
              parsed, err = analyze_receipt_with_gemini(uploaded_img)
              if err:
                st.warning(err)
              elif parsed:
                users_df.at[u_idx, "used_scans"] = used_scans + 1
                conn.update(worksheet="pro_users", data=users_df)
                st.session_state.scanned_hashes[img_hash] = parsed
                st.session_state.draft_receipt = parsed
                st.session_state.last_scan_msg = (
                    "warn"
                    if not parsed.get("has_tax_free_mark", True)
                    else "ok"
                )
                st.rerun()

  if st.session_state.get("last_scan_msg") == "warn":
    st.warning(
        "⚠️ 영수증에 'Tax-Free / 免税' 문구가 안 보입니다! 점원에게 면세 등록을 요청했는지 꼭 확인하세요."
    )
  elif st.session_state.get("last_scan_msg") == "ok":
    st.success("판독 완료! 아래 숫자가 원본과 맞는지 3초만 확인하세요.")

  draft = st.session_state.get("draft_receipt", {})
  with st.form("receipt_verify_form"):
    st.markdown("##### 3️⃣ 오기입 방지 검수 및 내 장부 저장")
    f1, f2 = st.columns(2)
    in_date = f1.text_input(
        "구매 날짜 (일본 현지 기준)", value=datetime.now(JST).strftime("%Y-%m-%d")
    )
    in_store = f2.text_input(
        "매장명", value=draft.get("store", ""), placeholder="예: 돈키호테 도톤보리점"
    )

    f3, f4, f5 = st.columns(3)
    in_total = f3.number_input(
        "세금포함 결제총액(¥)",
        min_value=0,
        step=100,
        value=int(draft.get("total_yen", 0)),
    )
    auto_tax = int(round(in_total - (in_total / 1.10))) if in_total > 0 else 0
    in_tax = f4.number_input(
        "환급받을 소비세(¥)",
        min_value=0,
        step=10,
        value=int(draft.get("tax_yen", auto_tax)),
    )
    rate_opts = ["10%(일반/잡화)", "8%(식품/의약품)", "혼합(8%+10%)"]
    ai_rate = draft.get("rate_type", "10%(일반/잡화)")
    rate_idx = rate_opts.index(ai_rate) if ai_rate in rate_opts else 0
    in_rate = f5.selectbox("세율 구분", rate_opts, index=rate_idx)

    if in_total > 0 and (in_tax > in_total * 0.12 or in_tax < in_total * 0.05):
      st.warning(
          f"⚠️ 결제총액(¥{in_total:,}) 대비 소비세(¥{in_tax:,}) 비율이 일반적이지 않습니다. 영수증의 '内消費税' 금액을 다시 확인하세요!"
      )

    in_memo = st.text_input(
        "구매 품목 메모 (공항 세관 검사 대비)",
        value=draft.get("memo", ""),
        placeholder="예: 동전파스, 과자, 의류 2벌 (캐리어 위탁 전 확인용)",
    )

    if st.form_submit_button(
        "✅ 검수 완료 및 내 장부에 저장", use_container_width=True, type="primary"
    ):
      if not in_store.strip() or in_total <= 0:
        st.error("매장명과 결제총액을 정확히 입력해 주세요.")
      else:
        new_row = pd.DataFrame([{
            "code": active_code,
            "date": in_date,
            "store": in_store.strip(),
            "total_yen": in_total,
            "tax_yen": in_tax,
            "rate_type": in_rate,
            "eligible": is_eligible,
            "checked_out": False,
            "refunded": False,
            "memo": in_memo.strip(),
        }])
        latest_all = load_all_records_df()
        updated_all = pd.concat([latest_all, new_row], ignore_index=True)
        safe_update_records(updated_all)
        st.session_state.pop("draft_receipt", None)
        st.session_state.pop("last_scan_msg", None)
        st.toast("면세 영수증 저장 완료!", icon="✅")
        st.rerun()

with tab2:
  st.subheader("📋 내 등록 영수증 & 공항 출국 체크")
  if my_df.empty:
    st.info(
        "아직 등록된 영수증이 없습니다. 왼쪽 탭에서 첫 영수증을 등록해 보세요!"
    )
  else:
    updated_my_rows = []
    state_changed = False
    for idx, row in my_df.iterrows():
      with st.container(border=True):
        c_top1, c_top2 = st.columns([0.75, 0.25])
        badge = "✅ 면세인정" if row["eligible"] else "🚫 면세불가"
        c_top1.markdown(f"#### {row['store']} (`{badge}`)")
        c_top1.caption(f"📅 {row['date']} · 🏷️ {row['rate_type']}")
        if c_top2.button("🗑️ 삭제", key=f"del_pro_{idx}"):
          state_changed = True
          continue

        m1, m2 = st.columns(2)
        m1.metric("결제 총액", f"¥{int(row['total_yen']):,}")
        m2.metric("예상 환급액", f"¥{int(row['tax_yen']):,}")
        if str(row["memo"]).strip():
          st.info(f"📦 품목: {row['memo']}")

        chk1, chk2 = st.columns(2)
        prev_out = bool(row["checked_out"])
        prev_ref = bool(row["refunded"])
        c_out = chk1.checkbox(
            "🛫 공항 세관 여권스캔 완료", value=prev_out, key=f"pco_{idx}"
        )
        c_ref = chk2.checkbox(
            "💸 실제 환급금 입금 완료", value=prev_ref, key=f"prf_{idx}"
        )
        if c_out != prev_out or c_ref != prev_ref:
          state_changed = True

        row_dict = row.to_dict()
        row_dict["checked_out"] = c_out
        row_dict["refunded"] = c_ref
        updated_my_rows.append(row_dict)

    if state_changed:
      latest_all = load_all_records_df()
      others_df = latest_all[latest_all["code"] != active_code]
      new_my_df = pd.DataFrame(updated_my_rows, columns=RECORD_COLS)
      safe_update_records(
          pd.concat([others_df, new_my_df], ignore_index=True)
      )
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
