"""
data/universe.csv に載っている全銘柄について、Yahoo!ファイナンスの非公式チャートAPIから
日次OHLCV(始値・高値・安値・終値・出来高)を取得し、銘柄ごとに data/prices/{code}.csv
として保存(または追記)する。

(補足: 当初はstooq.comを使う設計だったが、GitHub Actionsのランナー(データセンターの
固定IPレンジ)からのアクセスが極端に遅い/タイムアウトする問題が判明したため、
Yahoo!ファイナンスのチャートAPIに切り替えた。)

銘柄ごとに「保存済みの最終日の REFETCH_DAYS 日前」から取得するため、常に再開可能(resumable)。
直近の保存済みの日も取り直し、途中の値で保存された日を直す(要求の回数は変わらない)。
分割の疑いや、値のおかしさがあるときは、保存済みの値に触らず新しい日だけ足す。
当日分は日本時間 SETTLED_HOUR 時を過ぎるまで保存しない(GitHub の予約が遅れて取引時間中に
動くと、途中の値が確定値として残ってしまうため)。
初回実行でファイルが無い銘柄は過去 BACKFILL_YEARS 年分をまとめて取得する。
保存済みが YOUNG_ROWS 日未満の銘柄も同じ期間を取り、抜けている日を足す(上場直後は初回の取得で
最新の日しか返らないことがあり、そのままだと前の日が抜けたままになるため。要求の回数は変わらない)。
--mode は完了時のログ表示のためだけの区別で、取得ロジック自体は同じ。

GIT_CHECKPOINT_COMMIT=1 が設定されている場合(GitHub Actions上でのみ想定)、
CHECKPOINT_INTERVAL銘柄ごとに取得済み分をコミット・pushする。銘柄数が多い
初回バックフィルが途中で失敗・タイムアウトしても、次回実行時に続きから
再開できるようにするための保険。
"""
import argparse
import datetime as dt
import os
import subprocess
import time

import numpy as np
import pandas as pd
import requests

UNIVERSE_PATH = "data/universe.csv"
PRICES_DIR = "data/prices"

BACKFILL_YEARS = 14
REQUEST_INTERVAL_SECONDS = 0.3
REQUEST_TIMEOUT_SECONDS = 15
MAX_RETRIES = 2
CHECKPOINT_INTERVAL = 100
JST = dt.timezone(dt.timedelta(hours=9))
SETTLED_HOUR = 17  # 当日の値が固まったとみなす時刻(日本時間。取引終了は15:30、配信は約20分遅れ)
REFETCH_DAYS = 30  # 保存済みの最終日から何日さかのぼって取り直すか
YOUNG_ROWS = 60  # 保存済みがこの日数より少ない銘柄は、前の日や途中の日の抜けも埋める
SPLIT_MARGIN_DAYS = 3  # 分割の記録日は前後にずれることがあるので、この日数だけ余分に空けてから直す
SAME_CLOSE = 0.003     # 終値が「合っている」とみなす差
BIG_CLOSE = 0.03       # これより大きい終値の差は、分割調整の違いの疑いも調べる
PRICE_COLS = ["Open", "High", "Low", "Close"]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}


def yahoo_chart_url(code: str) -> str:
    return f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.T"


def settled_date(now: dt.datetime | None = None) -> dt.date:
    """値が固まっている最も新しい日(日本時間。休日かどうかは見ない)。"""
    now = (now or dt.datetime.now(JST)).astimezone(JST)
    return now.date() if now.hour >= SETTLED_HOUR else now.date() - dt.timedelta(days=1)


def parse_splits(result: dict) -> list[tuple[str, float]] | None:
    """分割の一覧 [(日付, 1株が何株になったか)]。読み取れないときは None(=分割の有無が不明)。"""
    try:
        out = []
        for s in ((result.get("events") or {}).get("splits") or {}).values():
            num, den = float(s["numerator"]), float(s["denominator"])
            day = dt.datetime.fromtimestamp(s["date"], tz=dt.timezone.utc).astimezone(JST)
            out.append((day.strftime("%Y-%m-%d"), num / den))
        return sorted(out)
    except (AttributeError, KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError, OSError):
        return None


def days_to_fix(a: np.ndarray, b: np.ndarray, dates: list[str],
                splits: list[tuple[str, float]] | None) -> list[int]:
    """保存済み a と取り直し b (行=日、列=始値・高値・安値・終値・出来高) から、直してよい行の番号を返す。
    CSV は分割をさかのぼって調整しない「当時の値」で、分割日の段差を別の処理が手がかりにしている。
    そのため、分割の疑いが少しでもあれば触らない。"""
    if splits is None:
        return []
    skip = 0
    if splits:  # 最後の分割から数日たった後だけを見る(それより前は調整の有無が混ざる)
        start = (dt.date.fromisoformat(splits[-1][0]) + dt.timedelta(days=SPLIT_MARGIN_DAYS)).isoformat()
        skip = sum(d <= start for d in dates)
        a, b, dates = a[skip:], b[skip:], dates[skip:]
    n = len(dates)
    if n == 0:
        return []
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio, vol_ratio = b[:, 3] / a[:, 3], b[:, 4] / a[:, 4]
    gap = np.abs(ratio - 1)
    big = ~(gap <= BIG_CLOSE)
    # 記録のない分割の疑い: 大きな差が同じ倍率で2日以上ある / 半分を超える日で値が違う
    r = np.sort(ratio[big & np.isfinite(ratio)])
    if (np.diff(r) <= 0.005 * r[:-1]).any() or (~(gap <= SAME_CLOSE)).sum() * 2 > n:
        return []
    vol_off = ~(np.abs(vol_ratio - 1) <= 0.2) & ~((a[:, 4] == 0) & (b[:, 4] == 0))
    if vol_off.sum() * 2 > n:
        return []
    out = []
    leading = True
    for i in range(n):
        leading = leading and bool(big[i] or vol_off[i])
        if leading:
            continue  # 期間の先頭から続く大きな差は、分割調整の違いと区別できない
        o, h, low, c, v = b[i]
        if not (np.isfinite(b[i]).all() and min(o, h, low, c) > 0 and low <= min(o, c) and h >= max(o, c)):
            continue
        if not v > a[i, 4] * 1.001:
            continue  # 途中の値なら出来高は確定値より少ないはず。増えていない日は途中の値ではない
        if big[i]:
            near = [a[j, 3] for j in (i - 1, i + 1) if 0 <= j < n]
            if any(not abs(c / x - 1) <= 0.35 for x in near):
                continue  # 前後の日とつながらない値は使わない
        out.append(skip + i)
    return out


def merge(old: pd.DataFrame, new: pd.DataFrame,
          splits: list[tuple[str, float]] | None) -> tuple[pd.DataFrame, int]:
    """保存済み old に新しい日を足し、途中の値で保存された日を直す。-> (結果, 直した日数)。old の日付は消さない。"""
    cols = PRICE_COLS + ["Volume"]
    old = old.drop_duplicates(subset="Date").set_index("Date").sort_index()
    new = new.drop_duplicates(subset="Date").set_index("Date").sort_index()
    new[cols] = new[cols].astype(float)
    result = old.copy()
    result[cols] = result[cols].astype(float)
    both = old.index.intersection(new.index)
    fix = days_to_fix(result.loc[both, cols].to_numpy(), new.loc[both, cols].to_numpy(), list(both), splits)
    for i in fix:
        result.loc[both[i], cols] = new.loc[both[i], cols]

    added = new.loc[new.index > old.index.max()] if len(old) else new
    result = pd.concat([result, added[cols]])
    if result["Volume"].notna().all():
        result["Volume"] = result["Volume"].round().astype("int64")
    result.index.name = "Date"
    return result.reset_index(), len(fix)


def fill_gaps(kept: pd.DataFrame, new: pd.DataFrame, old_dates: list[str],
              splits: list[tuple[str, float]] | None) -> tuple[pd.DataFrame, int]:
    """保存済みの最終日より前で抜けている日を new から足す。-> (結果, 足した日数)。すでにある日は変えない。
    分割があるか不明のとき、保存済みの日と値が合わないときは、調整の違いが混ざるので足さない。"""
    if splits is None or splits or not old_dates:
        return kept, 0
    cols = PRICE_COLS + ["Volume"]
    a = kept.set_index("Date")
    b = new.drop_duplicates(subset="Date").set_index("Date")[cols].astype(float)
    both = b.index.intersection(old_dates)
    if len(both) == 0:
        return kept, 0
    off = (b.loc[both, "Close"] / a.loc[both, "Close"] - 1).abs()
    if not (off <= BIG_CLOSE).all() or (off > SAME_CLOSE).sum() * 2 > len(both):
        return kept, 0
    add = b[(b.index < max(old_dates)) & ~b.index.isin(a.index)]
    good = (np.isfinite(add).all(axis=1) & (add[PRICE_COLS] > 0).all(axis=1) & (add["Volume"] >= 0)
            & (add["Low"] <= add[["Open", "Close"]].min(axis=1)) & (add["High"] >= add[["Open", "Close"]].max(axis=1)))
    add = add[good]
    if add.empty:
        return kept, 0
    if pd.api.types.is_integer_dtype(a["Volume"]):
        add = add.assign(Volume=add["Volume"].round().astype("int64"))
    result = pd.concat([a, add]).sort_index()
    result.index.name = "Date"
    return result.reset_index(), len(add)


def fetch_yahoo(code: str, period1: int, period2: int) -> pd.DataFrame | None:
    params = {"period1": period1, "period2": period2, "interval": "1d", "events": "split"}
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.get(
                yahoo_chart_url(code), params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT_SECONDS
            )
            if resp.status_code == 404:
                return None  # 上場廃止・コード不正など
            resp.raise_for_status()
            data = resp.json()
            result = (data.get("chart") or {}).get("result")
            if not result:
                return None
            result = result[0]
            timestamps = result.get("timestamp")
            if not timestamps:
                return None
            quote = result["indicators"]["quote"][0]
            df = pd.DataFrame({
                "Date": pd.to_datetime(timestamps, unit="s", utc=True)
                    .tz_convert("Asia/Tokyo").strftime("%Y-%m-%d"),
                "Open": quote.get("open"),
                "High": quote.get("high"),
                "Low": quote.get("low"),
                "Close": quote.get("close"),
                "Volume": quote.get("volume"),
            })
            df = df.dropna(subset=["Close"]).reset_index(drop=True)
            df.attrs["splits"] = parse_splits(result)
            return df
        except (requests.RequestException, ValueError, KeyError):
            if attempt == MAX_RETRIES:
                return None
            time.sleep(1.5 * attempt)
    return None


def existing_last_date(code: str) -> tuple[str | None, int]:
    """-> (保存済みの最終日, 保存済みの日数)"""
    path = os.path.join(PRICES_DIR, f"{code}.csv")
    if not os.path.exists(path):
        return None, 0
    df = pd.read_csv(path)
    if df.empty:
        return None, 0
    return str(df["Date"].max()), df["Date"].nunique()


def save(code: str, new_df: pd.DataFrame, splits: list[tuple[str, float]] | None) -> tuple[int, int]:
    """-> (値を直した日数, 抜けを埋めた日数)"""
    path = os.path.join(PRICES_DIR, f"{code}.csv")
    fixed = filled = 0
    if os.path.exists(path):
        old_df = pd.read_csv(path, float_precision="round_trip")
        rows = old_df["Date"].nunique()
        recent = new_df
        if 0 < rows < YOUNG_ROWS:  # 値の直しは、ほかの銘柄と同じく直近の日だけを対象にする
            since = dt.date.fromisoformat(str(old_df["Date"].max())) - dt.timedelta(days=REFETCH_DAYS)
            recent = new_df[new_df["Date"] >= since.isoformat()]
        combined, fixed = merge(old_df, recent, splits)
        if 0 < rows < YOUNG_ROWS:
            combined, filled = fill_gaps(combined, new_df, list(old_df["Date"].dropna().unique()), splits)
        if fixed == 0 and len(combined) == rows:
            return 0, 0
    else:
        combined = new_df.sort_values("Date")
    combined.to_csv(path, index=False, encoding="utf-8")
    return fixed, filled


def checkpoint_commit(progress_note: str) -> None:
    if os.environ.get("GIT_CHECKPOINT_COMMIT") != "1":
        return
    subprocess.run(["git", "add", "data/universe.csv", "data/prices"], check=False)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet"])
    if diff.returncode == 0:
        return  # 変更なし
    subprocess.run(["git", "commit", "-m", f"途中経過を保存: {progress_note}"], check=False)
    subprocess.run(["git", "push"], check=False)


def to_unix(d: dt.date) -> int:
    return int(dt.datetime.combine(d, dt.time.min, tzinfo=dt.timezone.utc).timestamp())


def run(mode: str, limit: int | None = None) -> None:
    os.makedirs(PRICES_DIR, exist_ok=True)
    universe = pd.read_csv(UNIVERSE_PATH, dtype={"code": str})
    codes = universe["code"].tolist()
    if limit:
        codes = codes[:limit]

    settled = settled_date()  # 途中で17時をまたいでも銘柄ごとに最終日が変わらないよう、最初に1回だけ決める
    ok, up_to_date, empty = 0, 0, 0
    fixed_stocks, fixed_days = 0, 0
    filled_stocks, filled_days = 0, 0
    start_time = time.monotonic()

    for i, code in enumerate(codes, start=1):
        last, rows = existing_last_date(code)
        if last is None:
            start_date = settled - dt.timedelta(days=365 * BACKFILL_YEARS)
        else:
            last_date = dt.datetime.strptime(last, "%Y-%m-%d").date()
            if last_date >= settled:
                up_to_date += 1
                continue
            start_date = last_date - dt.timedelta(days=REFETCH_DAYS)
            if rows < YOUNG_ROWS:
                start_date = settled - dt.timedelta(days=365 * BACKFILL_YEARS)

        df = fetch_yahoo(code, to_unix(start_date), to_unix(settled + dt.timedelta(days=1)))
        splits = []
        if df is not None:
            splits = df.attrs.get("splits")
            df = df[df["Date"] <= settled.isoformat()]  # 固まっていない当日分は捨てる
        if df is None or df.empty:
            empty += 1
        else:
            n, filled = save(code, df, splits)
            fixed_stocks += n > 0
            fixed_days += n
            filled_stocks += filled > 0
            filled_days += filled
            ok += 1

        if i % 50 == 0:
            elapsed = time.monotonic() - start_time
            print(
                f"進捗({mode}): {i}/{len(codes)} (取得 {ok} / 更新済み {up_to_date} / データなし {empty}) "
                f"経過{elapsed:.0f}秒 (1件あたり平均{elapsed / i:.2f}秒)",
                flush=True,
            )

        if i % CHECKPOINT_INTERVAL == 0:
            checkpoint_commit(f"{i}/{len(codes)} 銘柄処理済み")

        time.sleep(REQUEST_INTERVAL_SECONDS)

    checkpoint_commit(f"{len(codes)}/{len(codes)} 銘柄処理済み(完了)")
    print(f"直近{REFETCH_DAYS}日の取り直しで値を直した: {fixed_stocks} 銘柄・のべ {fixed_days} 日")
    print(f"保存済みが少ない銘柄の抜けを埋めた: {filled_stocks} 銘柄・のべ {filled_days} 日")
    print(f"完了({mode}): 取得 {ok} / 更新済み {up_to_date} / データなし {empty} (全 {len(codes)} 銘柄)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["backfill", "update"], default="update")
    parser.add_argument("--limit", type=int, default=None, help="動作確認用に先頭N銘柄だけ処理する")
    args = parser.parse_args()
    run(args.mode, limit=args.limit)
