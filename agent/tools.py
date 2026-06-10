"""エージェントのツール定義（スキーマ）とディスパッチャ。

発注系ツールは strict: true でパラメータのスキーマ保証を行う。
web_search はサーバーサイドツールのためディスパッチ対象外（API側で実行される）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import journal_io
from broker.guards import GuardRejection

# ---------------------------------------------------------------------------
# ツールスキーマ
# ---------------------------------------------------------------------------

TOOLS: list[dict] = [
    {
        "name": "get_account",
        "description": "口座の状態（エクイティ・現金・購買力・デイトレ回数・PDTフラグ等）を取得する。",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_positions",
        "description": "現在保有している全ポジション（数量・平均取得単価・現在値・含み損益）を取得する。",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_orders",
        "description": "注文一覧を取得する。未約定のストップ/ブラケット注文の確認に使う。",
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["open", "closed", "all"],
                    "description": "デフォルトは open（未約定）",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_market_data",
        "description": (
            "複数銘柄の価格データを一括取得する（1回の呼び出しで最大10銘柄。"
            "必ずまとめて取得し、1銘柄ずつ呼ばないこと）。"
            "最新価格・OHLCVバー・テクニカル指標（日足のみ: SMA5/20、ATR14、20日平均出来高、"
            "ギャップ率、前日比）を銘柄ごとに返す。"
            "複数銘柄指定時はバーは直近5本に圧縮される（指標は全期間から計算済み）。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "symbols": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "ティッカーシンボルのリスト（例: [\"AAPL\", \"NVDA\"]）。最大10",
                },
                "timeframe": {
                    "type": "string",
                    "enum": ["1Day", "1Hour", "15Min", "5Min", "1Min"],
                    "description": "デフォルトは 1Day",
                },
                "limit": {"type": "integer", "description": "取得するバー数。デフォルト60"},
            },
            "required": ["symbols"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_news",
        "description": (
            "ニュースを取得する。symbols を指定すればその銘柄群のニュース、"
            "省略すれば市場全体の最新ニュースを返す。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "symbols": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "ティッカーのリスト。省略可",
                },
                "limit": {"type": "integer", "description": "最大件数。デフォルト10"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "screen_stocks",
        "description": (
            "市場スクリーニング。movers（値上がり/値下がり率上位）または "
            "most_actives（出来高上位）を返す。取引候補の発掘に使う。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "screen_type": {
                    "type": "string",
                    "enum": ["movers", "most_actives"],
                    "description": "デフォルトは movers",
                },
                "top": {"type": "integer", "description": "上位何件か。デフォルト10"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "place_order",
        "description": (
            "注文を発注する。take_profit_price と stop_loss_price を両方指定するとブラケット注文になり、"
            "エントリーと同時に利確・損切りがブローカー側に予約される（次のサイクルまで不在の間も"
            "ポジションが保護されるため、新規エントリーでは原則ブラケットを使うこと）。"
            "qty は端株（小数）可。qty か notional（金額指定）のどちらか一方を指定する。"
            "注意: 端株（小数qty/notional）とブラケットの併用はAlpacaに拒否されることがある。"
            "その場合は整数qtyにするか、エントリー後に別途ストップ注文を置くこと。"
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "ティッカーシンボル"},
                "side": {"type": "string", "enum": ["buy", "sell"]},
                "order_type": {
                    "type": "string",
                    "enum": ["market", "limit", "stop", "stop_limit"],
                },
                "qty": {"type": ["number", "null"], "description": "株数（小数可）。notionalと排他"},
                "notional": {"type": ["number", "null"], "description": "金額指定（USD）。qtyと排他"},
                "limit_price": {"type": ["number", "null"], "description": "limit/stop_limit用"},
                "stop_price": {"type": ["number", "null"], "description": "stop/stop_limit用"},
                "take_profit_price": {"type": ["number", "null"], "description": "ブラケットの利確指値"},
                "stop_loss_price": {"type": ["number", "null"], "description": "ブラケットの損切り逆指値"},
                "time_in_force": {"type": "string", "enum": ["day", "gtc"]},
                "reasoning": {
                    "type": "string",
                    "description": "この注文の判断理由（1〜3文。監査ログに記録される）",
                },
            },
            "required": [
                "symbol", "side", "order_type", "qty", "notional",
                "limit_price", "stop_price", "take_profit_price", "stop_loss_price",
                "time_in_force", "reasoning",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "cancel_order",
        "description": "未約定の注文をIDで取り消す。",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "reasoning": {"type": "string", "description": "取消の理由"},
            },
            "required": ["order_id", "reasoning"],
            "additionalProperties": False,
        },
    },
    {
        "name": "close_position",
        "description": "保有ポジションを成行でクローズする。qty/percentage 両方 null なら全量。",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string"},
                "qty": {"type": ["number", "null"], "description": "クローズする株数"},
                "percentage": {"type": ["number", "null"], "description": "クローズする割合（0-100）"},
                "reasoning": {"type": "string", "description": "クローズの判断理由"},
            },
            "required": ["symbol", "qty", "percentage", "reasoning"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_journal",
        "description": "トレード日誌のファイル一覧を取得する。",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "read_journal",
        "description": "トレード日誌のファイルを読む（例: strategy.md, lessons.md, daily/2026-06-10.md）。",
        "input_schema": {
            "type": "object",
            "properties": {"relpath": {"type": "string", "description": "journal/ からの相対パス"}},
            "required": ["relpath"],
            "additionalProperties": False,
        },
    },
    {
        "name": "write_journal",
        "description": (
            "トレード日誌に書き込む。strategy.md（戦略仮説）、lessons.md（教訓）、"
            "watchlist.md（監視銘柄）、daily/YYYY-MM-DD.md（日次記録）を自分で管理すること。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "relpath": {"type": "string", "description": "journal/ からの相対パス（.md のみ）"},
                "content": {"type": "string"},
                "mode": {"type": "string", "enum": ["overwrite", "append"]},
            },
            "required": ["relpath", "content"],
            "additionalProperties": False,
        },
    },
]

# OpenAI Responses API 形式のツール定義（function + 組み込みweb_search）
# web_search はOpenAI側で実行されるためディスパッチ不要。
OPENAI_TOOLS: list[dict] = [
    {
        "type": "function",
        "name": t["name"],
        "description": t["description"],
        "parameters": t["input_schema"],
        "strict": bool(t.get("strict", False)),
    }
    for t in TOOLS
] + [
    {"type": "web_search"},
]


# ---------------------------------------------------------------------------
# ディスパッチャ
# ---------------------------------------------------------------------------

@dataclass
class ToolContext:
    broker: object
    guards: object
    store: object
    settings: object
    cycle_id: int


def dispatch(name: str, args: dict, ctx: ToolContext) -> tuple[str, bool]:
    """ツールを実行し (結果文字列, is_error) を返す。例外はここで吸収してAIに返す。"""
    try:
        result = _dispatch(name, args, ctx)
        ctx.guards.record_api_success()
        return json.dumps(result, ensure_ascii=False, default=str), False
    except GuardRejection as exc:
        # 防衛ラインによる拒否はAPI障害ではないので失敗カウントしない
        return f"注文拒否（最終防衛ライン）: {exc}", True
    except ValueError as exc:
        return f"パラメータエラー: {exc}", True
    except Exception as exc:
        if name in _BROKER_API_TOOLS:
            ctx.guards.record_api_failure("alpaca", str(exc))
        return f"ツール実行エラー（{type(exc).__name__}）: {exc}", True


_BROKER_API_TOOLS = {
    "get_account", "get_positions", "get_orders", "get_market_data",
    "get_news", "screen_stocks", "place_order", "cancel_order", "close_position",
}


def _dispatch(name: str, args: dict, ctx: ToolContext):
    b = ctx.broker
    s = ctx.settings

    if name == "get_account":
        return b.get_account()
    if name == "get_positions":
        return b.get_positions()
    if name == "get_orders":
        return b.get_orders(status=args.get("status") or "open")
    if name == "get_market_data":
        symbols = args["symbols"][:10]
        multi = len(symbols) > 1
        out = {}
        for sym in symbols:
            try:
                md = b.get_market_data(
                    symbol=sym,
                    timeframe=args.get("timeframe") or "1Day",
                    limit=args.get("limit") or 60,
                )
                if multi:
                    md["bars"] = md["bars"][-5:]  # 複数銘柄時はコンテキスト節約のため圧縮
                out[sym] = md
            except Exception as exc:
                out[sym] = {"error": str(exc)}
        return out if multi else out[symbols[0]]
    if name == "get_news":
        return b.get_news(symbols=args.get("symbols"), limit=args.get("limit") or 10)
    if name == "screen_stocks":
        return b.screen_stocks(
            screen_type=args.get("screen_type") or "movers",
            top=args.get("top") or 10,
        )

    if name == "place_order":
        order_args = {k: v for k, v in args.items() if k != "reasoning" and v is not None}
        ctx.guards.validate_order(order_args)
        order = b.place_order(**order_args)
        ctx.store.log_order(ctx.cycle_id, order, args.get("reasoning", ""))
        return order

    if name == "cancel_order":
        return b.cancel_order(args["order_id"])

    if name == "close_position":
        if ctx.guards.is_halted():
            raise GuardRejection("システムは停止中（HALT）です。")
        order = b.close_position(
            args["symbol"], qty=args.get("qty"), percentage=args.get("percentage")
        )
        ctx.store.log_order(ctx.cycle_id, order, args.get("reasoning", ""))
        return order

    if name == "list_journal":
        return journal_io.list_journal(s.journal_dir)
    if name == "read_journal":
        return journal_io.read_journal(s.journal_dir, args["relpath"])
    if name == "write_journal":
        return journal_io.write_journal(
            s.journal_dir, args["relpath"], args["content"],
            mode=args.get("mode") or "overwrite",
        )

    raise ValueError(f"未知のツール: {name}")
