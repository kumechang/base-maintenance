"""商品画像(1280x1280 PNG)の生成。

config/images.csv の1行 = 1枚。HTML/CSS でレイアウトし、Playwright でスクリーンショットする。
日本語フォントは Noto Sans CJK JP を想定(Ubuntu: `apt-get install fonts-noto-cjk`)。
"""
from __future__ import annotations

import csv
import html
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

SIZE = 1280
ORANGE = "#ff781c"
RED = "#f00000"
PER_LINE = 3  # 都道府県を1行に並べる数


class ImageSpecError(ValueError):
    pass


@dataclass(frozen=True)
class ImageSpec:
    filename: str
    category: str  # 例: 地域別
    name: str  # 例: 中国地方
    areas: str  # 例: 岡山県、広島県、鳥取県、島根県、山口県
    count: str  # 例: 約3,000件
    price: int  # 例: 2000
    kind: str = "CSVデータ"


def load_specs(path: str) -> list[ImageSpec]:
    with open(path, encoding="utf-8-sig") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    specs = []
    for n, rec in enumerate(csv.DictReader(lines), start=2):
        rec = {(k or "").strip(): (v or "").strip() for k, v in rec.items()}
        try:
            fn = rec["filename"]
            price = int(rec["price"].replace(",", "").replace("¥", ""))
            spec = ImageSpec(fn, rec["category"], rec["name"], rec.get("areas", ""), rec.get("count", ""), price,
                             rec.get("kind") or "CSVデータ")
        except (KeyError, ValueError) as e:
            raise ImageSpecError(f"{path} {n} 行目が不正です({e!r})。必須列: filename, category, name, price") from None
        if not spec.filename.lower().endswith(".png") or PurePosixPath(spec.filename).name != spec.filename:
            raise ImageSpecError(f"{path} {n} 行目: filename は「xxx.png」の形式で指定してください: {fn!r}")
        specs.append(spec)
    return specs


def area_lines(areas: str, per_line: int = PER_LINE) -> list[str]:
    """「、」区切りの地名を per_line 個ずつ改行する。行末には読点を残す(サンプル画像と同じ)。"""
    items = [a.strip() for a in areas.replace(",", "、").split("、") if a.strip()]
    lines = []
    for i in range(0, len(items), per_line):
        chunk = "、".join(items[i : i + per_line])
        lines.append(chunk + ("、" if i + per_line < len(items) else ""))
    return lines


def _fit(text: str, base: int, limit_chars: int, min_size: int) -> int:
    """長い文字列は、はみ出さないよう文字サイズを縮める。"""
    if len(text) <= limit_chars:
        return base
    return max(min_size, int(base * limit_chars / len(text)))


CSV_ICON = f"""
<svg class="icon" viewBox="0 0 440 340" width="440" height="340" xmlns="http://www.w3.org/2000/svg">
  <g fill="none" stroke="{ORANGE}" stroke-width="5" stroke-linejoin="miter">
    <path d="M82 4 H344 L386 46 V340 H82 Z"/>
    <path d="M344 4 L330 50 L386 46"/>
    <rect x="122" y="75" width="227" height="103"/>
    <path d="M122 109 H349 M122 143 H349 M159 75 V178 M206 75 V178 M254 75 V178 M301 75 V178"/>
  </g>
  <rect x="2" y="198" width="261" height="96" fill="{ORANGE}"/>
  <text x="132" y="265" text-anchor="middle" font-size="52" font-weight="700" fill="#fff">CSV</text>
</svg>
"""


def render_html(s: ImageSpec) -> str:
    e = html.escape
    lines = area_lines(s.areas)
    area_html = "<br>".join(e(ln) for ln in lines)
    cat_size = _fit(s.category, 90, 5, 56)
    name_size = _fit(s.name, 60, 9, 36)
    return f"""<!doctype html><html lang="ja"><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{width:{SIZE}px;height:{SIZE}px;background:#fff}}
body{{position:relative;overflow:hidden;color:#000;
  font-family:"Noto Sans CJK JP","Noto Sans JP","Hiragino Sans","Yu Gothic","IPAGothic",sans-serif}}
.frame{{position:absolute;inset:0;border:9px solid {ORANGE}}}
.t{{position:absolute;white-space:nowrap}}
.cat{{left:108px;top:54px;font-size:{cat_size}px;font-weight:700;line-height:1.2}}
.name{{left:110px;top:190px;font-size:{name_size}px;font-weight:700;line-height:1.2}}
.areas{{left:328px;top:338px;font-size:49px;font-weight:300;line-height:88px}}
.kind{{left:0;width:1357px;top:538px;text-align:center;font-size:66px;font-weight:700;line-height:1.2}}
.icon{{position:absolute;left:447px;top:654px}}
.count{{right:55px;top:1028px;font-size:65px;font-weight:700;line-height:1.2}}
.price{{right:55px;top:1098px;transform:scaleX(1.12);transform-origin:right bottom;color:{RED};font-weight:900;line-height:1;display:flex;align-items:baseline;
  font-family:"Noto Sans CJK JP","Liberation Sans",Arial,sans-serif}}
.price .y{{font-size:92px;margin-right:8px}}
.price .n{{font-size:142px;letter-spacing:-1px}}
</style><body>
<div class="frame"></div>
<div class="t cat">{e(s.category)}</div>
<div class="t name">{e(s.name)}</div>
<div class="t areas">{area_html}</div>
<div class="t kind">{e(s.kind)}</div>
{CSV_ICON}
<div class="t count">{e(s.count)}</div>
<div class="t price"><span class="y">¥</span><span class="n">{s.price:,}</span></div>
</body></html>"""


def render_all(specs: list[ImageSpec], out_dir: Path) -> list[Path]:
    from .base_client import browser_session

    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    with browser_session() as page:
        page.set_viewport_size({"width": SIZE, "height": SIZE})
        for s in specs:
            page.set_content(render_html(s), wait_until="load")
            page.evaluate("document.fonts.ready")
            dest = out_dir / s.filename
            page.screenshot(path=str(dest), clip={"x": 0, "y": 0, "width": SIZE, "height": SIZE})
            written.append(dest)
            print(f"OK    {dest}")
    return written
