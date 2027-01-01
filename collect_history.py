#!/usr/bin/env python3
"""履歴収集: スキー場のリフト運行状況(公式ページ)と、アメダスの風(気象庁)を、日次で保存する。

天気サイトのビルド(build.py)とは独立した収集で、.github/workflows/collect-history.yml が
朝(7:30)と夕方(18:30)に実行し、history/ 以下へコミットする。公式ページは毎日上書きされて
過去分が消えるため、「その日どのリフトが止まったか」を後から突き合わせられるようにするのが目的。

使い方:
  python collect_history.py                リフトのスナップショット + アメダスの今日・昨日分
  python collect_history.py --backfill 2026-12   アメダスの過去分(その月)を遡って取る

保存先:
  history/lifts/<id>.json     リフト運行状況のスナップショット(形式は history/README.md)
  history/amedas/<観測点コード>.json   毎時の風(平均・最大・最大瞬間、風向)
取得間隔は1秒以上あける。対象外のスキー場と理由は history/README.md に書く。
"""
import json
import re
import sys
import time
import urllib.error
import urllib.request
import urllib.robotparser
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).parent
HISTORY = ROOT / "history"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"}
SEASON_MONTHS = (12, 1, 2, 3, 4)      # 収集するのは雪のシーズンだけ

# ------------------------------------------------------------ リフト運行状況
# mode: "board"=運行ボードのページから抜き出す / "top"=トップページの状況・お知らせから抜き出す
LIFTS = [
    {"id": "takasu", "name": "高鷲スノーパーク", "url": "https://www.takasu.gr.jp/condition/", "mode": "board"},
    {"id": "dynaland", "name": "ダイナランド", "url": "https://www.dynaland.co.jp/condition/", "mode": "board"},
    {"id": "washigatake", "name": "鷲ヶ岳スキー場", "url": "https://ski.washigatake.jp/condition/", "mode": "board"},
    {"id": "winghills", "name": "ウイングヒルズ白鳥リゾート", "url": "https://winghills.net/", "mode": "top"},
    {"id": "whitepia", "name": "ホワイトピアたかす", "url": "https://whitepia.jp/operation/", "mode": "board"},
    {"id": "hirugano", "name": "ひるがの高原スキー場", "url": "https://www.hiruganokogen.com/condition/", "mode": "board"},
    {"id": "tsugaike", "name": "栂池高原スキー場", "url": "https://www.tsugaike.gr.jp/", "mode": "top"},
    {"id": "jam-katsuyama", "name": "JAM福井勝山マウンテンリゾート", "url": "https://jamresort.jp/activity-white/condition/", "mode": "board"},
    {"id": "okuibuki", "name": "グランスノー奥伊吹", "url": "https://www.okuibuki.co.jp/gelande/", "mode": "board"},
    {"id": "biwako-valley", "name": "びわ湖バレイ", "url": "https://www.biwako-valley.com/winter/", "mode": "board"},
    # 対象外(公式に静的取得できる運行ボードがない): 白馬岩岳スノーフィールド(JS描画)、
    # 白馬五竜スキー場(ランディングのみ)、Hakuba47(ボードが見当たらない)、
    # 白馬八方尾根スキー場(ボードが地図ウィジェットで状態がテキストにない)。詳細は history/README.md
]
ANCHORS = ("運行・営業状況", "■ リフト", "［リフト状況］", "リフト名", "リフト運行状況", "本日の運行状況", "RESORT STATUS", "リフト運行", "ゲレンデ状況", "運行状況")   # 具体的なものから順に探す
FLAG_WORDS = ("終日運休", "運休", "運転見合わせ", "一時見合わせ", "見合わせ", "減速", "強風")

ROBOTS = {}


def robots_ok(url):
    host = "/".join(url.split("/")[:3])
    if host not in ROBOTS:
        rp = urllib.robotparser.RobotFileParser()
        try:      # rp.read() はデフォルトUAで 403 を返すサイトがあるため、自前UAで取って parse する
            req = urllib.request.Request(host + "/robots.txt", headers=UA)
            lines = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore").splitlines()
            rp.parse(lines)
        except Exception:
            rp = None
        ROBOTS[host] = rp
    return bool(ROBOTS[host]) and ROBOTS[host].can_fetch(UA["User-Agent"], url)


def page_text(url):
    req = urllib.request.Request(url, headers=UA)
    h = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>|<[^>]+>", " ", h, flags=re.S)
    return re.sub(r"\s+", " ", t.replace("&nbsp;", " ")).strip()


def extract(text, mode):
    """運行ボードらしい範囲のテキストと、運休・見合わせ等の抜粋を返す"""
    flags = []
    for w in FLAG_WORDS:
        for m in re.finditer(re.escape(w), text):
            snip = text[max(0, m.start() - 70):m.start() + 90]
            if "［リフト状況］" in snip or "［コース状況］" in snip:
                continue      # 凡例(運行中/運休などの説明) は実際の状況ではないので除く
            if snip not in flags:
                flags.append(snip)
            if len(flags) >= 8:
                break
    start = None
    if mode == "board":
        for a in ANCHORS:
            i = text.find(a)
            if i >= 0:
                start = i
                break
    else:  # top: お知らせ・運転状況のあたり
        i = text.find("お知らせ")
        start = i if i >= 0 else 0
    seg = text[start:start + 2600] if start is not None else ""
    upd = re.search(r"(\d{4}/\d{1,2}/\d{1,2} \d{1,2}:\d{2}更新|\d{1,2}/\d{1,2} \d{1,2}:\d{2}更新|\d{1,2}:\d{2}更新)", text)
    return seg, flags, (upd.group(1) if upd else None)


def collect_lifts(now):
    out_dir = HISTORY / "lifts"
    out_dir.mkdir(parents=True, exist_ok=True)
    today = now.date().isoformat()
    for t in LIFTS:
        path = out_dir / f"{t['id']}.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"name": t["name"], "url": t["url"], "snapshots": []}
        snap = {"ts": now.isoformat(timespec="seconds"), "date": today}
        if not robots_ok(t["url"]):
            snap.update({"ok": False, "error": "robots.txt で取得不可"})
        else:
            try:
                seg, flags, upd = extract(page_text(t["url"]), t["mode"])
                snap.update({"ok": bool(seg), "page_updated": upd, "flags": flags, "text": seg})
            except Exception as ex:
                snap.update({"ok": False, "error": type(ex).__name__})
        time.sleep(1)
        last = data["snapshots"][-1] if data["snapshots"] else None
        if last and last.get("date") == today and last.get("text") == snap.get("text") and last.get("ok") == snap.get("ok"):
            print(f"リフト {t['name']}: 変化なし")
            continue
        data["snapshots"].append(snap)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"リフト {t['name']}: {'OK' if snap['ok'] else 'NG'} flags={len(snap.get('flags', []))}")


# ------------------------------------------------------------ アメダス(気象庁)
# 対象スキー場の最寄りの風向・風速観測点(距離は history/README.md)
STATIONS = {
    "52221": {"name": "長滝", "alt": 435, "resorts": ["高鷲スノーパーク", "ダイナランド", "鷲ヶ岳スキー場", "ウイングヒルズ白鳥リゾート", "ホワイトピアたかす", "ひるがの高原スキー場"]},
    "48141": {"name": "白馬", "alt": 701, "resorts": ["白馬岩岳スノーフィールド", "白馬八方尾根スキー場", "栂池高原スキー場", "白馬五竜スキー場", "Hakuba47"]},
    "57082": {"name": "勝山", "alt": 197, "resorts": ["JAM福井勝山マウンテンリゾート"]},
    "60102": {"name": "米原", "alt": 147, "resorts": ["グランスノー奥伊吹"]},
    "60116": {"name": "南小松", "alt": 89, "resorts": ["びわ湖バレイ"]},
}
DIRS = ["北北東", "北東", "東北東", "東", "東南東", "南東", "南南東", "南", "南南西", "南西", "西南西", "西", "西北西", "北西", "北北西", "北"]


def amedas_day(code, day):
    """1日分の毎時の風。気象庁の10分値(3時間ごとのファイル)を時間ごとに集計する。取れた時間だけ返す"""
    hours = {}
    missing = 0
    for hh in range(0, 24, 3):
        url = f"https://www.jma.go.jp/bosai/amedas/data/point/{code}/{day.strftime('%Y%m%d')}_{hh:02d}.json"
        try:
            req = urllib.request.Request(url, headers=UA)
            d = json.loads(urllib.request.urlopen(req, timeout=30).read())
        except Exception:
            missing += 1
            time.sleep(1)
            continue
        time.sleep(1)
        by_hour = {}
        for ts, v in d.items():
            by_hour.setdefault(int(ts[8:10]), []).append(v)
        for h, samples in by_hour.items():
            winds = [s["wind"][0] for s in samples if s.get("wind") and s["wind"][1] == 0]
            gusts = [s["gust"][0] for s in samples if s.get("gust") and s["gust"][1] == 0]
            last = samples[-1]
            dirv = last.get("windDirection")
            if not winds:
                continue
            hours[str(h)] = {"avg": round(sum(winds) / len(winds), 1), "max": max(winds),
                             "gust": max(gusts) if gusts else None,
                             "dir": DIRS[dirv[0] - 1] if dirv and dirv[1] == 0 and 1 <= dirv[0] <= 16 else None,
                             "dir_code": dirv[0] if dirv and dirv[1] == 0 else None, "n": len(winds)}
    return hours, missing


def collect_amedas(days):
    out_dir = HISTORY / "amedas"
    out_dir.mkdir(parents=True, exist_ok=True)
    for code, st in STATIONS.items():
        path = out_dir / f"{code}.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"code": code, "name": st["name"], "alt": st["alt"], "resorts": st["resorts"], "days": {}}
        for day in days:
            hours, missing = amedas_day(code, day)
            if hours:
                data["days"][day.isoformat()] = {"hours": hours, "missing_blocks": missing}
            print(f"アメダス {st['name']} {day}: {len(hours)}時間分 (取れなかったファイル {missing}/8)")
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def main():
    now = datetime.now(JST)
    if len(sys.argv) >= 3 and sys.argv[1] == "--backfill":
        y, m = (int(x) for x in sys.argv[2].split("-"))
        day = date(y, m, 1)
        days = []
        while day.month == m:
            days.append(day)
            day += timedelta(days=1)
        collect_amedas(days)
        return
    if now.month in SEASON_MONTHS:
        collect_lifts(now)
        collect_amedas([now.date() - timedelta(days=1), now.date()])
    else:
        print("シーズン外のため収集しない")


if __name__ == "__main__":
    main()
