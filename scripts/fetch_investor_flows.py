"""
JPX「投資部門別売買状況」(株式・週次・金額)を取得し、投資部門ごとの週次の
差引き(買い − 売り)金額を data/investor_flows.csv に保存する。

これは推定ではなく、取引所が集計した実際の売買金額(資本金30億円以上の
取引参加者ベース、東証+名証の「二市場」合計)。ただし市場全体の合計で、
業種別・銘柄別の内訳はない。

取得元:
  https://www.jpx.co.jp/markets/statistics-equities/investor-type/index.html
  と、そのバックナンバー 00-00-archives-NN.html (2016年〜)。
  ファイル形式は2種類:
    - stock_val_1_YYMMWW.xls  (2026年9月第2週まで。シート "Tokyo & Nagoya")
    - stock_1_w_YYYYMMDD_YYYYMMDD.xlsx (2026年9月中旬以降。"二市場" の金額行)

一度取得した週は data/investor_flows.csv に残り、次回以降は新しい週の
ファイルだけをダウンロードする。

出力列: week_end (YYYY-MM-DD), source(ファイル名), 各部門の差引き(億円)
"""
import io
import json
import os
import re
import sys
import time

import pandas as pd
import requests

BASE = "https://www.jpx.co.jp"
INDEX = BASE + "/markets/statistics-equities/investor-type/index.html"
ARCHIVE = BASE + "/markets/statistics-equities/investor-type/00-00-archives-{:02d}.html"
OUT_PATH = "data/investor_flows.csv"
JSON_PATH = "docs/data/investor_flows.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; jp-sector-fund-flow)"}

# 出力する投資部門(列名)
INVESTORS = ["海外投資家", "個人", "信託銀行", "投資信託", "事業法人", "生保・損保", "都銀・地銀等", "自己"]

# 旧形式(xls)の行番号: 売りの行(買いは +1 行)。今週分の金額は 8 列目。
OLD_ROWS = {
    "自己": 12, "個人": 26, "海外投資家": 29, "投資信託": 37, "事業法人": 40,
    "生保・損保": 51, "都銀・地銀等": 54, "信託銀行": 57,
}
OLD_COL = 8

# 新形式(xlsx)の「差引」列番号(0始まり)。複数列は合算する。
NEW_COLS = {
    "自己": [5, 9],          # 現金 + 信用
    "個人": [13, 17],        # 現金 + 信用
    "海外投資家": [21, 25],  # 法人 + 個人
    "投資信託": [33],
    "事業法人": [37],
    "生保・損保": [45],
    "都銀・地銀等": [49],
    "信託銀行": [53],
}

TO_OKU = 1e5  # 千円 → 億円


def get(url: str) -> bytes:
    for i in range(3):
        try:
            r = requests.get(url, headers=HEADERS, timeout=60)
            r.raise_for_status()
            return r.content
        except requests.RequestException as e:
            if i == 2:
                raise
            print(f"再試行 {url}: {e}", file=sys.stderr)
            time.sleep(5)
    raise RuntimeError("unreachable")


def list_files() -> list[str]:
    """週次・金額ファイルのURLを全て集める(新しい順とは限らない)。"""
    pages = [INDEX] + [ARCHIVE.format(n) for n in range(0, 11)]
    urls: set[str] = set()
    for p in pages:
        try:
            html = get(p).decode("utf-8", "ignore")
        except requests.RequestException as e:
            print(f"ページ取得失敗 {p}: {e}", file=sys.stderr)
            continue
        for href in re.findall(r'href="([^"]+\.xlsx?)"', html):
            name = href.rsplit("/", 1)[-1]
            if re.fullmatch(r"stock_val_1_\d{6}\.xls", name) or re.fullmatch(
                r"stock_1_w_\d{8}_\d{8}\.xlsx", name
            ):
                urls.add(BASE + href if href.startswith("/") else href)
    return sorted(urls)


def num(v) -> float:
    if v in ("", None):
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    return float(str(v).replace(",", "").strip() or 0)


def parse_old(content: bytes) -> tuple[str, dict]:
    import xlrd

    book = xlrd.open_workbook(file_contents=content)
    s = book.sheet_by_name("Tokyo & Nagoya")
    title = str(s.cell_value(3, 0))
    m = re.search(r"(\d{4})年(\d{1,2})月.*\(\s*\d{1,2}/\d{1,2}\s*-\s*(\d{1,2})/(\d{1,2})\s*\)", title)
    if not m:
        raise ValueError(f"週の表記を読めません: {title!r}")
    year, tmonth, emonth, eday = (int(x) for x in m.groups())
    if emonth == 12 and tmonth == 1:
        year -= 1
    elif emonth == 1 and tmonth == 12:
        year += 1
    week_end = f"{year:04d}-{emonth:02d}-{eday:02d}"
    vals = {}
    for k, r in OLD_ROWS.items():
        label_s, label_b = s.cell_value(r, 1), s.cell_value(r + 1, 1)
        if "売" not in str(label_s) or "買" not in str(label_b):
            raise ValueError(f"{k}: 行の位置が想定と違います ({label_s!r}, {label_b!r})")
        sell, buy = num(s.cell_value(r, OLD_COL)), num(s.cell_value(r + 1, OLD_COL))
        vals[k] = (buy - sell) / TO_OKU
    return week_end, vals


def parse_new(content: bytes, name: str) -> tuple[str, dict]:
    import openpyxl

    m = re.search(r"_(\d{8})\.xlsx$", name)
    e = m.group(1)
    week_end = f"{e[:4]}-{e[4:6]}-{e[6:]}"
    wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    ws = wb.worksheets[0]
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    target = None
    for i, r in enumerate(rows):
        if r[1] and "二市場" in str(r[1]):
            # 同じ行が株数、次の行が金額
            if r[2] and "金額" in str(r[2]):
                target = r
            elif i + 1 < len(rows) and rows[i + 1][2] and "金額" in str(rows[i + 1][2]):
                target = rows[i + 1]
            break
    if target is None:
        raise ValueError("二市場の金額行が見つかりません")
    vals = {k: sum(num(target[c]) for c in cols) / TO_OKU for k, cols in NEW_COLS.items()}
    return week_end, vals


def write_json(df: pd.DataFrame) -> None:
    """チャート用JSON。部門ごとに累積の差引き(買越額)を円単位で持つ。

    形式: {"unit": "円", "investors": [{"id", "name", "records": [{"date", "flow"}]}]}
    最初の週の前日に0の点を置き、各週の終了日にその週までの累積額を置く。
    """
    if df.empty:
        return
    start = (pd.to_datetime(df["week_end"].iloc[0]) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
    investors = []
    for k in INVESTORS:
        cum = (df[k].astype(float) * 1e8).cumsum()  # 億円 → 円
        records = [{"date": start, "flow": 0.0}] + [
            {"date": d, "flow": round(float(v), 0)} for d, v in zip(df["week_end"], cum)
        ]
        investors.append({"id": f"investor:{k}", "name": k, "records": records})
    os.makedirs(os.path.dirname(JSON_PATH), exist_ok=True)
    with open(JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {"unit": "円", "last_week_end": df["week_end"].iloc[-1], "investors": investors},
            f, ensure_ascii=False, separators=(",", ":"),
        )


def main() -> None:
    if os.path.exists(OUT_PATH):
        df = pd.read_csv(OUT_PATH)
    else:
        df = pd.DataFrame(columns=["week_end", "source"] + INVESTORS)
    have = set(df["source"].astype(str))

    urls = list_files()
    print(f"JPXの週次ファイル: {len(urls)} 件 (取得済み {len(have)} 件)")
    new_rows = []
    for url in urls:
        name = url.rsplit("/", 1)[-1]
        if name in have:
            continue
        try:
            content = get(url)
            if name.endswith(".xls"):
                week_end, vals = parse_old(content)
            else:
                week_end, vals = parse_new(content, name)
        except Exception as e:  # 1ファイルの失敗で全体を止めない
            print(f"読み取り失敗 {name}: {e}", file=sys.stderr)
            continue
        new_rows.append({"week_end": week_end, "source": name, **{k: round(v, 2) for k, v in vals.items()}})
        time.sleep(0.3)

    if new_rows:
        df = pd.concat([df, pd.DataFrame(new_rows)], ignore_index=True)
    # 同じ週が複数あれば新しい形式(xlsx)を優先
    df["_pri"] = df["source"].astype(str).str.endswith(".xlsx").astype(int)
    df = df.sort_values(["week_end", "_pri"]).drop_duplicates("week_end", keep="last").drop(columns="_pri")
    df = df.sort_values("week_end").reset_index(drop=True)
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    df.to_csv(OUT_PATH, index=False, encoding="utf-8")
    write_json(df)
    print(f"投資部門別データ: {len(df)} 週 (新規 {len(new_rows)} 週) 最新 {df['week_end'].iloc[-1] if len(df) else '-'}")


if __name__ == "__main__":
    main()
