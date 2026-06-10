"""最終防衛ライン — AIの裁量の外側でコードが強制する資金保護。

3つだけ:
1. 日次サーキットブレーカー（当日開始比 -N% で全決済・停止）
2. 注文サニティチェック（想定金額 > エクイティの注文を拒否）
3. API連続失敗での新規発注停止

これらはAIの判断力への不信ではなく、バグ・API障害・暴走への対策である。
"""

from __future__ import annotations

from store.db import TradeStore
from notify.discord import notify


class GuardRejection(Exception):
    """注文が防衛ラインにより拒否されたことを示す。ツール結果としてAIに返される。"""


class Guards:
    def __init__(self, settings, broker, store: TradeStore) -> None:
        self._settings = settings
        self._broker = broker
        self._store = store
        self.day_start_equity: float | None = None
        self._consecutive_api_failures = 0

    # ------------------------------------------------------------------
    # 停止フラグ（HALT ファイル）
    # ------------------------------------------------------------------

    def is_halted(self) -> bool:
        return self._settings.halt_flag_path.exists()

    def halt(self, reason: str) -> None:
        """取引を完全停止する。再開は人間が HALT ファイルを削除したときのみ。"""
        self._settings.halt_flag_path.write_text(reason, encoding="utf-8")
        self._store.log_event("critical", f"HALT: {reason}")
        notify(
            self._settings.discord_webhook_url,
            "🛑 取引停止（HALT）",
            f"{reason}\n\n再開するには `{self._settings.halt_flag_path}` を削除してください。",
            level="error",
        )

    # ------------------------------------------------------------------
    # 防衛ライン1: 日次サーキットブレーカー
    # ------------------------------------------------------------------

    def set_day_start_equity(self, equity: float) -> None:
        self.day_start_equity = equity

    def check_circuit_breaker(self, current_equity: float) -> bool:
        """発動したら True。全ポジション成行決済 + HALT。"""
        if self.day_start_equity is None or self.day_start_equity <= 0:
            return False
        drawdown = (self.day_start_equity - current_equity) / self.day_start_equity
        if drawdown < self._settings.circuit_breaker_pct:
            return False

        try:
            closed = self._broker.close_all_positions()
        except Exception as exc:  # 決済自体の失敗も停止理由に含めて人間に知らせる
            closed = [{"error": str(exc)}]
        self.halt(
            f"日次サーキットブレーカー発動: 開始時エクイティ ${self.day_start_equity:,.2f} → "
            f"現在 ${current_equity:,.2f}（-{drawdown * 100:.1f}%）。"
            f"全ポジションを成行決済しました: {closed}"
        )
        return True

    # ------------------------------------------------------------------
    # 防衛ライン2: 注文サニティチェック
    # ------------------------------------------------------------------

    def validate_order(self, order_args: dict) -> None:
        """想定注文金額が口座エクイティを超える注文を拒否する（バグ・暴走対策）。"""
        if self.is_halted():
            raise GuardRejection("システムは停止中（HALT）です。新規注文はできません。")
        if self._consecutive_api_failures >= self._settings.api_failure_threshold:
            raise GuardRejection(
                f"API連続失敗が閾値（{self._settings.api_failure_threshold}回）に達しているため"
                "新規発注は停止中です。"
            )

        account = self._broker.get_account()
        equity = float(account["equity"])

        notional = order_args.get("notional")
        if notional is None:
            qty = order_args.get("qty")
            if qty is None:
                raise GuardRejection("qty または notional のどちらかが必要です。")
            price = order_args.get("limit_price")
            if price is None:
                md = self._broker.get_market_data(order_args["symbol"], timeframe="1Day", limit=2)
                price = md.get("latest_price") or (md["bars"][-1]["c"] if md["bars"] else None)
                if price is None:
                    raise GuardRejection(
                        f"{order_args['symbol']} の価格を取得できず、注文金額を検証できません。"
                    )
            notional = float(qty) * float(price)

        if float(notional) > equity:
            raise GuardRejection(
                f"注文サニティチェック: 想定注文金額 ${float(notional):,.2f} が"
                f"口座エクイティ ${equity:,.2f} を超えています。注文を拒否しました。"
            )

    # ------------------------------------------------------------------
    # 防衛ライン3: API連続失敗の追跡
    # ------------------------------------------------------------------

    def record_api_success(self) -> None:
        self._consecutive_api_failures = 0

    def record_api_failure(self, source: str, error: str) -> None:
        self._consecutive_api_failures += 1
        self._store.log_event("error", f"API失敗（{source}）: {error}")
        if self._consecutive_api_failures == self._settings.api_failure_threshold:
            notify(
                self._settings.discord_webhook_url,
                "⚠️ API連続失敗 — 新規発注を停止",
                f"{source} のAPI呼び出しが{self._consecutive_api_failures}回連続で失敗しました。"
                "新規発注を停止します（既存のストップ注文はブローカー側に残っています）。"
                f"\n最新のエラー: {error}",
                level="warning",
            )

    @property
    def new_orders_blocked(self) -> bool:
        return (
            self.is_halted()
            or self._consecutive_api_failures >= self._settings.api_failure_threshold
        )
