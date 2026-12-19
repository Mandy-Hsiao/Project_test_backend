"""第一層：純規則的問題過濾（不呼叫 Embedding / Pinecone / Gemini，成本為 0）。

原則：寧可放行，也不要誤擋。
- 先看有沒有「工作相關關鍵字」→ 有就放行
- 沒有的話，只有「明顯」是閒聊／娛樂／美食／天氣／運動等才攔截
- 其餘一律放行，交給第二層（Pinecone 資料充分性）判斷

注意：前端 lib/questionFilter.ts 的規則要與這份保持一致。
"""
from __future__ import annotations

import re
import unicodedata

MAX_QUESTION_CHARS = 500

OFF_TOPIC_MESSAGE = (
    "這個問題似乎與本系統的範圍（公司 SOP、工作流程、系統操作）無關，"
    "請改問與工作相關的問題。"
)
GREETING_MESSAGE = "你好！請直接輸入與公司 SOP、工作流程或系統操作相關的問題。"
EMPTY_MESSAGE = "請輸入問題。"
TOO_LONG_MESSAGE = f"問題太長了，請精簡到 {MAX_QUESTION_CHARS} 字以內。"

# 只要出現任何一個，就視為可能與工作相關 → 直接放行
WORK_HINTS = [
    "sop", "流程", "作業", "系統", "帳號", "密碼", "權限", "申請", "登入", "操作", "步驟",
    "請假", "休假", "特休", "產假", "病假", "加班", "差勤", "打卡", "差旅", "報帳", "核銷",
    "報表", "上傳", "下載", "批次", "異常", "通報", "故障", "維護", "表單", "簽核", "核准",
    "設備", "耗材", "教育訓練", "新進", "窗口", "部門", "主管", "同仁", "公司", "制度",
    "資安", "稽核", "規範", "合規", "法規", "文件", "資料", "薪資", "考核", "合約", "採購",
    "接地", "電氣", "職安", "安全", "ai", "生成式", "機器學習", "資料治理", "數位",
    "vpn", "email", "信箱", "印表機", "網路", "軟體", "安裝",
]

# 明顯無關的主題（只有在沒有任何工作關鍵字時才會生效）
OFF_TOPIC_PATTERNS = [
    r"天氣|氣溫|會不會下雨|颱風|氣象",
    r"好吃|美食|餐廳|吃什麼|吃啥|午餐吃|晚餐吃|宵夜|火鍋|手搖|珍珠奶茶|食譜|甜點",
    r"球賽|比分|世界盃|奧運|棒球|籃球|足球|nba|mlb|wbc",
    r"星座|運勢|塔羅|算命|生肖",
    r"講個笑話|說個笑話|笑話|講個故事|猜謎|唱首歌|寫首詩",
    r"電影推薦|影集|追劇|綜藝|明星|偶像|演唱會|八卦|遊戲攻略|動漫",
    r"樂透|彩券|比特幣|加密貨幣|股票|基金推薦",
    r"交往|告白|怎麼追|失戀|減肥|健身菜單",
]
_OFF_TOPIC_RE = re.compile("|".join(OFF_TOPIC_PATTERNS), re.IGNORECASE)

_GREETING_RE = re.compile(
    r"^(你好|您好|哈囉|哈啰|嗨|嘿|hi|hello|hey|早安|午安|晚安|謝謝|感謝|多謝|thanks?|thank you|"
    r"再見|掰掰|bye|ok|好的|嗯|喔|哦)+[\s!！。.~～,，]*$",
    re.IGNORECASE,
)


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).strip().lower()


def check_question(question: str) -> tuple[bool, str]:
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

    # 有工作關鍵字 → 一律放行
    if any(hint in text for hint in WORK_HINTS):
        return True, ""

    # 純打招呼 / 道謝 → 不需要查知識庫
    if _GREETING_RE.match(text):
        return False, GREETING_MESSAGE

    if _OFF_TOPIC_RE.search(text):
        return False, OFF_TOPIC_MESSAGE

    return True, ""


if __name__ == "__main__":
    for q in ["", "???", "你好", "今天天氣如何", "午餐吃什麼", "請假怎麼申請", "產假可以請幾天",
              "差旅餐費怎麼報帳", "NBA 比分", "接地線怎麼檢查", "如何重置密碼", "什麼是生成式 AI"]:
        print(f"{q!r:20} -> {check_question(q)}")