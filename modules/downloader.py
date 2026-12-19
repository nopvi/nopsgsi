"""Download firmware and GSI archives from common hosting services."""

from __future__ import annotations

import html
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from tools.bin_helper import get_tool


class DownloadError(RuntimeError):
    pass


@dataclass
class DownloadResult:
    path: Path
    downloaded: bool
    source: str


def is_url(value: str) -> bool:
    parsed = urllib.parse.urlparse(value)
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _safe_filename(value: str, fallback: str = "download.bin") -> str:
    value = html.unescape(urllib.parse.unquote(value)).strip().strip('"\'')
    value = value.replace("\\", "/").rsplit("/", 1)[-1]
    value = re.sub(r"[^A-Za-z0-9._+@=-]+", "_", value)
    return value or fallback


def _filename_from_headers(headers, url: str) -> str:
    content_disposition = headers.get("Content-Disposition", "")
    match = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", content_disposition, re.I)
    if match:
        return _safe_filename(match.group(1))
    match = re.search(r"filename\s*=\s*([^;]+)", content_disposition, re.I)
    if match:
        return _safe_filename(match.group(1))
    name = Path(urllib.parse.urlparse(url).path).name
    return _safe_filename(name or "download.bin")


def _filename_from_url(url: str) -> str:
    name = Path(urllib.parse.urlparse(url).path).name
    return _safe_filename(name or "download.bin")


def _open(url: str, opener=None, headers=None):
    request = urllib.request.Request(url, headers=headers or {}, method="GET")
    return (opener or urllib.request).urlopen(request, timeout=60)


def _fetch_text(url: str, opener=None, headers=None) -> tuple[str, object]:
    try:
        request_headers = {"User-Agent": "nopsgsi/1"}
        if headers:
            request_headers.update(headers)
        response = _open(url, opener=opener, headers=request_headers)
        data = response.read(4 * 1024 * 1024)
        return data.decode("utf-8", "replace"), response
    except (urllib.error.URLError, OSError) as exc:
        raise DownloadError(f"unable to read hosting page: {exc}") from exc


def _is_html(path: Path, content_type: str = "") -> bool:
    if "text/html" in content_type.lower():
        return True
    try:
        sample = path.read_bytes()[:4096].lstrip().lower()
    except OSError:
        return False
    return sample.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))


def _check_download(path: Path, content_type: str = "") -> None:
    if not path.exists() or path.stat().st_size == 0:
        raise DownloadError(f"download did not produce a file: {path}")
    if _is_html(path, content_type):
        path.unlink(missing_ok=True)
        raise DownloadError("the server returned an HTML error page instead of a firmware file")


def _run(command: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, cwd=cwd, check=False, text=True)
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, "", str(exc))


def _python_download(url: str, destination: Path) -> str:
    existing = destination.stat().st_size if destination.exists() else 0
    headers = {"User-Agent": "nopsgsi/1"}
    if existing:
        headers["Range"] = f"bytes={existing}-"
    try:
        response = _open(url, headers=headers)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and destination.exists():
            return ""
        raise DownloadError(f"HTTP {exc.code} while downloading {url}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise DownloadError(f"unable to download {url}: {exc}") from exc

    content_type = response.headers.get("Content-Type", "")
    resumed = existing and response.status == 206
    if existing and not resumed:
        existing = 0
    destination.parent.mkdir(parents=True, exist_ok=True)
    mode = "ab" if resumed else "wb"
    with destination.open(mode) as output:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            output.write(chunk)
    _check_download(destination, content_type)
    return content_type


def _remote_filename(url: str) -> str | None:
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "nopsgsi/1"}, method="HEAD")
        response = urllib.request.urlopen(request, timeout=30)
        return _filename_from_headers(response.headers, url)
    except (urllib.error.HTTPError, urllib.error.URLError, OSError):
        return None


def _direct_download(url: str, download_dir: Path, filename: str | None = None) -> Path:
    download_dir.mkdir(parents=True, exist_ok=True)
    filename = _safe_filename(filename or _remote_filename(url) or _filename_from_url(url))
    destination = download_dir / filename

    aria2c = get_tool("aria2c")
    if aria2c:
        result = _run(
            [
                aria2c,
                "-x",
                "16",
                "-s",
                "16",
                "--allow-overwrite=true",
                "--auto-file-renaming=false",
                "--continue=true",
                "--file-allocation=none",
                "-d",
                str(download_dir),
                "-o",
                filename,
                url,
            ]
        )
        if result.returncode == 0:
            _check_download(destination)
            return destination

    curl = get_tool("curl")
    if curl:
        result = _run(
            [
                curl,
                "-L",
                "--fail",
                "--retry",
                "2",
                "-C",
                "-",
                "-o",
                str(destination),
                url,
            ]
        )
        if result.returncode == 0:
            _check_download(destination)
            return destination

    _python_download(url, destination)
    return destination


def _google_id(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url)
    match = re.search(r"/file/d/([^/]+)", parsed.path)
    if match:
        return match.group(1)
    return urllib.parse.parse_qs(parsed.query).get("id", [None])[0]


def _google_download(url: str, download_dir: Path) -> Path:
    gdown = get_tool("gdown")
    if gdown:
        expected = _filename_from_url(url)
        destination = download_dir / expected
        result = _run([gdown, "--fuzzy", "-O", str(destination), url])
        if result.returncode == 0 and destination.exists():
            _check_download(destination)
            return destination
        candidates = sorted(download_dir.glob("*"), key=lambda item: item.stat().st_mtime)
        if candidates:
            candidate = candidates[-1]
            _check_download(candidate)
            return candidate

    file_id = _google_id(url)
    if not file_id:
        raise DownloadError("could not find a Google Drive file ID")
    cookie_jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))
    first_url = "https://drive.usercontent.google.com/download?" + urllib.parse.urlencode(
        {"export": "download", "id": file_id}
    )
    try:
        response = _open(first_url, opener=opener, headers={"User-Agent": "nopsgsi/1"})
        body = response.read(4 * 1024 * 1024)
    except (urllib.error.URLError, OSError) as exc:
        raise DownloadError(f"Google Drive request failed: {exc}") from exc

    content_type = response.headers.get("Content-Type", "")
    filename = _filename_from_headers(response.headers, url)
    if "text/html" in content_type.lower() or body.lstrip().lower().startswith(b"<"):
        text = body.decode("utf-8", "replace")
        token = re.search(r"confirm=([0-9A-Za-z_-]+)", text)
        if token:
            query = {"export": "download", "id": file_id, "confirm": token.group(1)}
            response = _open(
                "https://drive.usercontent.google.com/download?" + urllib.parse.urlencode(query),
                opener=opener,
                headers={"User-Agent": "nopsgsi/1"},
            )
            body = None
            content_type = response.headers.get("Content-Type", "")
            filename = _filename_from_headers(response.headers, url)
        else:
            hidden = dict(re.findall(r'name=["\']([^"\']+)["\'][^>]*value=["\']([^"\']*)', text, re.I))
            hidden.update({"export": "download", "id": file_id})
            action = re.search(r'<form[^>]+action=["\']([^"\']+)', text, re.I)
            target = html.unescape(action.group(1)) if action else first_url
            response = _open(target + ("&" if "?" in target else "?") + urllib.parse.urlencode(hidden), opener=opener)
            body = None
            content_type = response.headers.get("Content-Type", "")
            filename = _filename_from_headers(response.headers, url)

    destination = download_dir / _safe_filename(filename, "gdrive.bin")
    if body is not None:
        destination.write_bytes(body)
    else:
        with destination.open("wb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
    _check_download(destination, content_type)
    return destination


def _mediafire_download(url: str, download_dir: Path) -> Path:
    text, _ = _fetch_text(url)
    links = re.findall(r'https?://[^"\'<> ]+', html.unescape(text))
    candidates = [link for link in links if "download" in link.lower() or "mediafireusercontent" in link.lower()]
    if not candidates:
        candidates = re.findall(r'(?:href|data-download)\s*=\s*["\']([^"\']+)', text, re.I)
    if not candidates:
        raise DownloadError("MediaFire page did not contain a download link")
    return _direct_download(candidates[0], download_dir)


def _pixeldrain_download(url: str, download_dir: Path) -> Path:
    match = re.search(r"/file/([^/?#]+)", urllib.parse.urlparse(url).path)
    if not match:
        raise DownloadError("could not find a Pixeldrain file ID")
    return _direct_download(f"https://pixeldrain.com/api/file/{match.group(1)}?download", download_dir)


def _gofile_download(url: str, download_dir: Path) -> Path:
    parsed = urllib.parse.urlparse(url)
    match = re.search(r"/(?:d|file)/([^/?#]+)", parsed.path)
    if not match:
        raise DownloadError("could not find a GoFile content ID")
    content_id = match.group(1)
    try:
        guest_request = urllib.request.Request(
            "https://api.gofile.io/accounts",
            data=b"",
            headers={"User-Agent": "nopsgsi/1", "Content-Type": "application/json"},
            method="POST",
        )
        guest_response = urllib.request.urlopen(guest_request, timeout=60)
        guest_data = json.loads(guest_response.read().decode("utf-8", "replace"))
        token = guest_data.get("data", {}).get("token", "")
        auth = {"Authorization": f"Bearer {token}"} if token else {}
        server_text, _ = _fetch_text("https://api.gofile.io/servers", headers=auth)
        server_data = json.loads(server_text)
        servers = server_data.get("data", {}).get("servers", [])
        server = servers[0].get("name") if servers else None
        api_url = f"https://api.gofile.io/contents/{content_id}"
        text, _ = _fetch_text(api_url, headers=auth)
        data = json.loads(text).get("data", {})
        files = data.get("children", data.get("files", {}))
        if isinstance(files, dict):
            values = files.values()
        else:
            values = files
        for item in values:
            link = item.get("link") or item.get("downloadPage")
            if link:
                return _direct_download(link, download_dir)
        if server:
            return _direct_download(f"https://{server}.gofile.io/download/{content_id}", download_dir)
    except (ValueError, KeyError, TypeError, DownloadError, urllib.error.URLError, OSError):
        pass
    raise DownloadError("GoFile API did not return a downloadable file")


def _mega_download(url: str, download_dir: Path) -> Path:
    tool = get_tool("mega-get") or get_tool("megadl")
    if not tool:
        raise DownloadError("Mega links need mega-get or megadl; install the Mega command-line client")
    before = {path.resolve() for path in download_dir.glob("*")}
    download_dir.mkdir(parents=True, exist_ok=True)
    if Path(tool).name == "mega-get":
        result = _run([tool, url, str(download_dir)])
    else:
        result = _run([tool, "--path", str(download_dir), url])
    if result.returncode:
        raise DownloadError("Mega download failed")
    candidates = [path for path in download_dir.glob("*") if path.resolve() not in before and path.is_file()]
    if not candidates:
        candidates = list(download_dir.glob("*"))
    if not candidates:
        raise DownloadError("Mega download did not create a file")
    candidate = max(candidates, key=lambda item: item.stat().st_mtime)
    _check_download(candidate)
    return candidate


def _normalize_host_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if "dropbox.com" in host:
        query["dl"] = ["1"]
        return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(query, doseq=True)))
    if "1drv.ms" in host or "onedrive.live.com" in host:
        query["download"] = ["1"]
        return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(query, doseq=True)))
    if "sourceforge.net" in host and "/files/" in parsed.path and not parsed.path.endswith("/download"):
        return urllib.parse.urlunparse(parsed._replace(path=parsed.path.rstrip("/") + "/download"))
    return url


def _download_url(url: str, download_dir: Path) -> Path:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if "drive.google.com" in host or "googleusercontent.com" in host:
        return _google_download(url, download_dir)
    if "mediafire.com" in host:
        return _mediafire_download(url, download_dir)
    if "pixeldrain.com" in host:
        return _pixeldrain_download(url, download_dir)
    if "gofile.io" in host:
        return _gofile_download(url, download_dir)
    if "mega.nz" in host or "mega.co.nz" in host:
        return _mega_download(url, download_dir)
    return _direct_download(_normalize_host_url(url), download_dir)


def download_input(source: str | os.PathLike[str], work_dir: str | os.PathLike[str] = "work") -> DownloadResult:
    value = os.fspath(source)
    if not is_url(value):
        path = Path(value).expanduser().resolve()
        if not path.exists():
            raise DownloadError(f"input does not exist: {path}")
        return DownloadResult(path=path, downloaded=False, source=value)
    download_dir = Path(work_dir).expanduser() / "downloads"
    path = _download_url(value, download_dir)
    return DownloadResult(path=path.resolve(), downloaded=True, source=value)


def remove_download(result: DownloadResult) -> None:
    if result.downloaded:
        try:
            result.path.unlink()
        except FileNotFoundError:
            pass


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Download a firmware archive or GSI")
    parser.add_argument("source", nargs="?")
    parser.add_argument("-i", "--input", dest="input_value")
    parser.add_argument("--url")
    parser.add_argument("--work-dir", default="work")
    args = parser.parse_args(argv)
    source = args.input_value or args.url or args.source
    if not source:
        parser.error("an input path or URL is required")
    try:
        result = download_input(source, args.work_dir)
    except DownloadError as exc:
        print(f"download error: {exc}", file=sys.stderr)
        return 2
    print(result.path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
