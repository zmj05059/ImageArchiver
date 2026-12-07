"""Check bilingual navigation and local inline Markdown links in tracked guides."""

from pathlib import Path, PurePosixPath
import re
import subprocess
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[2]
LINK = re.compile(r"\]\((?:<([^>]+)>|([^\s)]+))(?:\s+[\"'][^\"']*[\"'])?\)")


def link_targets(text):
    fence = None
    for line in text.splitlines():
        marker = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if marker:
            token = marker[1]
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence):
                fence = None
            continue
        if fence is None:
            for match in LINK.finditer(line):
                yield match[1] or match[2]


def main():
    listing = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    tracked = set(listing.decode("utf-8").rstrip("\0").split("\0"))
    destinations = tracked | {parent.as_posix() for name in tracked
                              for parent in PurePosixPath(name).parents}
    guides = sorted(path for path in tracked if path.endswith(".md")
                    and ("/" not in path or path.startswith("docs/")))
    errors = []
    links = 0
    for guide in guides:
        path = PurePosixPath(guide)
        paired = (path.name.removesuffix(".en.md") + ".md" if path.name.endswith(".en.md")
                  else path.stem + ".en.md")
        targets = list(link_targets((ROOT / guide).read_text(encoding="utf-8-sig")))
        if paired not in targets:
            errors.append(f"{guide}: missing language switch to {paired}")
        for target in targets:
            url = urlsplit(target)
            if url.scheme or url.netloc or not url.path:
                continue
            resolved = ((ROOT / guide).parent / unquote(url.path)).resolve()
            if not resolved.is_relative_to(ROOT) or resolved.relative_to(ROOT).as_posix() not in destinations:
                errors.append(f"{guide}: missing tracked target {target}")
            links += 1
    if errors:
        raise SystemExit("\n".join(errors))
    if not guides:
        raise SystemExit("No tracked guides found")
    print(f"{len(guides)} bilingual guide pages, {links} local links checked")


if __name__ == "__main__":
    main()
