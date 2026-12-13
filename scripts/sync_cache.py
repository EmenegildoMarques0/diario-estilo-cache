import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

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


def with_query_params(url: str, **params: str | int) -> str:
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    for k, v in params.items():
        if v is not None and str(v) != "":
            query[k] = str(v)
    return urlunparse(parsed._replace(query=urlencode(query)))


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


def fetch_all_articles(
    initial_url: str,
    timeout: int,
    user_agent: str,
    max_pages: int,
    per_page: int,
) -> tuple[list[dict], int]:
    all_articles: list[dict] = []
    seen_ids: set[object] = set()
    visited_urls: set[str] = set()

    next_url: str | None = with_query_params(initial_url, per_page=per_page) if per_page > 0 else initial_url
    detected_per_page = per_page if per_page > 0 else 20
    page_count = 0

    while next_url:
        if next_url in visited_urls:
            print(f"Aviso: URL de paginação repetida ({next_url}), encerrando paginação.", file=sys.stderr)
            break

        page_count += 1
        if max_pages > 0 and page_count > max_pages:
            print(f"Aviso: limite MAX_PAGES ({max_pages}) atingido.", file=sys.stderr)
            break

        visited_urls.add(next_url)
        payload = fetch_json(next_url, timeout=timeout, user_agent=user_agent)
        page_data = payload.get("data")

        if not isinstance(page_data, list):
            raise ValueError(f"Resposta inválida na página {page_count}: 'data' não é lista.")

        if len(page_data) == 0:
            break

        meta = payload.get("meta") or {}
        if isinstance(meta.get("per_page"), int) and meta["per_page"] > 0:
            detected_per_page = meta["per_page"]

        for item in page_data:
            if not isinstance(item, dict):
                continue
            item_id = item.get("id")
            if item_id is not None and item_id in seen_ids:
                continue
            if item_id is not None:
                seen_ids.add(item_id)
            all_articles.append(item)

        links = payload.get("links") or {}
        current_page = meta.get("current_page")
        last_page = meta.get("last_page")

        raw_next = links.get("next")
        if raw_next:
            next_url = clean_url(raw_next)
        elif (
            isinstance(current_page, int)
            and isinstance(last_page, int)
            and current_page < last_page
        ):
            next_url = with_query_params(initial_url, page=current_page + 1)
        else:
            next_url = None

    return all_articles, detected_per_page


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


def page_url(base_prefix_url: str, page: int) -> str:
    return f"{base_prefix_url}-page-{page}.json"


def build_laravel_paginated_payload(
    page_items: list[dict],
    current_page: int,
    last_page: int,
    per_page: int,
    total: int,
    base_prefix_url: str,
) -> dict:
    from_idx = ((current_page - 1) * per_page) + 1 if page_items else None
    to_idx = ((current_page - 1) * per_page) + len(page_items) if page_items else None

    first_url = page_url(base_prefix_url, 1)
    last_url = page_url(base_prefix_url, last_page)
    prev_url = page_url(base_prefix_url, current_page - 1) if current_page > 1 else None
    next_url = page_url(base_prefix_url, current_page + 1) if current_page < last_page else None

    meta_links = [
        {
            "url": prev_url,
            "label": "&laquo; Previous",
            "page": current_page - 1 if current_page > 1 else None,
            "active": False,
        }
    ]
    for p in range(1, last_page + 1):
        meta_links.append(
            {
                "url": page_url(base_prefix_url, p),
                "label": str(p),
                "page": p,
                "active": p == current_page,
            }
        )
    meta_links.append(
        {
            "url": next_url,
            "label": "Next &raquo;",
            "page": current_page + 1 if current_page < last_page else None,
            "active": False,
        }
    )

    return {
        "data": page_items,
        "links": {
            "first": first_url,
            "last": last_url,
            "prev": prev_url,
            "next": next_url,
        },
        "meta": {
            "current_page": current_page,
            "from": from_idx,
            "last_page": last_page,
            "links": meta_links,
            "path": base_prefix_url,
            "per_page": per_page,
            "to": to_idx,
            "total": total,
        },
    }


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(path)


def main() -> int:
    load_env_file(ROOT_DIR / ".env")

    api_url = os.environ.get("API_URL", "").strip()
    output_rel = os.environ.get("OUTPUT_FILE", "data/articles.json").strip().lstrip("/")
    media_rel = os.environ.get("MEDIA_DIR", "media").strip().strip("/") or "media"
    media_replace_from = os.environ.get("MEDIA_REPLACE_FROM", "api.diariodoestilo.site").strip()
    media_replace_to = os.environ.get("MEDIA_REPLACE_TO", "api.diariodoestilo.com").strip()
    http_timeout = get_int_env("HTTP_TIMEOUT", 15)
    image_timeout = get_int_env("IMAGE_TIMEOUT", 20)
    max_pages = get_int_env("MAX_PAGES", 100)
    per_page_env = get_int_env("PER_PAGE", 0)
    cache_per_page_env = get_int_env("CACHE_PER_PAGE", 0)
    user_agent = os.environ.get("USER_AGENT", "DiarioDoEstiloCacheSync/1.0").strip()
    cdn_base_url = resolve_cdn_base_url()

    if not api_url:
        print("Erro: defina a variável de ambiente API_URL.", file=sys.stderr)
        return 1

    try:
        articles, api_per_page = fetch_all_articles(
            initial_url=api_url,
            timeout=http_timeout,
            user_agent=user_agent,
            max_pages=max_pages,
            per_page=per_page_env,
        )
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
        print(f"Aviso: falha ao paginar API ({exc}). Mantendo cache atual.", file=sys.stderr)
        return 0

    if not articles:
        print("Aviso: nenhum artigo retornado. Mantendo cache atual.", file=sys.stderr)
        return 0

    new_images = 0
    for article in articles:
        raw_cover = clean_url(article.get("cover_image"))
        if not raw_cover:
            continue

        candidate_urls = build_candidate_urls(
            raw_cover,
            from_host=media_replace_from,
            to_host=media_replace_to,
        )
        fallback_cover_url = candidate_urls[0]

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
                    fallback_cover_url = used_url
            except Exception as exc:
                print(f"Aviso: não foi possível baixar {raw_cover}: {exc}", file=sys.stderr)

            # Mantém o próprio campo 'cover_image' apontando para o CDN quando o arquivo existir
            if local_media_path.exists() and local_media_path.stat().st_size > 0 and cdn_base_url:
                article["cover_image"] = f"{cdn_base_url}/{rel_media_path}"
            else:
                article["cover_image"] = fallback_cover_url

    # Deriva o prefixo a partir de OUTPUT_FILE (ex: "data/articles.json" -> "data/articles")
    output_path = ROOT_DIR / output_rel
    base_prefix_rel = output_rel[:-5] if output_rel.endswith(".json") else output_rel
    base_prefix_url = f"{cdn_base_url}/{base_prefix_rel}" if cdn_base_url else base_prefix_rel

    per_page = cache_per_page_env if cache_per_page_env > 0 else api_per_page
    total = len(articles)
    last_page = max(1, math.ceil(total / per_page))

    # 1. Gera cada arquivo de página (ex: data/articles-page-1.json, data/articles-page-2.json, ...)
    for page in range(1, last_page + 1):
        start = (page - 1) * per_page
        end = start + per_page
        page_items = articles[start:end]
        page_payload = build_laravel_paginated_payload(
            page_items=page_items,
            current_page=page,
            last_page=last_page,
            per_page=per_page,
            total=total,
            base_prefix_url=base_prefix_url,
        )
        atomic_write_json(ROOT_DIR / f"{base_prefix_rel}-page-{page}.json", page_payload)

    # 2. Remove arquivos de página antigos excedentes caso o total diminua
    prefix_name = Path(base_prefix_rel).name
    for existing_file in output_path.parent.glob(f"{prefix_name}-page-*.json"):
        match = re.fullmatch(rf"{re.escape(prefix_name)}-page-(\d+)\.json", existing_file.name)
        if match and int(match.group(1)) > last_page:
            existing_file.unlink(missing_ok=True)

    # 3. Salva também o arquivo completo (ex: data/articles.json) no mesmo contrato
    full_payload = build_laravel_paginated_payload(
        page_items=articles,
        current_page=1,
        last_page=1,
        per_page=total,
        total=total,
        base_prefix_url=base_prefix_url,
    )
    atomic_write_json(output_path, full_payload)

    print(
        f"OK: {total} artigos salvos em {output_rel} e em {last_page} páginas "
        f"({base_prefix_rel}-page-1..{last_page}.json) ({new_images} novas imagens)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
