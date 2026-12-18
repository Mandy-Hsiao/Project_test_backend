import os
import hashlib
import math
import time

from pathlib import Path
from types import SimpleNamespace

import httpx

from dotenv import load_dotenv


# ============================================================
# 1. 環境設定
# ============================================================

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(
    BASE_DIR / ".env",
    override=False
)


# ============================================================
# 2. Timeout
# ============================================================

def _positive_seconds(name: str, default: float) -> float:
    value = float(os.getenv(name, str(default)))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} 必須為正數")
    return value


CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = _positive_seconds("GEMINI_READ_TIMEOUT", 30.0)
WRITE_TIMEOUT = 10.0
POOL_TIMEOUT = 5.0

# 單次 Gemini 邏輯呼叫的重試預算，而非整個 RAG 請求的總時限。
# HTTPX 各 timeout 為分階段的網路等待限制，並非硬性總牆鐘時間。
CALL_BUDGET_SECONDS = _positive_seconds("GEMINI_CALL_BUDGET_SECONDS", 45.0)

# 一次邏輯呼叫的最大嘗試次數，不因為環境中有 20 把 Key 而掃完全部。
MAX_ATTEMPTS = max(1, min(3, int(os.getenv("GEMINI_MAX_ATTEMPTS", "2"))))


# ============================================================
# 3. 記住目前正在使用哪一把 Key
#
# Vercel warm instance 期間可以保留
# 新 instance 重啟則會重新從 Key 1 開始
# ============================================================

_current_key_index = 0


# ============================================================
# 4. 讀取所有 Gemini API Key
# ============================================================

def load_gemini_api_keys():

    keys = []

    for index in range(1, 21):

        key = os.getenv(
            f"GEMINI_API_KEY_{index}"
        )

        if not key:
            continue

        key = key.strip()

        if (
            key
            and key not in keys
        ):
            keys.append(key)


    if not keys:

        raise RuntimeError(
            "找不到任何 Gemini API Key。"
            "請確認 GEMINI_API_KEY_1、"
            "GEMINI_API_KEY_2..."
        )


    return keys


# ============================================================
# 5. Key 指紋
#
# 只拿來看 Log
# 不會暴露 API Key
# ============================================================

def get_key_fingerprint(api_key):

    return (
        hashlib
        .sha256(
            api_key.encode("utf-8")
        )
        .hexdigest()[:8]
    )


# ============================================================
# 6. 從 Gemini REST Response 抓回答
# ============================================================

def extract_output_text(data):

    candidates = data.get(
        "candidates",
        []
    )

    if not candidates:
        return ""


    content = (
        candidates[0]
        .get(
            "content",
            {}
        )
    )

    parts = content.get(
        "parts",
        []
    )


    output_parts = []


    for part in parts:

        text = part.get(
            "text"
        )

        if text:

            output_parts.append(
                text
            )


    return "\n".join(
        output_parts
    ).strip()


# ============================================================
# 7. Gemini API Key 自動切換
#
# 注意：
# 這裡「完全不建立 Prompt」
#
# prompt 是 ask_gemini_llm()
# 已經整合完成後傳進來的。
# ============================================================

def create_gemini_interaction(
    prompt: str,
    model: str = "gemini-3.6-flash"
):

    global _current_key_index


    if not prompt:

        raise ValueError(
            "Gemini prompt 不可為空"
        )


    api_keys = (
        load_gemini_api_keys()
    )


    key_count = len(
        api_keys
    )

    attempt_limit = min(key_count, MAX_ATTEMPTS)
    started_at = time.monotonic()

    print(
        f"[Gemini] model={model} max_attempts={attempt_limit} "
        f"read_timeout={READ_TIMEOUT:.1f}s retry_budget={CALL_BUDGET_SECONDS:.1f}s",
        flush=True
    )

    print(
        "\n========================================"
    )

    print(
        f"Gemini Key Manager："
        f"找到 {key_count} 組 API Key"
    )

    print(
        "收到 ask_gemini_llm() "
        "整合完成的 Prompt"
    )

    print(
        f"Prompt 長度："
        f"{len(prompt)} 字元"
    )

    print(
        "========================================"
    )


    # ========================================================
    # Gemini REST API
    # ========================================================

    url = (
        "https://generativelanguage.googleapis.com/"
        f"v1beta/models/{model}:generateContent"
    )


    # ========================================================
    # 這裡直接使用 ask_gemini_llm 傳來的 prompt
    #
    # 不新增、不修改、不覆蓋 Prompt
    # ========================================================

    payload = {

        "contents": [

            {

                "role": "user",

                "parts": [

                    {
                        "text": prompt
                    }

                ]

            }

        ],

        "generationConfig": {

            "temperature": 0.2,

            "maxOutputTokens": 4060

        }

    }


    last_error = None
    start_key_index = _current_key_index

    attempts_started = 0

    # ========================================================
    # 從目前 Key 開始輪流嘗試
    # ========================================================

    for offset in range(
        attempt_limit
    ):

        # 每次重試前檢查剩餘預算，避免連續等待多組完整 timeout。
        remaining = CALL_BUDGET_SECONDS - (time.monotonic() - started_at)
        if remaining <= 1.0:
            print("[Gemini] 重試預算已耗盡，停止嘗試其他 Key", flush=True)
            last_error = TimeoutError("Gemini 重試預算已耗盡")
            break

        timeout = httpx.Timeout(
            connect=min(CONNECT_TIMEOUT, remaining),
            read=min(READ_TIMEOUT, remaining),
            write=min(WRITE_TIMEOUT, remaining),
            pool=min(POOL_TIMEOUT, remaining)
        )

        key_index = (
            start_key_index
            + offset
        ) % key_count

        api_key = (
            api_keys[key_index]
        )


        fingerprint = (
            get_key_fingerprint(
                api_key
            )
        )


        print(
            f"\n嘗試 Gemini API Key "
            f"{key_index + 1}/{key_count}"
        )

        print(
            f"Key 指紋："
            f"{fingerprint}"
        )


        headers = {

            "x-goog-api-key":
                api_key,

            "Content-Type":
                "application/json"

        }


        # ====================================================
        # 發送 Gemini Request
        # ====================================================

        attempt_started = time.monotonic()
        attempts_started += 1

        print(
            f"[Gemini] attempt={attempts_started}/{attempt_limit} "
            f"remaining={remaining:.1f}s request_start",
            flush=True
        )

        try:
            with httpx.Client(
                timeout=timeout
            ) as client:

                response = (
                    client.post(
                        url,
                        headers=headers,
                        json=payload
                    )
                )


        # ====================================================
        # Timeout
        # ====================================================

        except httpx.TimeoutException as exc:
            last_error = exc

            print(
                f"[Gemini] attempt={attempts_started} timeout={type(exc).__name__} "
                f"elapsed={time.monotonic() - attempt_started:.1f}s",
                flush=True
            )

            print(
                f"⏱️ Key "
                f"{key_index + 1} "
                "呼叫 Timeout"
            )

            print(
                "➡️ 自動切換下一把 Key"
            )


            _current_key_index = (
                key_index + 1
            ) % key_count


            continue


        # ====================================================
        # Network Error
        # ====================================================

        except httpx.RequestError as exc:
            last_error = exc
            print(
                f"[Gemini] attempt={attempts_started} network_error={type(exc).__name__} "
                f"elapsed={time.monotonic() - attempt_started:.1f}s",
                flush=True
            )
            print(
                f"🌐 Key "
                f"{key_index + 1} "
                "發生網路錯誤："
                f"{type(exc).__name__}"
            )

            print(
                "➡️ 自動切換下一把 Key"
            )


            _current_key_index = (
                key_index + 1
            ) % key_count


            continue


        # ====================================================
        # HTTP Status
        # ====================================================

        status_code = (
            response.status_code
        )


        print(
            f"[Gemini] HTTP {status_code} "
            f"attempt={attempts_started} "
            f"elapsed={time.monotonic() - attempt_started:.1f}s",
            flush=True
        )


        # ====================================================
        # 200 成功
        # ====================================================

        if status_code == 200:

            try:

                data = (
                    response.json()
                )

            except Exception as exc:

                last_error = exc

                print(
                    "❌ Gemini Response "
                    "JSON 解析失敗"
                )

                continue


            output_text = (
                extract_output_text(
                    data
                )
            )


            if not output_text:

                last_error = RuntimeError(
                    "Gemini 沒有回傳文字"
                )

                print(
                    "⚠️ Gemini 沒有回傳有效文字"
                )

                continue

            # =================================================
            # Token Usage
            # =================================================
            usage_metadata = data.get(
                "usageMetadata",
                {}
            )

            input_tokens = usage_metadata.get(
                "promptTokenCount",
                0
            )

            thinking_tokens = usage_metadata.get(
                "thoughtsTokenCount",
                0
            )

            output_tokens = usage_metadata.get(
                "candidatesTokenCount",
                0
            )

            total_tokens = usage_metadata.get(
                "totalTokenCount",
                0
            )


            print(
                f"Input Tokens：{input_tokens}"
            )

            print(
                f"Thinking Tokens：{thinking_tokens}"
            )

            print(
                f"Output Tokens：{output_tokens}"
            )

            print(
                f"Total Tokens：{total_tokens}"
            )


            # =================================================
            # 建立 Usage Object
            # =================================================

            usage = SimpleNamespace(
                total_input_tokens=input_tokens,
                thinking_tokens=thinking_tokens,
                total_output_tokens=output_tokens,
                total_tokens=total_tokens
            )


            # =================================================
            # 模擬 Gemini Interaction
            # =================================================

            # 記住本次已成功的 Key，供同一個 warm instance 下次使用。
            _current_key_index = key_index
            print(
                f"[Gemini] success total_elapsed={time.monotonic() - started_at:.1f}s",
                flush=True
            )

            return SimpleNamespace(
                output_text=output_text,
                usage=usage
            )


        # ====================================================
        # 解析錯誤內容
        # ====================================================

        try:

            error_data = (
                response.json()
            )

        except Exception:

            error_data = {

                "raw":
                    response.text[:1000]

            }


        # 只保留狀態資訊，避免將服務端回傳的原始內容寫入日誌。
        provider_status = ""
        if isinstance(error_data, dict) and isinstance(error_data.get("error"), dict):
            provider_status = str(error_data["error"].get("status") or "")[:80]
        last_error = RuntimeError(
            f"Gemini HTTP {status_code} {provider_status}".strip()
        )


        # ====================================================
        # 429
        #
        # Quota / Rate Limit
        # ====================================================

        if status_code == 429:

            print(
                "[Gemini] HTTP 429：已達 quota / rate limit，停止本輪重試。"
                "同一 project 的 API Key 通常共用配額。",
                flush=True
            )

            # 不用輪詢其他 Key 來規避服務的配額限制。
            raise last_error


        # ====================================================
        # 401 / 403
        #
        # API Key / Permission
        # ====================================================

        if status_code in (
            401,
            403
        ):

            print(
                f"⚠️ Key "
                f"{key_index + 1} "
                "驗證或權限異常"
            )

            print(
                "➡️ 自動切換下一把 Key"
            )

            continue


        # ====================================================
        # Gemini Server Error
        # ====================================================

        if status_code in (
            408,
            500,
            502,
            503,
            504
        ):

            print(
                f"⚠️ Gemini Server "
                f"回傳 {status_code}"
            )

            print(
                "➡️ 自動切換下一把 Key"
            )

            continue


        # ====================================================
        # 其他錯誤
        #
        # 400 / 404 通常不是換 Key 能解決
        # ====================================================

        print(
            "❌ Gemini 發生"
            "非備援型錯誤"
        )

        print(
            f"[Gemini] terminal_error={last_error}",
            flush=True
        )

        raise last_error


    # ========================================================
    # 所有 Key 都失敗
    # ========================================================

    elapsed = time.monotonic() - started_at
    print(
        f"[Gemini] stopped attempts={attempts_started}/{attempt_limit} "
        f"total_elapsed={elapsed:.1f}s "
        f"last_error={type(last_error).__name__ if last_error else 'None'}",
        flush=True
    )

    if isinstance(last_error, (httpx.TimeoutException, TimeoutError)):
        raise TimeoutError(
            f"Gemini 呼叫逾時，已停止重試（{attempts_started} 次、{elapsed:.1f} 秒）。"
        ) from last_error

    raise RuntimeError(
        f"Gemini 呼叫失敗，已停止重試（{attempts_started} 次、{elapsed:.1f} 秒）。"
    ) from last_error