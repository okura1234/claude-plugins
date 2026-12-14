# 発火率の eval スイート

説明文（description）を変えた時に、「呼ばれるべき言い方で呼ばれるか／関係ない話で呼ばれないか」を測るためのもの。

- `fires/` 呼ばれるべき言い方 15本（grader: `skill-fired` ＝ Skill ツールで amedas-rain が1回以上呼ばれた）
- `ignores/` 呼ばれてはいけない言い方 8本（grader: `skill-not-fired` ＝ 1回も呼ばれていない）

実行（リポジトリの直下で）:

プラグインのフォルダ（`plugins/amedas-rain/`）には利用者に配る物だけを置き、開発用のこの試験はその外に置いている。`claude plugin eval` はプラグインの中の evals しか読まないので、一時フォルダで組み合わせて回す。

```bash
T=$(mktemp -d)
cp -r plugins/amedas-rain "$T/"
cp -r evals/amedas-rain "$T/amedas-rain/evals"
claude plugin eval "$T/amedas-rain" --ablation none            # 全部
claude plugin eval "$T/amedas-rain" --ablation none --tag should-fire
```

- 見ているのは「スキルが選ばれたか」だけ。Bash を許可していないのでスクリプトは実行されず、気象庁への通信も起きない。
- `--ablation none` を付けるのは、`tool: Skill` の grader がプラグインなしとの比較では採点から外れるため（付けないと表示だけになる）。
- 結果は一時フォルダの `amedas-rain/evals/results/` に出る（リポジトリには残らない）。
