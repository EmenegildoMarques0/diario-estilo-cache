import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse, urlunparse

ROOT_DIR = Path(__file__).resolve().parent.parent


def load_env_file(env_path: Path) -> None:
    if not env_path.is_file():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def get_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def clean_url(url: str | None) -> str | None:
    if not url:
        return None
    return re.sub(r"(?<!:)/{2,}", "/", url)


def replace_host(url: str, from_host: str, to_host: str) -> str:
    if not from_host or not to_host:
        return url
    parsed = urlparse(url)
    if parsed.netloc.lower() == from_host.lower():
        return urlunparse(parsed._replace(netloc=to_host))
    return url


def build_candidate_urls(raw_url: str, from_host: str, to_host: str) -> list[str]:
    candidates: list[str] = []
    preferred_url = replace_host(raw_url, from_host, to_host)

    for candidate in (preferred_url, raw_url):
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    return candidates


def resolve_cdn_base_url() -> str:
    explicit_cdn = os.environ.get("CDN_BASE_URL", "").strip().rstrip("/")
    if explicit_cdn:
        return explicit_cdn

    github_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    github_ref = os.environ.get("GITHUB_REF_NAME", "main").strip()
    if github_repo:
        return f"https://cdn.jsdelivr.net/gh/{github_repo}@{github_ref}"

    return ""


def fetch_json(url: str, timeout: int, user_agent: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw)


def download_image_from_candidates(
    urls: list[str],
    dest_path: Path,
    timeout: int,
    user_agent: str,
) -> tuple[bool, str | None]:
    if dest_path.exists() and dest_path.stat().st_size > 0:
        return False, urls[0] if urls else None

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
    last_error: Exception | None = None

    for url in urls:
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": user_agent,
                    "Accept": "image/*,*/*;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                if not data:
                    raise ValueError(f"Imagem vazia em {url}")
                tmp_path.write_bytes(data)

            tmp_path.replace(dest_path)
            return True, url
        except Exception as exc:
            last_error = exc
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    raise RuntimeError(f"Todas as URLs falharam ({urls}): {last_error}")


def main() -> int:
    load_env_file(ROOT_DIR / ".env")

    api_url = os.environ.get("API_URL", "").strip()
    output_rel = os.environ.get("OUTPUT_FILE", "data/featured.json").strip().lstrip("/")
    media_rel = os.environ.get("MEDIA_DIR", "media").strip().strip("/") or "media"
    media_replace_from = os.environ.get("MEDIA_REPLACE_FROM", "api.diariodoestilo.site").strip()
    media_replace_to = os.environ.get("MEDIA_REPLACE_TO", "api.diariodoestilo.com").strip()
    http_timeout = get_int_env("HTTP_TIMEOUT", 15)
    image_timeout = get_int_env("IMAGE_TIMEOUT", 20)
    user_agent = os.environ.get("USER_AGENT", "DiarioDoEstiloCacheSync/1.0").strip()
    cdn_base_url = resolve_cdn_base_url()

    if not api_url:
        print("Erro: defina a variável de ambiente API_URL.", file=sys.stderr)
        return 1

    try:
        payload = fetch_json(api_url, timeout=http_timeout, user_agent=user_agent)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"Aviso: falha ao consultar API ({exc}). Mantendo cache atual.", file=sys.stderr)
        return 0

    articles = payload.get("data")
    if not isinstance(articles, list) or len(articles) == 0:
        print("Aviso: resposta sem lista 'data' válida. Mantendo cache atual.", file=sys.stderr)
        return 0

    new_images = 0
    for article in articles:
        if not isinstance(article, dict):
            continue

        raw_cover = clean_url(article.get("cover_image"))
        if not raw_cover:
            continue

        candidate_urls = build_candidate_urls(
            raw_cover,
            from_host=media_replace_from,
            to_host=media_replace_to,
        )
        # Atualiza cover_image para o domínio preferencial (.com)
        article["cover_image"] = candidate_urls[0]

        filename = os.path.basename(raw_cover.split("?")[0])
        if filename:
            article_id = article.get("id", "misc")
            rel_media_path = f"{media_rel}/{article_id}/{filename}"
            local_media_path = ROOT_DIR / rel_media_path

            try:
                downloaded, used_url = download_image_from_candidates(
                    candidate_urls,
                    local_media_path,
                    timeout=image_timeout,
                    user_agent=user_agent,
                )
                if downloaded:
                    new_images += 1
                if used_url:
                    article["cover_image"] = used_url
            except Exception as exc:
                print(f"Aviso: não foi possível baixar {raw_cover}: {exc}", file=sys.stderr)

            if cdn_base_url:
                article["cached_cover_image"] = f"{cdn_base_url}/{rel_media_path}"
            else:
                article["cached_cover_image"] = rel_media_path

    output_path = ROOT_DIR / output_rel
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_json = output_path.with_suffix(".json.tmp")
    tmp_json.write_text(
        json.dumps({"data": articles}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_json.replace(output_path)

    print(f"OK: {len(articles)} artigos salvos em {output_rel} ({new_images} novas imagens).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
