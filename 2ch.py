import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from html import unescape
from pathlib import Path
import re
import sys
from urllib.parse import urljoin, urlparse
import requests


USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".svg"}
VIDEO_EXTS = {".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v", ".ogv"}


def parse_thread(url: str) -> tuple[str, str, str]:
    parsed = urlparse(url.strip())
    base = f"{parsed.scheme}://{parsed.netloc}"
    match = re.search(r"/([a-zA-Z0-9_]+)/(?:res|thread)/(\d+)\.html", parsed.path)
    if not match:
        raise ValueError(f"Не кривая ли ссылка? Ожидаю /<доска>/res/<номер>.html, пришло: {url}")
    return base, match.group(1), match.group(2)


def safe_name(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]+', "_", name).strip(" .")
    return cleaned or "file"


def get_category_folder(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in IMAGE_EXTS:
        return "images"
    if ext in VIDEO_EXTS:
        return "videos"
    return "other"


def format_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.2f} МБ"


def html_to_text(raw_html: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", raw_html, flags=re.IGNORECASE)
    text = re.sub(r"</p\s*>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_posts(data: dict) -> list[dict]:
    if isinstance(data.get("threads"), list) and data["threads"]:
        posts = data["threads"][0].get("posts") or []
    elif isinstance(data.get("posts"), list):
        posts = data["posts"] or []
    else:
        return []
    return [p for p in posts if isinstance(p, dict)]


def format_post_date(post: dict) -> str:
    if post.get("date"):
        return str(post["date"])
    ts = post.get("timestamp")
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    return ""


def save_thread_text(
    thread_url: str,
    board: str,
    thread_id: str,
    posts: list[dict],
    out_dir: Path,
    file_map: dict[str, str],
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    txt_lines: list[str] = [
        f"Board: /{board}/",
        f"Thread: {thread_id}",
        f"URL: {thread_url}",
        f"Posts: {len(posts)}",
        "=" * 60,
        "",
    ]
    md_lines: list[str] = [
        f"# /{board}/ — тред #{thread_id}",
        f"- Источник: {thread_url}",
        f"- Постов: {len(posts)}",
        "",
        "---",
        "",
    ]

    for post in posts:
        num = post.get("num", "?")
        name = html_to_text(str(post.get("name") or "Аноним"))
        subject = html_to_text(str(post.get("subject") or ""))
        date_str = format_post_date(post)
        op_mark = " [OP]" if str(post.get("op")) == "1" else ""
        comment = html_to_text(str(post.get("comment") or ""))

        attachments: list[str] = []
        for f in post.get("files") or []:
            if not isinstance(f, dict):
                continue
            raw_path = str(f.get("path") or "")
            rel = file_map.get(raw_path) or Path(raw_path).name
            if rel:
                attachments.append(rel)

        header_txt = f"№{num}{op_mark} | {name}" + (f" | {date_str}" if date_str else "")
        if subject:
            header_txt += f" | {subject}"
        txt_lines.append(header_txt)
        if attachments:
            txt_lines.append("Файлы: " + ", ".join(attachments))
        if comment:
            txt_lines.append(comment)
        txt_lines.extend(["", "-" * 40, ""])

        header_md = f"### №{num}{op_mark} — {name}"
        if subject:
            header_md += f" — *{subject}*"
        if date_str:
            header_md += f"  \n`{date_str}`"
        md_lines.append(header_md)
        if attachments:
            md_lines.append("**Файлы:** " + ", ".join(f"`{a}`" for a in attachments))
        if comment:
            quoted = "\n".join(
                f"> {line}" if line.startswith(">>") else line for line in comment.splitlines()
            )
            md_lines.append(quoted)
        md_lines.extend(["", "---", ""])

    (out_dir / "thread.txt").write_text("\n".join(txt_lines).strip() + "\n", encoding="utf-8")
    (out_dir / "thread.md").write_text("\n".join(md_lines).strip() + "\n", encoding="utf-8")


def collect_files(
    base_url: str, posts: list[dict], out_dir: Path
) -> tuple[list[tuple[str, Path]], dict[str, str]]:
    seen_urls: set[str] = set()
    tasks: list[tuple[str, Path]] = []
    file_map: dict[str, str] = {}

    for post in posts:
        files = post.get("files")
        if not files:
            continue

        for item in files:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("path")
            if not raw_path:
                continue

            raw_str = str(raw_path)
            file_url = urljoin(base_url + "/", raw_str.lstrip("/"))
            server_name = Path(urlparse(file_url).path).name or "attachment"
            orig_raw = item.get("fullname") or item.get("name") or server_name
            orig_name = safe_name(str(orig_raw))

            server_stem = Path(server_name).stem
            final_name = (
                f"{server_stem}_{orig_name}"
                if orig_name != server_name and not orig_name.startswith(server_stem)
                else orig_name
            )
            cleaned_final = safe_name(final_name)
            category = get_category_folder(cleaned_final)
            dest = out_dir / category / cleaned_final
            file_map[raw_str] = f"{category}/{cleaned_final}"

            if file_url in seen_urls:
                continue
            seen_urls.add(file_url)

            dest.parent.mkdir(parents=True, exist_ok=True)
            tasks.append((file_url, dest))

    return tasks, file_map


def download_one(session: requests.Session, url: str, dest: Path) -> tuple[str, str, int]:
    rel_label = f"{dest.parent.name}/{dest.name}"
    if dest.exists() and dest.stat().st_size > 0:
        return "skip", rel_label, dest.stat().st_size

    part_path = dest.with_name(f".{dest.name}.part")
    written_bytes = 0
    try:
        with session.get(url, stream=True, timeout=30) as resp:
            resp.raise_for_status()
            with open(part_path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=131072):
                    if chunk:
                        fh.write(chunk)
                        written_bytes += len(chunk)
        part_path.replace(dest)
        return "ok", rel_label, written_bytes
    except Exception as exc:
        if part_path.exists():
            part_path.unlink(missing_ok=True)
        return "err", f"{rel_label} ({exc})", 0


def render_progress(
    idx: int,
    total: int,
    ok: int,
    skip: int,
    err: int,
    downloaded_bytes: int,
    is_tty: bool,
) -> None:
    pct = (idx / total) * 100 if total else 100.0
    line = (
        f"[*] {idx}/{total} ({pct:.0f}%) | "
        f"+{ok} ={skip} !{err} | {format_mb(downloaded_bytes)}"
    )
    if is_tty:
        sys.stdout.write(f"\r\033[2K{line}")
        sys.stdout.flush()
    else:
        print(line)


def main() -> int:
    help_epilog = """\
        команды и режимы:
            python 2ch.py <url> [папка] [потоков]   обычная консервация (текст + медиа)
            python 2ch.py <url> --text-only         только thread.txt, thread.md и thread.json
            python 2ch.py <url> --full              построчный лог по каждому файлу
            python 2ch.py <url> --gb                размер в ГБ вместо МБ

        примеры:
            python 2ch.py https://ДВАЧ/b/res/339185521.html
            python 2ch.py https://ДВАЧ/b/res/339185521.html ./archive 8 --gb
            python 2ch.py https://ДВАЧ/b/res/339185521.html --text-only
"""

    parser = argparse.ArgumentParser(
        description="Качает файлы и текст треда с 2ch.",
        epilog=help_epilog,
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument("url", help="URL треда (например, https://ДВАЧ/b/res/123456.html)")
    parser.add_argument("out_dir", nargs="?", default="downloads", help="Корневая папка сохранения")
    parser.add_argument("workers", nargs="?", type=int, default=6, help="Число потоков")
    parser.add_argument("--text-only", action="store_true", help="Сохранить только текст и JSON, без медиа")
    parser.add_argument("--full", action="store_true", help="Подробный построчный вывод загрузки")
    parser.add_argument("--gb", action="store_true", help="Показывать размер в ГБ вместо МБ")
    args = parser.parse_args()

    base_url, board, thread_id = parse_thread(args.url)
    api_url = f"{base_url}/{board}/res/{thread_id}.json"
    out_dir = Path(args.out_dir) / board / thread_id

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    print(f"[*] JSON: {api_url}")
    resp = session.get(api_url, timeout=20)
    resp.raise_for_status()
    raw_json = resp.text
    payload = resp.json()

    posts = extract_posts(payload)
    tasks, file_map = collect_files(base_url, posts, out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "thread.json").write_text(raw_json, encoding="utf-8")
    save_thread_text(args.url, board, thread_id, posts, out_dir, file_map)
    print(f"[*] Текст: {out_dir / 'thread.txt'} / {out_dir / 'thread.md'}")

    if args.text_only:
        text_bytes = sum(
            (out_dir / name).stat().st_size
            for name in ("thread.txt", "thread.md", "thread.json")
            if (out_dir / name).exists()
        )
        print(f"[*] --text-only: медиа пропущены ({format_mb(text_bytes)}).")
        return 0

    total = len(tasks)
    print(f"[*] Файлов: {total} -> {out_dir}")

    if total == 0:
        print("[!] Файлов нет.")
        return 0

    ok_count = skip_count = err_count = 0
    downloaded_bytes = 0
    total_archive_bytes = 0
    is_tty = sys.stdout.isatty()

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(download_one, session, u, d): (u, d) for u, d in tasks}
        for idx, future in enumerate(as_completed(futures), start=1):
            status, info, size_bytes = future.result()
            if status == "ok":
                ok_count += 1
                downloaded_bytes += size_bytes
                total_archive_bytes += size_bytes
                if args.full:
                    print(f"[{idx}/{total}] + {info} ({format_mb(size_bytes)})")
            elif status == "skip":
                skip_count += 1
                total_archive_bytes += size_bytes
                if args.full:
                    print(f"[{idx}/{total}] = {info}")
            else:
                err_count += 1
                if args.full or not is_tty:
                    print(f"[{idx}/{total}] ! {info}")

            if not args.full:
                render_progress(
                    idx, total, ok_count, skip_count, err_count, downloaded_bytes, is_tty
                )

    if not args.full and is_tty:
        sys.stdout.write("\n")
        sys.stdout.flush()

    print(
        f"[*] Готово: +{ok_count} ({format_mb(downloaded_bytes)}), "
        f"={skip_count}, !{err_count} | всего {format_mb(total_archive_bytes)}."
    )
    return 0 if err_count == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
