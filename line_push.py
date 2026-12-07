"""用 LINE 官方帳號（Messaging API）推播，並可同步推播至 Discord Webhook。
環境變數（放在 GitHub Secrets）：
  LINE_CHANNEL_ACCESS_TOKEN、LINE_USER_ID（你自己）
  LINE_SHARE_IDS（選填）：一起收 13:00 確認通知的人，多個用逗號隔開
  DISCORD_WEBHOOK_URL（選填）：同步接收 13:00 確認通知的 Discord Webhook（不含私人庫存）
"""
import os

import requests

import config

MAX_LEN = 4900          # LINE 單則文字上限 5000 字
DISCORD_MAX_LEN = 1900  # Discord 單則文字上限 2000 字


def dashboard_url():
    if config.DASHBOARD_URL:
        return config.DASHBOARD_URL
    repo = os.environ.get("GITHUB_REPOSITORY", "")  # 例如 hy/tw-screener
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}/"
    return ""


HINT = {
    401: "token 不對：請確認貼的是 Channel access token（很長那串），不是 Channel secret",
    400: "User ID 不對，或對方還沒把官方帳號加為好友",
    429: "本月免費訊息額度用完了",
}


def _split_chunks(text: str, limit: int):
    """依換行切分長訊息，避免切斷股票列或網址。"""
    chunks, cur = [], ""
    for line in text.splitlines():
        while len(line) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:limit])
            line = line[limit:]
        cand = f"{cur}\n{line}" if cur else line
        if len(cand) > limit:
            chunks.append(cur)
            cur = line
        else:
            cur = cand
    if cur or not chunks:
        chunks.append(cur)
    return chunks


def _send(token, user, chunks):
    try:
        r = requests.post(
            "https://api.line.me/v2/bot/message/push",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"to": user, "messages": [{"type": "text", "text": t} for t in chunks]},
            timeout=30,
        )
    except Exception as e:  # noqa: BLE001
        print(f"::error::LINE 推播連線失敗：{e}")
        return False
    if r.status_code == 200:
        return True
    print(f"::error::LINE 推播失敗 {r.status_code}（{user[:6]}…）：{HINT.get(r.status_code, '')} {r.text}")
    return False


def discord_webhooks():
    raw = os.environ.get("DISCORD_WEBHOOK_URL", "")
    return [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]


def _send_discord(url: str, chunks) -> bool:
    for chunk in chunks:
        try:
            r = requests.post(url, json={"content": chunk}, timeout=30)
        except Exception as e:  # noqa: BLE001
            print(f"::error::Discord 推播連線失敗：{type(e).__name__}")
            return False
        if r.status_code not in (200, 204):
            print(f"::error::Discord 推播失敗 {r.status_code}：{r.text[:200]}")
            return False
    return True


def share_ids():
    raw = os.environ.get("LINE_SHARE_IDS", "")
    return [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]


def push(text: str, share: bool = False, discord: bool | None = None) -> bool:
    """推播給你；share=True 時也推給 LINE_SHARE_IDS 裡的人與 Discord（私人訊息不進 Discord）。
    discord=None 時預設跟隨 share；全部成功才回傳 True。失敗不會讓程式中斷。"""
    use_discord = share if discord is None else bool(discord)
    hooks = discord_webhooks() if use_discord else []

    token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
    user = os.environ.get("LINE_USER_ID", "").strip()
    line_ok = True
    if not token or not user:
        print("（沒有設定 LINE 金鑰，只印出訊息）\n" + text)
    else:
        chunks = [text[i:i + MAX_LEN] for i in range(0, len(text), MAX_LEN)][:5]
        to = [user] + ([x for x in share_ids() if x != user] if share else [])
        ok = [_send(token, u, chunks) for u in to]
        if all(ok):
            print(f"LINE 推播成功（{len(to)} 人）")
        else:
            line_ok = False
            if not ok[0]:
                print("（資料已照常存檔，修好金鑰後到 Actions 手動重跑即可）\n" + text)

    discord_ok = True
    if hooks:
        d_chunks = _split_chunks(text, DISCORD_MAX_LEN)
        d_res = [_send_discord(h, d_chunks) for h in hooks]
        if all(d_res):
            print(f"Discord 推播成功（{len(hooks)} 頻道）")
        else:
            discord_ok = False

    return line_ok and discord_ok
