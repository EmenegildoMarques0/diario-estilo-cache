import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent


def clean_url(url: str | None) -> str | None:
    if not url:
        return None
    # Corrige barras duplicadas após o domínio (mantendo https://)
    return re.sub(r"(?<!:)/{2,}", "/", url)


def fetch_json(url: str, timeout: int = 15) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "DiarioDoEstiloCacheSync/1.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw)


def download_image(url: str, dest_path: Path, timeout: int = 20) -> bool:
    if dest_path.exists() and dest_path.stat().st_size > 0:
        return False  # Já existe localmente

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "DiarioDoEstiloCacheSync/1.0",
            "Accept": "image/*,*/*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        if not data:
            raise ValueError(f"Imagem vazia em {url}")
        tmp_path.write_bytes(data)

    tmp_path.replace(dest_path)
    return True


def main() -> int:
    api_url = os.environ.get("API_URL", "").strip()
    output_rel = os.environ.get("OUTPUT_FILE", "data/featured.json").strip()
    github_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()  # ex: usuario/repo
    github_ref = os.environ.get("GITHUB_REF_NAME", "main").strip()

    if not api_url:
        print("Erro: defina a variável de ambiente API_URL.", file=sys.stderr)
        return 1

    try:
        payload = fetch_json(api_url)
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
        article["cover_image"] = raw_cover

        if raw_cover:
            filename = os.path.basename(raw_cover.split("?")[0])
            if filename:
                article_id = article.get("id", "misc")
                rel_media_path = f"media/{article_id}/{filename}"
                local_media_path = ROOT_DIR / rel_media_path

                try:
                    if download_image(raw_cover, local_media_path):
                        new_images += 1
                except Exception as exc:
                    print(f"Aviso: não foi possível baixar {raw_cover}: {exc}", file=sys.stderr)

                if github_repo:
                    article["cached_cover_image"] = (
                        f"https://cdn.jsdelivr.net/gh/{github_repo}@{github_ref}/{rel_media_path}"
                    )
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
