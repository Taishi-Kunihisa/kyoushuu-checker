"""
教習所（OBIC 教習生予約サイト）の空きを確認して、新しく空いた枠を ntfy でスマホに通知する。

確認するもの:
  1. 技能教習（教習予約）… 今日から DAYS_AHEAD 日先までの空き
  2. 学科の応急救護（応急24、予約すると応急25・26の3時限連続でセットになる）
     … 今日から OUKYU_UNTIL までの空き

必要な環境変数（GitHub Secrets に登録）:
  FAVORITE_URL   お気に入り登録用ページのURL（ZADFavo/Favorite.aspx?p=...）
  STUDENT_NO     教習生番号
  PASSWORD       予約サイトのパスワード
  NTFY_TOPIC     ntfy のトピック名（推測されにくい文字列にする）

任意の環境変数（GitHub Variables か workflow の env で設定）:
  WEEKS          技能の予約画面を何週分読むか（デフォルト 2）
  DAYS_AHEAD     技能: 今日から何日先までの空きを通知するか（デフォルト 7）
  WEEKDAYS       技能: 通知する曜日。例 "土,日"（空なら全曜日）
  PERIODS        技能: 通知する時限。例 "1-4,8"（空なら全時限）
  OUKYU_TARGET   学科で監視する項目名（デフォルト 応急24、空にすると学科の確認をしない）
  OUKYU_UNTIL    学科: この日付までの空きを通知する（デフォルト 2027/02/14）
  STATE_FILE     前回の結果を保存するファイル（デフォルト state.json）
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

JST = timezone(timedelta(hours=9))

FAVORITE_URL = os.environ["FAVORITE_URL"]
STUDENT_NO = os.environ["STUDENT_NO"]
PASSWORD = os.environ["PASSWORD"]
NTFY_TOPIC = os.environ["NTFY_TOPIC"]

WEEKS = int(os.environ.get("WEEKS") or 2)
DAYS_AHEAD = int(os.environ.get("DAYS_AHEAD") or 7)
WEEKDAYS = [w.strip() for w in (os.environ.get("WEEKDAYS") or "").split(",") if w.strip()]
PERIODS_RAW = os.environ.get("PERIODS") or ""
OUKYU_TARGET = os.environ.get("OUKYU_TARGET", "応急24").strip()
OUKYU_UNTIL = (os.environ.get("OUKYU_UNTIL") or "2027/02/14").strip()
STATE_FILE = os.environ.get("STATE_FILE") or "state.json"
LOOP_MINUTES = int(os.environ.get("LOOP_MINUTES") or 0)
INTERVAL_MINUTES = int(os.environ.get("INTERVAL_MINUTES") or 10)
ACTIVE_FROM = int(os.environ.get("ACTIVE_FROM") or 6)   # 日本時間でこの時から
ACTIVE_TO = int(os.environ.get("ACTIVE_TO") or 24)      # この時の手前まで確認する

DAY_RE = re.compile(r"^(\d{4}/\d{2}/\d{2})\s*\((.)\)\s*(空|×)")
SLOT_RE = re.compile(r"^(\d{1,2})時限\s*(\d{1,2}:\d{2})\s*～\s*(\d{1,2}:\d{2})")


def parse_periods(raw):
    s = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            s.update(range(int(a), int(b) + 1))
        else:
            s.add(int(part))
    return s


PERIODS = parse_periods(PERIODS_RAW)


def parse_week_text(text):
    """時限選択画面の innerText から空き枠を抜き出す。"""
    slots = []
    target = None
    m = re.search(r"予約対象\s*(\S+)", text)
    if m:
        target = m.group(1)
    current = None
    for line in text.splitlines():
        line = line.strip()
        dm = DAY_RE.match(line)
        if dm:
            current = (dm.group(1), dm.group(2)) if dm.group(3) == "空" else None
            continue
        sm = SLOT_RE.match(line)
        if sm and current:
            slots.append({
                "date": current[0],
                "weekday": current[1],
                "period": int(sm.group(1)),
                "start": sm.group(2),
                "end": sm.group(3),
            })
    return target, slots


def wanted(slot):
    if WEEKDAYS and slot["weekday"] not in WEEKDAYS:
        return False
    if PERIODS and slot["period"] not in PERIODS:
        return False
    return True


def slot_key(s):
    return f'{s["date"]}-{s["period"]:02d}'


def fmt(s):
    return f'{s["date"][5:]}({s["weekday"]}) {s["period"]}限 {s["start"]}～{s["end"]}'


def fmt_oukyu(s):
    # 応急は指定時限から3時限連続
    p = s["period"]
    return f'{s["date"][5:]}({s["weekday"]}) {p}〜{p + 2}限（{s["start"]}〜）'


def notify(title, message, priority=4, tag="car"):
    r = requests.post(
        "https://ntfy.sh/",
        json={
            "topic": NTFY_TOPIC,
            "title": title,
            "message": message,
            "priority": priority,
            "tags": [tag],
            "click": FAVORITE_URL,
        },
        timeout=20,
    )
    r.raise_for_status()


def frame_doc(page):
    return page.frame_locator("iframe")


def week_value(frame):
    return frame.locator("#ddlWeeks").input_value(timeout=10000)


def wait_week_change(frame, old_value, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = frame.locator("#ddlWeeks").input_value(timeout=2000)
            if v != old_value:
                return v
        except PWTimeout:
            pass
        time.sleep(0.5)
    raise RuntimeError("次週への切り替えがタイムアウトしました")


def next_week(frame):
    old = week_value(frame)
    # 次週ボタンは非表示扱いなので JS でクリックする
    frame.locator("#btnNextWeek").evaluate("el => el.click()")
    return wait_week_change(frame, old)


def has_next_week(frame):
    return frame.locator("#ddlWeeks").evaluate(
        "el => el.selectedIndex < el.options.length - 1"
    )


def read_weeks(frame, max_weeks=None, until=None):
    """今表示している週から順に読む。max_weeks 週読むか、週の開始日が until を超えたら止める。"""
    all_slots = []
    target = None
    i = 0
    while True:
        time.sleep(1)
        text = frame.locator("body").inner_text()
        t, slots = parse_week_text(text)
        target = target or t
        all_slots.extend(slots)
        i += 1
        if max_weeks is not None and i >= max_weeks:
            break
        if not has_next_week(frame):
            break
        v = next_week(frame)
        if until is not None and v[:10] > until:
            break
    return target, all_slots


def go_top(frame):
    frame.locator("#btnTop").evaluate("el => el.click()")
    frame.locator("#btnMenu_Kyoushuuyoyaku").wait_for()


def scrape():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(locale="ja-JP", timezone_id="Asia/Tokyo")
        page = ctx.new_page()
        page.set_default_timeout(30000)

        page.goto(FAVORITE_URL)
        page.get_by_text("ログインページへ").click()

        frame = frame_doc(page)
        frame.locator("#txtKyoushuuseiNO").fill(STUDENT_NO)
        frame.locator("#txtPassword").fill(PASSWORD)
        frame.locator("#btnAuthentication").click()

        try:
            frame.locator("#btnMenu_Kyoushuuyoyaku").wait_for(timeout=30000)
        except PWTimeout:
            body = frame.locator("body").inner_text()
            raise RuntimeError("ログインに失敗しました:\n" + body[:300])

        result = {}

        # 1. 技能教習
        frame.locator("#btnMenu_Kyoushuuyoyaku").click()
        frame.locator("#ddlWeeks").wait_for()
        result["ginou"] = read_weeks(frame, max_weeks=WEEKS)

        # 2. 学科（応急救護）
        if OUKYU_TARGET:
            go_top(frame)
            frame.locator("#btnMenu_GakkaYoyaku").click()
            item = frame.get_by_text(OUKYU_TARGET, exact=True)
            try:
                item.wait_for(timeout=15000)
            except PWTimeout:
                # 予約可能な一覧から消えた（受講済み・予約済みなど）
                result["oukyu"] = (OUKYU_TARGET, None)
            else:
                item.click()
                frame.locator("#ddlWeeks").wait_for()
                result["oukyu"] = read_weeks(frame, until=OUKYU_UNTIL)

        # 放置セッションが残らないようにログアウト
        try:
            frame.locator("#btnLogOut").evaluate("el => el.click()", timeout=5000)
            time.sleep(1)
        except Exception:
            pass

        browser.close()
        return result


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def check_once():
    """1回分の確認。成功なら True。"""
    state = load_state()
    try:
        result = scrape()
    except Exception as e:
        # 詳細はログに出さず通知でだけ送る（画面の文言に個人情報が含まれることがあるため）
        print(f"[{datetime.now(JST):%Y-%m-%d %H:%M}] エラー: {type(e).__name__}", file=sys.stderr)
        # 連続エラーで通知が鳴り続けないよう、エラー状態に入ったときだけ通知
        if not state.get("error"):
            try:
                notify("教習所チェック失敗", str(e)[:500], priority=3)
            except Exception:
                pass
        state["error"] = True
        save_state(state)
        return False

    now = datetime.now(JST)
    today = now.strftime("%Y/%m/%d")
    new_state = {"error": False, "checked_at": now.isoformat()}
    log = [f"[{now:%Y-%m-%d %H:%M}]"]

    # 1. 技能教習
    target, slots = result["ginou"]
    last_day = (now + timedelta(days=DAYS_AHEAD)).strftime("%Y/%m/%d")
    hits = [s for s in slots if wanted(s) and today <= s["date"] <= last_day]
    prev = set(state.get("slots", []))
    new = [s for s in hits if slot_key(s) not in prev]
    new_state["slots"] = sorted({slot_key(s) for s in hits})
    # リポジトリが Public なのでログには件数だけ出す（日時や予約対象は通知でのみ送る）
    log.append(f"技能 空き {len(hits)} 件 / 新規 {len(new)} 件")
    if new:
        lines = [fmt(s) for s in sorted(new, key=slot_key)]
        notify(f"教習の空き {len(new)}件（{target or ''}）", "\n".join(lines))

    # 2. 応急救護
    if "oukyu" in result:
        _, oslots = result["oukyu"]
        if oslots is None:
            log.append("応急 一覧になし")
            new_state["oukyu"] = state.get("oukyu", [])
        else:
            ohits = [s for s in oslots if today <= s["date"] <= OUKYU_UNTIL]
            okeys = {slot_key(s) for s in ohits}
            if "oukyu" not in state:
                # 初回は今ある空きを記録するだけで通知しない（既に把握しているため）
                onew = []
                log.append(f"応急 空き {len(ohits)} 件（初回記録）")
            else:
                oprev = set(state["oukyu"])
                onew = [s for s in ohits if slot_key(s) not in oprev]
                log.append(f"応急 空き {len(ohits)} 件 / 新規 {len(onew)} 件")
            new_state["oukyu"] = sorted(okeys)
            if onew:
                lines = [fmt_oukyu(s) for s in sorted(onew, key=slot_key)]
                notify(f"応急救護の空き {len(onew)}件", "\n".join(lines), priority=5, tag="ambulance")

    print(" / ".join(log))
    if state.get("error"):
        print("エラーから復帰しました")

    save_state(new_state)
    return True


def in_active_hours(now):
    return ACTIVE_FROM <= now.hour < ACTIVE_TO


def main():
    """
    LOOP_MINUTES が 0 なら1回だけ確認して終了。
    それ以外は INTERVAL_MINUTES ごとに確認を繰り返し、LOOP_MINUTES 経ったら終了する
    （終了後にワークフローが自分自身を再実行してループを繋ぐ）。
    """
    if LOOP_MINUTES <= 0:
        sys.exit(0 if check_once() else 1)

    deadline = time.time() + LOOP_MINUTES * 60
    while True:
        started = time.time()
        now = datetime.now(JST)
        if in_active_hours(now):
            check_once()
        next_at = started + INTERVAL_MINUTES * 60
        if next_at >= deadline:
            break
        time.sleep(max(0, next_at - time.time()))
    print("ループ終了")


if __name__ == "__main__":
    main()
