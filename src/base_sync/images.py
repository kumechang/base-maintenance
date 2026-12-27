"""商品画像(1280x1280 PNG)の生成。

config/images.csv の1行 = 1枚。HTML/CSS でレイアウトし、Playwright でスクリーンショットする。
日本語フォントは Noto Sans CJK JP を想定(Ubuntu: `apt-get install fonts-noto-cjk`)。
"""
from __future__ import annotations

import csv
import html
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

SIZE = 1280
ORANGE = "#ff781c"
RED = "#f00000"
PER_LINE = 3  # 都道府県を1行に並べる数


TEMPLATES = {"simple", "modern"}

# modern テンプレートの配色。データ取得元ごとに色合いを変えて、取得元が違うことが一目で分かるようにする。
# bg: 背景グラデーションの3色 / accent*: 強調色(見出し線・金額) / glow1,glow2: 背景の光(R,G,B) / tint: 取得元の文字の下側の色
THEMES = {
    "orange": dict(bg=("#070c1e", "#0e1a3b", "#170f2e"), accent="#ff781c", rgb="255,120,28", light="#ffd36b", dark="#ff4d2d",
                   glow2="64,120,255", tint="#c9d6ff"),
    "ana": dict(bg=("#021a45", "#06308a", "#0a1f5c"), accent="#2fb4ff", rgb="47,180,255", light="#c2ecff", dark="#1478ff",
                glow2="150,200,255", tint="#b9dcff"),
    "green": dict(bg=("#04140f", "#0a2a22", "#0b1f1a"), accent="#2ee6a6", rgb="46,230,166", light="#c9ffe9", dark="#12b886",
                  glow2="60,200,120", tint="#c6f5e3"),
    "purple": dict(bg=("#0d0720", "#1d1048", "#2a0f3d"), accent="#b48cff", rgb="180,140,255", light="#eadbff", dark="#7c4dff",
                   glow2="255,90,200", tint="#e2d4ff"),
    "crimson": dict(bg=("#1a0509", "#3a0d18", "#240a1a"), accent="#ff4d6d", rgb="255,77,109", light="#ffc2cf", dark="#d6204a",
                    glow2="255,140,60", tint="#ffd5dc"),
    "lime": dict(bg=("#0b1204", "#1c2a07", "#141f06"), accent="#a8e03a", rgb="168,224,58", light="#eeffc4", dark="#6aa31a",
                 glow2="120,200,60", tint="#e1f5b5"),
}
DEFAULT_THEME = "orange"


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
    template: str = "simple"  # simple=サンプル再現版 / modern=ダーク基調のデザイン版
    source: str = ""  # modern 用: データ取得元(例: au)
    acquired: str = ""  # modern 用: データ取得日(例: 2026.12.01)。空なら表示しない
    theme: str = DEFAULT_THEME  # modern 用: 配色(THEMES のキー)
    chips: tuple = ()  # modern 用: 商品に含まれるカテゴリーの名前の一覧。あると「対象カテゴリー」欄つきのレイアウトになる
    chips_label: str = "対象カテゴリー"  # modern 用: chips 欄の見出し(地方別では「対象エリア」)
    chips_unit: str = "種"  # modern 用: chips 欄の見出しの数の単位(地方別では「都道府県」)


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
                             rec.get("kind") or "CSVデータ", rec.get("template") or "simple", rec.get("source", ""),
                             rec.get("acquired", ""), rec.get("theme") or DEFAULT_THEME)
        except (KeyError, ValueError) as e:
            raise ImageSpecError(f"{path} {n} 行目が不正です({e!r})。必須列: filename, category, name, price") from None
        if not spec.filename.lower().endswith(".png") or PurePosixPath(spec.filename).name != spec.filename:
            raise ImageSpecError(f"{path} {n} 行目: filename は「xxx.png」の形式で指定してください: {fn!r}")
        if spec.template not in TEMPLATES:
            raise ImageSpecError(f"{path} {n} 行目: template は {sorted(TEMPLATES)} のいずれか: {spec.template!r}")
        if spec.theme not in THEMES:
            raise ImageSpecError(f"{path} {n} 行目: theme は {sorted(THEMES)} のいずれか: {spec.theme!r}")
        if spec.template == "modern" and not spec.source:
            raise ImageSpecError(f"{path} {n} 行目: template=modern には source(データ取得元)が必要です")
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


def split_count(count: str) -> tuple[str, str, str]:
    """「約3,000件」→ ("約", "3,000", "件")。数字が無ければ全体を本文として返す。"""
    m = re.search(r"[\d,]+", count)
    if not m:
        return "", count, ""
    return count[: m.start()].strip(), m.group(), (count[m.end():].strip() or "件")


def file_icon(light: str, accent: str) -> str:
    return f"""<svg viewBox="0 0 64 80" width="64" height="80" xmlns="http://www.w3.org/2000/svg">
<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{light}"/><stop offset="1" stop-color="{accent}"/></linearGradient></defs>
<path d="M6 4h36l16 16v54a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z" fill="none" stroke="url(#g)" stroke-width="4" stroke-linejoin="round"/>
<path d="M42 4v16h16" fill="none" stroke="url(#g)" stroke-width="4" stroke-linejoin="round"/>
<path d="M16 38h32M16 50h32M16 62h32M28 32v34" stroke="url(#g)" stroke-width="3" opacity=".9"/></svg>"""


def render_modern_html(s: ImageSpec) -> str:
    """ダーク基調のデザイン版。データ取得元 / 形式 / 件数 / 金額を見せる。"""
    e = html.escape
    pre, num, unit = split_count(s.count)
    name_size = _fit(s.name, 58, 14, 36)
    fmt = (s.kind if s.kind != "CSVデータ" else "CSV")
    t = THEMES[s.theme]
    ACC, RGB = t["accent"], t["rgb"]
    compact = bool(s.chips)
    src_px = 190 if compact else 300
    compact_css = f"""
.srcwrap{{top:112px;height:230px}}
.source{{font-size:{src_px}px}}
.name{{top:350px}}
.acq{{top:362px}}
.rule{{top:446px}}
.chips{{position:absolute;left:98px;right:98px;top:470px;height:322px}}
.chips .lab{{display:flex;align-items:center;gap:16px;font-size:25px}}
.chips .lab:after{{content:"";flex:1;height:2px;background:rgba(255,255,255,.14)}}
.chips .lab b{{color:{ACC};font-weight:700;letter-spacing:.04em}}
.chipbox{{margin-top:14px;height:270px;overflow:hidden;line-height:1;font-size:27px}}
.chip{{display:inline-block;margin:0 10px 10px 0;padding:.28em .8em;border-radius:999px;white-space:nowrap;
  border:2px solid rgba({RGB},.5);background:rgba({RGB},.13);color:rgba(255,255,255,.95);font-weight:500}}
.card{{top:818px;height:172px;padding:22px 34px;border-radius:26px}}
.card.fmt{{width:380px;gap:24px}}
.card.cnt{{left:528px}}
.card.fmt svg{{width:48px;height:60px}}
.lab{{font-size:23px}}
.fmtv{{font-size:62px}}
.fmt .txt{{gap:10px}}
.cntv{{margin-top:8px}}
.cntv .n{{font-size:84px}}.cntv .u,.cntv .p{{font-size:38px}}
.price{{top:1018px}}
.pv .y{{font-size:92px}}.pv .n{{font-size:176px}}""" if compact else ""
    chips_html = ""
    if compact:
        chips_html = (f'<div class="chips"><div class="lab">{e(s.chips_label)}<b>{len(s.chips)}{e(s.chips_unit)}</b></div>'
                      f'<div class="chipbox" id="chipbox">' + "".join(f'<span class="chip">{e(c)}</span>' for c in s.chips) + "</div></div>")
    return f"""<!doctype html><html lang="ja"><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{width:{SIZE}px;height:{SIZE}px}}
body{{position:relative;overflow:hidden;color:#fff;
  background:
    radial-gradient(circle at 88% 8%, rgba({RGB},.50), transparent 42%),
    radial-gradient(circle at 6% 98%, rgba({t["glow2"]},.34), transparent 46%),
    linear-gradient(145deg,{t["bg"][0]} 0%,{t["bg"][1]} 55%,{t["bg"][2]} 100%);
  font-family:"Noto Sans CJK JP","Noto Sans JP","Hiragino Sans","Yu Gothic","IPAGothic",sans-serif}}
.grid{{position:absolute;inset:0;
  background-image:linear-gradient(rgba(255,255,255,.045) 1px,transparent 1px),linear-gradient(90deg,rgba(255,255,255,.045) 1px,transparent 1px);
  background-size:64px 64px;
  -webkit-mask-image:linear-gradient(180deg,rgba(0,0,0,.9),rgba(0,0,0,.15) 70%,transparent)}}
.edge{{position:absolute;inset:26px;border:2px solid rgba(255,255,255,.12);border-radius:36px}}
.eyebrow{{position:absolute;left:96px;top:92px;display:flex;align-items:center;gap:18px;
  font:700 26px/1 "Liberation Sans",Arial,sans-serif;letter-spacing:.32em;color:{ACC}}}
.eyebrow i{{display:block;width:72px;height:3px;background:{ACC}}}
.tag{{position:absolute;right:96px;top:84px;padding:12px 26px;border:2px solid rgba(255,255,255,.3);border-radius:999px;
  font:600 24px/1 "Liberation Sans",Arial,sans-serif;letter-spacing:.2em;color:rgba(255,255,255,.85)}}
.srcwrap{{position:absolute;left:84px;top:118px;width:1112px;height:340px;display:flex;align-items:flex-end}}
.source{{display:inline-block;white-space:nowrap;font-size:300px;font-weight:800;letter-spacing:-.04em;line-height:1.1;
  font-family:"Liberation Sans","Noto Sans CJK JP",Arial,sans-serif;
  background:linear-gradient(180deg,#fff 30%,{t["tint"]});-webkit-background-clip:text;color:transparent}}
.name{{position:absolute;left:98px;top:470px;font-size:{name_size}px;font-weight:700;letter-spacing:.04em;color:rgba(255,255,255,.92)}}
.acq{{position:absolute;right:98px;top:482px;padding:12px 26px;border-radius:999px;display:flex;align-items:baseline;gap:14px;
  background:rgba(255,255,255,.08);border:2px solid rgba(255,255,255,.22);white-space:nowrap}}
.acq .k{{font-size:25px;font-weight:500;letter-spacing:.1em;color:rgba(255,255,255,.65)}}
.acq .v{{font:700 40px/1 "Liberation Sans",Arial,sans-serif;letter-spacing:.04em;color:#fff}}
.rule{{position:absolute;left:98px;right:98px;top:572px;height:2px;background:linear-gradient(90deg,{ACC},rgba({RGB},0))}}
.card{{position:absolute;top:620px;height:230px;border-radius:30px;padding:34px 40px;
  background:linear-gradient(160deg,rgba(255,255,255,.12),rgba(255,255,255,.04));border:2px solid rgba(255,255,255,.16)}}
.card.fmt{{left:98px;width:410px;display:flex;align-items:center;gap:30px}}
.card.cnt{{left:548px;right:98px}}
.lab{{font-size:27px;font-weight:500;letter-spacing:.12em;color:rgba(255,255,255,.62);white-space:nowrap}}
.fmtv{{font:800 84px/1 "Liberation Sans",Arial,sans-serif;letter-spacing:.02em}}
.fmt .txt{{display:flex;flex-direction:column;gap:16px}}
.cntv{{margin-top:18px;display:flex;align-items:baseline;gap:12px;white-space:nowrap}}
.cntv .n{{font:800 112px/1 "Liberation Sans",Arial,sans-serif;letter-spacing:-.01em}}
.cntv .u{{font-size:46px;font-weight:700;color:rgba(255,255,255,.85)}}
.cntv .p{{font-size:46px;font-weight:700;color:rgba(255,255,255,.85)}}
.price{{position:absolute;left:98px;right:98px;top:896px}}
.price .lab{{display:flex;align-items:center;gap:16px}}
.price .lab:after{{content:"";flex:1;height:2px;background:rgba(255,255,255,.14)}}
.pv{{margin-top:6px;display:flex;align-items:baseline;gap:14px;white-space:nowrap;
  background:linear-gradient(90deg,{t["light"]},{ACC} 55%,{t["dark"]});-webkit-background-clip:text;color:transparent;
  font-family:"Liberation Sans",Arial,sans-serif;font-weight:800;line-height:1.05}}
.pv .y{{font-size:120px}}
.pv .n{{font-size:236px;letter-spacing:-.03em}}
{compact_css}
</style><body>
<div class="grid"></div><div class="edge"></div>
<div class="eyebrow"><i></i>DATA SOURCE</div>
<div class="tag">DIGITAL DATA</div>
<div class="srcwrap"><div class="source" id="src">{e(s.source)}</div></div>
<div class="name">{e(s.name)}</div>
{f'<div class="acq"><span class="k">データ取得日</span><span class="v">{e(s.acquired)}</span></div>' if s.acquired else ''}
<div class="rule"></div>
{chips_html}
<div class="card fmt">{file_icon(t["light"], ACC)}<div class="txt"><div class="lab">購入データ形式</div><div class="fmtv">{e(fmt)}</div></div></div>
<div class="card cnt"><div class="lab">データ件数</div>
  <div class="cntv">{f'<span class="p">{e(pre)}</span>' if pre else ''}<span class="n">{e(num)}</span><span class="u">{e(unit)}</span></div></div>
<div class="price"><div class="lab">販売価格</div>
  <div class="pv"><span class="y">¥</span><span class="n">{s.price:,}</span></div></div>
<script>
// データ取得元の名前が長くても枠(1112px)に収まるよう、文字サイズを自動で縮める
document.fonts.ready.then(() => {{
  const el = document.getElementById('src'), max = 1112;
  let size = {src_px};
  for (let i = 0; i < 6 && el.scrollWidth > max; i++) {{ size = Math.floor(size * max / el.scrollWidth) - 1; el.style.fontSize = size + 'px'; }}
  // 対象カテゴリー欄: 枠(高さ)に収まるまで文字を小さくする
  const box = document.getElementById('chipbox');
  if (box) {{ let f = 27; while (box.scrollHeight > box.clientHeight && f > 12) {{ f -= 1; box.style.fontSize = f + 'px'; }} }}
  window.__ready = true;
}});
</script>
</body></html>"""


def render_html(s: ImageSpec) -> str:
    if s.template == "modern":
        return render_modern_html(s)
    e = html.escape
    lines = area_lines(s.areas)
    area_html = "<br>".join(e(ln) for ln in lines)
    cat_size = _fit(s.category, 90, 5, 56)
    name_size = _fit(s.name, 60, 9, 36)
    # 都道府県が3行以上(中部地方の9県など)になると、下の「CSVデータ」の見出しに重なるので、文字を少し小さくして上に寄せる
    a_top, a_size, a_line = (338, 49, 88) if len(lines) <= 2 else (292, 44, 76)
    return f"""<!doctype html><html lang="ja"><meta charset="utf-8"><style>
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{width:{SIZE}px;height:{SIZE}px;background:#fff}}
body{{position:relative;overflow:hidden;color:#000;
  font-family:"Noto Sans CJK JP","Noto Sans JP","Hiragino Sans","Yu Gothic","IPAGothic",sans-serif}}
.frame{{position:absolute;inset:0;border:9px solid {ORANGE}}}
.t{{position:absolute;white-space:nowrap}}
.cat{{left:108px;top:54px;font-size:{cat_size}px;font-weight:700;line-height:1.2}}
.name{{left:110px;top:190px;font-size:{name_size}px;font-weight:700;line-height:1.2}}
.areas{{left:328px;top:{a_top}px;font-size:{a_size}px;font-weight:300;line-height:{a_line}px}}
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
            if s.template == "modern":
                page.wait_for_function("window.__ready === true")
            dest = out_dir / s.filename
            page.screenshot(path=str(dest), clip={"x": 0, "y": 0, "width": SIZE, "height": SIZE})
            written.append(dest)
            print(f"OK    {dest}")
    return written
