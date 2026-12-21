"""第一層：問題過濾（純規則，不呼叫 Embedding / Pinecone / Gemini，成本為 0）。

原則：寧可放行，也不要誤擋。
- 有「工作關鍵字」→ 放行
- 沒有的話，只有「明顯」是閒聊／娛樂／美食／天氣／運動等才攔截
- 其餘一律放行，交給第二層（Pinecone 資料充分性）判斷

關鍵字清單存放在 Supabase 的 question_filter_keywords 資料表：
  category = 'work'      → 工作關鍵字
  category = 'off_topic' → 無關關鍵字
在 Supabase 後台新增 / 停用 / 刪除列，最多約 1 分鐘後生效，不需要改程式碼。
讀取失敗（沒設環境變數、網路錯誤、資料表不存在）時，自動使用下方的內建預設清單。

需要的環境變數（後端 .env 與 Vercel 後端專案都要設）：
  SUPABASE_URL        例如 https://xxxx.supabase.co
  SUPABASE_ANON_KEY   anon / publishable key（只用來讀取，資料表已用 RLS 限制為唯讀）
"""
from __future__ import annotations

import os
import re
import time
import unicodedata

MAX_QUESTION_CHARS = 500

OFF_TOPIC_MESSAGE = (
    "這個問題似乎與本系統的範圍（公司 SOP、工作流程、系統操作）無關，"
    "請改問與工作相關的問題。"
)
GREETING_MESSAGE = "你好！請直接輸入與公司 SOP、工作流程或系統操作相關的問題。"
EMPTY_MESSAGE = "請輸入問題。"
TOO_LONG_MESSAGE = f"問題太長了，請精簡到 {MAX_QUESTION_CHARS} 字以內。"

# ---------------------------------------------------------------------------
# 內建預設清單（Supabase 讀不到時的後備；平常以 Supabase 的內容為準）
# ---------------------------------------------------------------------------
DEFAULT_WORK_HINTS = [
    "sop", "流程", "作業", "系統", "帳號", "密碼", "權限", "申請", "登入", "操作", "步驟", "請假", "休假", "特休",
    "產假", "病假", "加班", "差勤", "打卡", "差旅", "報帳", "核銷", "報表", "上傳", "下載", "批次", "異常", "通報",
    "故障", "維護", "表單", "簽核", "核准", "設備", "耗材", "教育訓練", "新進", "窗口", "部門", "主管", "同仁", "公司",
    "制度", "資安", "稽核", "規範", "合規", "法規", "文件", "資料", "薪資", "考核", "合約", "採購", "接地", "電氣",
    "職安", "安全", "ai", "生成式", "機器學習", "資料治理", "數位", "vpn", "email", "信箱", "印表機", "網路", "軟體",
    "安裝",
]

DEFAULT_OFF_TOPIC_KEYWORDS = [
    "天氣", "氣溫", "會不會下雨", "颱風", "氣象", "好吃", "美食", "餐廳", "吃什麼", "吃啥", "午餐吃", "晚餐吃", "宵夜",
    "火鍋", "手搖", "珍珠奶茶", "食譜", "甜點", "球賽", "比分", "世界盃", "奧運", "棒球", "籃球", "足球", "nba",
    "mlb", "wbc", "星座", "運勢", "塔羅", "算命", "生肖", "講個笑話", "說個笑話", "笑話", "講個故事", "猜謎", "唱首歌",
    "寫首詩", "電影推薦", "影集", "追劇", "綜藝", "明星", "偶像", "演唱會", "八卦", "遊戲攻略", "動漫", "樂透", "彩券",
    "比特幣", "加密貨幣", "股票", "基金推薦", "交往", "告白", "怎麼追", "失戀", "減肥", "健身菜單",
]

# 純打招呼 / 道謝（這個規則不放資料庫）
_GREETING_RE = re.compile(
    r"^(你好|您好|哈囉|哈啰|嗨|嘿|hi|hello|hey|早安|午安|晚安|謝謝|感謝|多謝|thanks?|thank you|"
    r"再見|掰掰|bye|ok|好的|嗯|喔|哦)+[\s!！。.~～,，]*$",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# 從 Supabase 讀取關鍵字（含快取）
# ---------------------------------------------------------------------------
RULES_TTL_SECONDS = 60       # 成功讀取後，60 秒內不再重新讀
RULES_FAIL_TTL_SECONDS = 15  # 失敗時，15 秒後再試
FETCH_TIMEOUT_SECONDS = 2.0  # 最多等 2 秒，逾時就用預設清單

_rules_cache: dict = {"rules": None, "expires": 0.0}


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).strip().lower()


def _normalize_list(items) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        k = _normalize(item)
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def _default_rules() -> dict:
    return {
        "work": _normalize_list(DEFAULT_WORK_HINTS),
        "off_topic": _normalize_list(DEFAULT_OFF_TOPIC_KEYWORDS),
    }


def _fetch_rows() -> list[dict] | None:
    """從 Supabase 讀取啟用中的關鍵字。任何失敗都回傳 None（呼叫端會改用預設清單）。"""
    url = (os.getenv("SUPABASE_URL") or os.getenv("NEXT_PUBLIC_SUPABASE_URL") or "").rstrip("/")
    key = os.getenv("SUPABASE_ANON_KEY") or os.getenv("NEXT_PUBLIC_SUPABASE_ANON_KEY") or ""
    if not url or not key:
        print("[Filter] 未設定 SUPABASE_URL / SUPABASE_ANON_KEY，使用內建預設關鍵字")
        return None

    try:
        import httpx

        res = httpx.get(
            f"{url}/rest/v1/question_filter_keywords",
            params={"select": "category,keyword", "enabled": "eq.true"},
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            timeout=FETCH_TIMEOUT_SECONDS,
        )
        res.raise_for_status()
        data = res.json()
        return data if isinstance(data, list) else None
    except Exception as exc:  # noqa: BLE001  任何錯誤都不能影響使用者提問
        print("[Filter] 讀取 Supabase 關鍵字失敗，使用內建預設關鍵字：", repr(exc)[:200])
        return None


def get_filter_rules() -> dict:
    """取得目前的過濾關鍵字 {"work": [...], "off_topic": [...]}（有快取，不會丟出錯誤）。"""
    now = time.monotonic()
    if _rules_cache["rules"] is not None and _rules_cache["expires"] > now:
        return _rules_cache["rules"]

    rows = _fetch_rows()
    if rows:
        rules = {
            "work": _normalize_list(r.get("keyword", "") for r in rows if r.get("category") == "work"),
            "off_topic": _normalize_list(
                r.get("keyword", "") for r in rows if r.get("category") == "off_topic"
            ),
        }
        ttl = RULES_TTL_SECONDS
        print(f"[Filter] 已載入 Supabase 關鍵字 work={len(rules['work'])} off_topic={len(rules['off_topic'])}")
    else:
        rules = _default_rules()
        ttl = RULES_FAIL_TTL_SECONDS

    _rules_cache["rules"] = rules
    _rules_cache["expires"] = now + ttl
    return rules


# ---------------------------------------------------------------------------
# 判斷
# ---------------------------------------------------------------------------
def check_question(question: str, rules: dict | None = None) -> tuple[bool, str]:
    """回傳 (是否放行, 攔截時要顯示的訊息)。放行時訊息為空字串。"""
    raw = str(question or "").strip()
    text = _normalize(raw)

    if not text:
        return False, EMPTY_MESSAGE

    # 只有符號 / 表情 / 數字，沒有任何文字
    if not re.search(r"[A-Za-z\u4e00-\u9fff]", text):
        return False, EMPTY_MESSAGE

    if len(raw) > MAX_QUESTION_CHARS:
        return False, TOO_LONG_MESSAGE

    rules = rules or get_filter_rules()

    # 有工作關鍵字 → 一律放行
    if any(hint in text for hint in rules["work"]):
        return True, ""

    # 純打招呼 / 道謝 → 不需要查知識庫
    if _GREETING_RE.match(text):
        return False, GREETING_MESSAGE

    # 明顯無關的主題
    if any(keyword in text for keyword in rules["off_topic"]):
        return False, OFF_TOPIC_MESSAGE

    return True, ""


if __name__ == "__main__":
    for q in ["", "???", "你好", "今天天氣如何", "午餐吃什麼", "請假怎麼申請", "產假可以請幾天",
              "差旅餐費怎麼報帳", "NBA 比分", "接地線怎麼檢查", "如何重置密碼", "什麼是生成式 AI"]:
        print(f"{q!r:20} -> {check_question(q)}")