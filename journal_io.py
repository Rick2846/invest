"""File-based agent memory — read/write Markdown journal entries with path-traversal protection."""

from pathlib import Path


def _validate_path(journal_dir: Path, relpath: str) -> Path:
    """Resolve and verify that relpath stays within journal_dir. Raises ValueError if not."""
    if Path(relpath).is_absolute():
        raise ValueError(f"絶対パスは使用できません: {relpath!r}")
    resolved = (journal_dir / relpath).resolve()
    if not resolved.is_relative_to(journal_dir.resolve()):
        raise ValueError(
            f"パスがジャーナルディレクトリ外を指しています: {relpath!r}"
        )
    return resolved


def list_journal(journal_dir: Path) -> list[str]:
    """Return relative paths of all .md files under journal_dir (creates dir if absent)."""
    journal_dir = Path(journal_dir)
    journal_dir.mkdir(parents=True, exist_ok=True)
    return sorted(
        str(p.relative_to(journal_dir))
        for p in journal_dir.rglob("*.md")
    )


def read_journal(journal_dir: Path, relpath: str) -> str:
    """Read a journal entry. Returns a placeholder string if the file does not exist."""
    journal_dir = Path(journal_dir)
    target = _validate_path(journal_dir, relpath)
    if not target.exists():
        return f"（ファイルが存在しません: {relpath}）"
    return target.read_text(encoding="utf-8")


def write_journal(
    journal_dir: Path,
    relpath: str,
    content: str,
    mode: str = "overwrite",
) -> str:
    """Write or append to a journal entry. Returns 'OK: <relpath> (<n> bytes)'."""
    journal_dir = Path(journal_dir)

    if not relpath.endswith(".md"):
        raise ValueError(f".md 以外の拡張子には書き込めません: {relpath!r}")

    target = _validate_path(journal_dir, relpath)
    target.parent.mkdir(parents=True, exist_ok=True)

    if mode == "append":
        with target.open("a", encoding="utf-8") as fh:
            fh.write(content)
    elif mode == "overwrite":
        target.write_text(content, encoding="utf-8")
    else:
        raise ValueError(f"mode は 'overwrite' または 'append' である必要があります: {mode!r}")

    n = target.stat().st_size
    return f"OK: {relpath} ({n} bytes)"
