#!/usr/bin/env python3
"""新しい毎日の話の通知を、版ごとに 1 通送る（SPEC_131 1.5 節）。

「送った印」と「いまの公開の目録」の差で送る物を決める（git の履歴や push の前後の差は見ない）。
秘密（アクセス トークン）は環境変数 `FCM_ACCESS_TOKEN` で受け、印字しない。入力は全部、環境変数で受けて許す値の一覧で照らす
（ワークフローはシェルに埋め込まない）。
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Mapping

import notify_core as core
from notify_core import NotifyError, State
from notify_io import Http, UrllibHttp, fcm_send, own_run_mark, read_prev_state, verify_source

DEFAULT_BASE = {"ja": "https://packs.quietstudio.net/kowakaru/v1/", "en": "https://packs.quietstudio.net/kowakaru/v1/en/"}
# 本番の配信のリポジトリ。ここでは試しの変数（TRIAL_VARS）を一切受けない（空でなければ失敗）。取り残しで「送らずに印が進む」のを防ぐ。
PROD_REPOSITORY = "radiochikamori-hub/quietstudio-packs"
TRIAL_VARS = ("NOTIFY_FIXED_SUFFIX", "NOTIFY_NO_FCM", "NOTIFY_MANIFEST_BASE", "NOTIFY_KEYS_FILE", "NOTIFY_WINDOW")
EVENTS = ("push", "schedule", "workflow_dispatch")
POLL_INTERVAL = 30.0
POLL_MAX_WAIT = 15 * 60.0


@dataclass
class Config:
    lang: str
    event: str
    workflow: str
    out_dir: Path
    work_dir: Path
    dry_run: bool = False
    init: bool = False
    force: bool = False
    pack: str = ""
    topic_suffix_input: str = ""  # 手動の入力（`_test` なら試しの送信。印は変えない）
    fixed_suffix: str = ""  # 試しのリポジトリの変数（毎回付ける。印は普通に進める）
    no_fcm: bool = False  # 試しのリポジトリだけ（fixed_suffix が _test のときだけ）。FCM を呼ばずに送れた事にして鎖の確かめに使う
    window: tuple[tuple[int, int], tuple[int, int]] | None = None
    base_url: str = ""
    local_manifest: Path | None = None
    project: str = ""
    token: str = ""
    run_id: int = 0
    run_attempt: int = 1
    poll_interval: float = POLL_INTERVAL
    poll_max_wait: float = POLL_MAX_WAIT
    source_commit: str = ""
    repository: str = ""  # GITHUB_REPOSITORY
    prev_state_dir: Path = Path("notify_mark")  # actions/cache/restore が前の印を戻すフォルダ
    prev_state_key: str = ""  # 戻った cache のキー（cache-matched-key。ない時は空）


@dataclass
class Deps:
    http: Http
    public_keys: Mapping[str, bytes]
    now: Callable[[], datetime] = lambda: datetime.now(core.JST)
    sleep: Callable[[float], None] = time.sleep


@dataclass
class Outcome:
    ok: bool
    sent: list[str] = field(default_factory=list)
    summary: list[str] = field(default_factory=list)
    fcm_name: str = ""


def load_keys(path: Path) -> dict[str, bytes]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    out = {}
    for k, v in raw.items():
        b = base64.b64decode(v, validate=True)
        if len(b) != 32:
            raise NotifyError(f"公開鍵 {k} の長さが 32 バイトではありません")
        out[k] = b
    return out


def _fetch_manifest(cfg: Config, deps: Deps, local_serial: int | None) -> core.Manifest:
    url = cfg.base_url.rstrip("/") + "/manifest.json"
    waited = 0.0
    last = "公開の目録を取れませんでした"
    while True:
        try:
            m = core.verify_manifest(deps.http.get(url), deps.public_keys, cfg.lang)
            if local_serial is None or m.serial >= local_serial:
                return m
            last = f"公開の目録の serial（{m.serial}）が push した目録（{local_serial}）に追いついていません"
        except NotifyError as e:
            last = str(e)
        except (OSError, http.client.HTTPException) as e:
            last = f"目録の通信に失敗しました（{type(e).__name__}）"
        if local_serial is None or waited >= cfg.poll_max_wait:
            raise NotifyError(last)
        deps.sleep(cfg.poll_interval)
        waited += cfg.poll_interval


def _write_state(cfg: Config, state: State) -> None:
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.out_dir / f"notify_state_{cfg.lang}.json").write_text(state.to_json(), encoding="utf-8")


def run(cfg: Config, deps: Deps, log: list[str] | None = None) -> Outcome:
    """1 回の run。失敗は [NotifyError]（呼ぶ側が要約に書いて失敗で終わる）。印は成功した run だけが `out_dir` に書く。"""
    core.validate_inputs(cfg.lang, cfg.pack, cfg.topic_suffix_input)
    core.validate_inputs(cfg.lang, "", cfg.fixed_suffix)
    if cfg.event not in EVENTS:
        raise NotifyError("event が push・schedule・workflow_dispatch ではありません")
    manual = cfg.event == "workflow_dispatch"
    if not manual and (cfg.dry_run or cfg.init or cfg.force or cfg.pack or cfg.topic_suffix_input):
        raise NotifyError("手動の入力は workflow_dispatch のときだけ使えます")
    if cfg.repository == PROD_REPOSITORY and (cfg.fixed_suffix or cfg.no_fcm):
        raise NotifyError("本番の配信のリポジトリでは試しの設定（NOTIFY_FIXED_SUFFIX・NOTIFY_NO_FCM）は使えません。変数を消してください")
    if cfg.no_fcm and cfg.fixed_suffix != "_test":
        raise NotifyError("NOTIFY_NO_FCM は NOTIFY_FIXED_SUFFIX=_test の試しのリポジトリだけで使えます")
    if cfg.init and (cfg.dry_run or cfg.force):
        raise NotifyError("init は dry_run・force と一緒に使えません")
    if cfg.force and not cfg.pack:
        raise NotifyError("force には pack が要ります")
    if cfg.pack and not cfg.force:
        raise NotifyError("pack は force=true のときだけ使います")
    summary = log if log is not None else []
    trial_config = bool(cfg.fixed_suffix or cfg.no_fcm)
    if trial_config:
        summary.append("試しの設定です。本番の通知は送っていません")
    summary.append(f"版: {cfg.lang}／きっかけ: {cfg.event}／run {cfg.run_id}（試行 {cfg.run_attempt}）")
    if cfg.source_commit:
        summary.append(f"道具の元の commit: {cfg.source_commit}")
    now = deps.now()
    suffix = cfg.topic_suffix_input or cfg.fixed_suffix
    trial = bool(cfg.topic_suffix_input)  # 手動の試しの送信は印を変えない

    # 1. 印を取る（init は作り直すので要らない）
    state: State | None = None
    if not cfg.init:
        state = read_prev_state(cfg.prev_state_dir, cfg.lang)
        if state is None:
            raise NotifyError("送った印がありません（初めて・7 日使われず消えた・取れない・壊れている）。workflow_dispatch の init=true で作ってください")
        summary.append(f"印の元: {cfg.prev_state_key or '不明'}")
        # Re-run の守り: 試行 2 以上で、自分の run の前の試行の印が戻らなかった時は、前の試行が印を付ける前に止まっている。
        # 送る前に止まったなら送り直すのが正しい（普通の Re-run の使い道）。送った後に止まったなら二重になるので、要約で知らせる。
        if cfg.run_attempt >= 2 and not own_run_mark(cfg.prev_state_key, cfg.lang, cfg.run_id):
            summary.append(
                f"注意: Re-run（試行 {cfg.run_attempt}）ですが、前の試行の印がありません。前の試行が送った後・印を付ける前に止まっていたなら、"
                "この run は二重に送ります（FCM のログか端末で、前の試行が送ったかを確かめてください）"
            )

    # 2. 時刻の窓（push と schedule。手動は窓に関わらず動く）
    if not manual and cfg.window is not None and not core.in_window(now, cfg.window):
        assert state is not None
        state.updated_at = core.iso_jst(now)
        _write_state(cfg, state)
        summary.append("窓の外なので何もしません（公開を待たず・送らず・印は付け直し）。朝の schedule が送ります")
        return Outcome(True, summary=summary)

    # 3. 公開を待つ（push のときだけ）→ 4. 公開の目録を取り署名を確かめる
    local_serial = None
    if cfg.event == "push":
        if cfg.local_manifest is None:
            raise NotifyError("push のときは push した目録のパスが要ります")
        local_serial = core.local_manifest_serial(cfg.local_manifest.read_bytes())
    manifest = _fetch_manifest(cfg, deps, local_serial)
    summary.append(f"公開の目録: serial {manifest.serial}・毎日の集 {len(core.daily_packs(manifest))} 件")

    # init: 今の毎日の集を全部「済み」にする（送らない）
    if cfg.init:
        ids = [p.id for p in core.daily_packs(manifest)]
        _write_state(cfg, State(lang=cfg.lang, packs=ids, serial=manifest.serial, updated_at=core.iso_jst(now)))
        summary.append("init: 印を作り直しました（送っていません）。済みにした集: " + (", ".join(ids) or "なし"))
        return Outcome(True, summary=summary)

    assert state is not None
    # 5. 送る物を決める
    if cfg.force:
        chosen = next((p for p in core.daily_packs(manifest) if p.id == cfg.pack), None)
        if chosen is None:
            raise NotifyError(f"force の集 {cfg.pack} が公開の目録の毎日の集にありません")
        to_send = [chosen]
    else:
        to_send = core.new_packs(manifest, state.packs)
    if not to_send:
        state.serial = manifest.serial
        state.updated_at = core.iso_jst(now)
        _write_state(cfg, state)
        summary.append("送る物なし（新しい毎日の集がありません。訂正版・取り下げ・tuning だけの便は送りません）")
        return Outcome(True, summary=summary)

    newest = max(to_send, key=lambda p: p.order)
    message = core.build_message(cfg.lang, newest, suffix, now)
    body = message["message"]["notification"]["body"]
    summary.append(f"送る物: {', '.join(p.id for p in to_send)}（1 通・題: {newest.title}）／トピック: {message['message']['topic']}／文: {body}")

    if cfg.dry_run:
        summary.append("dry_run: 送っていません。送る中身:")
        summary.append(json.dumps(message, ensure_ascii=False, indent=2))
        state.updated_at = core.iso_jst(now)
        _write_state(cfg, state)
        return Outcome(True, summary=summary)

    # 6. 送る
    if cfg.no_fcm:
        name = "no-fcm（FCM は呼んでいません）"
        summary.append(f"（試し）送ったことにしました: {name}（{core.iso_jst(now)}）")
    else:
        name = fcm_send(deps.http, cfg.project, message, cfg.token)
        if suffix:
            summary.append(f"試しのトピックへ送りました: {name}（{core.iso_jst(now)}）。本番の通知は送っていません")
        else:
            summary.append(f"送りました: {name}（{core.iso_jst(now)}）")
    # 7. 印を書く（試しの送信は変えない）
    if trial:
        state.updated_at = core.iso_jst(now)
        summary.append("試しの送信（topic_suffix 入力）なので印は変えません")
        _write_state(cfg, state)
        return Outcome(True, sent=[p.id for p in to_send], summary=summary, fcm_name=name)
    for p in to_send:
        if p.id not in state.packs:
            state.packs.append(p.id)
    state.serial = manifest.serial
    state.updated_at = state.last_sent_at = core.iso_jst(now)
    _write_state(cfg, state)
    return Outcome(True, sent=[p.id for p in to_send], summary=summary, fcm_name=name)


# ---- 環境変数から組み立てる ----


def _flag(env: Mapping[str, str], key: str) -> bool:
    v = env.get(key, "")
    if v not in ("", "true", "false"):
        raise NotifyError(f"{key} が true・false ではありません")
    return v == "true"


def _window_of(env: Mapping[str, str], lang: str):
    spec = env.get("NOTIFY_WINDOW", "")
    if not spec:
        return core.DEFAULT_WINDOWS[lang]
    import re

    m = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", spec)
    if not m:
        raise NotifyError("NOTIFY_WINDOW の形が違います（例 7:00-22:00）")
    a, b, c, d = (int(x) for x in m.groups())
    if a > 23 or c > 24 or b > 59 or d > 59:
        raise NotifyError("NOTIFY_WINDOW の値が範囲の外です")
    return ((a, b), (c, d))


def config_from_env(env: Mapping[str, str], tool_dir: Path) -> Config:
    lang = env.get("NOTIFY_LANG", "")
    if lang not in core.LANGS:
        raise NotifyError("NOTIFY_LANG が ja・en ではありません")
    workdir = Path(env.get("NOTIFY_WORK_DIR", "") or "notify_work")
    local = env.get("NOTIFY_LOCAL_MANIFEST", "")
    try:
        run_id = int(env.get("GITHUB_RUN_ID", "0") or 0)
        attempt = int(env.get("GITHUB_RUN_ATTEMPT", "1") or 1)
    except ValueError as e:
        raise NotifyError("GITHUB_RUN_ID・GITHUB_RUN_ATTEMPT が整数ではありません") from e
    repo = env.get("GITHUB_REPOSITORY", "")
    if repo == PROD_REPOSITORY:
        set_vars = [k for k in TRIAL_VARS if env.get(k, "")]
        if set_vars:
            raise NotifyError("本番の配信のリポジトリでは試しの変数が使えません（空にしてください）: " + ", ".join(set_vars))
    return Config(
        repository=repo,
        lang=lang,
        event=env.get("NOTIFY_EVENT", ""),
        workflow=f"notify_{lang}.yml",
        out_dir=Path(env.get("NOTIFY_OUT_DIR", "") or "notify_out"),
        work_dir=workdir,
        dry_run=_flag(env, "NOTIFY_DRY_RUN"),
        init=_flag(env, "NOTIFY_INIT"),
        force=_flag(env, "NOTIFY_FORCE"),
        pack=env.get("NOTIFY_PACK", ""),
        topic_suffix_input=env.get("NOTIFY_TOPIC_SUFFIX", ""),
        fixed_suffix=env.get("NOTIFY_FIXED_SUFFIX", ""),
        no_fcm=_flag(env, "NOTIFY_NO_FCM"),
        window=_window_of(env, lang),
        base_url=env.get("NOTIFY_MANIFEST_BASE", "") or DEFAULT_BASE[lang],
        local_manifest=Path(local) if local else None,
        project=env.get("FCM_PROJECT_ID", ""),
        token=env.get("FCM_ACCESS_TOKEN", ""),
        run_id=run_id,
        run_attempt=attempt,
        prev_state_dir=Path(env.get("NOTIFY_PREV_DIR", "") or "notify_mark"),
        prev_state_key=env.get("NOTIFY_PREV_KEY", ""),
    )


def _emit(lines: list[str], env: Mapping[str, str]) -> None:
    text = "\n".join(lines) + "\n"
    print(text)
    path = env.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("### 新しい話の通知\n\n" + "\n".join(f"- {l}" if "\n" not in l else f"```json\n{l}\n```" for l in lines) + "\n")


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    tool_dir = Path(__file__).resolve().parent
    lines: list[str] = []
    try:
        # SOURCE の確かめを外せるのは試験だけ（環境変数を試験が立てた時）。本番のワークフローは渡さない・立てない。
        skip = "--no-source-check" in (argv if argv is not None else sys.argv[1:]) and env.get("NOTIFY_TEST_ONLY_NO_SOURCE_CHECK") == "1"
        if not skip:
            commit = verify_source(tool_dir)
        else:
            commit = ""
        cfg = config_from_env(env, tool_dir)
        cfg.source_commit = commit
        keys_file = env.get("NOTIFY_KEYS_FILE", "")
        deps = Deps(UrllibHttp(), load_keys(Path(keys_file) if keys_file else tool_dir / "keys.json"))
        out = run(cfg, deps, lines)
        _emit(lines, env)
        return 0
    except NotifyError as e:
        _emit(lines + [f"失敗: {e}"], env)
        return 1


if __name__ == "__main__":
    sys.exit(main())
