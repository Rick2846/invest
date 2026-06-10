"""AIエージェント自律トレーディングシステム — エントリポイント。

使い方:
  python3 main.py run         # 常駐運用（市場時間中 15〜30分ごとにサイクル実行）
  python3 main.py once [type] # 1サイクルだけ実行（type: regular|premarket|closing|weekly_review）
  python3 main.py smoke-test  # 接続確認（口座取得 + $5のテスト売買。要確認入力）
"""

from __future__ import annotations

import json
import sys
import time
import traceback
from datetime import datetime, timedelta

import openai

import journal_io
from agent.loop import run_cycle, transcript_to_json
from agent.tools import ToolContext
from broker.alpaca_client import AlpacaBroker
from broker.guards import Guards
from config import PROJECT_ROOT, Settings, load_settings
from notify.discord import notify
from store.db import TradeStore

_STATE_PATH = PROJECT_ROOT / "state.json"
_PREMARKET_LEAD_MIN = 35  # 寄り付き何分前にプレマーケットサイクルを走らせるか

_CYCLE_INSTRUCTIONS = {
    "regular": (
        "通常サイクルです。まず保有ポジションと未約定注文の状態を確認し、"
        "次に市場の状況（ニュース・スクリーナー・気になる銘柄）を確認して、"
        "必要な行動を取ってください。行動しないという判断も歓迎されます。"
    ),
    "premarket": (
        "プレマーケットサイクルです（市場はまだ開いていません）。"
        "前日からのニュース・プレマーケットの動き・本日の決算予定を調査し、"
        "本日の作戦を daily/{date}.md に書いてください。"
        "寄り付きに向けた指値・ブラケット注文を置くことは可能です。"
    ),
    "closing": (
        "クロージングサイクルです（市場は閉まりました）。本日の全取引を振り返り、"
        "daily/{date}.md に振り返りを追記してください。判断の妥当性を自己評価し、"
        "教訓があれば lessons.md を、戦略の修正があれば strategy.md を更新してください。"
        "オーバーナイトで持ち越すポジションがあれば、その根拠と保護注文の状態を明記してください。"
    ),
    "weekly_review": (
        "週次レビューセッションです。コンテキストに含まれる今週の全トレードと"
        "サイクル履歴を分析し、(1) 週間成績の集計、(2) うまくいった判断・いかなかった判断の分析、"
        "(3) strategy.md と lessons.md の更新、(4) 口座オーナー向けの週次レポート"
        "（最終サマリーとして出力。Discordに送信されます）を行ってください。"
    ),
}


# ---------------------------------------------------------------------------
# 状態ファイル（再起動への耐性）
# ---------------------------------------------------------------------------

def _load_state() -> dict:
    if _STATE_PATH.exists():
        try:
            return json.loads(_STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_state(state: dict) -> None:
    _STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# トレーダー本体
# ---------------------------------------------------------------------------

class Trader:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.broker = AlpacaBroker(
            settings.alpaca_api_key, settings.alpaca_api_secret, paper=settings.alpaca_paper
        )
        self.store = TradeStore(settings.db_path)
        self.guards = Guards(settings, self.broker, self.store)
        self.client = openai.OpenAI(api_key=settings.openai_api_key)
        self.state = _load_state()

    # -- コンテキスト構築 ------------------------------------------------

    def build_context(self, cycle_type: str, et_date: str, extra: str = "") -> str:
        account = self.broker.get_account()
        positions = self.broker.get_positions()
        open_orders = self.broker.get_orders("open")
        recent = self.store.recent_cycle_summaries(3)

        journal_parts = []
        for relpath in ("strategy.md", "lessons.md", "watchlist.md", f"daily/{et_date}.md"):
            text = journal_io.read_journal(self.settings.journal_dir, relpath)
            journal_parts.append(f"--- journal/{relpath} ---\n{text[:4000]}")

        parts = [
            f"# サイクル開始（{cycle_type}）",
            f"現在の市場日付（ET）: {et_date}",
            _CYCLE_INSTRUCTIONS[cycle_type].format(date=et_date),
            f"\n## 口座状態\n{json.dumps(account, ensure_ascii=False)}",
            f"\n## 保有ポジション\n{json.dumps(positions, ensure_ascii=False)}",
            f"\n## 未約定注文\n{json.dumps(open_orders, ensure_ascii=False)}",
            f"\n## 直近サイクルのサマリー（古い順ではなく新しい順）\n"
            + json.dumps(recent, ensure_ascii=False),
            f"\n## ジャーナル\n" + "\n\n".join(journal_parts),
        ]
        if extra:
            parts.append(f"\n## 追加コンテキスト\n{extra}")
        return "\n".join(parts)

    # -- サイクル実行 ----------------------------------------------------

    def run_one_cycle(self, cycle_type: str) -> None:
        s = self.settings
        if self.guards.is_halted():
            print("[trader] HALT中のためサイクルをスキップします。")
            return

        clock = self.broker.get_clock()
        et_date = clock["timestamp"][:10]

        account = self.broker.get_account()
        equity = float(account["equity"])

        # 日付が変わったら当日開始エクイティを記録（サーキットブレーカーの基準）
        if self.state.get("equity_date") != et_date:
            self.state["equity_date"] = et_date
            self.state["day_start_equity"] = equity
            _save_state(self.state)
        self.guards.set_day_start_equity(self.state["day_start_equity"])

        if self.guards.check_circuit_breaker(equity):
            return

        extra = ""
        if cycle_type == "weekly_review":
            week_start = (
                datetime.fromisoformat(clock["timestamp"]) - timedelta(days=7)
            ).isoformat()
            trades = self.store.all_trades()
            cycles = self.store.cycles_between(week_start, clock["timestamp"])
            extra = (
                f"今週のサイクル数: {len(cycles)}\n"
                f"全トレード履歴:\n{json.dumps(trades, ensure_ascii=False)}"
            )

        cycle_id = self.store.start_cycle(cycle_type, equity)
        ctx = ToolContext(
            broker=self.broker, guards=self.guards, store=self.store,
            settings=s, cycle_id=cycle_id,
        )

        print(f"[trader] サイクル開始: {cycle_type} (id={cycle_id}, equity=${equity:,.2f})")
        try:
            result = run_cycle(
                client=self.client,
                model=s.model,
                context_text=self.build_context(cycle_type, et_date, extra),
                ctx=ctx,
                max_tool_calls=s.max_tool_calls_per_cycle,
            )
        except Exception as exc:
            self.store.log_event("error", f"サイクル失敗（{cycle_type}）: {exc}")
            self.store.finish_cycle(cycle_id, equity, f"エラー: {exc}", "", {}, 0.0)
            notify(s.discord_webhook_url, "❌ サイクル実行エラー",
                   f"{cycle_type}: {exc}", level="error")
            traceback.print_exc()
            return

        equity_end = None
        try:
            equity_end = float(self.broker.get_account()["equity"])
        except Exception:
            pass

        self.store.finish_cycle(
            cycle_id, equity_end, result.summary,
            transcript_to_json(result.transcript), result.token_usage, result.api_cost,
        )
        print(
            f"[trader] サイクル完了: tool_calls={result.tool_calls} "
            f"cost=${result.api_cost} stop={result.stop_reason}"
        )

        titles = {
            "regular": "📊 サイクル完了",
            "premarket": "🌅 プレマーケット作戦",
            "closing": "🌇 本日の振り返り",
            "weekly_review": "📈 週次レビュー",
        }
        footer = (
            f"\n\n-# equity: ${equity_end:,.2f} / cost: ${result.api_cost} "
            f"/ tools: {result.tool_calls}" if equity_end else ""
        )
        level = "success" if cycle_type == "weekly_review" else "info"
        notify(s.discord_webhook_url, titles[cycle_type],
               (result.summary or "（サマリーなし）") + footer, level=level)

    # -- スケジューラ ----------------------------------------------------

    def run_forever(self) -> None:
        s = self.settings
        print(f"[trader] 常駐モード開始（model={s.model}, paper={s.alpaca_paper}, "
              f"interval={s.cycle_interval_minutes}min）")
        notify(s.discord_webhook_url, "🤖 トレーダー起動",
               f"モデル: {s.model} / {'Paper' if s.alpaca_paper else 'Live'}口座 / "
               f"サイクル間隔: {s.cycle_interval_minutes}分", level="info")

        while True:
            try:
                self._tick()
            except KeyboardInterrupt:
                print("\n[trader] 終了します。")
                return
            except Exception as exc:
                self.guards.record_api_failure("scheduler", str(exc))
                traceback.print_exc()
                time.sleep(120)

    def _tick(self) -> None:
        s = self.settings
        if self.guards.is_halted():
            time.sleep(600)
            return

        clock = self.broker.get_clock()
        self.guards.record_api_success()
        now = datetime.fromisoformat(clock["timestamp"])
        et_date = clock["timestamp"][:10]

        if clock["is_open"]:
            self.state["last_open_date"] = et_date
            _save_state(self.state)
            self.run_one_cycle("regular")
            next_close = datetime.fromisoformat(clock["next_close"])
            sleep_s = min(s.cycle_interval_minutes * 60, max((next_close - now).total_seconds(), 0) + 60)
            time.sleep(max(sleep_s, 60))
            return

        # --- 市場クローズ中 ---
        next_open = datetime.fromisoformat(clock["next_open"])
        secs_to_open = (next_open - now).total_seconds()

        # 引け後: 当日開場していて、まだクロージングを実行していなければ実行
        if (
            self.state.get("last_open_date") == et_date
            and self.state.get("last_closing_date") != et_date
        ):
            self.state["last_closing_date"] = et_date
            _save_state(self.state)
            self.run_one_cycle("closing")
            return

        # 土曜（ET）: 週次レビュー
        iso_week = f"{now.isocalendar().year}-W{now.isocalendar().week}"
        if now.weekday() == 5 and self.state.get("last_weekly_review") != iso_week:
            self.state["last_weekly_review"] = iso_week
            _save_state(self.state)
            self.run_one_cycle("weekly_review")
            return

        # 寄り付き前: プレマーケットサイクル
        if 0 < secs_to_open <= _PREMARKET_LEAD_MIN * 60:
            open_date = clock["next_open"][:10]
            if self.state.get("last_premarket_date") != open_date:
                self.state["last_premarket_date"] = open_date
                _save_state(self.state)
                self.run_one_cycle("premarket")
                return

        # 次のイベントまで待機（プレマーケット開始タイミングを逃さない粒度で）
        sleep_s = max(60, min(900, secs_to_open - _PREMARKET_LEAD_MIN * 60))
        time.sleep(sleep_s)


# ---------------------------------------------------------------------------
# スモークテスト（接続確認 + $5 テスト売買）
# ---------------------------------------------------------------------------

def smoke_test(trader: Trader) -> None:
    s = trader.settings
    print(f"=== スモークテスト（{'Paper' if s.alpaca_paper else '⚠️ LIVE'}口座）===")

    clock = trader.broker.get_clock()
    print(f"市場: {'開場中' if clock['is_open'] else '閉場中'} / 次の開場: {clock['next_open']}")

    account = trader.broker.get_account()
    print(f"口座: equity=${float(account['equity']):,.2f} cash=${float(account['cash']):,.2f} "
          f"daytrade_count={account['daytrade_count']}")

    news = trader.broker.get_news(limit=3)
    print(f"ニュース取得: {len(news)}件 OK")

    md = trader.broker.get_market_data("AAPL", limit=25)
    print(f"価格データ: AAPL latest=${md['latest_price']} bars={len(md['bars'])} OK")

    if not clock["is_open"]:
        print("市場が閉まっているため、テスト注文はスキップします（開場中に再実行してください）。")
        return

    answer = input("F（Ford）を$5だけ成行買い→即クローズのテスト売買を実行しますか？ [yes/no]: ")
    if answer.strip().lower() != "yes":
        print("テスト注文をスキップしました。")
        return

    order = trader.broker.place_order(symbol="F", side="buy", notional=5.0, order_type="market")
    print(f"テスト買い注文: {order['id']} status={order['status']}")
    time.sleep(5)
    closed = trader.broker.close_position("F")
    print(f"クローズ注文: {closed['id']} status={closed['status']}")
    print("=== スモークテスト完了 ===")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    trader = Trader(load_settings())

    if cmd == "run":
        trader.run_forever()
    elif cmd == "once":
        cycle_type = sys.argv[2] if len(sys.argv) > 2 else "regular"
        if cycle_type not in _CYCLE_INSTRUCTIONS:
            sys.exit(f"不明なサイクル種別: {cycle_type}（regular|premarket|closing|weekly_review）")
        trader.run_one_cycle(cycle_type)
    elif cmd == "smoke-test":
        smoke_test(trader)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
