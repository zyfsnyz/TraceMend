"""Subset NotoSansSC-VF.ttf to GB2312 + ASCII + repository text characters.

Run from the repository root against the full font file:
    python scripts/subset_font.py
Requires the dev-only `fonttools` package.
"""

from pathlib import Path
import string
import tempfile

from fontTools import subset

ROOT = Path(__file__).resolve().parents[1]
FONT = ROOT / "backend" / "assets" / "fonts" / "NotoSansSC-VF.ttf"


def gb2312_chars() -> set[str]:
    chars: set[str] = set()
    for high in range(0xA1, 0xF8):
        for low in range(0xA1, 0xFF):
            try:
                chars.add(bytes([high, low]).decode("gb2312"))
            except UnicodeDecodeError:
                continue
    return chars


def extra_chars() -> set[str]:
    extra = set(string.printable) | gb2312_chars() | set("，。！？：；（）【】《》「」—…·、￥℃✓✗→←↑↓")
    for folder in ("backend/app", "frontend/src", "scripts"):
        for path in (ROOT / folder).rglob("*"):
            if path.suffix in {".py", ".ts", ".tsx", ".js", ".html", ".json"} and path.is_file():
                extra.update(char for char in path.read_text(encoding="utf-8", errors="ignore") if ord(char) >= 0x20)
    return {char for char in extra if ord(char) != 0x7F}


def main() -> None:
    before = FONT.stat().st_size
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", delete=False) as handle:
        handle.write("".join(sorted(extra_chars())))
        text_file = Path(handle.name)
    output = FONT.with_suffix(".subset.ttf")
    try:
        subset.main([
            str(FONT),
            f"--text-file={text_file}",
            f"--output-file={output}",
            "--layout-features=ccmp,liga,calt,kern,vert",
            "--no-hinting",
            "--desubroutinize",
        ])
        output.replace(FONT)
    finally:
        text_file.unlink(missing_ok=True)
        output.unlink(missing_ok=True)
    after = FONT.stat().st_size
    print(f"NotoSansSC-VF.ttf: {before / 1024 / 1024:.2f} MB -> {after / 1024 / 1024:.2f} MB")


if __name__ == "__main__":
    main()
