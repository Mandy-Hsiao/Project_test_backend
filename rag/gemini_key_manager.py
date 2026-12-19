import os
import hashlib
import math
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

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

# 多輪輪巡設定：每輪依序嘗試所有可用 Key，成功立即返回。
# 最多可讀入 20 把 Key；MAX_ATTEMPTS 與時間預算仍是額外的停止條件。
MAX_ROUNDS = max(1, min(5, int(os.getenv("GEMINI_MAX_ROUNDS", "3"))))
MAX_ATTEMPTS = max(1, min(20 * MAX_ROUNDS, int(
    os.getenv("GEMINI_MAX_ATTEMPTS", str(20 * MAX_ROUNDS))
)))
RETRY_BASE_SECONDS = _positive_seconds("GEMINI_RETRY_BASE_SECONDS", 0.5)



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
# Gemini 限流等待時間（HTTP Retry-After 或 Google RetryInfo）
# ============================================================

def _retry_after_seconds(response, error_data):
    """取得服務端要求的等待秒數；無有效提示時返回 0。"""
    delays = []
    retry_after = response.headers.get("Retry-After", "").strip()

    if retry_after:
        try:
            delays.append(float(retry_after))
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(retry_after)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                delays.append(retry_at.timestamp() - time.time())
            except (TypeError, ValueError, OverflowError):
                pass

    if isinstance(error_data, dict):
        error = error_data.get("error", {})
        details = error.get("details", []) if isinstance(error, dict) else []
        if isinstance(details, list):
            for detail in details:
                if not isinstance(detail, dict):
                    continue
                if not str(detail.get("@type", "")).endswith("google.rpc.RetryInfo"):
                    continue
                retry_delay = detail.get("retryDelay")
                if isinstance(retry_delay, str) and retry_delay.endswith("s"):
                    try:
                        delays.append(float(retry_delay[:-1]))
                    except ValueError:
                        pass

    return max([0.0] + [
        delay for delay in delays if math.isfinite(delay) and delay >= 0
    ])


def _has_daily_quota_error(error_data):
    """僅在結構化回應明確指出每日配額時，停止本次呼叫。"""
    if not isinstance(error_data, dict):
        return False
    error = error_data.get("error", {})
    if not isinstance(error, dict):
        return False
    details = error.get("details", [])
    if not isinstance(details, list):
        return False
    for detail in details:
        if not isinstance(detail, dict):
            continue
        if not str(detail.get("@type", "")).endswith("google.rpc.QuotaFailure"):
            continue
        violations = detail.get("violations", [])
        if not isinstance(violations, list):
            continue
        for violation in violations:
            if not isinstance(violation, dict):
                continue
            quota = (
                str(violation.get("quotaId", "")) + " " +
                str(violation.get("quotaMetric", ""))
            ).lower().replace("_", "").replace("-", "")
            if "perday" in quota or "daily" in quota:
                return True
    return False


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

    attempt_limit = min(key_count * MAX_ROUNDS, MAX_ATTEMPTS)
    started_at = time.monotonic()

    print(
        f"[Gemini] model={model} max_rounds={MAX_ROUNDS} max_attempts={attempt_limit} "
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
    invalid_key_indices = set()
    consecutive_429s = 0
    next_attempt_at = started_at
    last_attempt_round = 0

    # ========================================================
    # 從目前 Key 開始多輪輪巡
    # 例如 3 把 Key：1 → 2 → 3 → 1 → 2 → 3，直到成功或達上限。
    # ========================================================

    for offset in range(attempt_limit):

        round_no = offset // key_count + 1
        key_index = (start_key_index + offset) % key_count

        # 401/403 為認證或權限問題，不在本次呼叫中反覆嘗試該 Key。
        if key_index in invalid_key_indices:
            continue

        # 非 429 錯誤在跨輪時也稍作退避，避免緊密重送請求。
        if last_attempt_round and round_no > last_attempt_round and consecutive_429s == 0:
            next_attempt_at = max(
                next_attempt_at,
                time.monotonic() + min(8.0, RETRY_BASE_SECONDS * 2 ** (round_no - 2))
            )

        remaining = CALL_BUDGET_SECONDS - (time.monotonic() - started_at)
        delay = max(0.0, next_attempt_at - time.monotonic())
        if delay > 0:
            if delay + 1.0 >= remaining:
                print(
                    f"[Gemini] 下一次重試需等待 {delay:.2f}s，"
                    "已超出剩餘重試預算，停止嘗試",
                    flush=True
                )
                break
            print(f"[Gemini] 等待 {delay:.2f}s 後進入下一次嘗試", flush=True)
            time.sleep(delay)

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

        api_key = (
            api_keys[key_index]
        )


        fingerprint = (
            get_key_fingerprint(
                api_key
            )
        )


        print(
            f"\n第 {round_no}/{MAX_ROUNDS} 輪：嘗試 Gemini API Key "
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
        last_attempt_round = round_no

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
            consecutive_429s = 0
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
            consecutive_429s = 0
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


        if status_code != 429:
            consecutive_429s = 0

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

            # 明確達每日配額時，在本次呼叫內重送無法解決。
            if _has_daily_quota_error(error_data):
                print(
                    "[Gemini] HTTP 429：偵測到每日配額限制，停止本次重試。",
                    flush=True
                )
                raise last_error

            consecutive_429s += 1

            # Retry-After / RetryInfo 可能適用於同一 project 的所有 Key。
            # 不忽略服務端要求的冷卻時間，也避免立即連續重送。
            server_delay = _retry_after_seconds(response, error_data)
            backoff = min(
                8.0,
                RETRY_BASE_SECONDS * 2 ** min(consecutive_429s - 1, 4)
            )
            delay = max(server_delay, backoff)
            next_attempt_at = time.monotonic() + delay

            _current_key_index = (key_index + 1) % key_count

            print(
                f"[Gemini] HTTP 429：第 {round_no}/{MAX_ROUNDS} 輪，"
                f"冷卻 {delay:.2f}s 後切換下一組可用 Key。",
                flush=True
            )

            continue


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

            invalid_key_indices.add(key_index)

            if len(invalid_key_indices) == key_count:
                print("[Gemini] 所有 Key 均有認證或權限問題，停止重試", flush=True)
                break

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
    # 所有嘗試均失敗或達到重試限制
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