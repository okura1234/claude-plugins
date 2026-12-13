#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
1kmてんき — 日本国内の場所ひとつで、いまの雨・雨量・警報・暑さ指数を調べる。

気象庁・環境省・国土地理院が公開しているデータを読むだけの、個人開発の非公式ツール
（気象庁・環境省の提供物ではない）。登録・認証は不要。Python 標準ライブラリだけで動く。

使い方:
  jma_amedas.py 東京                      # 地名で直近4日の雨量
  jma_amedas.py 大阪 --outlook            # 雨量＋発表中の警報・注意報＋気象台の見通し文
  jma_amedas.py 260-0013 --outlook --site # 郵便番号。--site でその場所の真上1kmメッシュも
  jma_amedas.py 35.6812,139.7671 --site   # 緯度,経度
  jma_amedas.py 東京都渋谷区 --days 7     # 住所
  jma_amedas.py 東京 --wbgt               # 推定の暑さ指数(WBGT)
  jma_amedas.py 府中 --list               # その名前を含む観測所の一覧

終了コード: 0=成功 / 1=取得に失敗したものがある / 2=場所を1つに決められない・入力の誤り
注意: 予報（降水確率など）は持たない。雨量は速報値で、残っているのは直近およそ10日ぶん。
"""
import sys, json, os, re, math, time, zlib, struct, socket, argparse, datetime, tempfile
import urllib.request, urllib.parse, urllib.error
from concurrent.futures import ThreadPoolExecutor

JMA = "https://www.jma.go.jp/bosai"
DATA = JMA + "/amedas/data"
TABLE_URL = JMA + "/amedas/const/amedastable.json"
AREA_URL = JMA + "/common/const/area.json"
WARN_URL = JMA + "/warning/data/r8/{office}.json"
OVERVIEW = JMA + "/forecast/data/overview_forecast"
TILE = JMA + "/jmatile/data"
ZIPAPI = "https://zipcloud.ibsnet.co.jp/api/search?zipcode={z}"
GSIGEO = "https://msearch.gsi.go.jp/address-search/AddressSearch?q={q}"
GSIREV = "https://mreversegeocoder.gsi.go.jp/reverse-geocoder/LonLatToAddress?lon={lon}&lat={lat}"
ENVCSV = "https://www.wbgt.env.go.jp/est15WG/dl/wbgt_{code}_{ym}.csv"

TABLE_MAX_AGE = 30 * 86400      # 観測所表は30日で取り直す
MAX_DAYS = 10                   # 速報値が残っているおよその日数
JP_LAT = (20.0, 46.0)           # 対応する座標の範囲（日本国内）
JP_LON = (122.0, 154.0)
WD = "月火水木金土日"


# ============ 通信 ============
class FetchError(Exception):
    """取得の失敗。what=何を取りに行ったか / reason=理由（利用者に見せる言葉）"""
    def __init__(self, what, reason, notfound=False):
        super().__init__(f"{what}（{reason}）")
        self.what = what; self.reason = reason; self.notfound = notfound


class Stop(Exception):
    """利用者に伝えて終わる（入力の誤り・候補が複数など）"""
    def __init__(self, msg, code=2):
        super().__init__(msg); self.msg = msg; self.code = code


def _reason(e):
    r = getattr(e, "reason", e)
    if isinstance(r, socket.gaierror): return "接続先の名前を引けません。ネットワークにつながっていない可能性があります"
    if isinstance(r, (socket.timeout, TimeoutError)): return "応答がなく時間切れ"
    if isinstance(r, ConnectionRefusedError): return "接続を拒否されました"
    return f"通信エラー: {r}"


_MEMO = {}


def _get(url, asjson=True, what="データ", binary=False, retries=1):
    """GET。失敗は1回だけやり直し、それでも駄目なら FetchError。同じURLは1回しか取りに行かない"""
    key = (url, asjson, binary)
    if key in _MEMO: return _MEMO[key]
    raw = None; why = "不明"
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (1km-tenki)"})
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read()
            break
        except urllib.error.HTTPError as e:
            if e.code == 404: raise FetchError(what, "該当するデータがありません(404)", notfound=True)
            why = f"相手のサーバーがエラーを返しました(HTTP {e.code})"
            if e.code < 500: break
        except Exception as e:
            why = _reason(e)
        if i < retries: time.sleep(0.8)
    if raw is None: raise FetchError(what, why)
    if binary: out = raw
    elif asjson:
        try: out = json.loads(raw.decode("utf-8"))
        except ValueError: raise FetchError(what, "応答の中身を読めませんでした")
    else: out = raw.decode("utf-8", errors="replace").strip()
    _MEMO[key] = out
    return out


# ============ 観測所表 ============
# 観測所コードの頭2桁 → 都道府県（候補一覧で「どこの府中か」を見せるためだけに使う）
AMEDAS_PREF = {
    "11": "北海道 宗谷", "12": "北海道 上川", "13": "北海道 留萌", "14": "北海道 石狩", "15": "北海道 空知",
    "16": "北海道 後志", "17": "北海道 網走・北見・紋別", "18": "北海道 根室", "19": "北海道 釧路", "20": "北海道 十勝",
    "21": "北海道 胆振", "22": "北海道 日高", "23": "北海道 渡島", "24": "北海道 檜山",
    "31": "青森県", "32": "秋田県", "33": "岩手県", "34": "宮城県", "35": "山形県", "36": "福島県",
    "40": "茨城県", "41": "栃木県", "42": "群馬県", "43": "埼玉県", "44": "東京都", "45": "千葉県", "46": "神奈川県",
    "48": "長野県", "49": "山梨県", "50": "静岡県", "51": "愛知県", "52": "岐阜県", "53": "三重県", "54": "新潟県",
    "55": "富山県", "56": "石川県", "57": "福井県", "60": "滋賀県", "61": "京都府", "62": "大阪府", "63": "兵庫県",
    "64": "奈良県", "65": "和歌山県", "66": "岡山県", "67": "広島県", "68": "島根県", "69": "鳥取県",
    "71": "徳島県", "72": "香川県", "73": "愛媛県", "74": "高知県", "81": "山口県", "82": "福岡県", "83": "大分県",
    "84": "長崎県", "85": "佐賀県", "86": "熊本県", "87": "宮崎県", "88": "鹿児島県",
    "91": "沖縄県", "92": "沖縄県 大東島", "93": "沖縄県 宮古", "94": "沖縄県 八重山",
}
_TABLE = None


def _table_paths():
    # プラグインのフォルダは更新のたびに入れ替わるので、そこには書かない
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    dirs = [os.path.join(base, "1km-tenki"), os.path.join(tempfile.gettempdir(), "1km-tenki")]
    return [os.path.join(d, "amedastable.json") for d in dirs]


def load_table():
    """観測所表。手元の写し（30日以内）があればそれを使い、無ければ取得してキャッシュフォルダに置く"""
    global _TABLE
    if _TABLE is not None: return _TABLE
    stale = None
    for p in _table_paths():
        try:
            with open(p, encoding="utf-8") as f: t = json.load(f)
            if not isinstance(t, dict) or not t: continue
            if time.time() - os.path.getmtime(p) < TABLE_MAX_AGE:
                _TABLE = t; return t
            stale = stale or t
        except Exception:
            continue
    try:
        t = _get(TABLE_URL, what="観測所の一覧（気象庁）")
    except FetchError:
        if stale is not None:      # 取り直せない時は古い写しで続ける
            _TABLE = stale; return stale
        raise
    for p in _table_paths():
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f: json.dump(t, f, ensure_ascii=False)
            break
        except Exception:
            continue
    _TABLE = t
    return t


def _st_latlon(v):
    return v["lat"][0] + v["lat"][1] / 60, v["lon"][0] + v["lon"][1] / 60


def _st_label(code, v=None):
    v = v or load_table().get(code) or {}
    return f"{v.get('kjName', code)}（{AMEDAS_PREF.get(code[:2], '')}・{code}）".replace("（・", "（")


def _has(v, idx):
    e = str(v.get("elems", "")); return len(e) > idx and e[idx] == "1"


def find_stations(place):
    """観測所名で探す → (完全一致, 部分一致)。カナ名の「：」以降（空港名などの注釈）は完全一致の照合から外す"""
    exact = []; partial = []
    for code, v in load_table().items():
        kj = v.get("kjName") or ""; kn = v.get("knName") or ""
        if place == kj or place == kn.split("：")[0]: exact.append(code)
        elif place in kj or place in kn: partial.append(code)
    return exact, partial


def _dist_km(lat1, lon1, lat2, lon2):
    return math.hypot((lat1 - lat2) * 111, (lon1 - lon2) * 111 * math.cos(math.radians(lat1)))


def nearest_station(lat, lon, need=(1,)):
    """need の要素（1=雨量、0=気温、5=湿度）を全部観測している最寄りの観測所 → (距離km, code)"""
    best = None
    for code, v in load_table().items():
        if not all(_has(v, i) for i in need): continue
        la, lo = _st_latlon(v)
        d = _dist_km(lat, lon, la, lo)
        if best is None or d < best[0]: best = (d, code)
    return best


# ============ 入力（郵便番号・緯度経度・住所・観測所名）を場所に決める ============
PREFS = ("北海道 青森県 岩手県 宮城県 秋田県 山形県 福島県 茨城県 栃木県 群馬県 埼玉県 千葉県 東京都 神奈川県 "
         "新潟県 富山県 石川県 福井県 山梨県 長野県 岐阜県 静岡県 愛知県 三重県 滋賀県 京都府 大阪府 兵庫県 "
         "奈良県 和歌山県 鳥取県 島根県 岡山県 広島県 山口県 徳島県 香川県 愛媛県 高知県 福岡県 佐賀県 長崎県 "
         "熊本県 大分県 宮崎県 鹿児島県 沖縄県").split()
_NUM = r"[+-]?\d+(?:\.\d+)?"


def is_zip(s):
    return bool(re.fullmatch(r"〒?\s*\d{3}-?\d{4}", (s or "").strip()))


def parse_latlon(s):
    """'緯度,経度'（区切りはカンマか空白）→ (lat, lon)。その形でなければ None"""
    m = re.fullmatch(rf"\s*({_NUM})\s*[,、\s]\s*({_NUM})\s*", s or "")
    return (float(m.group(1)), float(m.group(2))) if m else None


def check_japan(lat, lon):
    """日本国内の座標か。順序違いは入れ替えを案内し、範囲外は断る"""
    ok = lambda la, lo: JP_LAT[0] <= la <= JP_LAT[1] and JP_LON[0] <= lo <= JP_LON[1]
    if ok(lat, lon): return
    if ok(lon, lat):
        raise Stop(f"座標は「緯度,経度」の順で指定してください。入れ替えると {lon},{lat} です。")
    raise Stop(f"この座標（{lat},{lon}）は日本国内ではないため調べられません。"
               f"対応しているのは北緯{JP_LAT[0]:.0f}〜{JP_LAT[1]:.0f}度・東経{JP_LON[0]:.0f}〜{JP_LON[1]:.0f}度です。")


def _split_pref(s):
    for p in PREFS:
        if s.startswith(p): return p, s[len(p):]
    return "", s


def geocode_address(q):
    """住所・市区町村名を国土地理院の住所検索で座標にする。
    戻り: ("one", (title, lat, lon)) / ("many", [(title, lat, lon), ...]) / ("none", None)
    検索はあいまい一致で別の町も返すので、先頭を無条件には採らない"""
    g = _get(GSIGEO.format(q=urllib.parse.quote(q)), what="住所の検索（国土地理院）")
    items = []; seen = set()
    for x in g or []:
        try:
            lon, lat = x["geometry"]["coordinates"][:2]; title = x["properties"]["title"]
        except Exception:
            continue
        k = (round(lat, 3), round(lon, 3))
        if k in seen or not _split_pref(title)[0]: continue    # 都道府県の付かない候補（どこの町か分からない）は使わない
        seen.add(k); items.append((title, float(lat), float(lon)))
    if not items: return "none", None
    qpref, qn = _split_pref(q.strip())
    if qpref: items = [it for it in items if it[0].startswith(qpref)] or items
    # 1) 市区町村そのものに一致（「渋谷」→ 東京都渋谷区、「府中町」→ 広島県安芸郡府中町）
    want = {qn + s for s in ("", "市", "区", "町", "村")}
    muni = []
    for it in items:
        rem = _split_pref(it[0])[1]
        ward = re.fullmatch(r".+市(.+区)", rem)       # 政令指定都市の区（「中央区」は各地にある）
        if rem in want or re.sub(r"^.+?郡", "", rem) in want or (ward and ward.group(1) in want): muni.append(it)
    if len(muni) == 1: return "one", muni[0]
    if len(muni) > 1: return "many", muni[:10]
    # 2) 都道府県から書いてある住所は、その都道府県の中の第1候補を採る
    if qpref and items[0][0].startswith(qpref): return "one", items[0]
    # 3) 入力の文字列をそのまま含む候補
    hit = [it for it in items if qn in it[0]]
    if len(hit) == 1: return "one", hit[0]
    if len(hit) > 1: return "many", hit[:10]
    # 4) 文字列としては一致しない（番地の書き方の違いなど）。候補の市区町村名が入力に入っているものだけ残す
    #    （あいまい検索は無関係な町も返す。例: 国外の都市名 → 字の似た国内の町）
    def muni_of(title):
        pref, rem = _split_pref(title); m = re.match(r".+?[市区町村]", rem)
        return (pref, m.group(0)) if m else None
    near = [it for it in items if muni_of(it[0]) and muni_of(it[0])[1] in qn]
    if not near: return "none", None
    if len({muni_of(it[0]) for it in near}) == 1: return "one", near[0]
    return "many", near[:10]


def resolve_place(a):
    """引数から場所を1つに決める → dict(code, lat, lon, label, dist)。決められなければ Stop"""
    t = load_table()

    def by_station(code, how):
        la, lo = _st_latlon(t[code])
        return dict(code=code, lat=la, lon=lo, dist=0.0, point=False, label=f"{_st_label(code)} {how}")

    def by_point(lat, lon, label):
        best = nearest_station(lat, lon)
        if best is None or best[0] > 100:
            raise Stop(f"{label}（{lat:.4f},{lon:.4f}）の近くに雨量の観測所がありません"
                       f"（最寄りでも約{best[0]:.0f}km）。海の上か、日本国外の可能性があります。")
        return dict(code=best[1], lat=lat, lon=lon, dist=best[0], point=True, label=f"{label}（{lat:.4f},{lon:.4f}）")

    def candidates(codes):
        return "\n".join(f"  --code {c}  {_st_label(c)}" for c in codes[:20])

    if a.code:
        code = str(a.code)
        if code not in t:
            raise Stop(f"観測所コード {code} は気象庁の観測所の一覧にありません。地名・住所・郵便番号で指定し直してください。")
        return by_station(code, "観測所コードで指定")
    q = (a.place or "").strip()
    if not q:
        raise Stop("場所を指定してください（地名・住所・郵便番号・緯度,経度 のどれか）。")
    if is_zip(q):
        z = re.sub(r"\D", "", q)
        r = _get(ZIPAPI.format(z=z), what="郵便番号から住所への変換（zipcloud）")
        if not r.get("results"):
            raise Stop(f"郵便番号 {z[:3]}-{z[3:]} が見つかりません。番号を確かめるか、住所で指定してください。")
        x = r["results"][0]; addr = x["address1"] + x["address2"] + x["address3"]
        kind, hit = geocode_address(addr)
        if kind == "none":       # 町名まででは引けない時は市区町村で引く
            kind, hit = geocode_address(x["address1"] + x["address2"])
        if kind == "none":
            raise Stop(f"〒{z[:3]}-{z[3:]}（{addr}）の位置を引けませんでした。住所か緯度,経度で指定してください。")
        if kind == "many": hit = hit[0]     # 郵便番号で都道府県・市区町村は決まっている
        return by_point(hit[1], hit[2], f"〒{z[:3]}-{z[3:]} {addr}")
    ll = parse_latlon(q)
    if ll:
        check_japan(*ll)
        return by_point(ll[0], ll[1], "緯度経度")
    exact, partial = find_stations(q)
    if len(exact) == 1: return by_station(exact[0], "観測所名で一致")
    if len(exact) > 1:
        raise Stop(f"「{q}」という観測所が{len(exact)}か所あります。どれかを選んでください:\n{candidates(exact)}")
    kind, hit = geocode_address(q)
    if kind == "one": return by_point(hit[1], hit[2], hit[0])
    if kind == "many":
        msg = f"「{q}」に当たる場所が複数あります。都道府県から書くか、郵便番号で指定してください:\n"
        msg += "\n".join(f"  {title}" for title, _, _ in hit)
        if partial: msg += f"\n名前に「{q}」を含む観測所:\n{candidates(partial)}"
        raise Stop(msg)
    if len(partial) == 1: return by_station(partial[0], "観測所名の一部で一致")
    if partial:
        raise Stop(f"「{q}」を名前に含む観測所が{len(partial)}か所あります。どれかを選んでください:\n{candidates(partial)}")
    raise Stop(f"「{q}」という場所が見つかりません。都道府県から書いた住所か、郵便番号で指定してください（日本国内のみ対応）。")


# ============ 雨量（アメダス速報値） ============
def val(x):
    return None if (not isinstance(x, list) or not x or x[0] is None) else x[0]


def latest_time():
    s = _get(DATA + "/latest_time.txt", asjson=False, what="アメダスの最新時刻（気象庁）")
    try: return datetime.datetime.fromisoformat(s).replace(tzinfo=None)
    except ValueError: raise FetchError("アメダスの最新時刻（気象庁）", "応答の中身を読めませんでした")


def _block(code, day, hh):
    """3時間ぶんの観測値。戻り: (dict or None, 状態 'ok'/'none'/'fail')"""
    try: return _get(f"{DATA}/point/{code}/{day:%Y%m%d}_{hh:02d}.json", what="アメダスの観測値（気象庁）"), "ok"
    except FetchError as e: return None, ("none" if e.notfound else "fail")


def collect_10m(code, start, now):
    """10分雨量を集める → (値の辞書, 取得に失敗した本数)。まだ来ていない時間帯は取りに行かない"""
    jobs = []; d = start
    while d <= now:
        for hh in range(0, 24, 3):
            if d.replace(hour=hh) <= now: jobs.append((d, hh))
        d += datetime.timedelta(days=1)
    with ThreadPoolExecutor(max_workers=6) as ex:
        res = list(ex.map(lambda j: _block(code, j[0], j[1]), jobs))
    data = {}; fail = 0
    for j, st in res:
        if st == "fail": fail += 1
        for ts, rec in (j or {}).items():
            p = val(rec.get("precipitation10m"))
            if p is not None: data[ts] = p
    return data, fail


def rain_report(code, now, days):
    """雨量の表を出す → 終了コード（0=全部取れた / 1=取れなかったものがある）"""
    t = load_table(); name = (t.get(code) or {}).get("kjName", code); rc = 0
    note = ""
    if days > MAX_DAYS:
        note = f"（速報値は約{MAX_DAYS}日ぶんしか残っていないため、{MAX_DAYS}日に切り詰めました）"; days = MAX_DAYS
    days = max(1, days)
    start = (now - datetime.timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    data, fail = collect_10m(code, start, now)       # 最新値のぶんもここでまとめて取る
    print(f"【{name}観測所の雨】速報値・{now:%m/%d %H:%M} 現在")
    j, st = _block(code, now, (now.hour // 3) * 3)
    if st == "ok" and j:
        last = sorted(j.keys())[-1]; r = j[last]
        g = lambda k: "-" if val(r.get(k)) is None else f"{val(r.get(k))}mm"
        print(f"  いま（{last[8:10]}:{last[10:12]}）: 10分 {g('precipitation10m')} / 1時間 {g('precipitation1h')} / 24時間 {g('precipitation24h')}")
    else:
        print("  いまの値: 取得できませんでした"); rc = 1
    daily = {}; cnt = {}
    for ts, mm in data.items():
        dd = ts[:8]; daily[dd] = daily.get(dd, 0.0) + mm; cnt[dd] = cnt.get(dd, 0) + 1
    print(f"  日ごとの雨量（直近{days}日）{note}:")
    d = start
    while d <= now:
        dd = f"{d:%Y%m%d}"; head = f"    {d:%m/%d}({WD[d.weekday()]})"
        if dd not in daily: print(f"{head}  データなし" + ("（取得失敗）" if fail else "（保存期間の外か欠測）"))
        else:
            full = 144 if d.date() < now.date() else now.hour * 6 + now.minute // 10 + 1    # その日にあるはずの10分値の数
            if cnt[dd] >= full - 4: few = "" if full == 144 else f"  （{now:%H:%M} までの分）"
            else: few = f"  ※{cnt[dd]}コマのみ（{full}コマ中。欠測があり、実際より少ない可能性）"
            print(f"{head} {daily[dd]:6.1f} mm{few}")
        d += datetime.timedelta(days=1)
    if fail:
        print(f"  ※観測値の取得に{fail}回失敗しました。抜けがあるため合計は出しません（0mm という意味ではありません）。"
              "少し待ってもう一度試してください。")
        return 1
    if not daily:
        print("  ※この期間の雨量データがありません（雨量を観測していない観測所か、保存期間の外）。")
        return 1
    print(f"  合計（参考）: {sum(daily.values()):.1f} mm")
    return rc


# ============ 警報・注意報と気象台の見通し ============
# コード → (要素, レベル, 名称)。気象庁の警報ページで使われている対応
WARN_CODES = {
 "33": ("大雨", 5, "レベル5大雨特別警報"), "43": ("大雨", 4, "レベル4大雨危険警報"), "03": ("大雨", 3, "レベル3大雨警報"), "10": ("大雨", 2, "レベル2大雨注意報"),
 "39": ("土砂災害", 5, "レベル5土砂災害特別警報"), "49": ("土砂災害", 4, "レベル4土砂災害危険警報"), "09": ("土砂災害", 3, "レベル3土砂災害警報"), "29": ("土砂災害", 2, "レベル2土砂災害注意報"),
 "38": ("高潮", 5, "レベル5高潮特別警報"), "48": ("高潮", 4, "レベル4高潮危険警報"), "08": ("高潮", 3, "レベル3高潮警報"), "19": ("高潮", 2, "レベル2高潮注意報"),
 "35": ("暴風", 5, "暴風特別警報"), "05": ("暴風", 3, "暴風警報"), "15": ("暴風", 2, "強風注意報"),
 "32": ("暴風雪", 5, "暴風雪特別警報"), "02": ("暴風雪", 3, "暴風雪警報"), "13": ("暴風雪", 2, "風雪注意報"),
 "36": ("大雪", 5, "大雪特別警報"), "06": ("大雪", 3, "大雪警報"), "12": ("大雪", 2, "大雪注意報"),
 "37": ("波浪", 5, "波浪特別警報"), "07": ("波浪", 3, "波浪警報"), "16": ("波浪", 2, "波浪注意報"),
 "14": ("雷", 2, "雷注意報"), "17": ("融雪", 2, "融雪注意報"), "20": ("濃霧", 2, "濃霧注意報"), "21": ("乾燥", 2, "乾燥注意報"),
 "22": ("なだれ", 2, "なだれ注意報"), "23": ("低温", 2, "低温注意報"), "24": ("霜", 2, "霜注意報"), "25": ("着氷", 2, "着氷注意報"), "26": ("着雪", 2, "着雪注意報"),
}
# 見通し文（概況）を単独では出していない気象台 → その文を受け持つ気象台
OVERVIEW_ALT = {"014030": "014100", "460040": "460100"}


def area_for_point(lat, lon):
    """座標 → 市区町村 → 警報の区域と受け持ちの気象台（気象庁の area.json の親子関係でたどる）。
    戻り: dict(office, office_name, codes={区域コード: 名前}) / 市区町村を決められなければ None"""
    rg = _get(GSIREV.format(lon=lon, lat=lat), what="座標から市区町村への変換（国土地理院）")
    muni = str((rg.get("results") or {}).get("muniCd") or "")
    if not muni: return None
    muni = muni.zfill(5)
    A = _get(AREA_URL, what="地域の一覧（気象庁）")
    c20 = A["class20s"]
    codes = [k for k in c20 if k.startswith(muni)]
    if not codes and muni[2] == "1":
        # 政令指定都市の区 → 市。区のコードは市のコード（末尾0）のすぐ後ろに並ぶので、
        # 同じ県の「区のコード以下で最大の、末尾0の市コード」を採る（県内に政令市が複数あっても取り違えない）
        cities = {k[:5] for k in c20 if k[:2] == muni[:2] and k[2] == "1" and k[4] == "0" and k[:5] <= muni}
        if cities: codes = [k for k in c20 if k.startswith(max(cities))]
    if not codes: return None
    try:
        c15 = A["class15s"][c20[codes[0]]["parent"]]
        office = A["class10s"][c15["parent"]]["parent"]
    except KeyError:
        return None
    return dict(office=office, office_name=A["offices"].get(office, {}).get("name", ""),
                codes={k: c20[k]["name"] for k in codes})


def get_warnings(office, codes):
    """発表中の警報・注意報 → (発表時刻 or None, 名称リスト)。区域が電文に無ければ (None, None)"""
    data = _get(WARN_URL.format(office=office), what="警報・注意報（気象庁）")
    rdt = None; cur = {}; seen = False
    for r in data:
        for it in (r.get("warning") or {}).get("class20Items", []):
            if it.get("areaCode") not in codes: continue
            seen = True
            rd = r.get("reportDatetime")
            if rd and (rdt is None or rd > rdt): rdt = rd
            for k in it.get("kinds", []):
                c = k.get("code")
                if not c or k.get("status") == "解除": continue
                el, lv, nm = WARN_CODES.get(c, (f"?{c}", 1, f"種別不明の情報(コード{c})"))
                if el not in cur or lv > cur[el][0]: cur[el] = (lv, nm)
    if not seen: return None, None
    return rdt, [v[1] for v in sorted(cur.values(), key=lambda v: -v[0])]


def _hm(iso):
    try: return datetime.datetime.fromisoformat(iso).strftime("%m/%d %H:%M")
    except Exception: return iso or "?"


def outlook_report(lat, lon):
    """警報・注意報と気象台の見通し文 → 終了コード"""
    try:
        ar = area_for_point(lat, lon)
    except FetchError as e:
        print(f"【警報・注意報】調べられませんでした: {e.what}に失敗（{e.reason}）。"
              "どの市区町村か決められないため、警報と見通しは出していません。")
        return 1
    if ar is None:
        print("【警報・注意報】この位置の市区町村を決められませんでした（海の上など）。警報と見通しは出していません。")
        return 1
    rc = 0
    where = f"{ar['office_name']} {'／'.join(ar['codes'].values())}"
    try:
        rdt, kinds = get_warnings(ar["office"], ar["codes"])
        if kinds is None:
            print(f"【警報・注意報】{where}: 照合できませんでした（気象庁の発表データにこの市区町村が見当たりません）。"
                  "「発表なし」とは限りません。"); rc = 1
        else:
            print(f"【警報・注意報】{where}（{_hm(rdt)} 発表）")
            print("  " + ("・".join(kinds) if kinds else "発表なし"))
    except FetchError as e:
        print(f"【警報・注意報】{where}: 取得に失敗しました（{e.reason}）。発表の有無は分かりません。"); rc = 1
    try:
        try:
            d = _get(f"{OVERVIEW}/{ar['office']}.json", what="気象台の見通し文（気象庁）")
        except FetchError as e:
            alt = OVERVIEW_ALT.get(ar["office"])
            if not (e.notfound and alt): raise
            d = _get(f"{OVERVIEW}/{alt}.json", what="気象台の見通し文（気象庁）")
        text = (d.get("text") or "").strip()
        if len(text) > 1200: text = text[:1200] + "…（長いので以下略）"
        print(f"【気象台の見通し】{d.get('publishingOffice') or ''} {_hm(d.get('reportDatetime'))} 発表")
        print(text)
    except FetchError as e:
        print(f"【気象台の見通し】取得に失敗しました（{e.reason}）。"); rc = 1
    print("※警報がいつ解除されるかは、このツールでは分かりません。")
    return rc


# ============ --site: 指定地点の真上の1kmメッシュ（地図タイルの色を読む） ============
TILEZ = 10
# 雨の強さ（高解像度降水ナウキャスト hrpns）の色 → 1時間あたりの強さ
PRECIP = [((242, 242, 255), "ごく弱い雨（1mm/h未満）"), ((160, 210, 255), "弱い雨（1〜5mm/h）"), ((33, 140, 255), "雨（5〜10mm/h）"),
          ((0, 65, 255), "やや強い雨（10〜20mm/h）"), ((250, 245, 0), "強い雨（20〜30mm/h）"), ((255, 153, 0), "激しい雨（30〜50mm/h）"),
          ((255, 40, 0), "非常に激しい雨（50〜80mm/h）"), ((180, 0, 104), "猛烈な雨（80mm/h以上）")]
# キキクル（危険度分布）の色 → 警戒レベル相当
KIKI = [((242, 231, 0), "レベル2相当（注意・黄）"), ((255, 40, 0), "レベル3相当（警戒・赤）"),
        ((170, 0, 255), "レベル4相当（危険・紫）"), ((12, 0, 12), "レベル5相当（災害切迫・黒）"), ((12, 0, 64), "レベル5相当（災害切迫・黒）")]


def _tilexy(lat, lon, z):
    n = 2 ** z
    xt = (lon + 180) / 360 * n
    yt = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    tx, ty = int(xt), int(yt)
    return tx, ty, int((xt - tx) * 256), int((yt - ty) * 256)


def _nearest_color(rgb, table, thr=40):
    best = None; bd = 1e9
    for c, lab in table:
        d = sum((a - b) ** 2 for a, b in zip(rgb, c)) ** 0.5
        if d < bd: bd = d; best = lab
    return best if bd <= thr else None


def png_pixels(raw, points):
    """PNG を標準ライブラリ（zlib）だけで読み、points=[(x,y),...] の画素を (r,g,b,a) で返す。
    パレット・グレー・RGB・RGBA、ビット深度 1〜16 に対応。インターレースは非対応（ValueError）"""
    if raw[:8] != b"\x89PNG\r\n\x1a\n": raise ValueError("PNG ではありません")
    pos = 8; ihdr = None; plte = b""; trns = None; idat = []
    while pos + 8 <= len(raw):
        ln, typ = struct.unpack(">I4s", raw[pos:pos + 8]); body = raw[pos + 8:pos + 8 + ln]; pos += 12 + ln
        if typ == b"IHDR": ihdr = struct.unpack(">IIBBBBB", body)
        elif typ == b"PLTE": plte = body
        elif typ == b"tRNS": trns = body
        elif typ == b"IDAT": idat.append(body)
        elif typ == b"IEND": break
    if not ihdr: raise ValueError("IHDR がありません")
    w, h, bd, ct, _, _, il = ihdr
    if il: raise ValueError("インターレース PNG には対応していません")
    ch = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ct)
    if ch is None: raise ValueError(f"未知のカラータイプ {ct}")
    bits = ch * bd; bpp = max(1, bits // 8); stride = (w * bits + 7) // 8
    data = zlib.decompress(b"".join(idat))
    pts = [(min(max(x, 0), w - 1), min(max(y, 0), h - 1)) for x, y in points]
    rows = {}; prev = bytearray(stride); need = {y for _, y in pts}
    for y in range(max(need) + 1):
        o = y * (stride + 1); f = data[o]; cur = bytearray(data[o + 1:o + 1 + stride])
        if len(cur) < stride: raise ValueError("画像データが途中で切れています")
        if f == 1:
            for i in range(bpp, stride): cur[i] = (cur[i] + cur[i - bpp]) & 255
        elif f == 2:
            for i in range(stride): cur[i] = (cur[i] + prev[i]) & 255
        elif f == 3:
            for i in range(stride): cur[i] = (cur[i] + (((cur[i - bpp] if i >= bpp else 0) + prev[i]) >> 1)) & 255
        elif f == 4:
            for i in range(stride):
                a = cur[i - bpp] if i >= bpp else 0; b = prev[i]; c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c; pa = abs(p - a); pb = abs(p - b); pc = abs(p - c)
                cur[i] = (cur[i] + (a if (pa <= pb and pa <= pc) else (b if pb <= pc else c))) & 255
        elif f != 0: raise ValueError(f"未知のフィルタ {f}")
        if y in need: rows[y] = cur
        prev = cur

    def sample(row, x, k):          # x 番目の画素の k 番目の成分（生の値）
        if bd == 8: return row[x * ch + k]
        if bd == 16: return (row[(x * ch + k) * 2] << 8) | row[(x * ch + k) * 2 + 1]
        bit = x * bd; return (row[bit >> 3] >> (8 - bd - (bit & 7))) & ((1 << bd) - 1)

    to8 = lambda v: v if bd == 8 else (v >> 8 if bd == 16 else v * 255 // ((1 << bd) - 1))
    out = []
    for x, y in pts:
        row = rows[y]
        if ct == 3:
            i = sample(row, x, 0); rgb = tuple(plte[i * 3:i * 3 + 3])
            if len(rgb) < 3: raise ValueError("パレットの範囲外")
            out.append(rgb + ((trns[i] if trns is not None and i < len(trns) else 255),))
        elif ct == 0:
            v = sample(row, x, 0); key = struct.unpack(">H", trns[:2])[0] if trns and len(trns) >= 2 else None
            out.append((to8(v),) * 3 + ((0 if v == key else 255),))
        elif ct == 2:
            v = tuple(sample(row, x, k) for k in range(3))
            key = struct.unpack(">HHH", trns[:6]) if trns and len(trns) >= 6 else None
            out.append(tuple(to8(c) for c in v) + ((0 if v == key else 255),))
        elif ct == 4:
            out.append((to8(sample(row, x, 0)),) * 3 + (to8(sample(row, x, 1)),))
        else:
            out.append(tuple(to8(sample(row, x, k)) for k in range(4)))
    return out


def _sample_color(lat, lon, url):
    """タイルの、その座標の周り3x3画素でいちばん多い不透明色 → ('color', rgb) / ('none', None) / ('fail', 理由)"""
    tx, ty, px, py = _tilexy(lat, lon, TILEZ)
    try:
        raw = _get(url.format(z=TILEZ, x=tx, y=ty), binary=True, what="地図タイル（気象庁）")
        pix = png_pixels(raw, [(px + dx, py + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)])
    except FetchError as e:
        return "fail", e.reason
    except Exception as e:
        return "fail", f"画像を読めませんでした: {e}"
    cnt = {}
    for p in pix:
        if p[3] > 0: cnt[p[:3]] = cnt.get(p[:3], 0) + 1
    if not cnt: return "none", None
    return "color", max(cnt, key=cnt.get)


def _jst(ymdhms):
    dt = datetime.datetime.strptime(ymdhms, "%Y%m%d%H%M%S") + datetime.timedelta(hours=9)
    return dt.strftime("%m/%d %H:%M")


def site_report(lat, lon):
    """指定地点の真上の雨の強さとキキクル → 終了コード"""
    try:
        nowc = _get(TILE + "/nowc/targetTimes_N1.json", what="雨雲の時刻の一覧（気象庁）")[0]
        risk = _get(TILE + "/risk/targetTimes.json", what="キキクルの時刻の一覧（気象庁）")[0]
        nb, nv = nowc["basetime"], nowc["validtime"]
        rb, rm, rv = risk["basetime"], risk.get("member", "immed0"), risk["validtime"]
    except FetchError as e:
        print(f"【この地点の真上（1kmメッシュ）】取得に失敗しました: {e.what}（{e.reason}）"); return 1
    except (KeyError, IndexError, TypeError):
        print("【この地点の真上（1kmメッシュ）】取得に失敗しました: 時刻の一覧の形が想定と違います"); return 1
    rc = 0

    def read(url, table, empty):
        nonlocal rc
        st, c = _sample_color(lat, lon, url)
        if st == "none": return empty
        if st == "fail": rc = 1; return f"取得できませんでした（{c}）"
        lab = _nearest_color(c, table)
        if lab: return lab
        rc = 1; return f"判読できませんでした（色 {c[0]},{c[1]},{c[2]}。凡例が変わった可能性）"

    print(f"【この地点の真上（1kmメッシュ）】{lat:.4f},{lon:.4f}")
    rain = read(f"{TILE}/nowc/{nb}/none/{nv}/surf/hrpns/{{z}}/{{x}}/{{y}}.png", PRECIP, "降っていない")
    print(f"  いまの雨の強さ（{_jst(nv)}）: {rain}")
    print(f"  災害の危険度・キキクル（{_jst(rv)}）:")
    for elem, jp in (("rain_mesh", "浸水"), ("flood_mesh", "洪水"), ("land", "土砂災害")):
        lv = read(f"{TILE}/risk/{rb}/{rm}/{rv}/surf/{elem}/{{z}}/{{x}}/{{y}}.png", KIKI, "色なし（レベル1以下）")
        print(f"    {jp}: {lv}")
    print("※地図の色から読んだ階級で、正確な数値ではありません。")
    return rc


# ============ --wbgt: 推定の暑さ指数（屋外） ============
# 式: WBGT = 0.7×Tw + 0.2×Tg + 0.1×Ta。Tw は気温と湿度から Stull(2011) の近似式、Tg は気温で代用（=日かげ相当）。
# 環境省の実況値（4〜10月）がある時は、その差を日射の補正として足す。
def _stull_tw(t, h):
    return (t * math.atan(0.151977 * math.sqrt(h + 8.313659))
            + math.atan(t + h) - math.atan(h - 1.676331)
            + 0.00391838 * h ** 1.5 * math.atan(0.023101 * h) - 4.686035)


def _wbgt_base(t, h):
    if t is None or h is None: return None
    return 0.7 * _stull_tw(t, h) + 0.3 * t


def _wbgt_rank(v):
    if v is None: return ""
    for lim, lab in ((31, "危険"), (28, "厳重警戒"), (25, "警戒"), (21, "注意")):
        if v >= lim: return lab
    return "ほぼ安全"


def _env_official(code, months):
    """環境省の暑さ指数の実況値 {(年/月/日, 時:00): 値}。提供期間の外（11〜3月）は空"""
    off = {}
    for ym in months:
        try: raw = _get(ENVCSV.format(code=code, ym=ym), binary=True, what="暑さ指数の実況値（環境省）", retries=0)
        except FetchError: continue
        for line in raw.decode("utf-8-sig", errors="replace").splitlines()[1:]:
            p = [x.strip() for x in line.split(",")]
            if len(p) >= 3 and p[2]:
                try: off[(p[0], p[1])] = float(p[2])
                except ValueError: pass
    return off


def parse_times(times):
    out = []
    for s in (times or "").replace(" ", "").split(","):
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
        if not m or int(m.group(1)) > 23 or int(m.group(2)) % 10 or int(m.group(2)) > 50:
            raise Stop(f"--times の時刻「{s}」を読めません。0:00〜23:50 の10分きざみで、カンマ区切りにしてください（例: 8:30,13:00）。")
        out.append((int(m.group(1)), int(m.group(2))))
    return out


def wbgt_report(code, days, times, now):
    """推定の暑さ指数の表 → 終了コード"""
    t = load_table(); v0 = t.get(code) or {}; name = v0.get("kjName", code)
    days = max(1, min(days, MAX_DAYS))
    src = code
    if not (_has(v0, 0) and _has(v0, 5)):       # 気温・湿度を測っていない観測所は最寄りで代える
        la, lo = _st_latlon(v0); best = nearest_station(la, lo, need=(0, 5))
        if not best: print("気温と湿度を観測している観測所が近くに見つかりません。"); return 1
        src = best[1]
        print(f"※{name}観測所は気温・湿度を測っていないため、最寄りの {t[src]['kjName']}観測所（約{best[0]:.0f}km）の値で計算しています。")
    sname = t[src]["kjName"]
    today = now.date(); start = today - datetime.timedelta(days=days - 1)
    months = sorted({f"{(start + datetime.timedelta(days=i)):%Y%m}" for i in range(days)})
    off = _env_official(src, months)
    print(f"【暑さ指数(WBGT)の推定】{sname}観測所の気温と湿度から計算・{start:%m/%d}〜{today:%m/%d}")
    print(f"{'日付':<9}   " + "  ".join(f"{h:>2}:{m:02d}" for h, m in times) + "   区分（最後の時刻）")
    fail = 0; corrected = 0; shown = 0
    day = start
    while day <= today:
        cells = []
        for h, m in times:
            est = None
            if datetime.datetime(day.year, day.month, day.day, h, m) <= now:
                j, st = _block(src, day, (h // 3) * 3)
                if st == "fail": fail += 1
                r = (j or {}).get(f"{day:%Y%m%d}{h:02d}{m:02d}00", {})
                est = _wbgt_base(val(r.get("temp")), val(r.get("humidity")))
                if est is not None:
                    shown += 1
                    keys = [f"{h}:00"] if m == 0 else [f"{h}:00", f"{h + 1}:00"]
                    ov = [off.get((f"{day.year}/{day.month}/{day.day}", k)) for k in keys]
                    ov = [x for x in ov if x is not None]
                    if ov:      # 日射の補正: 環境省の実況値（前後の正時の平均）− 同じ式の値。負なら足さない
                        corrected += 1; est += max(0.0, sum(ov) / len(ov) - est)
            cells.append(est)
        s = "  ".join(f"{v:5.1f}" if v is not None else "   --" for v in cells)
        lastv = next((v for v in reversed(cells) if v is not None), None)
        print(f"{day:%m/%d}({WD[day.weekday()]})  {s}   {_wbgt_rank(lastv)}")
        day += datetime.timedelta(days=1)
    print("区分: 〜21 ほぼ安全 / 21〜25 注意 / 25〜28 警戒 / 28〜31 厳重警戒 / 31〜 危険")
    if shown and corrected == shown:
        print("※推定値です（環境省の実況値で日射ぶんを補正済み）。観測所の値からの計算なので、その場所そのものの値ではありません。")
    else:
        print("※推定値です。日射ぶんの補正なし＝日かげ相当の値で、晴れた日なたではこれより数度高くなります"
              "（環境省の実況値がある4〜10月だけ補正できます）。観測所の値からの計算なので、その場所そのものの値ではありません。")
    if fail:
        print(f"※観測値の取得に{fail}回失敗しました。「--」の中に取得失敗ぶんが含まれます。少し待ってもう一度試してください。")
        return 1
    if not shown:
        print("※この期間の気温・湿度のデータがありませんでした。"); return 1
    return 0


# ============ 入口 ============
def _run(argv=None):
    ap = argparse.ArgumentParser(
        description="1kmてんき: 日本国内の場所ひとつで、いまの雨・雨量・警報・暑さ指数を調べる（気象庁などの公開データを使う非公式ツール）")
    ap.add_argument("place", nargs="?", help="地名・住所・郵便番号・'緯度,経度' のどれか")
    ap.add_argument("--code", help="アメダス観測所コード（候補一覧から選ぶ時）")
    ap.add_argument("--days", type=int, default=4, help=f"雨量・暑さ指数を何日ぶん出すか（既定4・最大{MAX_DAYS}）")
    ap.add_argument("--list", action="store_true", help="その名前を含む観測所の一覧を出す")
    ap.add_argument("--outlook", action="store_true", help="発表中の警報・注意報と、気象台の見通し文も出す")
    ap.add_argument("--site", nargs="?", const="", default=None, metavar="緯度,経度",
                    help="その地点の真上1kmメッシュの雨の強さとキキクルも出す。値を省くと place の位置（例: --site 35.6812,139.7671）")
    ap.add_argument("--wbgt", action="store_true", help="推定の暑さ指数(WBGT)を出す")
    ap.add_argument("--times", default="8:30,13:00", help="--wbgt で見る時刻。10分きざみ・カンマ区切り（既定 8:30,13:00）")
    ap.add_argument("--pref", help=argparse.SUPPRESS)   # 1.3 までの引数。府県は場所から自動で決めるので使わない（受け取るだけ）
    a = ap.parse_args(argv)

    site_ll = None
    if a.site:
        site_ll = parse_latlon(a.site)
        if not site_ll:
            raise Stop(f"--site の値「{a.site}」を読めません。「緯度,経度」の形で指定してください（例: --site 35.6812,139.7671）。")
        check_japan(*site_ll)
        if not a.place and not a.code: a.place = f"{site_ll[0]},{site_ll[1]}"   # 座標だけでも動く
    times = parse_times(a.times) if a.wbgt else None

    if a.list:
        if not a.place: raise Stop("--list には地名を付けてください（例: 府中 --list）。")
        exact, partial = find_stations(a.place)
        if not exact + partial:
            raise Stop(f"「{a.place}」を名前に含む観測所はありません。住所や郵便番号ならそのまま指定できます。")
        print(f"「{a.place}」を名前に含む観測所 {len(exact + partial)}か所:")
        for c in (exact + partial)[:40]: print(f"  --code {c}  {_st_label(c)}")
        return 0

    pl = resolve_place(a)
    code = pl["code"]; st = load_table()[code]
    print(f"場所: {pl['label']}")
    far = "。離れているので、その場所の値とは違う可能性があります" if pl["dist"] > 30 else ""
    if a.wbgt:
        if pl["point"]:        # 雨量計だけの観測所ではなく、気温と湿度を測っている最寄りを選ぶ
            best = nearest_station(pl["lat"], pl["lon"], need=(0, 5))
            if best:
                code = best[1]; far = "。離れているので、その場所の値とは違う可能性があります" if best[0] > 30 else ""
                print(f"気温・湿度の観測所: {_st_label(code)} 約{best[0]:.1f}km先{far}")
        return wbgt_report(code, a.days, times, latest_time())
    if pl["point"]:
        print(f"雨量の観測所: {_st_label(code, st)} 約{pl['dist']:.1f}km先{far}")
    now = latest_time()
    rc = 0
    rc |= rain_report(code, now, a.days)
    if a.outlook:
        rc |= outlook_report(pl["lat"], pl["lon"])
    if a.site is not None:
        lat, lon = site_ll or (pl["lat"], pl["lon"])
        if not site_ll and not pl["point"]:
            print(f"（--site に座標が無いので、{st.get('kjName', code)}観測所の位置の真上を読みます）")
        rc |= site_report(lat, lon)
    return 1 if rc else 0


def main(argv=None):
    """失敗は分かる言葉で1〜数行にして出し、0 以外の終了コードで終わる"""
    try:
        rc = _run(argv)
    except Stop as e:
        print(e.msg); rc = e.code
    except FetchError as e:
        print(f"取得に失敗しました: {e.what}（{e.reason}）。値は出していません。少し待ってもう一度試してください。"); rc = 1
    if rc: sys.exit(rc)


if __name__ == "__main__":
    main()
