"""送る道具の、外とのやりとり（通信・`gh`・ファイル）。差し替えられるように小さく分ける。秘密は印字しない。"""

from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Protocol

from notify_core import NotifyError, State, parse_state

USER_AGENT = "kowakaru-notify/1"
FCM_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")  # Google Cloud のプロジェクト ID の形


class Http(Protocol):
    def get(self, url: str) -> bytes: ...

    def post_json(self, url: str, body: dict, bearer: str) -> tuple[int, bytes]: ...


class UrllibHttp:
    """標準ライブラリだけの HTTP。取る時は CDN の古い写しを避けるため、毎回 `?_=<時刻>` と no-cache を付ける。"""

    def __init__(self, timeout: float = 30.0, clock: Callable[[], float] = time.time) -> None:
        self.timeout = timeout
        self.clock = clock

    def get(self, url: str) -> bytes:
        sep = "&" if "?" in url else "?"
        req = urllib.request.Request(
            f"{url}{sep}_={int(self.clock() * 1000)}",
            headers={"Cache-Control": "no-cache", "Pragma": "no-cache", "User-Agent": USER_AGENT},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310（https の固定の住所だけ）
            return r.read(1024 * 1024)

    def post_json(self, url: str, body: dict, bearer: str) -> tuple[int, bytes]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json; charset=utf-8", "User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310
                return r.status, r.read(64 * 1024)
        except urllib.error.HTTPError as e:
            return e.code, e.read(64 * 1024)


def fcm_send(http: Http, project: str, message: dict, token: str) -> str:
    """FCM の HTTP v1 へ送り、返る `name`（`projects/.../messages/...`）を返す。失敗は [NotifyError]（本文は出さない）。"""
    if not PROJECT_RE.fullmatch(project):
        raise NotifyError("FCM のプロジェクト ID の形が違います")
    if not token:
        raise NotifyError("FCM のアクセス トークンがありません")
    try:
        status, raw = http.post_json(FCM_URL.format(project=project), message, token)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise NotifyError(f"FCM への通信に失敗しました（{type(e).__name__}）") from e
    if status != 200:
        detail = ""
        try:
            err = json.loads(raw.decode("utf-8")).get("error", {})
            detail = f" {err.get('status', '')}"
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            pass
        raise NotifyError(f"FCM が {status} を返しました{detail}")
    try:
        name = json.loads(raw.decode("utf-8")).get("name")
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
        name = None
    if not isinstance(name, str):
        raise NotifyError("FCM の返事に name がありません")
    return name


# ---- 送った印（actions/cache が戻したフォルダ）を読む ----


def read_prev_state(prev_dir: Path, lang: str) -> State | None:
    """`actions/cache/restore`（restore-keys で最新）が戻したフォルダから、前の印を読む。
    ない・壊れている物は None（呼ぶ側が「印がない」として失敗にする）。"""
    f = prev_dir / f"notify_state_{lang}.json"
    if not f.is_file():
        return None
    try:
        return parse_state(f.read_text(encoding="utf-8"), lang)
    except (OSError, UnicodeDecodeError, NotifyError):
        return None


def own_run_mark(key: str, lang: str, run_id: int) -> bool:
    """戻った印のキー（`notify_state_<版>_<run_id>_<試行>`）が、この run 自身の前の試行の物か。"""
    m = re.fullmatch(rf"notify_state_{lang}_(\d+)_(\d+)", key)
    return bool(m) and int(m.group(1)) == run_id


# ---- 道具の写しの確かめ（SOURCE） ----


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


TOOL_FILES = ("notify_core.py", "notify_io.py", "send_daily.py", "make_source.py", "keys.json", "requirements.txt")


def make_source(tool_dir: Path, commit: str) -> dict:
    """`SOURCE` の中身（写す時に PL が書く。元の commit の SHA と各ファイルの sha256）。"""
    return {"commit": commit, "files": {n: file_sha256(tool_dir / n) for n in TOOL_FILES}}


def verify_source(tool_dir: Path) -> str:
    """道具の写しが `SOURCE` と合うか。合わなければ [NotifyError]。元の commit の SHA を返す（要約に出す）。"""
    src = tool_dir / "SOURCE"
    if not src.is_file():
        raise NotifyError("tools/notify/SOURCE がありません（アプリのリポジトリから写し直してください）")
    try:
        meta = json.loads(src.read_text(encoding="utf-8"))
        files = meta["files"]
        commit = meta["commit"]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        raise NotifyError("tools/notify/SOURCE が壊れています") from e
    if not isinstance(files, dict) or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise NotifyError("tools/notify/SOURCE が壊れています")
    for name in TOOL_FILES:
        p = tool_dir / name
        if name not in files or not p.is_file() or file_sha256(p) != files[name]:
            raise NotifyError(f"道具の写しが SOURCE と合いません: {name}")
    return commit
