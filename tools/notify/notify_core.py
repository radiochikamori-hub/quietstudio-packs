"""新しい話の通知を送る道具の、純粋な部分（SPEC_131 1.5 節）。

通信・ファイル・時計は持たない（呼ぶ側が渡す）。標準ライブラリと `cryptography`（Ed25519 の確かめ）だけを使う。
アプリの目録の検査（`lib/models/pack_manifest.dart`）のうち、送る道具に要る分だけを写している。
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

JST = timezone(timedelta(hours=9))

MANIFEST_APP = "kowakaru"
MANIFEST_FORMAT = 1
MANIFEST_ENVELOPE_MAX_BYTES = 192 * 1024
MANIFEST_MAX_BYTES = 128 * 1024
MANIFEST_SERIAL_MAX = 1_000_000
MANIFEST_MAX_PACKS = 200

PACK_ID_RE = re.compile(r"^p\d{3}$")
SAFE_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")  # 送った印・入力の集の ID の形（SPEC_131 1.5 節）
STORY_ID_RE = re.compile(r"^s(\d{3,4})$")
LANGS = ("ja", "en")
TOPIC_SUFFIXES = ("", "_test")
TOPIC_PREFIX = "new_stories_"

# 送る文に使えない語（SPEC 4.5.1 の誤認・誇大の語と、煽りの語。アプリの `kMisleadingWords`・`kHypeWords` と同じ。
# 同じ内容かは `tests/test_notify_core.py` が `lib/models/constants.dart` と照らす）。
FORBIDDEN_WORDS = (
    "実話", "本当にあった話", "実際にあった話", "実際の事件", "実在の事件", "ノンフィクション", "実録",
    "最恐", "呪われる", "祟られる", "閲覧注意", "本物の心霊",
    "今すぐ", "無料", "プレゼント", "キャンペーン", "ポイント",
)

DEFAULT_WINDOWS: Mapping[str, tuple[tuple[int, int], tuple[int, int]]] = {
    # 版ごとの送る窓（日本時間。開始以上・終了未満）。Q3「日英とも 7:05」の推し: 英語も日本語と同じ。
    # 北米の朝へ遅らせる時は ("22:00", "02:00") の形（日をまたぐ）にし、ワークフローの schedule も合わせる（T-NF-13）。
    "ja": ((7, 0), (22, 0)),
    "en": ((7, 0), (22, 0)),
}


class NotifyError(Exception):
    """送らずに失敗で終わる理由（メッセージはそのまま要約に出す。秘密を入れない）。"""


# ---- 目録 ----


def _b64(value: Any) -> bytes | None:
    if not isinstance(value, str) or len(value) % 4 != 0:
        return None
    if not re.fullmatch(r"[A-Za-z0-9+/]*={0,2}", value):
        return None
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None


def verify_ed25519(message: bytes, signature: bytes, public_key: bytes) -> bool:
    """Ed25519 の署名の確かめ。形が違う・例外は偽。"""
    if len(signature) != 64 or len(public_key) != 32:
        return False
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
        return True
    except (InvalidSignature, ValueError):
        return False


@dataclass(frozen=True)
class Pack:
    id: str
    revision: int
    title: str
    order: int
    story_ids: tuple[str, ...]
    daily: bool | None
    day: str | None

    @property
    def is_daily(self) -> bool:
        """毎日の話の集か。`daily` がなければ、話が 1 つだけの集なら真（アプリの `ManifestPack.isDaily` と同じ）。"""
        return self.daily if self.daily is not None else len(self.story_ids) == 1


@dataclass(frozen=True)
class Manifest:
    serial: int
    enabled: bool
    packs: tuple[Pack, ...]
    withdrawn_packs: frozenset[str]
    lang: str


def _parse_pack(raw: Any) -> Pack | None:
    if not isinstance(raw, dict):
        return None
    pid, rev, title, order, ids = (raw.get(k) for k in ("id", "revision", "title", "order", "storyIds"))
    if not isinstance(pid, str) or not PACK_ID_RE.fullmatch(pid) or pid == "p001":
        return None
    if not isinstance(rev, int) or isinstance(rev, bool) or not 1 <= rev <= 999:
        return None
    if not isinstance(title, str) or not 1 <= len(title) <= 10:
        return None
    if not isinstance(order, int) or isinstance(order, bool) or not 2 <= order <= 9999:
        return None
    if not isinstance(ids, list) or not 1 <= len(ids) <= 60 or not all(isinstance(s, str) and STORY_ID_RE.fullmatch(s) for s in ids):
        return None
    daily = raw.get("daily")
    day = raw.get("day")
    return Pack(
        id=pid,
        revision=rev,
        title=title,
        order=order,
        story_ids=tuple(ids),
        daily=daily if isinstance(daily, bool) else None,
        day=day if isinstance(day, str) else None,
    )


def verify_manifest(envelope: bytes, public_keys: Mapping[str, bytes], lang: str) -> Manifest:
    """署名つきの目録の封筒を確かめて本体を読む。合わなければ [NotifyError]（署名が合う前に本体を解釈しない）。"""
    if len(envelope) > MANIFEST_ENVELOPE_MAX_BYTES:
        raise NotifyError("目録が大きすぎます")
    try:
        root = json.loads(envelope.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise NotifyError("目録が JSON ではありません") from e
    if not isinstance(root, dict) or root.get("format") != MANIFEST_FORMAT or isinstance(root.get("format"), bool):
        raise NotifyError("目録の format が合いません")
    key_id = root.get("keyId")
    key = public_keys.get(key_id) if isinstance(key_id, str) else None
    if key is None:
        raise NotifyError("目録の keyId が知らない鍵です")
    payload, signature = _b64(root.get("payload")), _b64(root.get("signature"))
    if payload is None or signature is None:
        raise NotifyError("目録の base64 が壊れています")
    if len(payload) > MANIFEST_MAX_BYTES:
        raise NotifyError("目録の本体が大きすぎます")
    if not verify_ed25519(payload, signature, key):
        raise NotifyError("目録の署名が合いません")
    try:
        body = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise NotifyError("目録の本体が JSON ではありません") from e
    if not isinstance(body, dict) or body.get("app") != MANIFEST_APP:
        raise NotifyError("目録の app が合いません")
    body_lang = body["lang"] if "lang" in body else "ja"
    if body_lang != lang:
        raise NotifyError(f"目録の言語が版と違います（{body_lang} と {lang}）")
    serial = body.get("serial")
    if not isinstance(serial, int) or isinstance(serial, bool) or not 1 <= serial <= MANIFEST_SERIAL_MAX:
        raise NotifyError("目録の serial が範囲の外です")
    raw_packs = body.get("packs")
    if not isinstance(raw_packs, list) or len(raw_packs) > MANIFEST_MAX_PACKS:
        raise NotifyError("目録の packs が壊れています")
    parsed = [p for p in (_parse_pack(r) for r in raw_packs) if p is not None]
    # 同じ id・同じ order が 2 つ以上あれば、その全部を飛ばす（アプリと同じ）。
    id_count: dict[str, int] = {}
    order_count: dict[int, int] = {}
    for p in parsed:
        id_count[p.id] = id_count.get(p.id, 0) + 1
        order_count[p.order] = order_count.get(p.order, 0) + 1
    packs = sorted((p for p in parsed if id_count[p.id] == 1 and order_count[p.order] == 1), key=lambda p: p.order)
    withdrawn: set[str] = set()
    w = body.get("withdrawn")
    if isinstance(w, dict) and isinstance(w.get("packs"), list):
        withdrawn = {p for p in w["packs"] if isinstance(p, str) and PACK_ID_RE.fullmatch(p) and p != "p001"}
    return Manifest(
        serial=serial,
        enabled=body.get("enabled") is True,
        packs=tuple(packs),
        withdrawn_packs=frozenset(withdrawn),
        lang=body_lang,
    )


def local_manifest_serial(envelope: bytes) -> int:
    """push した目録の serial（署名は確かめない。公開を待つ目安だけに使い、送る物は公開の目録から決める）。"""
    try:
        root = json.loads(envelope.decode("utf-8"))
        payload = _b64(root.get("payload"))
        serial = json.loads(payload.decode("utf-8")).get("serial") if payload else None
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError) as e:
        raise NotifyError("push した目録の serial を読めません") from e
    if not isinstance(serial, int) or isinstance(serial, bool):
        raise NotifyError("push した目録の serial を読めません")
    return serial


def daily_packs(manifest: Manifest) -> list[Pack]:
    """公開の目録の毎日の話の集（取り下げられていない物。`order` の小さい順）。"""
    return [p for p in manifest.packs if p.is_daily and p.id not in manifest.withdrawn_packs]


def new_packs(manifest: Manifest, sent: list[str]) -> list[Pack]:
    """送る物: 毎日の集のうち、印の一覧にない物。訂正版・取り下げて戻した集・`tuning` だけの便は、ID が印にあるので入らない。"""
    if not manifest.enabled:
        return []
    done = set(sent)
    return [p for p in daily_packs(manifest) if p.id not in done]


# ---- 送った印 ----


@dataclass
class State:
    lang: str
    packs: list[str] = field(default_factory=list)
    serial: int = 0
    updated_at: str = ""
    last_sent_at: str | None = None

    def to_json(self) -> str:
        d: dict[str, Any] = {
            "schema": 1,
            "lang": self.lang,
            "updatedAt": self.updated_at,
            "serial": self.serial,
            "packs": self.packs,
        }
        if self.last_sent_at:
            d["lastSentAt"] = self.last_sent_at
        return json.dumps(d, ensure_ascii=False, indent=2) + "\n"


_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?[+-]\d{2}:\d{2}$")


def parse_state(text: str, lang: str) -> State:
    """印を読む。壊れている物は [NotifyError]（印がないのと同じ扱い）。"""
    try:
        d = json.loads(text)
    except json.JSONDecodeError as e:
        raise NotifyError("送った印が JSON ではありません") from e
    if not isinstance(d, dict):
        raise NotifyError("送った印の形が違います")
    schema = d.get("schema")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema != 1:
        raise NotifyError("送った印の schema が 1 ではありません")
    if d.get("lang") != lang:
        raise NotifyError("送った印の lang がワークフローの版と違います")
    packs = d.get("packs")
    if not isinstance(packs, list) or not all(isinstance(p, str) and SAFE_ID_RE.fullmatch(p) for p in packs) or len(set(packs)) != len(packs):
        raise NotifyError("送った印の packs が壊れています")
    serial = d.get("serial")
    if not isinstance(serial, int) or isinstance(serial, bool):
        raise NotifyError("送った印の serial が壊れています")
    for key in ("updatedAt", "lastSentAt"):
        v = d.get(key)
        if v is not None and not (isinstance(v, str) and _ISO_RE.fullmatch(v)):
            raise NotifyError(f"送った印の {key} が壊れています")
    return State(lang=lang, packs=list(packs), serial=serial, updated_at=d.get("updatedAt") or "", last_sent_at=d.get("lastSentAt"))


def iso_jst(now: datetime) -> str:
    return now.astimezone(JST).replace(microsecond=0).isoformat()


# ---- 時刻の窓 ----


def in_window(now: datetime, window: tuple[tuple[int, int], tuple[int, int]]) -> bool:
    """日本時間の [now] が窓（開始以上・終了未満。終了が開始より前なら日をまたぐ）の中か。"""
    t = now.astimezone(JST)
    minutes = t.hour * 60 + t.minute
    (sh, sm), (eh, em) = window
    start, end = sh * 60 + sm, eh * 60 + em
    if start <= end:
        return start <= minutes < end
    return minutes >= start or minutes < end


# ---- 送る中身 ----


def validate_inputs(lang: str, pack: str, topic_suffix: str) -> None:
    """手動の入力の許す値（`pack` は空か `^[a-z0-9_-]{1,32}$`。シェルに埋め込まない前提でも、ここで弾く）。"""
    if lang not in LANGS:
        raise NotifyError("lang が ja・en ではありません")
    if pack and not SAFE_ID_RE.fullmatch(pack):
        raise NotifyError("pack の形が違います")
    if topic_suffix not in TOPIC_SUFFIXES:
        raise NotifyError("topic_suffix の値が違います")


def story_number(pack: Pack) -> int | None:
    m = STORY_ID_RE.fullmatch(pack.story_ids[-1])
    return int(m.group(1)) if m else None


def body_text(lang: str, pack: Pack) -> str:
    """通知の本文。題名・オチを出さない。ja は集の題（`150話 12/17` の形）、en は話の番号。"""
    if lang == "ja":
        return f"今日の話が届きました（{pack.title}）"
    n = story_number(pack)
    return f"Today's story is here (No.{n})" if n is not None else "Today's story is here"


def check_text(text: str) -> None:
    for w in FORBIDDEN_WORDS:
        if w in text:
            raise NotifyError(f"送る文に使えない語があります: {w}")


def build_message(lang: str, pack: Pack, topic_suffix: str, now: datetime) -> dict[str, Any]:
    """FCM の HTTP v1 の `message`（SPEC_131 1.5 節の例と同じ形）。`apns-expiration` は送る時刻の 24 時間後。"""
    validate_inputs(lang, pack.id, topic_suffix)
    text = body_text(lang, pack)
    title = "コワカル" if lang == "ja" else "Kowakaru"
    check_text(title)
    check_text(text)
    expiration = int(now.timestamp()) + 24 * 3600
    return {
        "message": {
            "topic": f"{TOPIC_PREFIX}{lang}{topic_suffix}",
            "notification": {"title": title, "body": text},
            "data": {"kind": "new_stories", "pack": pack.id, "lang": lang},
            "android": {
                "collapse_key": "new_stories",
                "ttl": "86400s",
                "notification": {"channel_id": "new_stories", "tag": "new_stories"},
            },
            "apns": {"headers": {"apns-collapse-id": "new_stories", "apns-expiration": str(expiration)}},
        }
    }
