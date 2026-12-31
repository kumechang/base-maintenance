"""Yahoo!ショッピングのカテゴリー別商品: 大きな CSV(店舗×カテゴリーの行)を、BASE 商品のグループごとに切り分ける。

CSV の「カテゴリー」列は「第1階層/その下の分類」の形(例: メンズファッション/その他メンズファッション)。
第1階層を config/yahoo_groups.csv でグループ(= BASE の商品)に割り当てる。
"""
from __future__ import annotations

import csv
from pathlib import Path

from .products import ProductError
from .sample import _detect_encoding

CATEGORY_COL = "カテゴリー"
STORE_COL = "URL"


def load_groups(path: str) -> dict[str, str]:
    """第1階層の名前 → グループ名。"""
    with open(path, encoding="utf-8-sig") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    out: dict[str, str] = {}
    for n, rec in enumerate(csv.DictReader(lines), start=2):
        name, group = (rec.get("name") or "").strip(), (rec.get("group") or "").strip()
        if not name or not group:
            raise ProductError(f"{path} {n} 行目: name と group は必須です")
        if name in out and out[name] != group:
            raise ProductError(f"{path} {n} 行目: {name!r} が複数のグループに割り当てられています({out[name]} / {group})")
        out[name] = group
    return out


SUBCATEGORY_SEP = " | "  # 1店舗が複数の第1階層に出ているときの区切り(カテゴリー名自体に「、」が含まれるため「、」は使わない)


def split_categories(cell: str) -> list[str]:
    """「カテゴリー」列の値を、カテゴリーごとに分ける(楽天のように、1店舗1行で複数のカテゴリーを ` | ` でつないだ形にも対応。Yahoo の元データは1行1カテゴリー)。"""
    return [c.strip() for c in cell.split(SUBCATEGORY_SEP) if c.strip()]


def first_level(category: str) -> str:
    return category.split("/", 1)[0].strip()


def group_of(category: str, groups: dict[str, str]) -> str | None:
    """カテゴリー(「第1階層/第2階層/…」)が入るグループ名。対応表に「第1階層/第2階層」の形の行があれば、それを優先する。"""
    parts = [p.strip() for p in category.split("/")]
    if len(parts) >= 2:
        g = groups.get(parts[0] + "/" + parts[1])
        if g is not None:
            return g
    return groups.get(parts[0])


def sub_name(category: str, groups: dict[str, str]) -> str:
    """グループの中で「サブカテゴリー」として数える名前。第1階層で割り当てたものは第1階層、「第1/第2」で割り当てたものは第2階層。"""
    parts = [p.strip() for p in category.split("/")]
    if len(parts) >= 2 and (parts[0] + "/" + parts[1]) in groups:
        return parts[1]
    return parts[0]


def detail_stats(path: Path, names: list[str]) -> dict[str, dict[str, list]]:
    """指定した第1階層の中の、第2階層ごとの行数・店舗数(店舗の情報は出さない)。名前 → {第2階層: [行数, 店舗URLの集合]}。"""
    enc = _detect_encoding(path)
    out: dict[str, dict[str, list]] = {n: {} for n in names}
    with open(path, encoding=enc, newline="") as f:
        reader = csv.reader(f)
        header = [c.strip() for c in next(reader, [])]
        try:
            ci, ui = header.index(CATEGORY_COL), header.index(STORE_COL)
        except ValueError:
            raise ProductError(f"列 {CATEGORY_COL!r} / {STORE_COL!r} が見つかりません: {header}") from None
        for row in reader:
            if len(row) <= max(ci, ui):
                continue
            for cat in split_categories(row[ci]):
                parts = [p.strip() for p in cat.split("/")]
                if parts[0] not in out:
                    continue
                second = parts[1] if len(parts) > 1 else "(なし)"
                ent = out[parts[0]].setdefault(second, [0, set()])
                ent[0] += 1
                ent[1].add(row[ui].strip())
    return out


def group_stats(path: Path, groups: dict[str, str]) -> dict:
    """グループごとの行数・店舗数(URL の種類)と、どのグループにも割り当たっていない第1階層を数える(値は店舗の情報を出さない)。"""
    enc = _detect_encoding(path)
    rows_by: dict[str, int] = {}
    stores_by: dict[str, set] = {}
    unmapped: dict[str, int] = {}
    total = 0
    with open(path, encoding=enc, newline="") as f:
        reader = csv.reader(f)
        header = [c.strip() for c in next(reader, [])]
        try:
            ci, ui = header.index(CATEGORY_COL), header.index(STORE_COL)
        except ValueError:
            raise ProductError(f"列 {CATEGORY_COL!r} / {STORE_COL!r} が見つかりません: {header}") from None
        for row in reader:
            if len(row) <= max(ci, ui) or not any(c.strip() for c in row):
                continue
            total += 1
            cats = split_categories(row[ci])
            if not cats:  # カテゴリーが付いていない店舗(楽天のジャンル付け直しの途中など)
                unmapped["(カテゴリーなし)"] = unmapped.get("(カテゴリーなし)", 0) + 1
                continue
            for cat in cats:
                name = first_level(cat)
                g = group_of(cat, groups)
                if g is None:
                    unmapped[name] = unmapped.get(name, 0) + 1
                    continue
                rows_by[g] = rows_by.get(g, 0) + 1
                stores_by.setdefault(g, set()).add(row[ui].strip())
    return {"total": total, "rows": rows_by, "stores": {g: len(s) for g, s in stores_by.items()}, "unmapped": unmapped}


# ---- グループ(= BASE の商品)ごとのファイル作成 ----
import io  # noqa: E402
import re  # noqa: E402
import zipfile  # noqa: E402

def split_groups(src: Path, groups: dict[str, str], out_dir: Path, skip_unlabeled: bool = False) -> dict[str, dict]:
    """大きな CSV を、グループごとの CSV に切り分ける。

    1店舗 = 1行(URL で重複を除く)。「カテゴリー」列は、その店舗がそのグループの中で属する第1階層の名前を ` | ` でつないだもの。
    元の文字コード・BOM・改行をそのまま使う。返り値: グループ名 → {path, stores, subcategories(店舗数の多い順)}。
    skip_unlabeled=True なら、カテゴリーが空の行は飛ばす(楽天。ジャンルがまだ付いていない店舗)。
    """
    enc = _detect_encoding(src)
    head = src.open("rb").read(65536)
    newline = "\r\n" if b"\r\n" in head else "\n"
    bom = head.startswith(b"\xef\xbb\xbf")
    out_dir.mkdir(parents=True, exist_ok=True)
    stores: dict[str, dict[str, list]] = {}  # group -> url -> [row, {first_level: None}]
    with open(src, encoding=enc, newline="") as f:
        reader = csv.reader(f)
        header = [c.strip() for c in next(reader, [])]
        try:
            ci, ui = header.index(CATEGORY_COL), header.index(STORE_COL)
        except ValueError:
            raise ProductError(f"列 {CATEGORY_COL!r} / {STORE_COL!r} が見つかりません: {header}") from None
        for row in reader:
            if len(row) <= max(ci, ui) or not any(c.strip() for c in row):
                continue
            cats = split_categories(row[ci])
            if not cats and skip_unlabeled:
                continue
            url = row[ui].strip()
            for cat in cats or [row[ci]]:
                name = sub_name(cat, groups)
                g = group_of(cat, groups)
                if g is None:
                    raise ProductError(f"対応表にないカテゴリーがあります: {name!r}(config/*_groups.csv に追加してください)")
                ent = stores.setdefault(g, {}).get(url)
                if ent is None:
                    stores[g][url] = [row, {name: None}]
                else:
                    ent[1][name] = None
    result: dict[str, dict] = {}
    for g, by_url in stores.items():
        counts: dict[str, int] = {}
        path = out_dir / f"{g}.csv"
        with open(path, "w", encoding="utf-8-sig" if bom or enc == "utf-8-sig" else enc, newline="") as w:
            writer = csv.writer(w, lineterminator=newline)
            writer.writerow(header)
            for url, (row, names) in by_url.items():
                row = list(row)
                row[ci] = SUBCATEGORY_SEP.join(names)
                writer.writerow(row)
                for n in names:
                    counts[n] = counts.get(n, 0) + 1
        subs = [n for n, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        result[g] = {"path": path, "stores": len(by_url), "subcategories": subs}
    return result


def make_zip(csv_path: Path, zip_path: Path, inner_name: str) -> None:
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(csv_path, arcname=inner_name)


# ---- 既存商品の商品名・説明文の更新(書式は既存のものを保つ) ----
_COUNT_RE = re.compile(r"約([\d,]+)件")


def format_count(old: str, n: int) -> str:
    """既存の書式(カンマの有無)に合わせて「約N件」の N を作る。"""
    return f"{n:,}" if "," in old else str(n)


def new_title(old_title: str, n: int) -> str:
    m = _COUNT_RE.search(old_title)
    if not m:
        raise ProductError(f"商品名に「約N件」が見つかりません: {old_title!r}")
    return old_title[: m.start(1)] + format_count(m.group(1), n) + old_title[m.end(1):]


def new_description(old: str, n: int, acquired: str, subcategories: list[str]) -> str:
    """既存の説明文のうち、件数・データ取得日・サブカテゴリー一覧だけを更新する(それ以外の文章はそのまま)。

    acquired は「2026.12.02」の形。見つからない部分があれば例外にする(想定外の書式を壊さないため)。
    """
    m = _COUNT_RE.search(old)
    if not m:
        raise ProductError("説明文に「約N件」が見つかりません")
    text = old[: m.start(1)] + format_count(m.group(1), n) + old[m.end(1):]
    line = f"（データ取得日 {acquired}）"
    if "（データ取得日" in text:
        text = re.sub(r"（データ取得日[^）]*）", line, text, count=1)
    else:  # 概要の行(最初の行)の直後に入れる
        first, sep, rest = text.partition("\n")
        text = first + "\n" + line + (sep + rest if sep else "")
    block = re.compile(r"(■データに含まれるサブカテゴリー\n)(.*?)(\n\n|\Z)", re.S)
    if block.search(text):
        text = block.sub(lambda mm: mm.group(1) + "、".join(subcategories) + mm.group(3), text, count=1)
    return text


# ---- 説明文の「項目」と、法人情報(gBizINFO・処分歴)の入力率 ----
# 入力率を載せる項目(営業で使いやすい順)。全件で埋まっているわけではないので、割合を正直に書く
GBIZ_HIGHLIGHT = ("法人番号", "社会保険被保険者数", "従業員数", "企業ホームページ", "業種", "設立年月日", "代表者（登記）", "資本金", "売上高",
                  "補助金件数", "特許件数", "商標件数", "届出・認定", "表彰", "処分歴")
GBIZ_HEADING = "■法人情報・処分歴の項目と入力率"


def _pct(n: int, total: int) -> str:
    p = n * 100 / total if total else 0
    return f"{int(p)}%" if p >= 1 else "1%未満"


def gbiz_block(rows: int, rates: dict[str, int]) -> str:
    """法人情報(gBizINFO)と処分歴の項目の入力率の段落。該当する列がCSVになければ空文字。"""
    items = [f"{c} {_pct(rates[c], rows)}" for c in GBIZ_HIGHLIGHT if rates.get(c)]
    if not items or not rows:
        return ""
    lines = [GBIZ_HEADING,
             "会社名と都道府県が一致した法人に、経済産業省の法人情報(gBizINFO)から、法人番号・従業員数・資本金・設立年月日・補助金・特許・商標・届出認定・表彰などの項目を付けています。"
             "一致しない店舗は空欄です。",
             f"入力のある割合(全{rows:,}件中): " + " / ".join(items)]
    lines.append("出典: 経済産業省 gBizINFO(https://info.gbiz.go.jp/)の情報を、編集・加工して作成しています。")
    if rates.get("処分歴"):
        lines.append("「処分歴」は、消費者庁などが公表した行政処分の事業者名と会社名が一致したものです。名称での照合のため、同名の別会社を含む場合があります。")
    return "\n".join(lines)


def refresh_columns(text: str, columns: list[str], rows: int, rates: dict[str, int]) -> str:
    """既存の説明文の「■データに含まれている項目」を今のCSVの列に直し、法人情報の入力率の段落を入れ直す(それ以外の文章はそのまま)。
    項目の段落が見つからない書式のときは、何も変えない。"""
    text = re.sub(re.escape(GBIZ_HEADING) + r".*?(?:\n\n+|\Z)", "", text, flags=re.S)
    block = re.compile(r"(■データに含まれている項目\n)(.*?)(\n\n|\Z)", re.S)
    m = block.search(text)
    if not m:
        return text
    extra = gbiz_block(rows, rates)
    new = m.group(1) + "\n".join(columns) + (("\n\n\n" + extra) if extra else "") + m.group(3)
    return text[: m.start()] + new + text[m.end():]


from dataclasses import dataclass  # noqa: E402


FULL_GROUP = "全件"  # config/yahoo_products.csv の group がこれの行は、全グループをまとめた「全件データ」商品
CATEGORY_NAME = "Yahoo!ショッピング"  # BASE の商品カテゴリ名


@dataclass(frozen=True)
class Mall:
    """カテゴリー別の商品を作るモールごとの違い。"""
    name: str  # 商品名・説明文・画像に出るモール名
    marker: str  # 既存の商品がこのモールのものか確かめるための、商品名の一部
    base_category: str  # BASE の商品カテゴリ名(BASE にあるもの。空ならカテゴリなし)
    state_prefix: str  # 状態ファイルに登録済みの商品IDを記録するときの接頭辞
    key: str  # S3 のキー
    groups: str  # 第1階層 → グループの対応表
    products: str  # 商品の一覧
    skip_unlabeled: bool = False  # カテゴリーが空の行を飛ばす


MALLS = {
    "yahoo": Mall("Yahoo!ショッピング", "Yahoo", CATEGORY_NAME, "yahoo:", "shops/yahoo/yahoo_latest.csv",
                  "config/yahoo_groups.csv", "config/yahoo_products.csv"),
    "rakuten": Mall("楽天市場", "楽天", "", "rakuten:", "shops/rakuten/rakuten_latest.csv",
                    "config/rakuten_groups.csv", "config/rakuten_products.csv", skip_unlabeled=True),
}


@dataclass(frozen=True)
class YahooProduct:
    group: str
    base_item_id: str  # 空欄なら新規に登録する商品(登録後は状態ファイルに商品IDを記録する)
    file_stem: str
    theme: str
    price: int | None  # None = 件数×単価(rate)を step 円単位で切り捨て。数字なら固定の価格
    rate: tuple = (7, 10, 100)  # price が None のときの規則: (単価の分子, 分母, 切り捨ての単位)。既定は 件数×0.7円 を 100円単位
    slug: str = ""  # 新規登録する商品のサンプルのファイル名に使う英数字(sample_<slug>.csv)
    image_only: bool = False  # True なら商品画像だけ差し替える(データ・商品名・説明文・価格は触らない)。画像には count と price をそのまま載せる
    count: int | None = None  # image_only のとき、画像に載せる件数(現在の商品名の「約N件」と同じ数)

    @property
    def is_full(self) -> bool:
        return self.group == FULL_GROUP

    @property
    def key(self) -> str:
        """画像のファイル名などに使う識別子。"""
        return self.base_item_id or f"new_{self.slug or self.group}"


def parse_price(raw: str) -> tuple[int | None, tuple]:
    """price 列の書き方 → (固定の価格 or None, (単価の分子, 分母, 切り捨ての単位))。

    auto = 件数×0.7円を100円単位で切り捨て / rate:単価/単位(例 rate:0.45/1000 = 件数×0.45円を1000円単位で切り捨て) / 数字 = その金額で固定。
    """
    from fractions import Fraction

    raw = raw.replace(",", "").strip()
    if raw == "auto":
        return None, (7, 10, 100)
    if raw.isdigit():
        return int(raw), (7, 10, 100)
    if raw.startswith("rate:"):
        try:
            unit, step = raw[5:].split("/")
            fr = Fraction(unit)
            if fr <= 0 or int(step) <= 0:
                raise ValueError
            return None, (fr.numerator, fr.denominator, int(step))
        except (ValueError, ZeroDivisionError):
            raise ProductError(f"price の rate:単価/単位 の書き方が不正です: {raw!r}") from None
    raise ProductError(f"price は数字、auto、rate:単価/単位 のいずれかです: {raw!r}")


def load_yahoo_products(path: str) -> list[YahooProduct]:
    from .images import DEFAULT_THEME, THEMES

    with open(path, encoding="utf-8-sig") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    out: list[YahooProduct] = []
    seen: set[str] = set()
    for n, rec in enumerate(csv.DictReader(lines), start=2):
        rec = {(k or "").strip(): (v or "").strip() for k, v in rec.items()}
        group = rec.get("group", "")
        item_id = rec.get("base_item_id", "")
        raw_price = rec.get("price", "").replace(",", "")
        slug = rec.get("slug", "")
        try:
            fixed, rate = parse_price(raw_price)
        except ProductError as e:
            raise ProductError(f"{path} {n} 行目: {e}") from None
        if fixed is None:
            raw_price = "auto"
        if not group or not (raw_price == "auto" or raw_price.isdigit()):
            raise ProductError(f"{path} {n} 行目: group と price(数字、auto、rate:単価/単位)は必須です")
        if item_id and not item_id.isdigit():
            raise ProductError(f"{path} {n} 行目: base_item_id は数字か空欄です: {item_id!r}")
        if not item_id and not re.fullmatch(r"[a-z0-9_]+", slug):
            raise ProductError(f"{path} {n} 行目: 新規登録する商品({group})には slug(英小文字・数字・_)が必要です")
        key = item_id or f"slug:{slug}"
        if key in seen or any(g.group == group for g in out):
            raise ProductError(f"{path} {n} 行目: 商品ID・グループが重複しています: {group!r}")
        seen.add(key)
        theme = rec.get("theme") or DEFAULT_THEME
        if theme not in THEMES:
            raise ProductError(f"{path} {n} 行目: theme は {sorted(THEMES)} のいずれか: {theme!r}")
        image_only = rec.get("mode", "") == "image"
        count = int(rec["count"].replace(",", "")) if rec.get("count", "").replace(",", "").isdigit() else None
        if image_only and (not item_id or raw_price == "auto" or not count):
            raise ProductError(f"{path} {n} 行目: mode=image の行には base_item_id・price(数字)・count(数字)が必要です")
        out.append(YahooProduct(group, item_id, rec.get("file_stem") or group, theme,
                                None if raw_price == "auto" else int(raw_price), rate, slug, image_only, count))
    return out


# ---- 新しく登録する商品の商品名・説明文(既存の Yahoo の商品と同じ書式) ----
def build_title(group: str, n: int, mall: str = "Yahoo!ショッピング") -> str:
    return f"{mall}　{group}カテゴリ法人名簿データ(CSVデータ/約{n}件)"


def build_description(group: str, n: int, acquired: str, columns: list[str], subcategories: list[str], sample_link: str, gbiz: str = "",
                      mall: str = "Yahoo!ショッピング") -> str:
    cols = "\n".join(columns) + (f"\n\n\n{gbiz}" if gbiz else "")
    return (
        f"{mall}「{group}」カテゴリに出品している企業のリストです。約{n}件のデータが入っているCSVファイルです。\n"
        f"（データ取得日 {acquired}）\n\n\n"
        f"■データに含まれている項目\n{cols}\n\n\n"
        f"■サンプルデータ\nサンプルデータはこちらをクリックしてください。\n{sample_link}\n\n\n"
        f"■データに含まれるサブカテゴリー\n{'、'.join(subcategories)}\n\n\n"
        f"■商品送付方法\n商品購入後、データをダウンロードいただけます。\n\n"
        f"※データはすべてインターネットに公開されているものを弊社が独自に集めたものです。そのため違法性はありません。"
    )
