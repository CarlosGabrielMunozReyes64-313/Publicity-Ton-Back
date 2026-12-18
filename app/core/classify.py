"""Clasificación de contactos por país y sector del negocio (perfil de prospectos de Parze).

Orden de las fuentes, de la más fiable a la menos:

1. Perfil del agente local (`class_source = "profile"`): el lote llega como
   `parze-<nivel>-<país>-<sector>` (p. ej. `parze-A-MX-ferreterias`). Se toma tal cual.
2. Deducción (`class_source = "inferred"`), para el motor de la nube, los webhooks y los
   contactos antiguos:
   - país: dominio de la página (.co, .com.mx, .es…), dominio del correo, prefijo del teléfono
     (+57, +52, +34…) y, en el motor de scraping, nombres de países y ciudades en la página;
   - sector: palabras del dominio y la ruta de la URL, del dominio del correo y, en el motor
     de scraping, del título y el texto de la página.
3. Si no se puede deducir nada: `class_source = "none"` (se muestra como «Sin clasificar»).

`class_source = NULL` significa que el contacto aún no pasó por el clasificador (contactos
guardados antes de esta versión); `app.core.backfill` los completa en segundo plano.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from urllib.parse import urlparse

UNKNOWN = "unknown"  # valor de los filtros y de las estadísticas para «Sin clasificar»

SOURCE_PROFILE = "profile"
SOURCE_INFERRED = "inferred"
SOURCE_NONE = "none"

COUNTRY_NAMES: dict[str, str] = {
    "CO": "Colombia",
    "MX": "México",
    "AR": "Argentina",
    "CL": "Chile",
    "PE": "Perú",
    "EC": "Ecuador",
    "VE": "Venezuela",
    "UY": "Uruguay",
    "PY": "Paraguay",
    "BO": "Bolivia",
    "CR": "Costa Rica",
    "PA": "Panamá",
    "GT": "Guatemala",
    "HN": "Honduras",
    "SV": "El Salvador",
    "NI": "Nicaragua",
    "DO": "República Dominicana",
    "PR": "Puerto Rico",
    "CU": "Cuba",
    "BR": "Brasil",
    "ES": "España",
    "US": "Estados Unidos",
    "HISP": "Hispano (país sin identificar)",
}

SECTOR_LABELS: dict[str, str] = {
    "supermercados": "Supermercados",
    "droguerias": "Droguerías y farmacias",
    "ferreterias": "Ferreterías",
    "licores": "Licores",
    "panaderias": "Panaderías",
    "restaurantes": "Restaurantes",
    "mascotas": "Mascotas",
    "moda": "Moda",
    "belleza": "Belleza",
    "tecnologia": "Tecnología",
    "hogar": "Hogar",
    "papelerias": "Papelerías",
    "distribuidoras": "Distribuidoras",
    "floristerias": "Floristerías",
}

# --------------------------------------------------------------------------- #
# Perfil del agente local: <prefijo>-<nivel>-<país>-<sector>
# --------------------------------------------------------------------------- #
_PROFILE_RE = re.compile(
    r"^(?P<prefix>[A-Za-z0-9_]+)-(?P<level>[A-Da-dXx]|cliente|red)-(?P<country>[A-Za-z]{2}|HISP|hisp)-(?P<sector>[A-Za-z0-9_-]+)$"
)


@dataclass(frozen=True)
class Classification:
    country: str | None = None
    sector: str | None = None
    level: str | None = None
    source: str = SOURCE_NONE

    @property
    def empty(self) -> bool:
        return not (self.country or self.sector)


def parse_profile(batch_id: str | None) -> Classification | None:
    """Lee el perfil Parze del lote (`parze-A-MX-ferreterias`). None si el lote no lo trae."""
    if not batch_id:
        return None
    match = _PROFILE_RE.match(batch_id.strip())
    if not match:
        return None
    level = match.group("level")
    return Classification(
        country=match.group("country").upper(),
        sector=match.group("sector").lower()[:40],
        level=level.upper() if len(level) == 1 else level.lower(),
        source=SOURCE_PROFILE,
    )


# --------------------------------------------------------------------------- #
# Normalización de texto
# --------------------------------------------------------------------------- #
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _fold(text: str) -> str:
    """Minúsculas y sin tildes ('Droguería' → 'drogueria', 'Ñandú' → 'nandu')."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _tokens(text: str) -> list[str]:
    return [t for t in _NON_ALNUM.split(_fold(text)) if t]


# --------------------------------------------------------------------------- #
# País
# --------------------------------------------------------------------------- #
_TLD_COUNTRY: dict[str, str] = {
    "co": "CO", "mx": "MX", "ar": "AR", "cl": "CL", "pe": "PE", "ec": "EC", "ve": "VE", "uy": "UY",
    "py": "PY", "bo": "BO", "cr": "CR", "pa": "PA", "gt": "GT", "hn": "HN", "sv": "SV", "ni": "NI",
    "do": "DO", "pr": "PR", "cu": "CU", "br": "BR", "es": "ES", "cat": "ES", "gal": "ES", "eus": "ES",
    "us": "US",
}

# Prefijos internacionales (el más largo primero). Solo se usan con «+» delante.
_PHONE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("1809", "DO"), ("1829", "DO"), ("1849", "DO"), ("1787", "PR"), ("1939", "PR"),
    ("593", "EC"), ("598", "UY"), ("595", "PY"), ("591", "BO"), ("506", "CR"), ("507", "PA"),
    ("502", "GT"), ("504", "HN"), ("503", "SV"), ("505", "NI"),
    ("57", "CO"), ("52", "MX"), ("54", "AR"), ("56", "CL"), ("51", "PE"), ("58", "VE"),
    ("53", "CU"), ("55", "BR"), ("34", "ES"), ("1", "US"),
)

# Nombres de países y ciudades grandes (solo para el texto de una página: pista débil)
_COUNTRY_WORDS: dict[str, tuple[str, ...]] = {
    "CO": ("colombia", "bogota", "medellin", "barranquilla", "bucaramanga", "cali", "pereira", "manizales"),
    "MX": ("mexico", "cdmx", "guadalajara", "monterrey", "puebla", "queretaro", "tijuana", "merida yucatan"),
    "AR": ("argentina", "buenos aires", "rosario santa fe", "mendoza", "caba"),
    "CL": ("santiago de chile", "chile", "valparaiso", "vina del mar", "concepcion chile"),
    "PE": ("peru", "lima peru", "arequipa", "trujillo peru", "miraflores lima"),
    "EC": ("ecuador", "quito", "guayaquil"),
    "VE": ("venezuela", "caracas", "maracaibo", "barquisimeto"),
    "UY": ("uruguay", "montevideo"),
    "PY": ("paraguay", "asuncion"),
    "BO": ("bolivia", "cochabamba"),
    "CR": ("costa rica",),
    "PA": ("panama",),
    "GT": ("guatemala",),
    "HN": ("honduras", "tegucigalpa", "san pedro sula"),
    "SV": ("el salvador", "san salvador"),
    "NI": ("nicaragua", "managua"),
    "DO": ("republica dominicana", "santo domingo"),
    "PR": ("puerto rico",),
    "CU": ("cuba", "la habana"),
    "BR": ("brasil", "brazil", "sao paulo", "rio de janeiro", "belo horizonte"),
    "ES": ("espana", "spain", "madrid", "barcelona", "sevilla", "malaga", "zaragoza", "bilbao"),
    "US": ("estados unidos", "united states", "new york", "los angeles", "miami", "texas", "florida",
           "california", "chicago", "houston"),
}


def host_of(url: str | None) -> str | None:
    if not url:
        return None
    candidate = url if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", url) else f"https://{url}"
    try:
        host = urlparse(candidate).hostname
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower().strip(".")
    return host[4:] if host.startswith("www.") else host


def country_from_host(host: str | None) -> str | None:
    if not host or "." not in host:
        return None
    return _TLD_COUNTRY.get(host.rsplit(".", 1)[1])


def _email_domain(email: str | None) -> str | None:
    if not email or "@" not in email:
        return None
    return email.rsplit("@", 1)[1].lower() or None


def country_from_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if phone.strip().startswith("+"):
        for prefix, country in _PHONE_PREFIXES:
            if digits.startswith(prefix):
                return country
        return None
    # Sin «+»: solo los formatos sin ambigüedad (indicativo + número nacional completo)
    if len(digits) == 12 and digits.startswith("57"):
        return "CO"
    if len(digits) == 12 and digits.startswith("52"):
        return "MX"
    return None


def _count_phrases(padded: str, phrases: tuple[str, ...]) -> int:
    return sum(padded.count(f" {phrase} ") for phrase in phrases)


def country_from_text(text: str | None) -> str | None:
    """Pista débil: el país que más se nombra en la página (al menos 2 menciones y sin empate)."""
    if not text:
        return None
    padded = f" {' '.join(_tokens(text))} "
    scores = Counter({code: _count_phrases(padded, words) for code, words in _COUNTRY_WORDS.items()})
    ranked = scores.most_common(2)
    if not ranked or ranked[0][1] < 2:
        return None
    if len(ranked) > 1 and ranked[1][1] == ranked[0][1]:
        return None
    return ranked[0][0]


# --------------------------------------------------------------------------- #
# Sector
# --------------------------------------------------------------------------- #
# Palabras en español, inglés y portugués. Las que empiezan por «=» solo cuentan como palabra
# completa (son cortas o aparecen dentro de otras: «pet» en «competencia», «market» en «marketing»).
_SECTOR_WORDS: dict[str, tuple[str, ...]] = {
    "supermercados": (
        "supermercado", "supermarket", "hipermercado", "minimercado", "minimarket", "autoservicio",
        "abarrotes", "groceries", "grocery", "mercearia", "fruver", "=market", "=mercado", "=tienda de barrio",
    ),
    "droguerias": (
        "drogueria", "farmacia", "pharmacy", "drugstore", "botica", "drogaria", "farmaceutic", "=pharma",
    ),
    "ferreterias": (
        "ferreteria", "ferragens", "hardware", "herramientas", "materiales de construccion",
        "tornilleria", "ferretero", "=pinturas",
    ),
    "licores": (
        "licores", "licorera", "liquor", "vinoteca", "vinos", "wines", "cerveceria", "brewery", "destilados",
        "spirits", "adega", "=wine", "=beer", "=cervezas",
    ),
    "panaderias": (
        "panaderia", "pasteleria", "reposteria", "bakery", "padaria", "panificadora", "bizcocheria", "=tortas",
        "=pasteles", "=cakes",
    ),
    "restaurantes": (
        "restaurante", "restaurant", "pizzeria", "taqueria", "asadero", "parrilla", "burger", "hamburguesa",
        "comidas rapidas", "sushi", "cevicheria", "marisqueria", "steakhouse", "pizza", "=grill", "=food",
    ),
    "mascotas": (
        "mascota", "petshop", "veterinaria", "veterinary", "petstore", "=pet", "=pets", "=vet", "=perros",
        "=gatos",
    ),
    "moda": (
        "boutique", "fashion", "clothing", "calzado", "zapatos", "zapateria", "lenceria", "apparel",
        "=moda", "=ropa", "=roupa", "=shoes", "=jeans", "=vestidos",
    ),
    "belleza": (
        "belleza", "beauty", "cosmetic", "peluqueria", "barberia", "barbershop", "maquillaje", "makeup",
        "perfumeria", "estetica", "=spa", "=nails", "=unas", "=salon de belleza",
    ),
    "tecnologia": (
        "tecnologia", "technology", "computadores", "computo", "celulares", "electronica", "electronics",
        "informatica", "gadgets", "=tech", "=gamer",
    ),
    "hogar": (
        "muebles", "furniture", "decoracion", "colchones", "electrodomesticos", "moveis", "=hogar",
        "=decor", "=cocinas",
    ),
    "papelerias": (
        "papeleria", "papelaria", "stationery", "utiles escolares", "=libreria", "=miscelanea",
    ),
    "distribuidoras": (
        "distribuidor", "distribuciones", "mayorista", "wholesale", "importadora",
        "distributor", "=distribucion",
    ),
    "floristerias": (
        "floristeria", "floreria", "florist", "floricultura", "=flores", "=flowers",
    ),
}

_SECTOR_ORDER = tuple(_SECTOR_WORDS)
# Palabras compuestas (con espacio) se buscan como frase; el resto, dentro del texto o como palabra
_PREPARED: dict[str, tuple[tuple[str, bool], ...]] = {
    sector: tuple((w.lstrip("="), w.startswith("=") or " " in w) for w in words)
    for sector, words in _SECTOR_WORDS.items()
}


def _score_blob(compact: str, padded: str) -> Counter:
    """`compact`: texto sin separadores (para dominios pegados); `padded`: palabras separadas."""
    scores: Counter = Counter()
    for sector, words in _PREPARED.items():
        total = 0
        for word, exact in words:
            if exact:
                total += padded.count(f" {word} ")
            else:
                total += compact.count(word.replace(" ", ""))
        if total:
            scores[sector] = total
    return scores


def _best(scores: Counter, minimum: int = 1) -> str | None:
    if not scores:
        return None
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], _SECTOR_ORDER.index(kv[0])))
    best, value = ranked[0]
    if value < minimum:
        return None
    if len(ranked) > 1 and ranked[1][1] == value and minimum > 1:
        return None  # empate en el texto de la página: no se adivina
    return best


def sector_from_url(source_url: str | None, email: str | None = None) -> str | None:
    """Sector por las palabras del dominio (peso 3), del correo (peso 3) y de la ruta (peso 1)."""
    scores: Counter = Counter()
    host = host_of(source_url)
    parts: list[tuple[str, int]] = []
    if host:
        parts.append((host, 3))
        try:
            path = urlparse(source_url if "://" in (source_url or "") else f"https://{source_url}").path
        except ValueError:
            path = ""
        if path and path != "/":
            parts.append((path, 1))
    domain = _email_domain(email)
    if domain and domain != host:
        parts.append((domain, 3))
    for text, weight in parts:
        tokens = _tokens(text)
        compact = "".join(tokens)
        padded = f" {' '.join(tokens)} "
        for sector, value in _score_blob(compact, padded).items():
            scores[sector] += value * weight
    return _best(scores)


def sector_from_text(title: str | None, text: str | None) -> str | None:
    """Sector por el contenido de una página (título con peso 3). Exige al menos 3 coincidencias."""
    scores: Counter = Counter()
    for chunk, weight in ((title or "", 3), (text or "", 1)):
        if not chunk:
            continue
        tokens = _tokens(chunk)
        padded = f" {' '.join(tokens)} "
        # En el texto todas las palabras cuentan como palabra completa o prefijo de palabra
        # («restaurantes» cuenta para «restaurante»), nunca dentro de otra palabra.
        for sector, words in _PREPARED.items():
            total = 0
            for word, exact in words:
                if exact or " " in word:
                    total += padded.count(f" {word} ")
                else:
                    total += padded.count(f" {word}")
            if total:
                scores[sector] += total * weight
    return _best(scores, minimum=3)


# --------------------------------------------------------------------------- #
# API principal
# --------------------------------------------------------------------------- #
_TEXT_HEAD = 6000
_TEXT_TAIL = 2000


def classify_page(url: str | None, title: str | None, text: str | None) -> Classification:
    """Pista para todos los contactos de una página (la usa el motor de scraping)."""
    body = text or ""
    if len(body) > _TEXT_HEAD + _TEXT_TAIL:
        body = f"{body[:_TEXT_HEAD]} {body[-_TEXT_TAIL:]}"
    country = country_from_host(host_of(url)) or country_from_text(f"{title or ''} {body}")
    sector = sector_from_url(url) or sector_from_text(title, body)
    if not (country or sector):
        return Classification()
    return Classification(country=country, sector=sector, source=SOURCE_INFERRED)


def classify_contact(
    *,
    email: str | None,
    phone: str | None,
    source_url: str | None,
    batch_id: str | None = None,
    hint: Classification | None = None,
) -> Classification:
    profile = parse_profile(batch_id)
    if profile is not None:
        return profile
    country = (
        country_from_host(host_of(source_url))
        or country_from_host(_email_domain(email))
        or country_from_phone(phone)
        or (hint.country if hint else None)
    )
    sector = sector_from_url(source_url, email) or (hint.sector if hint else None)
    if not (country or sector):
        return Classification()
    return Classification(country=country, sector=sector, source=SOURCE_INFERRED)


def catalog() -> dict:
    """Catálogo para el panel (/api/meta)."""
    return {"countries": COUNTRY_NAMES, "sectors": SECTOR_LABELS, "unknown": UNKNOWN}


def countryName_es(code: str | None) -> str:
    """Nombre del país para mostrar (o el código si no está en el catálogo)."""
    if not code:
        return ""
    return COUNTRY_NAMES.get(code, code)


def sectorName_es(slug: str | None) -> str:
    """Nombre del sector para mostrar (o el código legible si no está en el catálogo)."""
    if not slug:
        return ""
    return SECTOR_LABELS.get(slug) or slug.replace("_", " ").replace("-", " ").capitalize()


# Nombres en inglés para las rutas de correo en inglés ({{pais}} y {{sector}})
COUNTRY_NAMES_EN: dict[str, str] = {
    "CO": "Colombia", "MX": "Mexico", "AR": "Argentina", "CL": "Chile", "PE": "Peru", "EC": "Ecuador",
    "VE": "Venezuela", "UY": "Uruguay", "PY": "Paraguay", "BO": "Bolivia", "CR": "Costa Rica",
    "PA": "Panama", "GT": "Guatemala", "HN": "Honduras", "SV": "El Salvador", "NI": "Nicaragua",
    "DO": "Dominican Republic", "PR": "Puerto Rico", "CU": "Cuba", "BR": "Brazil", "ES": "Spain",
    "US": "United States", "HISP": "Spanish-speaking country",
}
SECTOR_LABELS_EN: dict[str, str] = {
    "supermercados": "Supermarkets", "droguerias": "Pharmacies", "ferreterias": "Hardware stores",
    "licores": "Liquor stores", "panaderias": "Bakeries", "restaurantes": "Restaurants", "mascotas": "Pet stores",
    "moda": "Fashion", "belleza": "Beauty", "tecnologia": "Technology", "hogar": "Home goods",
    "papelerias": "Stationery stores", "distribuidoras": "Distributors", "floristerias": "Florists",
}


def countryName(code: str | None, language: str = "es") -> str:
    if language == "en" and code in COUNTRY_NAMES_EN:
        return COUNTRY_NAMES_EN[code]
    return countryName_es(code)


def sectorName(slug: str | None, language: str = "es") -> str:
    if language == "en" and slug in SECTOR_LABELS_EN:
        return SECTOR_LABELS_EN[slug]
    return sectorName_es(slug)
