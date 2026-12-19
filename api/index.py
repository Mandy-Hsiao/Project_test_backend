import os
import re
from pathlib import Path
from dotenv import load_dotenv
from fastapi import FastAPI
from pydantic import BaseModel

     
from rag.rag_answer import get_rag_answer

from rag.gemini_key_manager import create_gemini_interaction




from fastapi.middleware.cors import CORSMiddleware







BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"

print("BASE_DIR =", BASE_DIR)
print("ENV_PATH =", ENV_PATH)
print("ENV EXISTS =", ENV_PATH.exists())

load_dotenv(dotenv_path=ENV_PATH, override=True)


# =========================================================
# 1. FastAPI
# =========================================================

app = FastAPI(
    title="SOP AI API",
    description="Gemini API 測試版本",
    version="1.0.0",
    docs_url="/api/docs",
    openapi_url="/api/openapi.json"
)


app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://project-test-tau-self.vercel.app",
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ③ 定義請求格式
class ChatRequest(BaseModel):
    question: str





#Test

@app.get("/api/gemini-test")
def gemini_test():

    try:

        interaction = create_gemini_interaction(
            prompt="請只回答：Gemini 測試成功",
            model="gemini-4-hydrogen"
        )

        return {
            "status": "ok",
            "answer": interaction.output_text
        }

    except Exception as exc:

        return {
            "status": "error",
            "error": str(exc)
        }



# =========================================================
# 4. Request Model
# =========================================================

class QuestionRequest(BaseModel):
    question: str





# =========================================================
# 5.1 主題相關性判斷（judge專用）
# =========================================================

# 這裡描述目前 chatbot 的主題範圍，之後要換主題只要改這個字串即可
TOPIC_DESCRIPTION = """
本系統是企業內部的 SOP 與知識問答系統，知識庫涵蓋多種工作相關文件，主要服務對象是新進人員與同仁，
目的是降低新人學習成本、減少重複性問題的人工回覆。範圍涵蓋：

1. 資訊系統操作與帳號權限：系統登入、帳號申請、權限開通/變更、密碼重置、系統故障通報。
2. 內部作業與資料處理流程：報表產出、資料上傳下載、批次作業、異常處理與通報流程。
3. 資安與合規相關作業規範：資料存取規範、對外傳輸規範、稽核相關作業。
4. 全公司通用的行政與人資類問題：請假（含產假等各類假別）、差勤/加班申報、差旅報帳、設備/耗材申請、教育訓練報名。
5. 新進人員上手相關問題：辦公環境與設備介紹、常用系統與工具介紹、聯絡窗口與部門分工、教育訓練排程。
6. 資訊科技與 AI 相關的專業知識與制度：生成式 AI、機器學習、AI 服務導入與評估（自行建置或採購）、
   政府機關或企業的數位應用、資料治理等。
7. 工作現場的技術、設備與安全規範：例如電氣、接地線、設備操作與維護、職業安全。
8. 其他與工作、公司制度、法規、專業技術或內部文件內容有關的問題。

只要問題落在上述任一類別，或是同仁在工作、學習公司制度與專業知識的過程中合理會問的問題，都算相關。
只有明確屬於日常閒聊、娛樂、美食餐飲、天氣、運動賽事、個人生活瑣事、時事八卦等，
與工作及公司知識完全無關的內容，才算不相關。
""".strip()

# 判斷不相關時要回傳給使用者的訊息
OFF_TOPIC_MESSAGE = "很抱歉，這個問題似乎與本系統的主題（SOP 流程相關問題）無關，請重新提出與 SOP 相關的問題。"


def is_question_on_topic(question: str) -> bool:
    """
    使用 Gemini 判斷使用者問題是否與指定主題相關。
    回傳 True 表示相關（放行），False 表示不相關（擋住）。

    原則：寧可放行也不要誤擋。
    - 只有 Gemini 明確回答「否」才擋住
    - Gemini 回答不清楚、空白、或呼叫失敗時一律放行（交給後面的 RAG 處理）
    """

    question = question.strip()

    if not question:
        # 空問題視為不相關，直接擋住
        return False

    classify_prompt = f"""
你是一個主題分類器。

請判斷下方的「使用者問題」是否與以下主題相關：

【主題】
{TOPIC_DESCRIPTION}

規則：
1. 只要問題內容與上述主題有一點關聯，就算相關，回答「是」。
2. 只有「明確」屬於日常閒聊、娛樂、美食、天氣、運動賽事、個人生活瑣事、時事八卦等，
   與工作及公司知識完全無關的問題，才回答「否」。
3. 如果你不確定，一律回答「是」。
4. 只能回答一個字："是" 或 "否"，不要有任何其他文字、標點或解釋。

【使用者問題】
{question}

請只回答「是」或「否」：
""".strip()

    try:
        interaction = create_gemini_interaction(
            prompt=classify_prompt,
            model="gemini-4-hydrogen"
        )

        answer = (interaction.output_text or "").strip()
        print("Topic judge raw answer:", repr(answer), "| question:", question[:30])

        # 去掉開頭可能出現的引號、括號等符號後，只看第一個字
        answer = answer.lstrip(" \t\n\"'「『（([【")

        if not answer:
            return True

        # 只有明確以「否」開頭才擋住，其餘（是／不清楚）都放行
        return not answer.startswith("否")

    except Exception as exc:

        # Gemini 出錯時不要擋使用者，直接放行讓 RAG 處理
        print("Gemini Topic Classification Error:", exc)
        return True


# =========================================================
# 6. 首頁
# =========================================================

@app.get("/api")
def home():
    return {
        "message": "SOP AI API is running"
    }


# =========================================================
# 7. Chat API
# =========================================================

@app.post("/api/chat")
def chat(data: QuestionRequest):

    result = get_rag_answer(data.question)

    return result



# =========================================================
# 7.1 對話標題摘要（給左側討論串標題用）
# =========================================================

class TitleMessage(BaseModel):
    role: str
    content: str


class TitleRequest(BaseModel):
    messages: list[TitleMessage]


def _clean_for_title(text: str, limit: int) -> str:
    """移除【來源】標記與 Markdown 符號，並截短，避免浪費 token。"""
    text = re.sub(r"[（(]?【來源】[^）)\n]*[）)]?", "", text or "")
    text = re.sub(r"[#*`>]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _clean_title(raw: str, max_len: int = 20) -> str:
    title = (raw or "").strip().splitlines()[0] if (raw or "").strip() else ""
    title = re.sub(r"^(標題|對話標題|Title)\s*[:：]\s*", "", title)
    title = title.strip(" \t\"'「」『』《》。.，,！!？?")
    return title[:max_len]


@app.post("/api/title")
def make_title(data: TitleRequest):
    # 只取最近 12 則，避免對話太長
    msgs = data.messages[-12:]

    lines = []
    for m in msgs:
        is_user = m.role == "user"
        text = _clean_for_title(m.content, 200 if is_user else 300)
        if text:
            lines.append(f"{'使用者' if is_user else 'AI'}：{text}")

    first_user = next(
        (_clean_for_title(m.content, 15) for m in data.messages if m.role == "user"),
        "",
    )
    fallback = first_user or "新對話"

    if not lines:
        return {"title": fallback}

    conversation = "\n".join(lines)
    prompt = f"""
請閱讀下方「使用者」與「AI」的對話，用繁體中文整理出整段對話的大意，並濃縮成一個對話標題。

規則：
1. 標題要概括整段對話在討論什麼，不是只複製第一個問題。
2. 長度 8 到 15 個字，不要超過 20 字。
3. 不要加標點符號、引號、「標題：」這類前綴。
4. 只輸出標題本身，不要任何解釋。

【對話內容】
{conversation}

標題：
""".strip()

    try:
        interaction = create_gemini_interaction(
            prompt=prompt,
            model="gemini-4-hydrogen"
        )
        title = _clean_title(interaction.output_text)
    except Exception as exc:
        print("Gemini Title Error:", exc)
        title = ""

    return {"title": title or fallback}


@app.get("/api/test")
def test():
    return {
        "status": "ok",
        "message": "Vercel FastAPI routing works"
    }

@app.post("/api/judge")
def test1(data: QuestionRequest):

    question = data.question.strip()

    if not question:
        return {
            "status": "blocked",
            "message": "請輸入問題。"
        }

    # 不再用 Gemini 判斷主題。
    # 三層過濾都在 get_rag_answer() 裡：
    #   第一層：規則過濾（rag/question_filter.py），不呼叫任何 API
    #   第二層：Pinecone 資料充分性檢查，資料不足直接回覆，不呼叫 Gemini
    #   第三層：通過前兩層才呼叫 Gemini 回答
    result = get_rag_answer(question)

    # 第一層攔截 → 維持原本 judge 的 blocked 回傳格式
    if result.get("status") == "blocked":
        return {
            "status": "blocked",
            "message": result["answer"]
        }

    return {
        "status": "ok",
        "result": result
    }