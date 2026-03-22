#!/usr/bin/env python3
"""
Probe ChatGPT Codex quota headers for an OpenAI OAuth account.

Protocol summary (mirrors sub2api backend logic):
1. POST https://chatgpt.com/backend-api/codex/responses
2. Headers:
   - Authorization: Bearer <access_token>
   - Content-Type: application/json
   - Accept: text/event-stream
   - OpenAI-Beta: responses=experimental
   - Originator: codex_cli_rs
   - Version: 0.104.0
   - User-Agent: codex_cli_rs/0.104.0
   - chatgpt-account-id: <chatgpt_account_id>
3. Minimal payload:
   {
     "model": "gpt-5.1-codex",
     "input": [{"role":"user","content":[{"type":"input_text","text":"hi"}]}],
     "stream": true,
     "store": false,
     "instructions": "You are a helpful assistant."
   }
4. Parse response headers:
   - x-codex-primary-used-percent
   - x-codex-primary-reset-after-seconds
   - x-codex-primary-window-minutes
   - x-codex-secondary-used-percent
   - x-codex-secondary-reset-after-seconds
   - x-codex-secondary-window-minutes
   - x-codex-primary-over-secondary-limit-percent
5. Normalize primary/secondary to canonical 5h/7d windows using window_minutes.

This script intentionally treats HTTP 429 with Codex headers as a valid quota snapshot,
just like the backend probe path.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from typing import Any


DEFAULT_URL = "https://chatgpt.com/backend-api/codex/responses"
DEFAULT_MODEL = "gpt-5.1-codex"
DEFAULT_ORIGINATOR = "codex_cli_rs"
DEFAULT_VERSION = "0.104.0"
DEFAULT_USER_AGENT = "codex_cli_rs/0.104.0"
DEFAULT_INSTRUCTIONS = "You are a helpful assistant."
DEFAULT_INPUT_TEXT = "hi"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Probe Codex quota snapshot from ChatGPT internal responses API."
    )
    parser.add_argument(
        "--access-token",
        default=os.getenv("OPENAI_ACCESS_TOKEN", ""),
        help="OpenAI OAuth access token. Defaults to OPENAI_ACCESS_TOKEN.",
    )
    parser.add_argument(
        "--chatgpt-account-id",
        default=os.getenv("CHATGPT_ACCOUNT_ID", ""),
        help="ChatGPT account id. If omitted, try to decode from access token.",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Model for the probe request. Default: {DEFAULT_MODEL}",
    )
    parser.add_argument(
        "--input-text",
        default=DEFAULT_INPUT_TEXT,
        help=f"Probe prompt text. Default: {DEFAULT_INPUT_TEXT!r}",
    )
    parser.add_argument(
        "--instructions",
        default=DEFAULT_INSTRUCTIONS,
        help="Responses API instructions field.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="HTTP timeout in seconds. Default: 15.",
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help=f"Probe URL. Default: {DEFAULT_URL}",
    )
    parser.add_argument(
        "--originator",
        default=DEFAULT_ORIGINATOR,
        help=f"Originator header. Default: {DEFAULT_ORIGINATOR}",
    )
    parser.add_argument(
        "--version",
        default=DEFAULT_VERSION,
        help=f"Version header. Default: {DEFAULT_VERSION}",
    )
    parser.add_argument(
        "--user-agent",
        default=DEFAULT_USER_AGENT,
        help=f"User-Agent header. Default: {DEFAULT_USER_AGENT}",
    )
    parser.add_argument(
        "--show-all-headers",
        action="store_true",
        help="Include all response headers in the output.",
    )
    return parser.parse_args()


def jwt_payload(token: str) -> dict[str, Any]:
    if token.count(".") < 2:
        return {}
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    try:
        data = base64.urlsafe_b64decode(payload.encode("ascii"))
        value = json.loads(data.decode("utf-8"))
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def token_profile(token: str) -> dict[str, Any]:
    payload = jwt_payload(token)
    auth_claim = payload.get("https://api.openai.com/auth")
    profile_claim = payload.get("https://api.openai.com/profile")
    auth_claim = auth_claim if isinstance(auth_claim, dict) else {}
    profile_claim = profile_claim if isinstance(profile_claim, dict) else {}
    return {
        "email": profile_claim.get("email"),
        "plan_type": auth_claim.get("chatgpt_plan_type"),
        "chatgpt_account_id": auth_claim.get("chatgpt_account_id"),
        "chatgpt_user_id": auth_claim.get("chatgpt_user_id"),
        "exp": payload.get("exp"),
    }


def parse_float(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def parse_int(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def build_payload(model: str, input_text: str, instructions: str) -> dict[str, Any]:
    return {
        "model": model,
        "input": [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": input_text}],
            }
        ],
        "stream": True,
        "store": False,
        "instructions": instructions,
    }


def build_snapshot(headers: dict[str, str], now: datetime) -> dict[str, Any] | None:
    snapshot = {
        "primary_used_percent": parse_float(headers.get("x-codex-primary-used-percent")),
        "primary_reset_after_seconds": parse_int(
            headers.get("x-codex-primary-reset-after-seconds")
        ),
        "primary_window_minutes": parse_int(headers.get("x-codex-primary-window-minutes")),
        "secondary_used_percent": parse_float(
            headers.get("x-codex-secondary-used-percent")
        ),
        "secondary_reset_after_seconds": parse_int(
            headers.get("x-codex-secondary-reset-after-seconds")
        ),
        "secondary_window_minutes": parse_int(
            headers.get("x-codex-secondary-window-minutes")
        ),
        "primary_over_secondary_percent": parse_float(
            headers.get("x-codex-primary-over-secondary-limit-percent")
        ),
        "updated_at": now.isoformat(),
    }
    has_data = any(value is not None for key, value in snapshot.items() if key != "updated_at")
    return snapshot if has_data else None


def normalize_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    primary_mins = snapshot.get("primary_window_minutes")
    secondary_mins = snapshot.get("secondary_window_minutes")
    has_primary_window = primary_mins is not None
    has_secondary_window = secondary_mins is not None

    use_5h_from_primary = False
    use_7d_from_primary = False

    if has_primary_window and has_secondary_window:
        if primary_mins < secondary_mins:
            use_5h_from_primary = True
        else:
            use_7d_from_primary = True
    elif has_primary_window:
        if primary_mins <= 360:
            use_5h_from_primary = True
        else:
            use_7d_from_primary = True
    elif has_secondary_window:
        if secondary_mins <= 360:
            use_7d_from_primary = True
        else:
            use_5h_from_primary = True
    else:
        use_7d_from_primary = True

    normalized: dict[str, Any] = {
        "used_5h_percent": None,
        "reset_5h_seconds": None,
        "window_5h_minutes": None,
        "used_7d_percent": None,
        "reset_7d_seconds": None,
        "window_7d_minutes": None,
    }

    if use_5h_from_primary:
        normalized["used_5h_percent"] = snapshot.get("primary_used_percent")
        normalized["reset_5h_seconds"] = snapshot.get("primary_reset_after_seconds")
        normalized["window_5h_minutes"] = snapshot.get("primary_window_minutes")
        normalized["used_7d_percent"] = snapshot.get("secondary_used_percent")
        normalized["reset_7d_seconds"] = snapshot.get("secondary_reset_after_seconds")
        normalized["window_7d_minutes"] = snapshot.get("secondary_window_minutes")
    elif use_7d_from_primary:
        normalized["used_7d_percent"] = snapshot.get("primary_used_percent")
        normalized["reset_7d_seconds"] = snapshot.get("primary_reset_after_seconds")
        normalized["window_7d_minutes"] = snapshot.get("primary_window_minutes")
        normalized["used_5h_percent"] = snapshot.get("secondary_used_percent")
        normalized["reset_5h_seconds"] = snapshot.get("secondary_reset_after_seconds")
        normalized["window_5h_minutes"] = snapshot.get("secondary_window_minutes")

    return normalized


def reset_at(base_time: datetime, seconds: int | None) -> str | None:
    if seconds is None:
        return None
    if seconds < 0:
        seconds = 0
    return (base_time + timedelta(seconds=seconds)).isoformat()


def extract_headers(response_headers: Any) -> dict[str, str]:
    pairs = response_headers.items() if response_headers is not None else []
    return {str(key).lower(): str(value) for key, value in pairs}


def probe(
    url: str,
    access_token: str,
    chatgpt_account_id: str,
    model: str,
    input_text: str,
    instructions: str,
    timeout: float,
    originator: str,
    version: str,
    user_agent: str,
) -> tuple[int, dict[str, str], str | None]:
    payload = build_payload(model, input_text, instructions)
    body = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "text/event-stream")
    req.add_header("OpenAI-Beta", "responses=experimental")
    req.add_header("Originator", originator)
    req.add_header("Version", version)
    req.add_header("User-Agent", user_agent)
    req.add_header("Authorization", f"Bearer {access_token}")
    if chatgpt_account_id:
        req.add_header("chatgpt-account-id", chatgpt_account_id)

    opener = urllib.request.build_opener(urllib.request.ProxyHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.getcode(), extract_headers(resp.headers), None
    except urllib.error.HTTPError as err:
        return err.code, extract_headers(err.headers), None
    except urllib.error.URLError as err:
        reason = getattr(err, "reason", err)
        return 0, {}, str(reason)


def make_output(
    http_status: int,
    headers: dict[str, str],
    now: datetime,
    identity: dict[str, Any],
    request_meta: dict[str, Any],
    error: str | None,
    show_all_headers: bool,
) -> dict[str, Any]:
    snapshot = build_snapshot(headers, now)
    result: dict[str, Any] = {
        "request": request_meta,
        "identity": identity,
        "http_status": http_status,
        "error": error,
    }

    interesting_header_keys = [
        "x-codex-primary-used-percent",
        "x-codex-primary-reset-after-seconds",
        "x-codex-primary-window-minutes",
        "x-codex-secondary-used-percent",
        "x-codex-secondary-reset-after-seconds",
        "x-codex-secondary-window-minutes",
        "x-codex-primary-over-secondary-limit-percent",
        "retry-after",
        "cf-ray",
    ]
    result["response_headers"] = {
        key: headers[key] for key in interesting_header_keys if key in headers
    }
    if show_all_headers:
        result["all_response_headers"] = headers

    if snapshot is None:
        result["snapshot_raw"] = None
        result["snapshot_normalized"] = None
        result["note"] = "No Codex quota headers found in the response."
        return result

    normalized = normalize_snapshot(snapshot)
    snapshot_normalized = {
        **normalized,
        "reset_5h_at": reset_at(now, normalized.get("reset_5h_seconds")),
        "reset_7d_at": reset_at(now, normalized.get("reset_7d_seconds")),
        "usage_updated_at": now.isoformat(),
    }

    result["snapshot_raw"] = snapshot
    result["snapshot_normalized"] = snapshot_normalized
    return result


def main() -> int:
    args = parse_args()
    if not args.access_token:
        print(
            "error: missing access token. Use --access-token or OPENAI_ACCESS_TOKEN.",
            file=sys.stderr,
        )
        return 2

    identity = token_profile(args.access_token)
    chatgpt_account_id = args.chatgpt_account_id or identity.get("chatgpt_account_id") or ""
    if not chatgpt_account_id:
        print(
            "error: missing chatgpt account id. Use --chatgpt-account-id or provide a token that contains it.",
            file=sys.stderr,
        )
        return 2

    now = datetime.now().astimezone()
    http_status, headers, error = probe(
        url=args.url,
        access_token=args.access_token,
        chatgpt_account_id=chatgpt_account_id,
        model=args.model,
        input_text=args.input_text,
        instructions=args.instructions,
        timeout=args.timeout,
        originator=args.originator,
        version=args.version,
        user_agent=args.user_agent,
    )

    request_meta = {
        "url": args.url,
        "model": args.model,
        "timeout_seconds": args.timeout,
        "originator": args.originator,
        "version": args.version,
        "user_agent": args.user_agent,
        "chatgpt_account_id": chatgpt_account_id,
    }
    output = make_output(
        http_status=http_status,
        headers=headers,
        now=now,
        identity=identity,
        request_meta=request_meta,
        error=error,
        show_all_headers=args.show_all_headers,
    )
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if error is None else 1


if __name__ == "__main__":
    raise SystemExit(main())
