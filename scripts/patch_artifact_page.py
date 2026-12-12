"""
Claude Artifact版のページ本体(index.html)に「投資部門別 累積買越額」チャートを
組み込む。すでに組み込まれていれば何もしない(何度実行しても同じ結果になる)。

Artifactのページ本体は別の経路で古い版に上書きされることがあるため、
日次のArtifact更新時に公開中の index.html をこのスクリプトに通してから公開する。

使い方: python3 scripts/patch_artifact_page.py <index.html>
終了コード: 0 = 変更した / 3 = すでに組み込み済み(変更なし) / 1 = 想定外の形で組み込めない
"""
import sys

MARKER = "renderInvestorChart"

FUNC = '''
  // 投資部門別売買状況(JPX公表の実データ・週次・市場全体)。推定値ではない。
  let investorData = null;
  async function renderInvestorChart(container, rebase) {
    try {
      if (!investorData) investorData = await fetchJson("data/investor_flows.json");
    } catch (e) {
      return; // データが無い場合は表示しない
    }
    const entries = investorData.investors.map((inv) => ({ id: inv.id, name: inv.name, records: inv.records }));
    renderMultiLineChart(
      container,
      `実際の資金の動き: 投資部門別 累積買越額(JPX公表・週次・市場全体、〜${investorData.last_week_end})`,
      entries, "flow", rebase, null
    );
    const note = document.createElement("p");
    note.className = "chart-note";
    note.textContent =
      "日本取引所グループ(JPX)の「投資部門別売買状況」(東証・名証の二市場、資本金30億円以上の取引参加者)の" +
      "買い−売りを週ごとに積み上げた実データです。上の業種別の指数(値動きと売買代金からの推定)とは違い、" +
      "誰が実際に買い越し/売り越したかを表しますが、業種別・銘柄別の内訳はありません。凡例をクリックで表示切替。";
    container.lastElementChild.appendChild(note);
  }

  async function renderTop() {'''

CALL_OLD = '''      path = [path[0], { id: nodeId, name: node.name }];
      render();
    });
  }

  async function renderSector'''

CALL_NEW = '''      path = [path[0], { id: nodeId, name: node.name }];
      render();
    });
    await renderInvestorChart(chartArea, true);
  }

  async function renderSector'''

CSS_ANCHOR = ".page-footer a { color: var(--series-1); }"
CSS = CSS_ANCHOR + "\n.chart-note { font-size: 11px; line-height: 1.6; color: var(--text-secondary); margin: 8px 0 0; }"


def main() -> int:
    path = sys.argv[1]
    s = open(path, encoding="utf-8").read()
    if MARKER in s:
        print("組み込み済み(変更なし)")
        return 3
    for needle in ("  async function renderTop() {", CALL_OLD, CSS_ANCHOR):
        if s.count(needle) != 1:
            print(f"想定した箇所が見つかりません: {needle[:40]!r}", file=sys.stderr)
            return 1
    s = s.replace("  async function renderTop() {", FUNC, 1)
    s = s.replace(CALL_OLD, CALL_NEW, 1)
    s = s.replace(CSS_ANCHOR, CSS, 1)
    open(path, "w", encoding="utf-8").write(s)
    print("投資部門別チャートを組み込みました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
