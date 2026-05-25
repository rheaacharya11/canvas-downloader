#!/usr/bin/env python3
"""
Canvas Course Downloader
Downloads all files and content from a Canvas course, organized by module.

Usage:
    python canvas_downloader.py <course_url_or_id> [--token TOKEN] [--output DIR]

    export CANVAS_TOKEN=your_token_here
    python canvas_downloader.py https://canvas.harvard.edu/courses/163477
"""

import os
import re
import sys
import time
import argparse
import requests
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import urlparse, unquote

CANVAS_BASE = "https://canvas.harvard.edu"
API_BASE = f"{CANVAS_BASE}/api/v1"


# ── helpers ──────────────────────────────────────────────────────────────────

def sanitize(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name)
    return name.strip('. ')[:120] or 'untitled'


def paginate(session, url, params=None):
    """Yield all items across paginated Canvas API responses."""
    params = dict(params or {})
    params.setdefault('per_page', 100)
    while url:
        resp = session.get(url, params=params)
        resp.raise_for_status()
        yield from resp.json()
        url = None
        for part in resp.headers.get('Link', '').split(','):
            if 'rel="next"' in part:
                url = part.split(';')[0].strip().strip('<>')
        params = {}


def download_file(session, url, dest: Path, label=''):
    if dest.exists():
        print(f"    [skip] {dest.name}")
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        resp = session.get(url, stream=True, timeout=60)
        resp.raise_for_status()
        with open(dest, 'wb') as f:
            for chunk in resp.iter_content(chunk_size=16384):
                f.write(chunk)
        size_kb = dest.stat().st_size // 1024
        print(f"    [dl]   {dest.name}  ({size_kb} KB){' — ' + label if label else ''}")
        return True
    except Exception as e:
        print(f"    [err]  {dest.name}: {e}")
        return False


def save_text(path: Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')


# ── HTML link extractor ───────────────────────────────────────────────────────

class LinkExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'a' and 'href' in attrs:
            self.links.append(attrs['href'])
        elif tag in ('img', 'source') and 'src' in attrs:
            self.links.append(attrs['src'])
        elif tag == 'iframe' and 'src' in attrs:
            self.links.append(attrs['src'])

    @classmethod
    def extract(cls, html: str) -> list[str]:
        p = cls()
        p.feed(html)
        return p.links


def canvas_file_id_from_url(url: str) -> str | None:
    """Extract Canvas file ID from a /files/NNNN URL."""
    m = re.search(r'/files/(\d+)', url)
    return m.group(1) if m else None


# ── core downloader ───────────────────────────────────────────────────────────

class CanvasDownloader:
    def __init__(self, token: str, output_dir: str):
        self.session = requests.Session()
        self.session.headers.update({'Authorization': f'Bearer {token}'})
        self.output_dir = Path(output_dir)
        self._file_cache: dict[str, dict] = {}

    def get_file_info(self, file_id) -> dict | None:
        fid = str(file_id)
        if fid in self._file_cache:
            return self._file_cache[fid]
        try:
            resp = self.session.get(f"{API_BASE}/files/{fid}", timeout=15)
            if resp.status_code == 200:
                info = resp.json()
                self._file_cache[fid] = info
                return info
        except Exception:
            pass
        return None

    def prime_file_cache(self, course_id):
        """Load all course files into cache upfront (best-effort — may be restricted)."""
        print("  Indexing course files…")
        try:
            for f in paginate(self.session, f"{API_BASE}/courses/{course_id}/files"):
                self._file_cache[str(f['id'])] = f
            print(f"  Found {len(self._file_cache)} files")
        except requests.HTTPError as e:
            print(f"  Files tab restricted ({e.response.status_code}) — will fetch individually from modules")

    # ── item handlers ─────────────────────────────────────────────────────────

    def handle_file_item(self, file_id, dest_dir: Path, fallback_name='file'):
        info = self.get_file_info(file_id)
        if not info:
            print(f"    [miss] file {file_id} not accessible")
            return
        filename = sanitize(info.get('display_name') or fallback_name)
        url = info.get('url')
        if url:
            download_file(self.session, url, dest_dir / filename)

    def handle_page_item(self, course_id, page_slug, dest_dir: Path, title='page'):
        resp = self.session.get(f"{API_BASE}/courses/{course_id}/pages/{page_slug}", timeout=15)
        if resp.status_code != 200:
            return
        page = resp.json()
        body = page.get('body') or ''

        # Save raw HTML
        html_path = dest_dir / f"{sanitize(title)}.html"
        if not html_path.exists():
            save_text(html_path, body)
            print(f"    [page] {html_path.name}")

        # Pull embedded Canvas files out of the page body
        for href in LinkExtractor.extract(body):
            file_id = canvas_file_id_from_url(href)
            if file_id:
                self.handle_file_item(file_id, dest_dir)

    def handle_assignment_item(self, course_id, assignment_id, dest_dir: Path, title='assignment'):
        resp = self.session.get(
            f"{API_BASE}/courses/{course_id}/assignments/{assignment_id}", timeout=15
        )
        if resp.status_code != 200:
            return
        a = resp.json()
        desc = a.get('description') or ''

        # Save description HTML
        desc_path = dest_dir / f"{sanitize(title)}_description.html"
        if desc and not desc_path.exists():
            save_text(desc_path, desc)
            print(f"    [asgn] {desc_path.name}")

        # Pull Canvas file links from description
        for href in LinkExtractor.extract(desc):
            file_id = canvas_file_id_from_url(href)
            if file_id:
                self.handle_file_item(file_id, dest_dir)

    def save_external_link(self, dest_dir: Path, title: str, url: str):
        dest_dir.mkdir(parents=True, exist_ok=True)
        links_file = dest_dir / '_external_links.txt'
        with open(links_file, 'a', encoding='utf-8') as f:
            f.write(f"{title}\n{url}\n\n")
        print(f"    [link] {title[:60]}")

    # ── module processing ─────────────────────────────────────────────────────

    def process_module(self, course_id, module: dict, module_dir: Path):
        items = module.get('items') or list(
            paginate(self.session, f"{API_BASE}/courses/{course_id}/modules/{module['id']}/items")
        )

        for item in items:
            itype = item.get('type')
            title = item.get('title') or 'untitled'

            if itype == 'SubHeader':
                print(f"    ── {title}")

            elif itype == 'File':
                self.handle_file_item(item.get('content_id'), module_dir, title)

            elif itype == 'Page':
                slug = item.get('page_url')
                if slug:
                    self.handle_page_item(course_id, slug, module_dir, title)

            elif itype == 'Assignment':
                self.handle_assignment_item(
                    course_id, item.get('content_id'), module_dir, title
                )

            elif itype == 'ExternalUrl':
                self.save_external_link(module_dir, title, item.get('external_url', ''))

            elif itype == 'Quiz':
                print(f"    [quiz] {title} (skipped)")

            time.sleep(0.05)  # be a polite API client

    # ── top-level ─────────────────────────────────────────────────────────────

    def download_course(self, course_id: str):
        resp = self.session.get(f"{API_BASE}/courses/{course_id}", timeout=15)
        resp.raise_for_status()
        course = resp.json()

        course_name = sanitize(course.get('name') or f'course_{course_id}')
        course_dir = self.output_dir / course_name
        course_dir.mkdir(parents=True, exist_ok=True)

        print(f"\nCourse: {course_name}")
        print(f"Output: {course_dir}\n")

        self.prime_file_cache(course_id)

        # Home / front page
        self._download_home(course_id, course, course_dir)

        # Process modules
        modules = list(paginate(
            self.session,
            f"{API_BASE}/courses/{course_id}/modules",
            {'include[]': 'items'}
        ))
        print(f"\nFound {len(modules)} modules\n")

        for i, module in enumerate(modules, 1):
            name = sanitize(module.get('name') or f'Module {i}')
            module_dir = course_dir / f"{i:02d}_{name}"
            print(f"[{i}/{len(modules)}] {name}")
            self.process_module(course_id, module, module_dir)

        # Collect IDs already handled via modules (to avoid re-downloading)
        self._seen_page_slugs: set[str] = set()
        self._seen_assignment_ids: set[str] = set()
        self._collect_module_ids(modules)

        # Syllabus
        self._download_syllabus(course_id, course_dir)

        # Pages and assignments not in any module
        self._download_orphan_pages(course_id, course_dir)
        self._download_orphan_assignments(course_id, course_dir)

        # Catch any files not surfaced in modules
        self._download_unmodule_files(course_id, course_dir)

        print(f"\nDone — files saved to: {course_dir}")

    def _download_home(self, course_id: str, course: dict, course_dir: Path):
        # Course description field
        desc = course.get('public_description') or course.get('description') or ''
        if desc.strip():
            dest = course_dir / 'Course_Description.html'
            if not dest.exists():
                save_text(dest, desc)
                print(f"[home] Course_Description.html")

        # Front page (only exists when home is set to a wiki page)
        resp = self.session.get(f"{API_BASE}/courses/{course_id}/front_page", timeout=15)
        if resp.status_code == 200:
            page = resp.json()
            body = page.get('body') or ''
            title = page.get('title') or 'Home'
            dest = course_dir / f"{sanitize(title)}.html"
            if not dest.exists():
                save_text(dest, body)
                print(f"[home] {dest.name}")
            for href in LinkExtractor.extract(body):
                file_id = canvas_file_id_from_url(href)
                if file_id:
                    self.handle_file_item(file_id, course_dir)

    def _collect_module_ids(self, modules: list):
        """Build sets of page slugs and assignment IDs already covered by modules."""
        self._seen_page_slugs = set()
        self._seen_assignment_ids = set()
        for module in modules:
            items = module.get('items') or []
            for item in items:
                if item.get('type') == 'Page' and item.get('page_url'):
                    self._seen_page_slugs.add(item['page_url'])
                elif item.get('type') == 'Assignment' and item.get('content_id'):
                    self._seen_assignment_ids.add(str(item['content_id']))

    def _download_syllabus(self, course_id: str, course_dir: Path):
        resp = self.session.get(
            f"{API_BASE}/courses/{course_id}",
            params={'include[]': 'syllabus_body'},
            timeout=15
        )
        if resp.status_code != 200:
            return
        body = resp.json().get('syllabus_body') or ''
        if not body.strip():
            return
        dest = course_dir / 'Syllabus.html'
        if not dest.exists():
            save_text(dest, body)
            print(f"\n[syllabus] Syllabus.html")
        # Pull any Canvas files embedded in the syllabus
        for href in LinkExtractor.extract(body):
            file_id = canvas_file_id_from_url(href)
            if file_id:
                self.handle_file_item(file_id, course_dir)

    def _download_orphan_pages(self, course_id: str, course_dir: Path):
        dest_dir = course_dir / '_pages'
        count = 0
        try:
            for page in paginate(self.session, f"{API_BASE}/courses/{course_id}/pages"):
                slug = page.get('url') or ''
                if slug in self._seen_page_slugs:
                    continue
                title = page.get('title') or slug
                self.handle_page_item(course_id, slug, dest_dir, title)
                self._seen_page_slugs.add(slug)
                count += 1
                time.sleep(0.05)
        except requests.HTTPError:
            return
        if count:
            print(f"\n[+] {count} page(s) not in any module saved to _pages/")

    def _download_orphan_assignments(self, course_id: str, course_dir: Path):
        dest_dir = course_dir / '_assignments'
        count = 0
        try:
            for a in paginate(self.session, f"{API_BASE}/courses/{course_id}/assignments"):
                aid = str(a.get('id', ''))
                if aid in self._seen_assignment_ids:
                    continue
                title = a.get('name') or f'assignment_{aid}'
                self.handle_assignment_item(course_id, aid, dest_dir, title)
                self._seen_assignment_ids.add(aid)
                count += 1
                time.sleep(0.05)
        except requests.HTTPError:
            return
        if count:
            print(f"\n[+] {count} assignment(s) not in any module saved to _assignments/")

    def _download_unmodule_files(self, course_id: str, course_dir: Path):
        """Download files from the Files tab that weren't in any module."""
        if not self._file_cache:
            return
        misc_dir = course_dir / '_all_files'
        downloaded = 0
        for info in self._file_cache.values():
            filename = sanitize(info.get('display_name') or 'file')
            dest = misc_dir / filename
            if not dest.exists():
                url = info.get('url')
                if url and download_file(self.session, url, dest):
                    downloaded += 1
        if downloaded:
            print(f"\n[+] {downloaded} extra file(s) saved to _all_files/")


# ── CLI ───────────────────────────────────────────────────────────────────────

def extract_course_id(raw: str) -> str:
    m = re.search(r'/courses/(\d+)', raw)
    if m:
        return m.group(1)
    if raw.isdigit():
        return raw
    print(f"Could not parse course ID from: {raw}")
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description='Download a Canvas course')
    parser.add_argument('course', help='Course URL or numeric ID')
    parser.add_argument('--token', help='Canvas API token (or set CANVAS_TOKEN)')
    parser.add_argument('--output', default='.', help='Output directory (default: .)')
    args = parser.parse_args()

    token = args.token or os.environ.get('CANVAS_TOKEN')
    if not token:
        print("Error: provide --token or set the CANVAS_TOKEN environment variable")
        print("Generate one at: canvas.harvard.edu → Account → Settings → New Access Token")
        sys.exit(1)

    course_id = extract_course_id(args.course)
    CanvasDownloader(token, args.output).download_course(course_id)


if __name__ == '__main__':
    main()
