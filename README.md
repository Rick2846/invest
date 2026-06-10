# AI 自律トレーディングシステム

GPT-5.x が米国株を自律的に売買するエージェントシステム。Alpaca 証券の API を通じて、ニュース取得・銘柄スクリーニング・注文執行・自己記録までをすべて AI が判断・実行する。

---

## アーキテクチャ概要

```
┌─────────────────────────────────────────────────────────┐
│  スケジューラ（main.py）                                  │
│  市場時間中 30 分ごと / 寄り前1回 / 引け後1回 / 週次1回   │
└────────────────────────┬────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────────┐
│  エージェントループ（agent/loop.py）                      │
│  OpenAI Responses API  ·  previous_response_id 連結      │
│  GPT-5.5 (reasoning.effort: high)                        │
│  ┌──────────────┐  function_call  ┌──────────────────┐  │
│  │  GPT モデル  │ ──────────────▶ │   ツールディスパッチ  │  │
│  │              │ ◀────────────── │   (agent/tools.py)│  │
│  └──────────────┘  tool_output   └──────────────────┘  │
└─────────────────────────────────────────────────────────┘
                         │
          ┌──────────────┼──────────────┐
          ▼              ▼              ▼
   ┌────────────┐ ┌────────────┐ ┌────────────────┐
   │ Alpaca API │ │ OpenAI     │ │  ファイル日誌   │
   │ (broker/) │ │ web_search │ │  (journal/)    │
   └────────────┘ └────────────┘ └────────────────┘
          │
   ┌──────┴──────┐
   │  SQLite DB  │  ←── 全サイクル・注文・AI推論を記録
   │ (store/db)  │
   └─────────────┘
          │
   ┌──────┴──────┐
   │   Discord   │  ←── 売買・エラー・日次サマリーを通知
   │  (notify/)  │
   └─────────────┘
```

---

## ディレクトリ構成

```
.
├── main.py              # エントリーポイント。スケジューラ・CLI
├── config.py            # 設定読み込み（.env → Settings dataclass）
├── journal_io.py        # ジャーナル読み書き（パストラバーサル防止付き）
├── requirements.txt     # 依存ライブラリ
│
├── agent/
│   ├── loop.py          # OpenAI Responses API エージェントループ本体
│   ├── prompts.py       # システムプロンプト（凍結固定文字列、キャッシュ対象）
│   └── tools.py         # ツール定義スキーマ + ディスパッチャ
│
├── broker/
│   ├── alpaca_client.py # alpaca-py SDK ラッパー（全メソッドが JSON 返却）
│   └── guards.py        # 最終防衛ライン（サーキットブレーカー・注文検証）
│
├── store/
│   └── db.py            # SQLite: cycles / orders / trades / events テーブル
│
└── notify/
    └── discord.py       # Discord Webhook 通知
```

---

## エージェントの動作フロー

### 1サイクルの流れ（30分ごと）

```
main.py: run_one_cycle()
  │
  ├─ 1. サーキットブレーカーチェック
  │      当日始値から -20% 以上の損失 → 全決済 + HALT ファイル作成 + Discord 通知
  │
  ├─ 2. コンテキスト組み立て（build_context）
  │      ├─ 口座情報（エクイティ・現金・購買力・デイトレ回数）
  │      ├─ 保有ポジション一覧
  │      ├─ 未約定注文一覧（ブラケット損切りレッグも含む）
  │      ├─ 直近3サイクルのサマリー
  │      └─ ジャーナル抜粋（strategy.md / 今日の日次記録）
  │
  ├─ 3. エージェントループ（agent/loop.py: run_cycle）
  │      ├─ OpenAI Responses API に context_text を投入
  │      ├─ モデルがツールを呼ぶたびに dispatch() で実行 → 結果を返す
  │      ├─ ツール呼び出しがなくなるまでループ（最大 50 回 API 呼び出し）
  │      ├─ ツール上限 25 回に達したら「終了してください」と伝える
  │      └─ previous_response_id で推論コンテキストを前回から引き継ぐ
  │
  ├─ 4. 結果をDBに記録（store/db.py: finish_cycle）
  │      全トランスクリプト・トークン使用量・コスト・サイクルタイプを保存
  │
  └─ 5. Discord に通知（notify/discord.py）
         サイクルサマリー + コスト + ツール呼び出し回数
```

### サイクルタイプ

| タイプ | タイミング | AI への指示 |
|--------|-----------|-------------|
| `premarket` | 市場オープン 35 分前 | 今日の作戦立案・ウォッチリスト整理 |
| `regular` | 市場時間中 30 分ごと | 通常の相場観察・売買判断 |
| `closing` | 引け後（次のクローズ後 1 時間以内） | 本日の振り返り・ジャーナル更新 |
| `weekly_review` | 土曜日 | 週次パフォーマンスレビュー・戦略修正 |

---

## AI が使えるツール一覧

| ツール名 | 概要 |
|---------|------|
| `get_account` | 口座情報（エクイティ・PDT フラグ・デイトレ回数等） |
| `get_positions` | 保有ポジション一覧 |
| `get_orders` | 未約定注文一覧（ブラケットの held レッグも含む） |
| `get_market_data` | 複数銘柄の OHLCV + テクニカル指標（最大 10 銘柄一括） |
| `get_news` | 銘柄別または市場全体のニュース（Alpaca News API） |
| `screen_stocks` | 値上がり/値下がり上位・出来高上位スクリーニング |
| `place_order` | 成行・指値・逆指値・ブラケット注文の発注 |
| `cancel_order` | 注文の取消 |
| `close_position` | ポジションのクローズ（全量・部分） |
| `list_journal` | ジャーナルファイル一覧 |
| `read_journal` | ジャーナルファイルの読み込み |
| `write_journal` | ジャーナルファイルへの書き込み |
| `web_search` | OpenAI サーバーサイドのリアルタイム Web 検索 |

**バッチ取得の強制**: `get_market_data` は 1 回の呼び出しで最大 10 銘柄を取得できる。1 銘柄ずつ呼ぶと 25 回のツール上限をほぼ使い切るため、システムプロンプトで複数銘柄の一括取得を強制している。

---

## 最終防衛ライン（ハードコード）

AI の判断とは独立して、コードが強制する 3 つのガード（`broker/guards.py`）:

| ガード | 条件 | 動作 |
|--------|------|------|
| **サーキットブレーカー** | 当日始値比エクイティ -20% | 全ポジション成行決済 → HALT ファイル作成 → Discord 通知 |
| **注文サイズ検証** | 注文想定額 > 口座エクイティ | 注文拒否（`GuardRejection` 例外） |
| **API 障害閾値** | Alpaca/OpenAI 連続 3 回失敗 | 新規注文ブロック → Discord 通知 |

**HALT ファイル**: `HALT` ファイルが存在するとシステムは起動しない。人間がファイルを削除するまで再開不可（バグ・暴走からの回復手段）。

---

## AI の記憶システム（ジャーナル）

AI はファイルベースのジャーナルを自分で読み書きして、サイクル間の記憶を維持する:

```
journal/
├── strategy.md        # 現在の戦略仮説・自己評価
├── lessons.md         # 損失・失敗から学んだ教訓
├── watchlist.md       # 監視中の銘柄とその理由
└── daily/
    └── YYYY-MM-DD.md  # 日次記録（寄り前に計画、日中に追記、引け後に振り返り）
```

毎サイクルの開始時、`strategy.md` と当日の日次記録がコンテキストに自動注入される。

---

## コスト設計

| モデル | Input $/1M | Cached $/1M | Output $/1M | 1サイクル目安 |
|--------|-----------|------------|------------|-------------|
| gpt-5.5 | $5.00 | $0.50 | $30.00 | ~$0.15 |
| gpt-5.4-mini | $0.75 | $0.075 | $4.50 | ~$0.06 |
| gpt-5.4-nano | $0.20 | $0.02 | $1.25 | ~$0.02 |

- システムプロンプトは固定文字列のためキャッシュされ、繰り返し呼び出しはキャッシュ価格（1/10）が適用される
- 1 日 15 サイクル程度 → **月 $20〜50 程度**（gpt-5.4-mini 使用時）

---

## セットアップ

### 前提条件

- Python 3.11+
- Alpaca 証券口座（Paper または Live）
- OpenAI API キー（GPT-5.x アクセス付き）
- Discord Webhook URL（任意）

### インストール

```bash
pip install -r requirements.txt
```

### 環境変数設定

`.env.example` をコピーして `.env` を作成し、各値を設定する:

```bash
cp .env.example .env
```

```env
ALPACA_API_KEY=your_alpaca_key
ALPACA_API_SECRET=your_alpaca_secret
ALPACA_PAPER=true          # Paper 口座なら true、Live なら false
OPENAI_API_KEY=your_openai_key
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...  # 任意

MODEL=gpt-5.4-mini         # gpt-5.5 / gpt-5.4-mini / gpt-5.4-nano
CYCLE_INTERVAL_MINUTES=30  # 任意（デフォルト 30）
MAX_TOOL_CALLS_PER_CYCLE=25 # 任意（デフォルト 25）
```

### 実行

```bash
# 接続確認（オプションで $5 テスト売買）
python3 main.py smoke-test

# 1 サイクルだけ実行
python3 main.py once

# 常駐実行（市場時間中自動スケジュール）
python3 main.py run

# サイクルタイプを指定して 1 回だけ実行
python3 main.py once premarket
python3 main.py once regular
python3 main.py once closing
python3 main.py once weekly_review
```

### Mac でスリープを防ぐ

```bash
caffeinate -i python3 main.py run
```

---

## 技術詳細

### OpenAI Responses API + Function Calling

`agent/loop.py` は OpenAI の Responses API を使ったマニュアルエージェントループを実装している:

```python
# ツール呼び出しがなくなるまでループ
for _ in range(_MAX_ITERATIONS):
    response = client.responses.create(
        model=model,
        instructions=SYSTEM_PROMPT,  # キャッシュされる固定プロンプト
        input=input_items,
        previous_response_id=prev_response_id,  # 推論コンテキストを引き継ぐ
        tools=OPENAI_TOOLS,
        reasoning={"effort": "high"},
    )
    
    function_calls = [item for item in response.output if item.type == "function_call"]
    if not function_calls:
        break  # 終了
    
    # ツール実行 → 結果をフィードバック
    input_items = [{"type": "function_call_output", "call_id": fc.call_id, "output": ...}]
    prev_response_id = response.id  # 次のループで推論コンテキストを引き継ぐ
```

### ブラケット注文の可視化

Alpaca では、ブラケット注文の損切りレッグは `held` ステータスになり、通常の `open` クエリでは見えない。そのまま使うと AI が「ポジションが保護されていない」と誤認して重複注文を置いてしまう。

対策として `get_orders("open")` は `nested=True` + 全ステータスで取得し、`_ACTIVE_STATUSES`（`held` を含む）でクライアント側フィルタリングを行う:

```python
_ACTIVE_STATUSES = {
    "new", "accepted", "held", "pending_new", "partially_filled",
    "accepted_for_bidding", "pending_replace", "calculated",
}
```

### PDT ルール対応

$25,000 未満の口座は 5 営業日以内のデイトレードが 3 回に制限される（米国 FINRA 規制）。これはコードで強制するのではなく、システムプロンプトで AI に知識として与え、`daytrade_count` を確認した上で AI 自身が判断する設計になっている。

---

## ライセンス

MIT

---

## 注意事項

- このシステムは実際の資金を取引します。Paper モード（`ALPACA_PAPER=true`）で十分に検証してから Live に移行してください
- AI の判断に誤りが含まれる可能性があります。サーキットブレーカーが発動した場合は Discord 通知を確認し、HALT ファイルを削除する前に状況を判断してください
- API コストが発生します。予算に応じてモデルを選択してください
