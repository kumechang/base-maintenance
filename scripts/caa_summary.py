"""処分歴データの集計(店名・住所・URL などは一切出力しない)。

使い方: python scripts/caa_summary.py <caa_matches.csv> <caa_actions.csv>
ログは public で誰でも読めるため、出すのは件数だけ。件数が MIN_CELL 未満の区分は「その他(少数)」にまとめる。
"""
import csv
import re
import sys
from collections import Counter

MIN_CELL = 5

REGIONS = {
    "北海道・東北": ["北海道", "青森", "岩手", "宮城", "秋田", "山形", "福島"],
    "関東": ["茨城", "栃木", "群馬", "埼玉", "千葉", "東京", "神奈川"],
    "中部": ["新潟", "富山", "石川", "福井", "山梨", "長野", "岐阜", "静岡", "愛知"],
    "近畿": ["三重", "滋賀", "京都", "大阪", "兵庫", "奈良", "和歌山"],
    "中国": ["鳥取", "島根", "岡山", "広島", "山口"],
    "四国": ["徳島", "香川", "愛媛", "高知"],
    "九州・沖縄": ["福岡", "佐賀", "長崎", "熊本", "大分", "宮崎", "鹿児島", "沖縄"],
}
VIOLATIONS = {
    "景品表示法(優良誤認・有利誤認など)": ["景品表示", "優良誤認", "有利誤認", "不当表示"],
    "特定商取引法(広告表示・誇大広告など)": ["特定商取引", "誇大広告", "表示義務", "通信販売"],
    "定期購入・申込み確認": ["定期購入", "最終確認", "申込み"],
    "消費者契約・その他": ["消費者契約"],
}


def read(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def region_of(addr):
    for r, prefs in REGIONS.items():
        if any(addr.lstrip("〒0-9- 　").startswith(p) or p in addr[:12] for p in prefs):
            return r
    return "不明"


def show(title, counter, total):
    print(f"-- {title}")
    other = 0
    for k, n in counter.most_common():
        if n < MIN_CELL:
            other += n
            continue
        print(f"  {k or '(空)'}: {n} ({n / total:.1%})")
    if other:
        print(f"  その他(少数): {other}")


def main(matches_path, actions_path):
    m = read(matches_path)
    a = read(actions_path)
    print(f"matches 行数: {len(m)} / actions 行数: {len(a)}")
    # 店(モール+URL)・会社(商号)・処分を受けた事業者の重複を数える
    stores = {(r["モール"], r["URL"]) for r in m}
    companies = {r["会社名（商号）"] for r in m}
    penalized = {r["処分を受けた事業者名"] for r in m}
    print(f"店舗数(モール+URL): {len(stores)} / 会社数(商号): {len(companies)} / 処分を受けた事業者数: {len(penalized)}")
    show("モール別(行)", Counter(r["モール"] for r in m), len(m))
    show("照合方法", Counter(r["照合"] for r in m), len(m))
    show("情報源", Counter(r["情報源"] for r in m), len(m))
    show("処分内容", Counter(r["処分内容"] for r in m), len(m))
    show("取引類型", Counter(r["取引類型"] for r in m), len(m))
    show("根拠法令", Counter(r["根拠法令"] for r in m), len(m))
    show("処分年", Counter(r["処分日"][:4] for r in m), len(m))
    show("地方(住所から判定)", Counter(region_of(r["住所"]) for r in m), len(m))

    def vio(r):
        t = r["違反行為"] + r["根拠法令"]
        hits = [k for k, ws in VIOLATIONS.items() if any(w in t for w in ws)]
        return hits[0] if hits else "その他・判別不能"

    show("違反の種類(キーワード判定)", Counter(vio(r) for r in m), len(m))
    # 1社あたりの処分回数
    per = Counter(r["処分を受けた事業者名"] for r in m)
    show("同じ事業者の処分回数(1社あたり)", Counter(str(n) for n in per.values()), len(per))
    # 元の執行事例側
    print(f"== 執行事例 {len(a)} 件のうち、店舗と一致した事業者: {len(penalized)}")
    show("執行事例 処分日の年", Counter(r["処分日"][:4] for r in a), len(a))
    show("執行事例 処分内容", Counter(r["処分内容"] for r in a), len(a))


main(sys.argv[1], sys.argv[2])
