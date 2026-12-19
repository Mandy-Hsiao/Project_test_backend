import os
import hashlib
import math
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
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

# 固定於程式內，不需新增或變更 Vercel 重試相關環境變數。
# 只有 GEMINI_API_KEY_1 ～ GEMINI_API_KEY_7 仍從環境變數讀取，
# 避免將 API Key 明文寫進 Git 或程式碼。
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 30.0
WRITE_TIMEOUT = 10.0
POOL_TIMEOUT = 5.0

# 單次 Gemini 邏輯呼叫的重試預算，而非整個 RAG 請求的總時限。
# HTTPX 各 timeout 為分階段的網路等待限制，並非硬性總牆鐘時間。
CALL_BUDGET_SECONDS = 45.0

# 固定七個獨立 Project，每把 Key 最多三次嘗試。
EXPECTED_KEY_COUNT = 7
MAX_KEY_SLOTS = EXPECTED_KEY_COUNT
MAX_ROUNDS = 3
MAX_ATTEMPTS = EXPECTED_KEY_COUNT * MAX_ROUNDS  # 21
RETRY_BASE_SECONDS = 0.5


# ============================================================
# 3. 記住目前正在使用哪一把 Key
#
# Vercel warm instance 期間可以保留
# 新 instance 重啟則會重新從 Key 1 開始
# ============================================================

_current_key_index = 0

# 每把 Key 對應獨立 Google Cloud Project（本專案的配置前提）。
# 只將 Key 的完整 SHA-256 雜湊與 model 作為索引，不記錄明文 Key。
# 每日配額、暫時限流皆只影響發生錯誤的 Key。
_daily_quota_blocked_until = {}
_rate_limit_blocked_until = {}


# ============================================================
# 4. 讀取所有 Gemini API Key
# ============================================================

def load_gemini_api_keys():

    keys = []
    source_slots = {}
    configured_slots = []
    missing_expected_slots = []
    duplicated_slots = []

    for index in range(1, MAX_KEY_SLOTS + 1):

        env_name = f"GEMINI_API_KEY_{index}"
        key = (os.getenv(env_name) or "").strip()

        if not key:
            if index <= EXPECTED_KEY_COUNT:
                missing_expected_slots.append(env_name)
            continue

        configured_slots.append(env_name)

        if key in source_slots:
            duplicated_slots.append(
                f"{env_name}={source_slots[key]}（重複）"
            )
            continue

        source_slots[key] = env_name
        keys.append(key)

    # 僅記錄環境變數名稱、數量與是否重複，不記錄 API Key 的值。
    print(
        f"[Gemini] key_inventory expected={EXPECTED_KEY_COUNT} "
        f"configured={len(configured_slots)} unique={len(keys)}",
        flush=True
    )
    if missing_expected_slots:
        print(
            "[Gemini] missing_env=" + ", ".join(missing_expected_slots),
            flush=True
        )
    if duplicated_slots:
        print(
            "[Gemini] duplicate_env=" + ", ".join(duplicated_slots),
            flush=True
        )
    if len(keys) != EXPECTED_KEY_COUNT:
        print(
            f"[Gemini] 警告：預期 {EXPECTED_KEY_COUNT} 把，"
            f"實際載入 {len(keys)} 把不重複的 Key。"
            "請檢查 Vercel Production 環境變數。",
            flush=True
        )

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
# 獨立 Project 的配額狀態
# ============================================================

def _quota_state_key(api_key, model):
    return (model, hashlib.sha256(api_key.encode("utf-8")).hexdigest())


def _next_daily_quota_reset():
    """傳回下一個美國太平洋時間午夜的 Unix timestamp。"""
    try:
        pacific = ZoneInfo("America/Los_Angeles")
    except ZoneInfoNotFoundError:
        # Windows 若無 tzdata，仍可在本次請求內跳過該 Key；
        # 不猜測下一個配額重置時間，以免錯誤封鎖。
        return None

    now = datetime.fromtimestamp(time.time(), pacific)
    tomorrow = now.date() + timedelta(days=1)
    return datetime(
        tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=pacific
    ).timestamp()


def _is_daily_quota_blocked(state_key):
    until = _daily_quota_blocked_until.get(state_key, 0.0)
    return until > time.time()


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

    full_round_limit = key_count * MAX_ROUNDS
    attempt_limit = min(full_round_limit, MAX_ATTEMPTS)
    started_at = time.monotonic()

    print(
        f"[Gemini] model={model} keys={key_count}/{EXPECTED_KEY_COUNT} "
        f"max_rounds={MAX_ROUNDS} max_attempts={attempt_limit} "
        f"configured_max_attempts={MAX_ATTEMPTS} "
        f"read_timeout={READ_TIMEOUT:.1f}s retry_budget={CALL_BUDGET_SECONDS:.1f}s",
        flush=True
    )
    if attempt_limit < full_round_limit:
        print(
            f"[Gemini] 固定最大嘗試次數 {MAX_ATTEMPTS} "
            f"小於 {key_count} 把 × {MAX_ROUNDS} 輪 = {full_round_limit} 次。",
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
    daily_exhausted_indices = set()
    attempts_by_key = [0] * key_count
    cooldown_until = [started_at] * key_count
    states = [_quota_state_key(key, model) for key in api_keys]
    cursor = start_key_index % key_count

    # 每次只選擇尚未達每日配額、認證有效、且已冷卻的 Key。
    # 每把 Key 最多嘗試 MAX_ROUNDS 次；跳過 Key 不消耗實際嘗試次數。
    while attempts_started < attempt_limit:

        for idx, state_key in enumerate(states):
            if _is_daily_quota_blocked(state_key):
                daily_exhausted_indices.add(idx)

        if len(daily_exhausted_indices) == key_count:
            raise RuntimeError(
                f"Gemini 所有 {key_count} 組 API Key 均已達每日配額，"
                "請等待配額重置。"
            ) from last_error

        candidates = [
            (cursor + i) % key_count
            for i in range(key_count)
            if (cursor + i) % key_count not in invalid_key_indices
            and (cursor + i) % key_count not in daily_exhausted_indices
            and attempts_by_key[(cursor + i) % key_count] < MAX_ROUNDS
        ]

        if not candidates:
            print("[Gemini] 無其他可用 Key，停止本次重試", flush=True)
            break

        now = time.monotonic()
        ready_at = {
            idx: max(
                cooldown_until[idx],
                _rate_limit_blocked_until.get(states[idx], 0.0)
            )
            for idx in candidates
        }
        ready = [idx for idx in candidates if ready_at[idx] <= now]

        if not ready:
            # 僅在所有可用 Project 均處於冷卻時才等待。
            delay = max(0.0, min(ready_at.values()) - now)
            remaining = CALL_BUDGET_SECONDS - (now - started_at)
            if delay + 1.0 >= remaining:
                print(
                    f"[Gemini] 所有可用 Key 正在冷卻；最早需等待 {delay:.2f}s，"
                    "超過剩餘重試預算",
                    flush=True
                )
                break
            print(f"[Gemini] 所有可用 Key 正在冷卻，等待 {delay:.2f}s", flush=True)
            time.sleep(delay)
            continue

        key_index = ready[0]
        cursor = (key_index + 1) % key_count
        round_no = attempts_by_key[key_index] + 1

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
        attempts_by_key[key_index] += 1
        # 一般失敗的短暫退避；若收到 429，後續再延長該 Key 的冷卻。
        cooldown_until[key_index] = (
            attempt_started + min(8.0, RETRY_BASE_SECONDS * 2 ** (round_no - 1))
        )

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

            _current_key_index = cursor

            if _has_daily_quota_error(error_data):
                # 每日配額只封鎖目前 Project，其他 Project 立即繼續。
                daily_exhausted_indices.add(key_index)
                reset_at = _next_daily_quota_reset()
                if reset_at is not None:
                    _daily_quota_blocked_until[states[key_index]] = reset_at
                    reset_text = datetime.fromtimestamp(
                        reset_at, timezone.utc
                    ).isoformat()
                else:
                    reset_text = "本次呼叫內跳過（系統缺少時區資料）"

                print(
                    f"[Gemini] HTTP 429：Key {key_index + 1}/{key_count} "
                    f"每日配額已達上限，跳過此 Key；"
                    f"已耗盡 {len(daily_exhausted_indices)}/{key_count} 組，"
                    f"重置時間={reset_text}。",
                    flush=True
                )

                if len(daily_exhausted_indices) == key_count:
                    raise RuntimeError(
                        f"Gemini 所有 {key_count} 組 API Key 均已達每日配額，"
                        "請等待配額重置。"
                    ) from last_error

                continue

            # 暫時限流只冷卻目前 Project，無須等待其他獨立 Project。
            server_delay = _retry_after_seconds(response, error_data)
            backoff = min(
                8.0,
                RETRY_BASE_SECONDS * 2 ** min(round_no - 1, 4)
            )
            delay = max(server_delay, backoff)
            until = time.monotonic() + delay
            cooldown_until[key_index] = until
            _rate_limit_blocked_until[states[key_index]] = max(
                _rate_limit_blocked_until.get(states[key_index], 0.0),
                until
            )

            print(
                f"[Gemini] HTTP 429：Key {key_index + 1}/{key_count} "
                f"暫時限流，冷卻 {delay:.2f}s；立即切換其他可用 Key。",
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
        f"[Gemini] daily_quota_exhausted={len(daily_exhausted_indices)}/{key_count} "
        f"invalid_keys={len(invalid_key_indices)}/{key_count}",
        flush=True
    )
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