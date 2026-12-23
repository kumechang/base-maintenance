"""gBizINFO の法人情報の集計(会社名・法人番号・住所・URL などは一切出力しない)。

使い方: python scripts/gbiz_summary.py <gbiz_companies.csv> [<mall.csv> ...]
ログは public で誰でも読めるため、出すのは件数と、区分ごとの件数だけ。件数が MIN_CELL 未満の区分は「その他(少数)」にまとめる。
"""
import csv
import re
import sys
from collections import Counter

MIN_CELL = 5
csv.field_size_limit(10**8)

GBIZ_COLS = [
    "法人番号", "従業員数", "企業ホームページ", "業種", "資本金", "設立年月日", "代表者（登記）",
    "財務_事業年度", "売上高", "経常利益", "当期純利益", "純資産額", "総資産額", "従業員数（財務情報）",
    "平均年齢", "月平均所定外労働時間", "女性労働者の割合", "平均継続勤務年数",
    "社会保険被保険者数", "事業所数", "届出・認定", "表彰", "補助金件数", "補助金合計額", "調達件数", "調達合計額",
    "特許件数", "意匠件数", "商標件数",
]


def read(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def shape(v):
    """値の「形」だけ(数字→9、英字→x、かな漢字→あ)。値そのものは出さない。"""
    s = re.sub(r"\d", "9", v.strip())
    s = re.sub(r"[A-Za-z]", "x", s)
    s = re.sub(r"[ぁ-んァ-ヶ一-龥ー]", "あ", s)
    s = re.sub(r"9+", "9", s)
    s = re.sub(r"あ+", "あ", s)
    return s[:30]


def to_int(v):
    t = re.sub(r"[,\s円人件]", "", v or "")
    return int(t) if re.fullmatch(r"-?\d+", t) else None


def yen_value(v):
    """「123000000百万円」「5000千円」「1億2千万円」などをざっくり円にする(読めなければ None)。"""
    t = (v or "").replace(",", "").strip()
    m = re.fullmatch(r"(-?\d+)(円|千円|百万円|万円|億円)?", t)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2) or "円"
    return n * {"円": 1, "千円": 1_000, "万円": 10_000, "百万円": 1_000_000, "億円": 100_000_000}[unit]


def bucket(n, edges, labels):
    for e, lb in zip(edges, labels):
        if n < e:
            return lb
    return labels[-1]


def show(title, counter, total):
    print(f"-- {title}")
    other = 0
    for k, n in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0])):
        if n < MIN_CELL:
            other += n
            continue
        print(f"  {k or '(空)'}: {n} ({n / total:.1%})")
    if other:
        print(f"  その他(少数): {other}")


def fill_rates(rows, cols):
    n = len(rows)
    print(f"行数: {n}")
    for c in cols:
        if c not in rows[0]:
            print(f"  {c}: (列なし)")
            continue
        k = sum(1 for r in rows if (r.get(c) or "").strip())
        print(f"  {c}: {k} ({k / n:.1%})")


def company_file(path):
    rows = read(path)
    if not rows:
        print("空のファイルです")
        return
    print(f"=== {path.split('/')[-1]}")
    print("列名: " + " / ".join(rows[0].keys()))
    fill_rates(rows, GBIZ_COLS)
    n = len(rows)

    # 値の形(最大5種類)
    print("-- 値の形(数字→9、かな漢字→あ)")
    for c in ("従業員数", "資本金", "設立年月日", "売上高", "純資産額", "女性労働者の割合", "平均年齢", "補助金合計額"):
        sh = Counter(shape(r.get(c) or "") for r in rows if (r.get(c) or "").strip())
        print(f"  {c}: " + " | ".join(f"{k}×{v}" for k, v in sh.most_common(5)))

    emp = [to_int(r.get("従業員数")) for r in rows]
    emp = [e for e in emp if e is not None]
    show("従業員数の規模", Counter(bucket(e, [5, 10, 30, 100, 300], ["〜4人", "5〜9人", "10〜29人", "30〜99人", "100〜299人", "300人〜"]) for e in emp), n)

    cap = [yen_value(r.get("資本金")) for r in rows]
    cap = [c for c in cap if c is not None]
    show("資本金の規模", Counter(bucket(c, [3_000_000, 10_000_000, 30_000_000, 100_000_000], ["〜300万円未満", "300万〜1000万円未満", "1000万〜3000万円未満", "3000万〜1億円未満", "1億円〜"]) for c in cap), n)

    yrs = []
    for r in rows:
        m = re.match(r"(\d{4})", (r.get("設立年月日") or "").strip())
        if m:
            yrs.append(int(m.group(1)))
    show("設立年の区分", Counter(bucket(y, [1980, 2000, 2010, 2020], ["1980年より前", "1980年代〜1999年", "2000年代", "2010年代", "2020年〜"]) for y in yrs), n)

    sales = [yen_value(r.get("売上高")) for r in rows]
    sales = [s for s in sales if s is not None]
    show("売上高の規模", Counter(bucket(s, [100_000_000, 1_000_000_000, 10_000_000_000], ["1億円未満", "1億〜10億円未満", "10億〜100億円未満", "100億円〜"]) for s in sales), n)

    for c in ("補助金件数", "調達件数", "特許件数", "商標件数", "意匠件数", "事業所数"):
        v = [to_int(r.get(c)) for r in rows]
        v = [x for x in v if x]
        show(f"{c}", Counter(bucket(x, [2, 4, 11], ["1件", "2〜3件", "4〜10件", "11件〜"]) for x in v), n)

    # 届出・認定・表彰は、名称のキーワードごとの社数だけ
    kws = ["えるぼし", "くるみん", "ユースエール", "健康経営", "認定", "女性活躍", "子育て", "経営革新", "経営力向上", "地域未来", "ものづくり", "ホワイト", "表彰"]
    for c in ("届出・認定", "表彰"):
        cnt = Counter()
        for r in rows:
            t = r.get(c) or ""
            for k in kws:
                if k in t:
                    cnt[k] += 1
        show(f"{c}に含まれる語(社数)", cnt, n)

    hp = sum(1 for r in rows if (r.get("企業ホームページ") or "").strip())
    print(f"-- ホームページあり: {hp}")
    # 項目が何個埋まっているか(GBIZ_COLS のうち)
    dist = Counter(sum(1 for c in GBIZ_COLS if (r.get(c) or "").strip()) for r in rows)
    show("埋まっている項目の数(29項目中)", Counter({f"{k}項目": v for k, v in dist.items()}), n)


def mall_file(path):
    rows = read(path)
    print(f"=== {path.split('/')[-1]}")
    if not rows:
        print("空のファイルです")
        return
    print("列名: " + " / ".join(rows[0].keys()))
    cols = [c for c in GBIZ_COLS if c in rows[0]]
    print(f"gBizINFO の列が入っているか: {len(cols)}/{len(GBIZ_COLS)}列")
    n = len(rows)
    for c in ("法人番号", "従業員数", "企業ホームページ", "資本金", "設立年月日", "売上高", "処分歴"):
        if c in rows[0]:
            k = sum(1 for r in rows if (r.get(c) or "").strip())
            print(f"  {c}: {k}/{n} ({k / n:.1%})")


def main(paths):
    for i, p in enumerate(paths):
        (company_file if i == 0 else mall_file)(p)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("使い方: gbiz_summary.py <gbiz_companies.csv> [<mall.csv> ...]")
    main(sys.argv[1:])
