import streamlit as st
import streamlit.components.v1 as components
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials
import random
import re
import time
from datetime import datetime
import pytz

# ================= 基本設定 =================
st.set_page_config(
    page_title="大一英文線上測驗系統",
    page_icon="📝",
    layout="centered",
    initial_sidebar_state="collapsed"
)

TZ = pytz.timezone('Asia/Taipei')
SPREADSHEET_ID = "1dtHgGX83k91_9dB4VS_qa7BoqJyN2ajmzAdDu0uKBiA"
MAX_VIOLATIONS = 3  # 允許切出畫面／跳轉／退出全螢幕最大次數

st.markdown("""
    <style>
    #MainMenu {visibility: hidden;}
    footer {visibility: hidden;}
    .stDeployButton {display:none;}
    .reading-box {
        background-color: #f8f9fa;
        border-left: 4px solid #4a90e2;
        padding: 14px 16px;
        border-radius: 6px;
        margin-top: 12px;
        margin-bottom: 16px;
        line-height: 1.6;
        white-space: pre-wrap;
    }
    </style>
""", unsafe_allow_html=True)

# ================= 輔助函式：轉換 Google Drive 音檔與圖片連結 =================
def normalize_gdrive_url(url: str, mode="download") -> str:
    """將 Google Drive 分享連結自動轉為可直接播放/顯示的網址"""
    url = str(url).strip()
    if not url:
        return ""
    file_id = None
    m = re.search(r"/file/d/([a-zA-Z0-9_-]+)", url)
    if m:
        file_id = m.group(1)
    else:
        m2 = re.search(r"[?&]id=([a-zA-Z0-9_-]+)", url)
        if m2 and "drive.google.com" in url:
            file_id = m2.group(1)

    if file_id:
        if mode == "image":
            return f"https://drive.google.com/uc?export=view&id={file_id}"
        return f"https://drive.google.com/uc?export=download&id={file_id}"
    return url

def is_audio_link(text: str) -> bool:
    t = str(text).strip().lower()
    if not t.startswith("http"):
        return False
    return any(ext in t for ext in [".mp3", ".m4a", ".wav", ".ogg", ".aac"]) or "drive.google.com" in t

# ================= Google Sheets 連線與快取 =================
@st.cache_resource
def get_gsheet_client():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]
    creds_dict = dict(st.secrets["gcp_service_account"])
    creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    return gspread.authorize(creds)

def get_spreadsheet():
    client = get_gsheet_client()
    return client.open_by_key(SPREADSHEET_ID)

@st.cache_data(ttl=60)
def list_bank_sheets():
    """自動掃描所有包含『題庫』的工作表名稱，供老師後台切換"""
    sh = get_spreadsheet()
    titles = [ws.title for ws in sh.worksheets()]
    banks = [t for t in titles if "題庫" in t]
    return banks if banks else ["題庫"]

@st.cache_data(ttl=60)
def list_roster_sheets():
    """自動掃描所有包含『名單』的工作表名稱，供老師後台切換班級"""
    sh = get_spreadsheet()
    titles = [ws.title for ws in sh.worksheets()]
    rosters = [t for t in titles if "名單" in t]
    return rosters if rosters else ["名單_華文一甲"]

@st.cache_data(ttl=60)
def load_sheet_data(worksheet_name):
    """快取 60 秒，降低 60 人同時連線時的 Google API 讀取壓力"""
    sh = get_spreadsheet()
    ws = sh.worksheet(worksheet_name)
    return ws.get_all_records()

@st.cache_data(ttl=30)
def load_settings():
    """讀取『測驗設定』分頁"""
    rows = load_sheet_data("測驗設定")
    settings = {}
    for r in rows:
        key = str(r.get("設定項目", "")).strip()
        val = str(r.get("設定值", "")).strip()
        if key:
            settings[key] = val
    return settings

def update_setting_in_sheet(updates: dict):
    """老師後台儲存設定回『測驗設定』分頁"""
    sh = get_spreadsheet()
    ws = sh.worksheet("測驗設定")
    all_vals = ws.get_all_values()
    key_to_row = {}
    for r_idx, row in enumerate(all_vals, start=1):
        if row and r_idx > 1:
            key_to_row[row[0].strip()] = r_idx

    for k, v in updates.items():
        if k in key_to_row:
            ws.update_cell(key_to_row[k], 2, str(v))
        else:
            ws.append_row([k, str(v)])

def append_row_with_retry(worksheet_name, row_values, max_retries=5):
    """高併發寫入保護：隨機錯峰延遲 + 指數退避重試"""
    time.sleep(random.uniform(0.3, 1.5))
    sh = get_spreadsheet()
    ws = sh.worksheet(worksheet_name)
    for attempt in range(max_retries):
        try:
            ws.append_row(row_values, value_input_option="USER_ENTERED")
            return True
        except Exception as e:
            if attempt == max_retries - 1:
                raise e
            wait_time = (2 ** attempt) + random.uniform(0.5, 1.5)
            time.sleep(wait_time)
    return False

# ================= 試卷組裝（保留大題與題號順序，打亂選項內容，支援單題圖片與題組文章） =================
def build_exam_sections(raw_rows):
    def sort_key(row):
        sec_raw = str(row.get("大題編號", "1")).strip()
        q_raw = str(row.get("題號", "0")).strip()
        sec_num = int(re.sub(r"\D", "", sec_raw)) if re.search(r"\d", sec_raw) else 999
        q_num = int(re.sub(r"\D", "", q_raw)) if re.search(r"\d", q_raw) else 999
        return (sec_num, sec_raw, q_num, q_raw)

    sorted_rows = sorted(raw_rows, key=sort_key)

    sections_map = {}
    sections_order = []
    global_idx = 0

    for row in sorted_rows:
        sec_id = str(row.get("大題編號", "1")).strip() or "1"
        sec_name = str(row.get("大題名稱", f"第 {sec_id} 大題")).strip() or f"第 {sec_id} 大題"
        sec_key = f"{sec_id}__{sec_name}"

        if sec_key not in sections_map:
            sections_map[sec_key] = {
                "sec_id": sec_id,
                "sec_name": sec_name,
                "audio_url": "",
                "questions": []
            }
            sections_order.append(sec_key)

        shared = str(row.get("共享內容", "")).strip()
        passage_text = ""
        if shared:
            if is_audio_link(shared):
                if not sections_map[sec_key]["audio_url"]:
                    sections_map[sec_key]["audio_url"] = shared
            else:
                passage_text = shared

        img_url = str(row.get("圖片網址", "")).strip()

        # 讀取 A/B/C/D 選項
        opt_dict = {}
        for letter in ["A", "B", "C", "D"]:
            val = str(row.get(f"選項{letter}", "")).strip()
            if val:
                opt_dict[letter] = val

        ans_letter = str(row.get("正解", "")).strip().upper()
        correct_text = opt_dict.get(ans_letter, "")
        if not correct_text and ans_letter in [v.upper() for v in opt_dict.values()]:
            correct_text = str(row.get("正解", "")).strip()

        options_list = list(opt_dict.values())
        random.shuffle(options_list)  # 只打亂選項順序，不打亂題號！

        # 讀取配分（預設 1 分）
        pts_raw = str(row.get("配分", "")).strip()
        try:
            pts = float(pts_raw) if pts_raw else 1.0
        except ValueError:
            pts = 1.0

        sections_map[sec_key]["questions"].append({
            "q_idx": global_idx,
            "q_num": str(row.get("題號", global_idx + 1)).strip(),
            "prompt": str(row.get("題目內容", "")).strip(),
            "passage": passage_text,
            "image_url": img_url,
            "options": options_list,
            "correct_text": correct_text,
            "points": pts
        })
        global_idx += 1

    return [sections_map[k] for k in sections_order]

# ================= Session State 初始化 =================
defaults = {
    "stage": "login",
    "pending_student": None,   # 暫存待確認身分的學生資料
    "student_id": "",
    "student_name": "",
    "class_name": "",
    "exam_title": "",
    "exam_sections": [],
    "user_answers": {},
    "start_time": None,
    "duration_min": 60,
    "violations": 0,
    "submit_reason": "",
    "score": 0,
    "max_score": 0,
    "correct_count": 0,
    "total_q": 0,
    "submitted_records": [],
    "is_teacher": False
}
for k, v in defaults.items():
    if k not in st.session_state:
        st.session_state[k] = v

# ================= 批改與交卷核心函式 =================
def grade_and_submit(reason="正常交卷"):
    if st.session_state.stage == "done":
        return

    sections = st.session_state.exam_sections
    answers = st.session_state.user_answers
    total_q = 0
    correct_count = 0
    earned_pts = 0.0
    max_pts = 0.0
    detail_logs = []

    for sec in sections:
        for q in sec["questions"]:
            total_q += 1
            pts = q["points"]
            max_pts += pts
            u_ans = str(answers.get(q["q_idx"], "")).strip()
            c_ans = str(q["correct_text"]).strip()
            is_right = (u_ans == c_ans) and (c_ans != "")
            if is_right:
                correct_count += 1
                earned_pts += pts
            detail_logs.append({
                "大題": sec["sec_name"],
                "題號": q["q_num"],
                "學生作答": u_ans if u_ans else "(未作答)",
                "正確答案": c_ans,
                "得分": f"{pts:g}" if is_right else "0",
                "對錯": "⭕" if is_right else "❌"
            })

    if max_pts > 0:
        final_score = round(earned_pts, 1) if abs(max_pts - 100) < 0.01 else round((earned_pts / max_pts) * 100, 1)
    else:
        final_score = 0

    now_str = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    row_data = [
        now_str,
        st.session_state.exam_title,
        st.session_state.class_name,
        st.session_state.student_id,
        st.session_state.student_name,
        final_score,
        f"{correct_count}/{total_q}",
        reason,
        st.session_state.violations
    ]
    try:
        append_row_with_retry("成績紀錄", row_data)
    except Exception as e:
        st.error(f"成績寫入雲端時發生暫時性錯誤，請截圖本頁並告知老師：{e}")

    st.session_state.score = final_score
    st.session_state.max_score = max_pts
    st.session_state.correct_count = correct_count
    st.session_state.total_q = total_q
    st.session_state.submit_reason = reason
    st.session_state.submitted_records = detail_logs
    st.session_state.stage = "done"

# ================= 交卷後面板（零背景輪詢） =================
def render_student_post_submit_panel():
    st.success(f"🎉 已完成交卷！（狀態：{st.session_state.submit_reason}）")
    col1, col2 = st.columns(2)
    with col1:
        st.metric("測驗得分", f"{st.session_state.score:g} 分")
    with col2:
        st.metric("答對題數", f"{st.session_state.correct_count} / {st.session_state.total_q}")

    st.info("⏳ 為維持考試公平，答案解析將於全班考完後開放。**請等候老師通知再點擊下方按鈕檢查答案。**")

    if st.button("🔍 檢查答案（全班考完後老師通知再按）", use_container_width=True):
        load_settings.clear()
        cur_settings = load_settings()
        show_ans = cur_settings.get("開放檢討答案", "FALSE").upper() in ("TRUE", "YES", "1", "是")
        if show_ans:
            st.subheader("📋 作答結果與正確答案")
            df_res = pd.DataFrame(st.session_state.submitted_records)
            st.dataframe(df_res, use_container_width=True, hide_index=True)
        else:
            st.warning("🔒 老師尚未開放檢討答案，請稍後等候老師通知。")

# ================= 階段 0：老師管理後台（側邊欄） =================
with st.sidebar:
    st.header("👩‍🏫 教師管理區")
    if not st.session_state.is_teacher:
        t_pwd = st.text_input("教師密碼", type="password")
        if st.button("登入後台"):
            if t_pwd == st.secrets.get("teacher_password", "admin123"):
                st.session_state.is_teacher = True
                st.rerun()
            else:
                st.error("密碼錯誤")
    else:
        st.success("已登入教師模式")
        cur_set = load_settings()

        roster_list = list_roster_sheets()
        cur_roster = cur_set.get("目前名單分頁", roster_list[0])
        roster_idx = roster_list.index(cur_roster) if cur_roster in roster_list else 0

        bank_list = list_bank_sheets()
        cur_bank = cur_set.get("目前題庫分頁", bank_list[0])
        bank_idx = bank_list.index(cur_bank) if cur_bank in bank_list else 0

        with st.form("teacher_ctrl_form"):
            sel_roster = st.selectbox("切換本次班級名單", roster_list, index=roster_idx)
            sel_bank = st.selectbox("切換本次題庫分頁", bank_list, index=bank_idx)
            sel_title = st.text_input("測驗名稱（寫入成績紀錄用）", value=cur_set.get("測驗名稱", "115-1 期末考"))
            sel_dur = st.number_input("作答時間（分鐘）", min_value=1, max_value=180, value=int(cur_set.get("測驗時間_分鐘", "60")))
            sel_open = st.checkbox("開放學生登入作答", value=cur_set.get("開放測驗", "TRUE").upper() in ("TRUE", "YES", "1", "是"))
            sel_review = st.checkbox("開放學生檢討答案", value=cur_set.get("開放檢討答案", "FALSE").upper() in ("TRUE", "YES", "1", "是"))
            save_btn = st.form_submit_button("💾 儲存設定並立即套用", use_container_width=True)

        if save_btn:
            try:
                update_setting_in_sheet({
                    "目前名單分頁": sel_roster,
                    "目前題庫分頁": sel_bank,
                    "測驗名稱": sel_title.strip() or sel_bank,
                    "測驗時間_分鐘": str(sel_dur),
                    "開放測驗": "TRUE" if sel_open else "FALSE",
                    "開放檢討答案": "TRUE" if sel_review else "FALSE"
                })
                st.cache_data.clear()
                st.success("✅ 設定已更新！學生端重新整理即可套用。")
            except Exception as e:
                st.error(f"儲存失敗：{e}")

        if st.button("🔄 強制清除快取", use_container_width=True):
            st.cache_data.clear()
            st.success("已清除快取！")
        if st.button("登出教師模式", use_container_width=True):
            st.session_state.is_teacher = False
            st.rerun()

# ================= 階段 1：學生登入頁（含姓名確認） =================
if st.session_state.stage == "login":
    settings = load_settings()
    exam_open = settings.get("開放測驗", "TRUE").upper() in ("TRUE", "YES", "1", "是")
    exam_title = settings.get("測驗名稱", "大一英文線上測驗")
    roster_sheet = settings.get("目前名單分頁", list_roster_sheets()[0])
    bank_sheet = settings.get("目前題庫分頁", list_bank_sheets()[0])
    duration_min = int(settings.get("測驗時間_分鐘", "60"))

    st.title(f"📝 {exam_title}")

    if not exam_open:
        st.warning("🔒 目前尚未開放測驗，請等候老師宣布開始。")
        st.stop()

    st.caption(f"作答限時：**{duration_min} 分鐘** ｜ 本次測驗包含聽力播放，**請先確認已戴上耳機並測試音量**。")

    # --- 步驟 1：尚未查詢學號 ---
    if st.session_state.pending_student is None:
        with st.form("login_form"):
            sid_input = st.text_input("請輸入學號（例如 U1321051）").strip().upper()
            submitted = st.form_submit_button("🔍 查詢學號並確認姓名", type="primary", use_container_width=True)

        if submitted:
            if not sid_input:
                st.error("請輸入學號！")
            else:
                try:
                    roster = load_sheet_data(roster_sheet)
                except Exception as e:
                    st.error(f"讀取名單「{roster_sheet}」失敗，請通知老師檢查試算表分頁名稱。({e})")
                    st.stop()

                student_row = next((r for r in roster if str(r.get("學號", "")).strip().upper() == sid_input), None)

                if not student_row:
                    st.error(f"在「{roster_sheet}」中找不到此學號，請確認是否輸入正確或舉手告知老師。")
                else:
                    st.session_state.pending_student = {
                        "id": sid_input,
                        "name": str(student_row.get("姓名", "")).strip(),
                        "class_name": str(student_row.get("班級", roster_sheet.replace("名單_", ""))).strip(),
                    }
                    st.rerun()

    # --- 步驟 2：顯示姓名供學生確認 ---
    else:
        ps = st.session_state.pending_student
        st.info(
            f"### 👤 請確認您的身分\n"
            f"* **班級：** {ps['class_name']}\n"
            f"* **學號：** {ps['id']}\n"
            f"* **姓名：** {ps['name']}"
        )
        col1, col2 = st.columns(2)
        with col1:
            if st.button("✅ 確認是我本人，開始測驗", type="primary", use_container_width=True):
                try:
                    raw_rows = load_sheet_data(bank_sheet)
                except Exception as e:
                    st.error(f"讀取題庫「{bank_sheet}」失敗，請通知老師檢查試算表分頁名稱。({e})")
                    st.stop()

                if not raw_rows:
                    st.error(f"題庫「{bank_sheet}」內沒有題目，請通知老師。")
                else:
                    sections = build_exam_sections(raw_rows)
                    st.session_state.student_id = ps["id"]
                    st.session_state.student_name = ps["name"]
                    st.session_state.class_name = ps["class_name"]
                    st.session_state.exam_title = exam_title
                    st.session_state.exam_sections = sections
                    st.session_state.user_answers = {}
                    st.session_state.start_time = datetime.now(TZ)
                    st.session_state.duration_min = duration_min
                    st.session_state.violations = 0
                    st.session_state.pending_student = None
                    st.session_state.stage = "quiz"
                    st.rerun()
        with col2:
            if st.button("↩️ 不是我，重新輸入", use_container_width=True):
                st.session_state.pending_student = None
                st.rerun()

# ================= 階段 2：學生作答頁 =================
elif st.session_state.stage == "quiz":
    st.title(f"📝 {st.session_state.exam_title}")
    st.caption(f"考生：**{st.session_state.student_name} ({st.session_state.student_id})** — {st.session_state.class_name}")

    elapsed = (datetime.now(TZ) - st.session_state.start_time).total_seconds()
    remaining_sec = max(0, int(st.session_state.duration_min * 60 - elapsed))

    # 隱藏觸發按鈕：切出畫面／跳轉／退出全螢幕違規交卷
    if st.button("VIOLATION_TRIGGER", key="hidden_violation_btn"):
        st.session_state.violations += 1
        if st.session_state.violations >= MAX_VIOLATIONS:
            grade_and_submit(reason=f"⚠️ 切出畫面/退出全螢幕達 {MAX_VIOLATIONS} 次強制交卷")
            st.rerun()
        else:
            st.warning(f"⚠️ 警告：偵測到您切出作答畫面或退出全螢幕！（第 {st.session_state.violations}/{MAX_VIOLATIONS} 次）")

    # 隱藏觸發按鈕：時間到強制自動交卷（不受二次確認勾選框鎖定影響）
    if st.button("TIMEUP_TRIGGER", key="hidden_timeup_btn"):
        grade_and_submit(reason="⏰ 時間到自動交卷")
        st.rerun()

    anti_cheat_js = f"""
    <div id="timer-box" style="
        background:#fff3cd; border:1px solid #ffe69c; color:#664d03;
        padding:10px 14px; border-radius:8px; font-weight:bold;
        font-size:18px; text-align:center; margin-bottom:8px;">
        ⏳ 剩餘時間計算中...
    </div>
    <div style="text-align:center; margin-bottom:6px;">
        <button id="fs-btn" type="button" style="
            background:#0d6efd; color:#fff; border:none;
            padding:8px 18px; border-radius:6px; font-size:15px;
            font-weight:bold; cursor:pointer;">
            🖥️ 進入全螢幕作答（防誤觸跳轉）
        </button>
    </div>
    <script>
    const parentDoc = window.parent.document;
    const parentWin = window.parent;

    function clickHiddenButton(keyword) {{
        const buttons = parentDoc.querySelectorAll('button');
        buttons.forEach(b => {{
            const txt = (b.innerText || b.textContent || '').trim();
            if (txt.includes(keyword)) b.click();
        }});
    }}

    function hideTriggerButtons() {{
        const buttons = parentDoc.querySelectorAll('button');
        buttons.forEach(b => {{
            const txt = (b.innerText || b.textContent || '').trim();
            if (txt.includes('VIOLATION_TRIGGER') || txt.includes('TIMEUP_TRIGGER')) {{
                const wrap = b.closest('div[data-testid="stButton"]') || b;
                wrap.style.position = 'fixed';
                wrap.style.left = '-9999px';
                wrap.style.opacity = '0';
                wrap.style.pointerEvents = 'none';
            }}
        }});
    }}
    hideTriggerButtons();
    setInterval(hideTriggerButtons, 800);

    // 全螢幕切換按鈕
    const fsBtn = document.getElementById('fs-btn');
    function updateFsBtnText() {{
        if (parentDoc.fullscreenElement) {{
            fsBtn.innerText = '✅ 已進入全螢幕模式';
            fsBtn.style.background = '#198754';
        }} else {{
            fsBtn.innerText = '🖥️ 進入全螢幕作答（防誤觸跳轉）';
            fsBtn.style.background = '#0d6efd';
        }}
    }}
    fsBtn.addEventListener('click', () => {{
        const docEl = parentDoc.documentElement;
        if (!parentDoc.fullscreenElement) {{
            if (docEl.requestFullscreen) docEl.requestFullscreen().catch(() => {{}});
            else if (docEl.webkitRequestFullscreen) docEl.webkitRequestFullscreen();
        }}
    }});
    updateFsBtnText();

    // 倒數計時器
    let remaining = {remaining_sec};
    const timerBox = document.getElementById('timer-box');
    const countdown = setInterval(() => {{
        const m = Math.floor(remaining / 60);
        const s = remaining % 60;
        timerBox.innerText = `⏳ 剩餘時間：${{m}} 分 ${{s < 10 ? '0' : ''}}${{s}} 秒`;
        if (remaining <= 60) {{
            timerBox.style.background = '#f8d7da';
            timerBox.style.borderColor = '#f5c2c7';
            timerBox.style.color = '#842029';
        }}
        if (remaining <= 0) {{
            clearInterval(countdown);
            timerBox.innerText = "⏰ 時間到！正在強制交卷...";
            clickHiddenButton('TIMEUP_TRIGGER');
        }}
        remaining -= 1;
    }}, 1000);

    // 防跳轉與防作弊事件（加上 2.5 秒冷卻時間避免一次切出重複扣 2 次）
    if (!parentWin._antiCheatBound) {{
        parentWin._antiCheatBound = true;
        let lastViolationTime = 0;

        function reportViolation() {{
            const now = Date.now();
            if (now - lastViolationTime < 2500) return;
            lastViolationTime = now;
            clickHiddenButton('VIOLATION_TRIGGER');
        }}

        // 1. 切換分頁或跳去其他 App
        parentDoc.addEventListener('visibilitychange', () => {{
            if (parentDoc.hidden) reportViolation();
        }});

        // 2. 視窗失去焦點（例如電腦開雙分割畫面偷查資料）
        parentWin.addEventListener('blur', () => {{
            reportViolation();
        }});

        // 3. 退出全螢幕警告
        parentDoc.addEventListener('fullscreenchange', () => {{
            updateFsBtnText();
            if (!parentDoc.fullscreenElement) {{
                reportViolation();
            }}
        }});

        // 4. 防止誤按重新整理或上一頁跳轉離開
        parentWin.addEventListener('beforeunload', (e) => {{
            e.preventDefault();
            e.returnValue = '';
        }});

        // 5. 停用右鍵與複製
        parentDoc.addEventListener('contextmenu', (e) => e.preventDefault());
        parentDoc.addEventListener('copy', (e) => e.preventDefault());
    }}
    </script>
    """
    components.html(anti_cheat_js, height=115)

    if st.session_state.violations > 0:
        st.warning(f"⚠️ 目前已累計違規（切出畫面/退出全螢幕）：{st.session_state.violations} / {MAX_VIOLATIONS} 次（滿 {MAX_VIOLATIONS} 次將自動強制交卷）")

    for sec in st.session_state.exam_sections:
        st.divider()
        st.subheader(f"📌 {sec['sec_name']}")

        if sec.get("audio_url"):
            st.caption("🎧 請點擊下方播放器聆聽音檔並作答本大題：")
            st.audio(normalize_gdrive_url(sec["audio_url"], mode="download"))

        for q in sec["questions"]:
            if q.get("passage"):
                st.markdown(f'<div class="reading-box">{q["passage"]}</div>', unsafe_allow_html=True)

            if q.get("image_url"):
                st.image(normalize_gdrive_url(q["image_url"], mode="image"), use_container_width=True)

            q_label = f"**第 {q['q_num']} 題**"
            if q["prompt"]:
                q_label += f"：{q['prompt']}"
            q_label += f"  `({q['points']:g} 分)`"

            prev_val = st.session_state.user_answers.get(q["q_idx"], None)
            prev_idx = q["options"].index(prev_val) if prev_val in q["options"] else None

            choice = st.radio(
                q_label,
                options=q["options"],
                index=prev_idx,
                key=f"q_{q['q_idx']}"
            )
            st.session_state.user_answers[q["q_idx"]] = choice if choice is not None else ""

    st.divider()

    total_questions = sum(len(s["questions"]) for s in st.session_state.exam_sections)
    answered_count = sum(1 for v in st.session_state.user_answers.values() if str(v).strip() != "")
    if answered_count < total_questions:
        st.caption(f"💡 作答進度：{answered_count} / {total_questions} 題（尚有 **{total_questions - answered_count}** 題未作答）")
    else:
        st.caption(f"✅ 作答進度：{answered_count} / {total_questions} 題（已全部作答完畢）")

    confirm_submit = st.checkbox(
        "☑️ 我已檢查所有答案，確認要送出試卷（交卷後無法修改）",
        key="confirm_submit_chk"
    )
    if st.button(
        "✅ 確認交卷（送出後無法修改）",
        type="primary",
        use_container_width=True,
        disabled=not confirm_submit
    ):
        grade_and_submit(reason="正常交卷")
        st.rerun()

# ================= 階段 3：交卷完成頁 =================
elif st.session_state.stage == "done":
    render_student_post_submit_panel()