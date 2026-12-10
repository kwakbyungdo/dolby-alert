#!/usr/bin/env python3
"""메가박스 대전신세계 아트앤사이언스 돌비시네마 예매 오픈 텔레그램 알리미.

메가박스 상영시간표 API를 주기적으로 조회해서 돌비시네마관(DBC)에
- 새 영화가 예매 오픈되면
- (옵션) 이미 있던 영화의 새 날짜가 열리면
- (옵션) 기존 날짜에 새 회차가 추가되면
텔레그램으로 알려줍니다.

사용법:
  python3 dolby_alert.py              # 한 번 확인하고 새 오픈이 있으면 알림
  python3 dolby_alert.py --dry-run    # 텔레그램 전송 없이 메시지만 출력 (상태 저장 안 함)
  python3 dolby_alert.py --status     # 지금 예매 가능한 돌비관 상영 목록 출력
  python3 dolby_alert.py --test       # 텔레그램 테스트 메시지 전송
  python3 dolby_alert.py --chat-id    # 봇에게 온 메시지로 chat_id 찾기

외부 라이브러리 없이 python3(3.9+)만으로 동작합니다.

텔레그램 토큰/chat_id는 저장소에 올라가지 않도록 config.json이 아니라
- GitHub Actions: 저장소 Secrets (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
- Mac: ~/Library/Application Support/dolby-alert/secrets.json (mac/install.sh가 만들어 줌)
에서 읽습니다.
"""

from __future__ import annotations

import argparse
import getpass
import html
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("DOLBY_ALERT_CONFIG", os.path.join(BASE_DIR, "config.json"))
STATE_PATH = os.environ.get("DOLBY_ALERT_STATE", os.path.join(BASE_DIR, "state.json"))
SECRETS_PATH = os.environ.get(
    "DOLBY_ALERT_SECRETS",
    os.path.expanduser("~/Library/Application Support/dolby-alert/secrets.json"),
)

KST = timezone(timedelta(hours=9))
SCHEDULE_URL = "https://www.megabox.co.kr/on/oh/ohc/Brch/schedulePage.do"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DOW_KR = ["월", "화", "수", "목", "금", "토", "일"]

DEFAULT_CONFIG = {
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "brch_no": "0028",            # 대전신세계아트앤사이언스
    "brch_name": "대전신세계 아트앤사이언스",
    "theab_kind_cd": "DBC",        # DBC = DOLBY CINEMA
    "notify_new_movie": True,      # 새 영화가 돌비관에 열리면 알림
    "notify_new_date": True,       # 기존 영화의 새 날짜가 열리면 알림
    "notify_new_showtime": False,  # 이미 열린 날짜에 회차가 추가되면 알림
    "request_delay_sec": 0.4,
    "forget_movie_after_days": 30, # 이 기간 동안 안 보이던 영화가 다시 열리면 '새 영화'로 취급
    "error_alert_after_min": 30,   # 메가박스 조회가 이 시간 이상 계속 실패하면 텔레그램으로 경고
}


# ---------------------------------------------------------------- utils

def log(msg: str) -> None:
    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    for path in (CONFIG_PATH, SECRETS_PATH):
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                cfg.update({k: v for k, v in json.load(f).items() if v not in ("", None)})
    # 환경변수가 있으면 우선 (GitHub Actions에서 사용)
    for key, env in (("telegram_bot_token", "TELEGRAM_BOT_TOKEN"),
                     ("telegram_chat_id", "TELEGRAM_CHAT_ID")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    return cfg


def load_state() -> dict | None:
    if not os.path.exists(STATE_PATH):
        return None
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        log("state.json을 읽지 못해 새로 시작합니다.")
        return None


def save_state(state: dict) -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, STATE_PATH)


def fmt_date(play_de: str) -> str:
    d = datetime.strptime(play_de, "%Y%m%d")
    return f"{d.month}/{d.day}({DOW_KR[d.weekday()]})"


def clean(text: str | None) -> str:
    return html.unescape(text or "").strip()


# ---------------------------------------------------------------- megabox

def post_schedule(body: dict, retries: int = 3) -> dict:
    data = json.dumps(body).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(
            SCHEDULE_URL,
            data=data,
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/json;charset=UTF-8",
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
                "Referer": "https://www.megabox.co.kr/theater/time?brchNo=" + body.get("brchNo", ""),
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            mega = payload.get("megaMap")
            if not isinstance(mega, dict):
                raise ValueError("응답에 megaMap이 없습니다")
            return mega
        except (urllib.error.URLError, ValueError, OSError) as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"메가박스 조회 실패 ({body.get('playDe')}): {last_err}")


def fetch_dolby_schedule(cfg: dict) -> tuple[dict, list[str], list[str]]:
    """돌비관 상영 목록을 날짜별로 가져온다.

    반환: (movies, ok_dates, failed_dates)
      movies = {rpstMovieNo: {"name": str, "dates": {playDe: [show, ...]}}}
      show   = {"no": playSchdlNo, "time": "HH:MM", "kind": str, "rest": int, "total": int}
    """
    brch = cfg["brch_no"]
    kind = cfg["theab_kind_cd"]
    today = datetime.now(KST).strftime("%Y%m%d")

    def body(play_de: str, first: bool) -> dict:
        return {"masterType": "brch", "brchNo": brch, "brchNo1": brch,
                "firstAt": "Y" if first else "N", "playDe": play_de}

    first = post_schedule(body(today, True))
    date_list = [d["playDe"] for d in (first.get("movieFormDeList") or []) if d.get("formAt") == "Y"]
    if not date_list:
        raise RuntimeError("예매 가능 날짜 목록이 비어 있습니다 (API 변경 가능성)")

    per_date: dict[str, list] = {}
    failed: list[str] = []
    for play_de in date_list:
        if play_de == today and first.get("playDe") == today:
            rows = first.get("movieFormList") or []
        else:
            time.sleep(cfg["request_delay_sec"])
            try:
                rows = post_schedule(body(play_de, False)).get("movieFormList") or []
            except RuntimeError as e:
                log(str(e))
                failed.append(play_de)
                continue
        per_date[play_de] = rows

    movies: dict[str, dict] = {}
    for play_de, rows in per_date.items():
        for r in rows:
            if r.get("brchNo") != brch or r.get("theabKindCd") != kind:
                continue
            key = r.get("rpstMovieNo") or r.get("movieNo")
            m = movies.setdefault(key, {"name": clean(r.get("rpstMovieNm") or r.get("movieNm")),
                                        "dates": {}})
            m["dates"].setdefault(play_de, []).append({
                "no": r.get("playSchdlNo"),
                "time": r.get("playStartTime"),
                "kind": clean(r.get("playKindNm")),
                "rest": r.get("restSeatCnt"),
                "total": r.get("totSeatCnt"),
                "bookable": r.get("bokdAbleAt") == "Y",
            })
    for m in movies.values():
        for shows in m["dates"].values():
            shows.sort(key=lambda s: s["time"] or "")
    return movies, sorted(per_date), failed


# ---------------------------------------------------------------- diff & messages

def build_snapshot(movies: dict) -> dict:
    return {
        key: {"name": m["name"], "dates": {d: sorted(s["no"] for s in shows) for d, shows in m["dates"].items()}}
        for key, m in movies.items()
    }


def diff(prev: dict, movies: dict, cfg: dict) -> list[dict]:
    """이전 상태(prev)와 비교해 알림 이벤트 목록을 만든다."""
    events = []
    seen = prev.get("movies", {})
    for key, m in movies.items():
        old = seen.get(key)
        if old is None:
            if cfg["notify_new_movie"]:
                events.append({"type": "movie", "key": key, "movie": m, "dates": sorted(m["dates"])})
            continue
        old_dates = old.get("dates", {})
        new_dates = sorted(d for d in m["dates"] if d not in old_dates)
        if new_dates and cfg["notify_new_date"]:
            events.append({"type": "date", "key": key, "movie": m, "dates": new_dates})
        if cfg["notify_new_showtime"]:
            for d, shows in m["dates"].items():
                if d in new_dates or d not in old_dates:
                    continue
                known = set(old_dates[d])
                added = [s for s in shows if s["no"] not in known]
                if added:
                    events.append({"type": "show", "key": key, "movie": m, "dates": [d], "shows": added})
    return events


def merge_state(prev: dict, movies: dict, cfg: dict) -> dict:
    """본 적 있는 영화/날짜/회차를 누적 저장한다 (일시적 조회 실패로 중복 알림이 가지 않도록)."""
    today = datetime.now(KST).strftime("%Y%m%d")
    forget_before = (datetime.now(KST) - timedelta(days=cfg["forget_movie_after_days"])).strftime("%Y%m%d")
    state_movies = prev.get("movies", {})
    for key, snap in build_snapshot(movies).items():
        entry = state_movies.setdefault(key, {"name": snap["name"], "dates": {}})
        entry["name"] = snap["name"]
        entry["last_seen"] = today
        for d, nos in snap["dates"].items():
            entry["dates"][d] = sorted(set(entry["dates"].get(d, [])) | set(nos))
    # 지난 날짜, 오래 안 보인 영화 정리
    for key in list(state_movies):
        entry = state_movies[key]
        entry["dates"] = {d: v for d, v in entry.get("dates", {}).items() if d >= today}
        if entry.get("last_seen", today) < forget_before:
            del state_movies[key]
    # 매 실행마다 바뀌는 값(시각 등)은 넣지 않는다 → GitHub에서 변화가 있을 때만 커밋됨
    return {"movies": state_movies}


def links(cfg: dict, movie_key: str) -> str:
    brch = cfg["brch_no"]
    return (f'<a href="https://www.megabox.co.kr/theater/time?brchNo={brch}">상영시간표</a> · '
            f'<a href="https://www.megabox.co.kr/booking">예매하기</a> · '
            f'<a href="https://www.megabox.co.kr/movie-detail?rpstMovieNo={urllib.parse.quote(movie_key)}">영화정보</a>')


def show_line(s: dict) -> str:
    seat = f" ({s['rest']}석)" if s.get("rest") is not None else ""
    return f"{s['time']}{seat}"


def date_block(movie: dict, dates: list[str], max_dates: int = 7, shows_override: list | None = None) -> str:
    lines = []
    for d in dates[:max_dates]:
        shows = shows_override if shows_override is not None else movie["dates"][d]
        kinds = sorted({s["kind"] for s in shows if s.get("kind")})
        kind_txt = f" <i>{html.escape(' / '.join(kinds))}</i>" if kinds else ""
        lines.append(f"📅 <b>{fmt_date(d)}</b>{kind_txt}\n    " + ", ".join(show_line(s) for s in shows))
    if len(dates) > max_dates:
        lines.append(f"… 외 {len(dates) - max_dates}일")
    return "\n".join(lines)


def format_event(ev: dict, cfg: dict) -> str:
    name = html.escape(ev["movie"]["name"])
    head = f"🎬 <b>[{html.escape(cfg['brch_name'])} 돌비시네마]</b>"
    if ev["type"] == "movie":
        title = f"{head}\n🆕 <b>새 영화 예매 오픈!</b>\n\n<b>{name}</b>"
    elif ev["type"] == "date":
        title = f"{head}\n📆 <b>새 날짜 예매 오픈</b>\n\n<b>{name}</b>"
    else:
        title = f"{head}\n➕ <b>회차 추가</b>\n\n<b>{name}</b>"
    body = date_block(ev["movie"], ev["dates"], shows_override=ev.get("shows"))
    return f"{title}\n{body}\n\n{links(cfg, ev['key'])}"


def format_status(movies: dict, cfg: dict, title: str) -> str:
    if not movies:
        return f"{title}\n\n현재 예매 가능한 돌비시네마 상영이 없습니다."
    parts = [title]
    for key, m in sorted(movies.items(), key=lambda kv: min(kv[1]["dates"])):
        ds = sorted(m["dates"])
        span = fmt_date(ds[0]) if len(ds) == 1 else f"{fmt_date(ds[0])} ~ {fmt_date(ds[-1])}"
        parts.append(f"• <b>{html.escape(m['name'])}</b> — {span} ({len(ds)}일)")
    parts.append("")
    parts.append(f'<a href="https://www.megabox.co.kr/theater/time?brchNo={cfg["brch_no"]}">상영시간표 보기</a>')
    return "\n".join(parts)


# ---------------------------------------------------------------- telegram

def telegram(cfg: dict, method: str, params: dict) -> dict:
    token = cfg.get("telegram_bot_token", "").strip()
    if not token or "여기에" in token:
        raise RuntimeError("텔레그램 봇 토큰이 없습니다. (Mac: mac/install.sh 실행 / GitHub: Secrets에 TELEGRAM_BOT_TOKEN 등록)")
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode("utf-8")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"텔레그램 API 오류 {e.code}: {detail}") from None


def send(cfg: dict, text: str) -> None:
    chat_id = str(cfg.get("telegram_chat_id", "")).strip()
    if not chat_id or "여기에" in chat_id:
        raise RuntimeError("텔레그램 chat_id가 없습니다. (Mac: mac/install.sh 실행 / GitHub: Secrets에 TELEGRAM_CHAT_ID 등록)")
    telegram(cfg, "sendMessage", {
        "chat_id": chat_id,
        "text": text[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    })


# ---------------------------------------------------------------- main

def handle_fetch_error(cfg: dict, prev: dict, err_msg: str) -> None:
    """조회 실패가 error_alert_after_min 이상 이어지면 한 번만 텔레그램으로 경고한다."""
    now = datetime.now(KST)
    err = dict(prev.get("error") or {})
    if not err.get("since"):
        err = {"since": now.isoformat(timespec="seconds"), "notified": False}
    minutes = int((now - datetime.fromisoformat(err["since"])).total_seconds() // 60)
    if not err.get("notified") and minutes >= cfg["error_alert_after_min"]:
        send(cfg, f"⚠️ <b>돌비시네마 알리미</b>\n메가박스 조회가 {minutes}분째 실패하고 있어요. "
                  f"복구되면 다시 알려드릴게요.\n\n<code>{html.escape(err_msg[:300])}</code>")
        err["notified"] = True
    if err != prev.get("error"):
        save_state({**prev, "error": err})


def run(cfg: dict, dry_run: bool) -> int:
    prev = load_state() or {}
    try:
        movies, ok_dates, failed = fetch_dolby_schedule(cfg)
    except RuntimeError as e:
        log(f"조회 실패: {e}")
        if not dry_run:
            handle_fetch_error(cfg, prev, str(e))
        return 1
    log(f"조회 완료: 날짜 {len(ok_dates)}개, 돌비관 영화 {len(movies)}편"
        + (f", 실패 날짜 {failed}" if failed else ""))

    if (prev.get("error") or {}).get("notified") and not dry_run:
        send(cfg, "✅ <b>돌비시네마 알리미</b>\n메가박스 조회가 다시 정상으로 돌아왔어요.")

    if "movies" not in prev:
        # 첫 실행: 현재 상태를 기준점으로 저장하고 시작 알림만 보냄
        msg = format_status(movies, cfg, f"✅ <b>{html.escape(cfg['brch_name'])} 돌비시네마 알리미 시작</b>\n"
                                         "지금부터 새로 열리는 예매를 알려드릴게요.\n\n현재 예매 가능:")
        if dry_run:
            print(msg)
            log("첫 실행 (dry-run이라 상태는 저장하지 않음)")
        else:
            send(cfg, msg)
            save_state(merge_state({}, movies, cfg))
            log("첫 실행 — 기준 상태 저장")
        return 0

    events = diff(prev, movies, cfg)
    for ev in events:
        msg = format_event(ev, cfg)
        if dry_run:
            print(msg + "\n" + "-" * 40)
        else:
            send(cfg, msg)
            time.sleep(0.5)
        log(f"알림: {ev['type']} {ev['movie']['name']} {ev['dates']}")
    if not events:
        log("새로 열린 예매 없음")
    if not dry_run:
        save_state(merge_state(prev, movies, cfg))
    return 0


def find_chat_id(cfg: dict) -> int:
    token = str(cfg.get("telegram_bot_token", "")).strip()
    if not token or "여기에" in token:
        cfg["telegram_bot_token"] = getpass.getpass("봇 토큰을 붙여넣고 Enter (화면에 안 보여요): ").strip()
    res = telegram(cfg, "getUpdates", {"limit": 50})
    chats = {}
    for upd in res.get("result", []):
        msg = upd.get("message") or upd.get("channel_post") or upd.get("my_chat_member") or {}
        chat = msg.get("chat")
        if chat:
            chats[chat["id"]] = chat.get("title") or chat.get("username") or chat.get("first_name") or ""
    if not chats:
        print("봇에게 온 메시지가 없습니다. 텔레그램에서 봇에게 아무 메시지나 보낸 뒤 다시 실행하세요.")
        return 1
    for cid, name in chats.items():
        print(f"chat_id: {cid}   ({name})")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="메가박스 대전 돌비시네마 예매 오픈 알리미")
    ap.add_argument("--dry-run", action="store_true", help="텔레그램 전송/상태 저장 없이 출력만")
    ap.add_argument("--status", action="store_true", help="현재 예매 가능한 돌비관 상영 목록 출력")
    ap.add_argument("--test", action="store_true", help="텔레그램 테스트 메시지 전송")
    ap.add_argument("--chat-id", action="store_true", help="봇에게 메시지 보낸 채팅의 chat_id 출력")
    args = ap.parse_args()
    cfg = load_config()

    try:
        if args.chat_id:
            return find_chat_id(cfg)
        if args.test:
            send(cfg, f"🔔 <b>{html.escape(cfg['brch_name'])} 돌비시네마 알리미</b> 테스트 메시지입니다.")
            print("전송 완료! 텔레그램을 확인하세요.")
            return 0
        if args.status:
            movies, ok_dates, failed = fetch_dolby_schedule(cfg)
            for key, m in sorted(movies.items(), key=lambda kv: min(kv[1]["dates"])):
                print(f"\n■ {m['name']} ({key})")
                for d in sorted(m["dates"]):
                    print(f"  {fmt_date(d)}: " + ", ".join(
                        f"{s['time']}[{s['rest']}/{s['total']}]" for s in m["dates"][d]))
            if failed:
                print(f"\n(조회 실패 날짜: {failed})")
            return 0
        return run(cfg, args.dry_run)
    except Exception as e:  # noqa: BLE001 - launchd 로그에 남기고 종료
        log(f"오류: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
