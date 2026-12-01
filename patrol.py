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

# iPhone写真 (.heic/.heif) や .avif/.bmp も含めて画像判定
VALID_IMAGE_EXTS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".heic",
    ".heif",
    ".avif",
    ".bmp",
)
TAG_REGEX = re.compile(r"[#＃]推し投稿祭", re.IGNORECASE)
REACTION_EMOJI = "🎁"
MAX_FETCH_PAGES = 10
LOOKBACK_HOURS = 24  # 通常パトロール時の遡り上限（最低100件は常に取得）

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
    for attempt in range(1, 4):
        try:
            creds.refresh(Request())
            return creds.token
        except Exception as exc:
            if attempt < 3:
                wait_sec = 2.0 * attempt
                logger.warning(
                    "Google 認証トークン取得で一時エラー (%s)。%.1f秒後にリトライします (%d/3)...",
                    exc,
                    wait_sec,
                    attempt,
                )
                time.sleep(wait_sec)
                continue
            raise
    raise RuntimeError("Google 認証トークン取得に失敗しました。")


def http_json_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict | None = None,
    max_retries: int = 3,
    retry_on_ambiguous: bool = True,
) -> tuple[int, str]:
    if body is not None:
        data: bytes | None = json.dumps(body).encode("utf-8")
    elif method.upper() in ("PUT", "POST", "PATCH"):
        # 空ボディの PUT/POST/PATCH でも Content-Length: 0 を明示送信（411回避）
        data = b""
    else:
        data = None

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
            if retry_on_ambiguous and e.code in (500, 502, 503, 504) and attempt < max_retries:
                wait_sec = 2.0 * attempt
                logger.warning(
                    "一時的なサーバーエラー (%d) を受信。%.1f秒待機してリトライします (%d/%d)...",
                    e.code,
                    wait_sec,
                    attempt,
                    max_retries,
                )
                time.sleep(wait_sec)
                continue
            return e.code, err_body
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if retry_on_ambiguous and attempt < max_retries:
                wait_sec = 2.0 * attempt
                logger.warning(
                    "一時的な通信エラー (%s) を受信。%.1f秒待機してリトライします (%d/%d)...",
                    e,
                    wait_sec,
                    attempt,
                    max_retries,
                )
                time.sleep(wait_sec)
                continue
            raise
    raise RuntimeError(f"リトライ上限超過: {method} {url}")


def sheets_load_registered_records(
    access_token: str, spreadsheet_id: str, sheet_name: str
) -> tuple[set[str], set[str]]:
    """シートのA列(user_id)とE列(message_id)を読み込む"""
    encoded_range = urllib.parse.quote(f"'{sheet_name}'!A2:E")
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{encoded_range}"
    status, text = http_json_request(
        "GET", url, {"Authorization": f"Bearer {access_token}"}
    )
    if status != 200:
        raise RuntimeError(f"スプレッドシート読み込みエラー ({status}): {text}")
    data = json.loads(text)
    registered_user_ids: set[str] = set()
    recorded_msg_ids: set[str] = set()
    for row in data.get("values", []):
        if row:
            uid = str(row[0]).strip().lstrip("'").strip()
            if uid:
                registered_user_ids.add(uid)
        if len(row) >= 5:
            mid = str(row[4]).strip().lstrip("'").strip()
            if mid:
                recorded_msg_ids.add(mid)
    return registered_user_ids, recorded_msg_ids


def sheets_append_participant(
    access_token: str,
    spreadsheet_id: str,
    sheet_name: str,
    row_values: list[str],
) -> None:
    encoded_range = urllib.parse.quote(f"'{sheet_name}'!A1:F1")
    url = (
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/"
        f"{encoded_range}:append?valueInputOption=RAW&insertDataOption=INSERT_ROWS"
    )
    # POST :append は非冪等なため、5xx/タイムアウト時は二重書き込み防止のためリトライしない
    status, text = http_json_request(
        "POST",
        url,
        {"Authorization": f"Bearer {access_token}"},
        body={"values": [row_values]},
        retry_on_ambiguous=False,
    )
    if status != 200:
        raise RuntimeError(f"スプレッドシート書き込みエラー ({status}): {text}")


def discord_fetch_messages(
    bot_token: str,
    channel_id: str,
    is_test_mode: bool,
    now_jst: datetime,
    full_scan: bool = False,
) -> list[dict]:
    headers = {
        "Authorization": f"Bot {bot_token}",
        "User-Agent": DISCORD_USER_AGENT,
    }
    all_messages: list[dict] = []
    before_id: str | None = None
    max_pages = 1 if is_test_mode else MAX_FETCH_PAGES
    lookback_cutoff = now_jst - timedelta(hours=LOOKBACK_HOURS)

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

        # 通常パトロールは最低1ページ(100件)取得したうえで、24時間より前なら打ち切り
        if not full_scan and oldest_ts < lookback_cutoff:
            break

        before_id = str(batch[-1]["id"])
        time.sleep(0.3)

    return all_messages


def discord_fetch_member_nick(
    bot_token: str, guild_id: str, user_id: str
) -> str | None:
    """サーバー専用ニックネームを取得（取得失敗や未設定時は None）"""
    url = f"https://discord.com/api/v10/guilds/{guild_id}/members/{user_id}"
    headers = {
        "Authorization": f"Bot {bot_token}",
        "User-Agent": DISCORD_USER_AGENT,
    }
    try:
        status, text = http_json_request("GET", url, headers, max_retries=2)
        if status == 200:
            data = json.loads(text)
            nick = data.get("nick")
            if isinstance(nick, str) and nick.strip():
                return nick.strip()
    except Exception as exc:
        logger.debug("サーバーニックネーム取得をスキップ (%s): %s", user_id, exc)
    return None


def discord_add_gift_reaction(bot_token: str, channel_id: str, message_id: str) -> bool:
    emoji_encoded = urllib.parse.quote(REACTION_EMOJI)
    url = (
        f"https://discord.com/api/v10/channels/{channel_id}/messages/"
        f"{message_id}/reactions/{emoji_encoded}/@me"
    )
    headers = {
        "Authorization": f"Bot {bot_token}",
        "User-Agent": DISCORD_USER_AGENT,
    }
    try:
        status, text = http_json_request("PUT", url, headers)
    except Exception as exc:
        logger.warning(
            "リアクション付与通信エラー (message_id=%s): %s", message_id, exc
        )
        return False
    if status in (200, 204):
        return True
    logger.warning(
        "リアクション付与エラー (message_id=%s, status=%s): %s",
        message_id,
        status,
        text[:300],
    )
    return False


def github_disable_workflow() -> None:
    """イベント終了後に GitHub Actions ワークフロー自体を自動停止する"""
    gh_token = os.getenv("GITHUB_TOKEN", "").strip()
    gh_repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    workflow_file = os.getenv("WORKFLOW_FILENAME", "patrol.yml").strip()
    if not (gh_token and gh_repo and workflow_file):
        logger.info("GitHub Actions 環境外のためワークフロー自動停止をスキップします。")
        return

    url = (
        f"https://api.github.com/repos/{gh_repo}/actions/workflows/"
        f"{urllib.parse.quote(workflow_file)}/disable"
    )
    headers = {
        "Authorization": f"Bearer {gh_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "oshi-tokosai-aggregator",
    }
    status, text = http_json_request("PUT", url, headers, max_retries=2)
    if status in (200, 204):
        logger.info(
            "🏁 イベント期間終了のため最終集計を完了し、ワークフロー (%s) を自動停止しました。",
            workflow_file,
        )
    else:
        logger.warning(
            "ワークフロー自動停止に失敗しました (status=%s): %s", status, text[:300]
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


def has_bot_gift_reaction(msg: dict) -> bool:
    for reaction in msg.get("reactions") or []:
        emoji = reaction.get("emoji") or {}
        if emoji.get("name") == REACTION_EMOJI and reaction.get("me"):
            return True
    return False


def run_patrol(test_mode: bool, dry_run: bool, full_scan: bool) -> None:
    now_jst = datetime.now(JST)
    logger.info(
        "パトロール開始 (現在時刻: %s, test_mode=%s, dry_run=%s, full_scan=%s)",
        now_jst.strftime("%Y-%m-%d %H:%M:%S JST"),
        test_mode,
        dry_run,
        full_scan,
    )

    if not test_mode and now_jst < EVENT_START:
        logger.info("イベント開始前のためスキップします。")
        return

    bot_token = get_env_required("DISCORD_BOT_TOKEN")
    guild_id = get_env_required("GUILD_ID")
    channel_id = get_env_required("TARGET_CHANNEL_ID")
    spreadsheet_id = get_env_required("SPREADSHEET_ID")
    sheet_name = TEST_SHEET_NAME if test_mode else PROD_SHEET_NAME

    # 1. Google Sheets 認証 & 登録済みユーザーID・メッセージID読み込み
    access_token = load_google_access_token()
    registered_user_ids, recorded_msg_ids = sheets_load_registered_records(
        access_token, spreadsheet_id, sheet_name
    )
    logger.info("シート '%s' の既存登録者数: %d 件", sheet_name, len(registered_user_ids))

    # 2. Discord メッセージ取得
    messages = discord_fetch_messages(
        bot_token, channel_id, test_mode, now_jst, full_scan=full_scan
    )
    logger.info("Discord から %d 件のメッセージを取得しました。", len(messages))

    added_count = 0
    healed_count = 0
    failed_reactions = 0

    if messages:
        # 古い順（投稿順）に並び替えて判定
        messages.reverse()

        for msg in messages:
            message_id = str(msg["id"])

            # シートに記録済みだが🎁リアクションが付いていない場合は自動補完
            if message_id in recorded_msg_ids:
                if not has_bot_gift_reaction(msg):
                    if dry_run:
                        logger.info(
                            "[DRY RUN] 未付与の🎁リアクション補完対象: msg=%s",
                            message_id,
                        )
                        healed_count += 1
                    else:
                        if discord_add_gift_reaction(bot_token, channel_id, message_id):
                            logger.info(
                                "🔧 未付与だった🎁リアクションを補完しました: msg=%s",
                                message_id,
                            )
                            healed_count += 1
                        else:
                            failed_reactions += 1
                        time.sleep(0.5)
                continue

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
            member_nick = discord_fetch_member_nick(bot_token, guild_id, user_id)
            display_name = (
                member_nick
                or (msg.get("member") or {}).get("nick")
                or author.get("global_name")
                or username
            )
            posted_at_jst_str = created_jst.strftime("%Y-%m-%d %H:%M:%S")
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
                recorded_msg_ids.add(message_id)
                added_count += 1
                time.sleep(0.3)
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
            recorded_msg_ids.add(message_id)

            if not discord_add_gift_reaction(bot_token, channel_id, message_id):
                failed_reactions += 1
            logger.info("✅ 新規参加者を記録しました: %s (%s)", display_name, user_id)
            added_count += 1
            time.sleep(0.5)

    logger.info(
        "パトロール完了: 新規記録 %d 件 / リアクション補完 %d 件 / リアクション失敗 %d 件",
        added_count,
        healed_count,
        failed_reactions,
    )

    # イベント終了＋猶予時間（12/27 00:10 JST）を過ぎていたら最終集計完了後に自動停止
    # リアクション失敗が残っている場合は最大1時間まで自動停止を見送り、次回補完させる
    if not test_mode and not dry_run and now_jst > AUTO_STOP:
        if failed_reactions > 0 and now_jst <= AUTO_STOP + timedelta(hours=1):
            logger.warning(
                "リアクション未完了 (%d 件) があるため、ワークフロー自動停止を次回パトロールへ見送ります。",
                failed_reactions,
            )
        else:
            github_disable_workflow()


def main() -> None:
    parser = argparse.ArgumentParser(description="推し投稿祭 クラウド自動集計パトロール")
    parser.add_argument("--test", action="store_true", help="テストシート対象・期間制限なし")
    parser.add_argument("--dry-run", action="store_true", help="書き込み・リアクションせず検知のみ")
    parser.add_argument(
        "--full-scan",
        action="store_true",
        help="24時間打ち切りを使わずイベント開始まで最大1000件遡って全件スキャン",
    )
    args = parser.parse_args()
    run_patrol(test_mode=args.test, dry_run=args.dry_run, full_scan=args.full_scan)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        logger.exception("パトロール中にエラーが発生しました: %s", exc)
        sys.exit(1)
