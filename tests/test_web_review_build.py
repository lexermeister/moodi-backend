import os

from tests.web_review import source_newer_than


def write(path, at):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("fictional")
    os.utime(path, (at, at))
    return path


def test_a_build_older_than_the_app_is_recognised(tmp_path):
    dist = tmp_path / "dist"
    write(dist / "index.html", 1_000)
    write(tmp_path / "package.json", 900)
    write(tmp_path / "src/ui/theme.ts", 950)
    assert source_newer_than(dist) is None

    write(tmp_path / "src/features/shell/older.ts", 1_010)
    changed = write(tmp_path / "src/features/shell/chat.tsx", 1_020)
    assert source_newer_than(dist) == changed


def test_a_build_kept_away_from_the_app_cannot_be_compared(tmp_path):
    dist = tmp_path / "dist"
    write(dist / "index.html", 1_000)
    assert source_newer_than(dist) is None
