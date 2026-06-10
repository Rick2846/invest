"""Trading system configuration — loads settings from .env and environment variables."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Settings:
    alpaca_api_key: str
    alpaca_api_secret: str
    alpaca_paper: bool
    openai_api_key: str
    discord_webhook_url: str
    model: str = "gpt-5.5"  # コスト重視なら MODEL=gpt-5.4-nano / バランスは gpt-5.4-mini
    cycle_interval_minutes: int = 30
    max_tool_calls_per_cycle: int = 25
    circuit_breaker_pct: float = 0.20
    api_failure_threshold: int = 3
    db_path: Path = field(default_factory=lambda: PROJECT_ROOT / "trader.db")
    journal_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "journal")
    halt_flag_path: Path = field(default_factory=lambda: PROJECT_ROOT / "HALT")


def load_settings() -> Settings:
    """Load settings from PROJECT_ROOT/.env and environment variables."""
    load_dotenv(PROJECT_ROOT / ".env")

    def _require(key: str) -> str:
        val = os.getenv(key, "").strip()
        if not val:
            raise RuntimeError(
                f"必須の環境変数 {key} が設定されていません。"
                f" {PROJECT_ROOT / '.env'} を確認してください。"
            )
        return val

    def _get_int(key: str, default: int) -> int:
        raw = os.getenv(key, "").strip()
        if not raw:
            return default
        try:
            return int(raw)
        except ValueError:
            raise RuntimeError(f"環境変数 {key} は整数である必要があります（現在値: {raw!r}）")

    def _get_float(key: str, default: float) -> float:
        raw = os.getenv(key, "").strip()
        if not raw:
            return default
        try:
            return float(raw)
        except ValueError:
            raise RuntimeError(f"環境変数 {key} は数値である必要があります（現在値: {raw!r}）")

    def _get_bool(key: str, default: bool) -> bool:
        raw = os.getenv(key, "").strip().lower()
        if not raw:
            return default
        return raw in ("1", "true", "yes")

    return Settings(
        alpaca_api_key=_require("ALPACA_API_KEY"),
        alpaca_api_secret=_require("ALPACA_API_SECRET"),
        alpaca_paper=_get_bool("ALPACA_PAPER", False),
        openai_api_key=_require("OPENAI_API_KEY"),
        discord_webhook_url=os.getenv("DISCORD_WEBHOOK_URL", "").strip(),
        model=os.getenv("MODEL", "gpt-5.5").strip() or "gpt-5.5",
        cycle_interval_minutes=_get_int("CYCLE_INTERVAL_MINUTES", 30),
        max_tool_calls_per_cycle=_get_int("MAX_TOOL_CALLS_PER_CYCLE", 25),
        circuit_breaker_pct=_get_float("CIRCUIT_BREAKER_PCT", 0.20),
        api_failure_threshold=_get_int("API_FAILURE_THRESHOLD", 3),
        db_path=Path(os.getenv("DB_PATH", str(PROJECT_ROOT / "trader.db"))),
        journal_dir=Path(os.getenv("JOURNAL_DIR", str(PROJECT_ROOT / "journal"))),
        halt_flag_path=Path(os.getenv("HALT_FLAG_PATH", str(PROJECT_ROOT / "HALT"))),
    )
