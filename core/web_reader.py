"""Web reader — fetch and extract text from URLs (web pages, GitHub, etc.)."""

import asyncio
import html
import re
import socket
import ipaddress
import logging
from urllib.parse import urljoin, urlparse

import httpx

from core.config import settings

logger = logging.getLogger(__name__)

_GITHUB_API = "https://api.github.com"


def _resolve(url, public_only=False):
    target = httpx.URL(url)
    if (
        target.scheme not in ("https", "http")
        or not target.host
        or target.userinfo
        or target.port is not None
        or (public_only and target.scheme != "https")
    ):
        raise UnsafeURLError()
    own = {h.strip().lower() for h in settings.OWN_HOSTS.split(",") if h.strip()}
    if not public_only and target.scheme == "https" and target.host in own:
        return target.host
    addresses = [ipaddress.ip_address(i[4][0]) for i in socket.getaddrinfo(target.host, None)]
    if not addresses or any(not a.is_global or a.is_multicast or a.is_reserved for a in addresses):
        raise UnsafeURLError()
    return str(addresses[0])


def is_safe_public_url(url):
    try:
        _resolve(url)
        return True
    except Exception:
        return False


class UnsafeURLError(Exception):
    """URL (или шаг его редиректа) ведёт во внутреннюю сеть."""


def _http_client(timeout: float) -> httpx.AsyncClient:
    # Редиректы — только вручную в safe_get, с проверкой каждого шага.
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False)


async def safe_get(
    url: str,
    *,
    headers: dict | None = None,
    timeout: float = 15,
    max_redirects: int = 5,
    max_bytes=4 * 1024 * 1024,
    public_only=False,
) -> httpx.Response:
    """Resolve each hop once. Connect to the checked IP with the original Host and TLS name."""
    async with asyncio.timeout(timeout):
        for _ in range(max_redirects + 1):
            try:
                ip = await asyncio.to_thread(_resolve, url, public_only)
            except Exception:
                raise UnsafeURLError() from None
            target = httpx.URL(url)
            h = {**(headers or {}), "Host": target.netloc.decode(), "Accept-Encoding": "identity"}
            async with _http_client(timeout) as client:
                async with client.stream(
                    "GET",
                    target.copy_with(host=ip),
                    headers=h,
                    extensions={"sni_hostname": target.raw_host.decode()},
                ) as r:
                    if r.is_redirect:
                        url = urljoin(url, r.headers["location"])
                        headers = None
                        continue
                    if r.headers.get("content-encoding", "identity") != "identity":
                        raise UnsafeURLError()
                    data = bytearray()
                    async for chunk in r.aiter_bytes():
                        if len(data) + len(chunk) > max_bytes:
                            raise UnsafeURLError()
                        data.extend(chunk)
                    return httpx.Response(
                        r.status_code,
                        headers=r.headers,
                        content=bytes(data),
                        request=httpx.Request("GET", target),
                    )
    raise UnsafeURLError()


def _github_headers(repository="") -> dict:
    """Build GitHub API headers, with auth token if available."""
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "VKAdminBot/1.0",
    }
    if settings.GITHUB_TOKEN and repository in {
        r.strip() for r in settings.GITHUB_REPOS.split(",") if r.strip()
    }:
        headers["Authorization"] = f"token {settings.GITHUB_TOKEN}"
    return headers


async def read_url(url: str) -> str:
    """
    Fetch a URL and return extracted text content.
    Automatically detects GitHub repos and uses API for better data.
    Returns plain text, max ~5000 chars.
    """
    parsed = urlparse(url)

    if parsed.hostname in ("github.com", "www.github.com"):
        return await _read_github(parsed.path.strip("/"))

    return await _read_webpage(url)


async def _read_webpage(url: str) -> str:
    """Fetch a web page and extract readable text."""
    try:
        resp = await safe_get(url, timeout=20, headers={
            "User-Agent": "Mozilla/5.0 (compatible; VKAdminBot/1.0)"
        })
        resp.raise_for_status()

        raw_html = resp.text

        # Remove script/style tags
        raw_html = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", "", raw_html, flags=re.DOTALL | re.IGNORECASE)
        # Remove HTML tags
        text = re.sub(r"<[^>]+>", " ", raw_html)
        # Clean up whitespace
        text = re.sub(r"\s+", " ", text).strip()
        # Decode HTML entities
        text = html.unescape(text)

        return text[:5000]
    except Exception as e:
        logger.error("Page fetch failed (%s)", type(e).__name__)
        return "Ошибка загрузки страницы"


async def _read_github(repo_path: str) -> str:
    """
    Read GitHub repo data via API.
    Supports:
      - owner/repo → recent commits + description
      - owner/repo/releases → releases
      - owner/repo/commits → commits
    """
    parts = repo_path.split("/")
    if len(parts) < 2:
        return await _read_webpage(f"https://github.com/{repo_path}")

    owner, repo = parts[0], parts[1]
    # Remove .git suffix if present
    repo = repo.removesuffix(".git")
    sub = parts[2] if len(parts) > 2 else ""

    if not re.fullmatch(r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+", f"{owner}/{repo}") or repo in {".", ".."}:
        return "Ошибка: адрес репозитория"
    headers = _github_headers(f"{owner}/{repo}")

    try:
        # Always get repo info
        repo_resp = await safe_get(f"{_GITHUB_API}/repos/{owner}/{repo}", headers=headers)
        repo_data = repo_resp.json() if repo_resp.status_code == 200 else {}
        result_parts = []
        if repo_data:
            result_parts.append(
                f"Репозиторий: {repo_data.get('full_name', repo_path)}\n"
                f"Описание: {repo_data.get('description', 'нет')}\n"
                f"Звёзды: {repo_data.get('stargazers_count', 0)}, "
                f"Форки: {repo_data.get('forks_count', 0)}\n"
                f"Язык: {repo_data.get('language', '?')}"
            )
        if sub == "releases" or not sub:
            # Fetch releases
            rel_resp = await safe_get(
                f"{_GITHUB_API}/repos/{owner}/{repo}/releases?per_page=5",
                headers=headers,
            )
            if rel_resp.status_code == 200:
                releases = rel_resp.json()
                if releases:
                    result_parts.append("\n--- Последние релизы ---")
                    for rel in releases[:5]:
                        tag = rel.get("tag_name", "?")
                        name = rel.get("name", tag)
                        body = rel.get("body", "")[:500]
                        date = rel.get("published_at", "")[:10]
                        result_parts.append(f"\n[{tag}] {name} ({date})\n{body}")
        # Always fetch recent commits
        commits_resp = await safe_get(
            f"{_GITHUB_API}/repos/{owner}/{repo}/commits?per_page=20",
            headers=headers,
        )
        if commits_resp.status_code == 200:
            commits = commits_resp.json()
            if commits:
                result_parts.append("\n--- Последние коммиты ---")
                for c in commits[:20]:
                    sha = c.get("sha", "")[:7]
                    msg = c.get("commit", {}).get("message", "").split("\n")[0]
                    date = c.get("commit", {}).get("author", {}).get("date", "")[:10]
                    author = c.get("commit", {}).get("author", {}).get("name", "?")
                    result_parts.append(f"[{sha}] {date} {author}: {msg}")
        return "\n".join(result_parts)[:5000]
    except Exception as e:
        logger.error("GitHub API error (%s)", type(e).__name__)
        return await _read_webpage(f"https://github.com/{repo_path}")


