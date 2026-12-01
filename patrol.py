import argparse
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2 import service_account

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

# Event period (JST)
JST = timezone(timedelta(hours=9), "JST")
EVENT_START = datetime(2026, 12, 1, 13, 0, 0, tzinfo=JST)
EVENT_END = datetime(2026, 12, 26, 23, 59, 59, 999999, tzinfo=JST)
AUTO_STOP = EVENT_END + timedelta(minutes=10)

PROD_SHEET_NAME = "本番_参加者一覧"
TEST_SHEET_NAME = "テスト_参加者一覧"

VALID_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
TAG_REGEX = re.compile(r"[#＃]推し投稿祭", re.IGNORECASE)
REACTION_EMOJI = "🎁"
MAX_FETCH_PAGES = 10

DISCORD_USER_AGENT = "DiscordBot (https://discord.com, 1.0)"
SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


def get_env_required(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        raise RuntimeError(f"必須の環境変数が未設定です: {name}")
    return val


def load_google_access_token() -> str:
    sa_json_str = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if sa_json_str:
        info = json.loads(sa_json_str)
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=SHEETS_SCOPES
        )
    else:
        sa_path = Path(os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json"))
        if not sa_path.exists():
            raise RuntimeError(
                "GOOGLE_SERVICE_ACCOUNT_JSON または service_account.json が見つかりません。"
            )
        creds = service_account.Credentials.from_service_account_file(
            str(sa_path), scopes=SHEETS_SCOPES
        )
    creds.refresh(Request())
    return creds.token


def http_json_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict | None = None,
    max_retries: int = 3,
) -> tuple[int, str]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers)
    if body is not None:
        req_headers.setdefault("Content-Type", "application/json")

    for attempt in range(1, max_retries + 1):
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            if e.code == 429 and attempt < max_retries:
                retry_after = 2.0
                try:
                    parsed = json.loads(err_body)
                    retry_after = float(parsed.get("retry_after", retry_after))
                except Exception:
                    hdr = e.headers.get("Retry-After")
                    if hdr:
                        try:
                            retry_after = float(hdr)
                        except ValueError:
                            pass
                wait_sec = min(max(retry_after, 1.0), 15.0)
                logger.warning(
                    "レート制限 (429) を受信。%.1f秒待機してリトライします (%d/%d)...",
                    wait_sec,
                    attempt,
                    max_retries,
                )
                time.sleep(wait_sec)
                continue
            return e.code, err_body
    raise RuntimeError(f"リトライ上限超過: {method} {url}")


def sheets_load_registered_users(
    access_token: str, spreadsheet_id: str, sheet_name: str
) -> set[str]:
    encoded_range = urllib.parse.quote(f"'{sheet_name}'!A2:A")
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{encoded_range}"
    status, text = http_json_request(
        "GET", url, {"Authorization": f"Bearer {access_token}"}
    )
    if status != 200:
        raise RuntimeError(f"スプレッドシート読み込みエラー ({status}): {text}")
    data = json.loads(text)
    registered: set[str] = set()
    for row in data.get("values", []):
        if row:
            uid = str(row[0]).lstrip("'").strip()
            if uid:
                registered.add(uid)
    return registered


def sheets_append_participant(
    access_token: str,
    spreadsheet_id: str,
    sheet_name: str,
    row_values: list[str],
) -> None:
    encoded_range = urllib.parse.quote(f"'{sheet_name}'!A1")
    url = (
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/"
        f"{encoded_range}:append?valueInputOption=RAW&insertDataOption=INSERT_ROWS"
    )
    status, text = http_json_request(
        "POST",
        url,
        {"Authorization": f"Bearer {access_token}"},
        body={"values": [row_values]},
    )
    if status != 200:
        raise RuntimeError(f"スプレッドシート書き込みエラー ({status}): {text}")


def discord_fetch_messages(
    bot_token: str, channel_id: str, is_test_mode: bool
) -> list[dict]:
    headers = {
        "Authorization": f"Bot {bot_token}",
        "User-Agent": DISCORD_USER_AGENT,
    }
    all_messages: list[dict] = []
    before_id: str | None = None
    max_pages = 1 if is_test_mode else MAX_FETCH_PAGES

    for page in range(max_pages):
        url = f"https://discord.com/api/v10/channels/{channel_id}/messages?limit=100"
        if before_id:
            url += f"&before={urllib.parse.quote(before_id)}"
        status, text = http_json_request("GET", url, headers)
        if status != 200:
            raise RuntimeError(f"Discordメッセージ取得エラー ({status}): {text[:500]}")

        batch = json.loads(text)
        if not batch:
            break

        all_messages.extend(batch)
        if len(batch) < 100 or is_test_mode:
            break

        oldest_ts = parse_discord_timestamp(batch[-1]["timestamp"])
        if oldest_ts < EVENT_START:
            break

        before_id = str(batch[-1]["id"])
        time.sleep(0.3)

    return all_messages


def discord_add_gift_reaction(bot_token: str, channel_id: str, message_id: str) -> None:
    emoji_encoded = urllib.parse.quote(REACTION_EMOJI)
    url = (
        f"https://discord.com/api/v10/channels/{channel_id}/messages/"
        f"{message_id}/reactions/{emoji_encoded}/@me"
    )
    headers = {
        "Authorization": f"Bot {bot_token}",
        "User-Agent": DISCORD_USER_AGENT,
    }
    status, text = http_json_request("PUT", url, headers)
    if status not in (200, 204):
        logger.warning(
            "リアクション付与エラー (message_id=%s, status=%s): %s",
            message_id,
            status,
            text[:300],
        )


def parse_discord_timestamp(ts_str: str) -> datetime:
    return datetime.fromisoformat(ts_str.replace("Z", "+00:00")).astimezone(JST)


def has_valid_image(attachments: list[dict]) -> bool:
    for att in attachments:
        filename = str(att.get("filename") or "").lower()
        content_type = str(att.get("content_type") or "").lower()
        if content_type.startswith("image/"):
            return True
        if filename.endswith(VALID_IMAGE_EXTS):
            return True
    return False


def run_patrol(test_mode: bool, dry_run: bool) -> None:
    now_jst = datetime.now(JST)
    logger.info(
        "パトロール開始 (現在時刻: %s, test_mode=%s, dry_run=%s)",
        now_jst.strftime("%Y-%m-%d %H:%M:%S JST"),
        test_mode,
        dry_run,
    )

    if not test_mode:
        if now_jst < EVENT_START:
            logger.info("イベント開始前のためスキップします。")
            return
        if now_jst > AUTO_STOP:
            logger.info("イベント期間＋猶予時間終了済みのためスキップします。")
            return

    bot_token = get_env_required("DISCORD_BOT_TOKEN")
    guild_id = get_env_required("GUILD_ID")
    channel_id = get_env_required("TARGET_CHANNEL_ID")
    spreadsheet_id = get_env_required("SPREADSHEET_ID")
    sheet_name = TEST_SHEET_NAME if test_mode else PROD_SHEET_NAME

    # 1. Google Sheets 認証 & 登録済みユーザーID読み込み
    access_token = load_google_access_token()
    registered_user_ids = sheets_load_registered_users(
        access_token, spreadsheet_id, sheet_name
    )
    logger.info("シート '%s' の既存登録者数: %d 件", sheet_name, len(registered_user_ids))

    # 2. Discord メッセージ取得
    messages = discord_fetch_messages(bot_token, channel_id, test_mode)
    logger.info("Discord から %d 件のメッセージを取得しました。", len(messages))
    if not messages:
        return

    # 古い順（投稿順）に並び替えて判定
    messages.reverse()

    added_count = 0
    for msg in messages:
        author = msg.get("author") or {}
        if not author or author.get("bot"):
            continue

        created_jst = parse_discord_timestamp(msg["timestamp"])
        if not test_mode and not (EVENT_START <= created_jst <= EVENT_END):
            continue

        content = msg.get("content") or ""
        if not TAG_REGEX.search(content):
            continue

        if not has_valid_image(msg.get("attachments") or []):
            continue

        user_id = str(author["id"])
        if user_id in registered_user_ids:
            continue

        username = author.get("username") or ""
        display_name = (
            (msg.get("member") or {}).get("nick")
            or author.get("global_name")
            or username
        )
        posted_at_jst_str = created_jst.strftime("%Y-%m-%d %H:%M:%S")
        message_id = str(msg["id"])
        message_url = (
            f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"
        )

        if dry_run:
            logger.info(
                "[DRY RUN] 新規対象投稿を検知: %s (%s) @ %s msg=%s",
                display_name,
                user_id,
                posted_at_jst_str,
                message_id,
            )
            registered_user_ids.add(user_id)
            added_count += 1
            continue

        # 先にスプレッドシートへ記録し、成功してからリアクションを付与
        sheets_append_participant(
            access_token,
            spreadsheet_id,
            sheet_name,
            [
                user_id,
                username,
                display_name,
                posted_at_jst_str,
                message_id,
                message_url,
            ],
        )
        registered_user_ids.add(user_id)

        discord_add_gift_reaction(bot_token, channel_id, message_id)
        logger.info("✅ 新規参加者を記録しました: %s (%s)", display_name, user_id)
        added_count += 1
        time.sleep(0.5)

    logger.info("パトロール完了: 新規記録 %d 件", added_count)


def main() -> None:
    parser = argparse.ArgumentParser(description="推し投稿祭 クラウド自動集計パトロール")
    parser.add_argument("--test", action="store_true", help="テストシート対象・期間制限なし")
    parser.add_argument("--dry-run", action="store_true", help="書き込み・リアクションせず検知のみ")
    args = parser.parse_args()
    run_patrol(test_mode=args.test, dry_run=args.dry_run)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        logger.exception("パトロール中にエラーが発生しました: %s", exc)
        sys.exit(1)
