"""Search agent: finds the best product image using DuckDuckGo Images."""

# O pacote `duckduckgo-search` foi renomeado para `ddgs`. As versões antigas
# falham com "403 Ratelimit" em toda requisição — o DuckDuckGo mudou o
# protocolo anti-bot e o cliente velho não acompanha. Preferimos `ddgs` e
# mantemos o antigo apenas como fallback.
try:
    from ddgs import DDGS

    _NEW_API = True
except ImportError:  # pragma: no cover
    from duckduckgo_search import DDGS

    _NEW_API = False

# Região usada na busca — produtos importados são catalogados no varejo BR.
_REGION = "br-pt"


# Keywords added to the query to bias toward clean product photos
_QUERY_SUFFIX = "produto foto fundo branco"

# Domains known to have clean product photos (preference order)
_PREFERRED_DOMAINS = [
    "mercadolivre.com.br",
    "americanas.com.br",
    "shopee.com.br",
    "amazon.com.br",
    "magazineluiza.com.br",
    "submarino.com.br",
    "aliexpress.com",
]


def build_query(description: str, reference: str = "") -> str:
    base = description
    # Use only first ~60 chars of description to keep query focused
    words = base.split()
    short = " ".join(words[:10])
    if reference and reference.upper() != "S/N":
        short = f"{reference} {short}"
    return f"{short} {_QUERY_SUFFIX}"


def _images(query: str, max_results: int) -> list:
    """Consulta o DuckDuckGo Images, abstraindo a diferença entre as duas APIs."""
    if _NEW_API:
        return DDGS().images(
            query,
            region=_REGION,
            safesearch="moderate",
            max_results=max_results,
        )
    with DDGS() as ddgs:
        return list(ddgs.images(query, max_results=max_results, safesearch="moderate"))


def search_product_image(description: str, reference: str = "", max_results: int = 10):
    """Return the best image URL found for the product, or None."""
    query = build_query(description, reference)

    try:
        results = _images(query, max_results)
    except Exception as exc:
        print(f"  [search] Error for '{query[:40]}...': {exc}")
        return None

    if not results:
        return None

    # Prefer results from known e-commerce domains
    for domain in _PREFERRED_DOMAINS:
        for r in results:
            if domain in r.get("url", ""):
                return r["image"]

    # Fallback: first result with a usable image extension
    for r in results:
        img = r.get("image", "")
        if any(img.lower().endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp")):
            return img

    # Last resort: whatever the first result has
    return results[0].get("image") if results else None
