"""Configuración central: variables de entorno, fuentes y pre-filtros."""
from __future__ import annotations

import os
import re
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _env(nombre: str, defecto: str = "") -> str:
    """Lee una variable de entorno tratando el string vacío como 'no definida'."""
    return (os.getenv(nombre) or "").strip() or defecto


# --------------------------------------------------------------------------- #
# Secrets / entorno
# --------------------------------------------------------------------------- #
FINNHUB_API_KEY = _env("FINNHUB_API_KEY")
TELEGRAM_BOT_TOKEN = _env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = _env("TELEGRAM_CHAT_ID")

LLM_PROVIDER = _env("LLM_PROVIDER", "gemini").lower()  # gemini | openai | anthropic
_MODELOS_POR_DEFECTO = {
    "gemini": "gemini-2.5-flash",
    "openai": "gpt-4.1-mini",
    "anthropic": "claude-haiku-5-5",
}
LLM_MODEL = _env("LLM_MODEL", _MODELOS_POR_DEFECTO.get(LLM_PROVIDER, ""))
_LLM_KEY_ENV = {
    "gemini": "GEMINI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
}
GEMINI_API_KEY = _env("GEMINI_API_KEY")
OPENAI_API_KEY = _env("OPENAI_API_KEY")
ANTHROPIC_API_KEY = _env("ANTHROPIC_API_KEY")

DRY_RUN = _env("DRY_RUN", "0") in {"1", "true", "True"}  # no envía ni guarda
BOT_TZ = _env("BOT_TZ", "America/Argentina/Buenos_Aires")

# --------------------------------------------------------------------------- #
# Persistencia
# --------------------------------------------------------------------------- #
DB_PATH = Path(_env("DB_PATH", str(BASE_DIR / "noticias_vistas.db")))
DB_RETENCION_DIAS = 30

# --------------------------------------------------------------------------- #
# Recolección
# --------------------------------------------------------------------------- #
HTTP_TIMEOUT = 15  # segundos
RSS_MAX_EDAD_HORAS = 24
FINNHUB_BASE_URL = "https://finnhub.io/api/v1"

# Las URLs de RSS cambian con el tiempo: si alguna falla, el bot sigue con el resto.
RSS_FEEDS: dict[str, str] = {
    "Yahoo Finance": "https://finance.yahoo.com/news/rssindex",
    "CNBC Top News": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
    "CNBC Earnings": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=15839135",
    "CNBC Finance": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664",
    "MarketWatch Top": "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    "MarketWatch Realtime": "https://feeds.content.dowjones.io/public/rss/mw_realtimeheadlines",
    "Investing.com": "https://www.investing.com/rss/news_25.rss",
}

# Finnhub: ventanas y umbrales
EARNINGS_DIAS_ATRAS = 1
EARNINGS_DIAS_ADELANTE = 7
EARNINGS_MIN_REVENUE_USD = 10_000_000_000  # además de la lista de mega-caps
IPO_DIAS_ATRAS = 3
IPO_DIAS_ADELANTE = 14
IPO_MIN_VALOR_USD = 100_000_000
IPO_BOLSAS = ("NASDAQ", "NYSE")

# Fuentes ya estructuradas y pre-filtradas: no pasan por el filtro de keywords.
FUENTES_SIN_PREFILTRO = {"Finnhub Earnings", "Finnhub IPO"}

# Mega-caps / referentes del S&P 500 (no exhaustivo; el umbral de revenue completa).
SP500_REFERENTES: frozenset[str] = frozenset(
    """AAPL MSFT NVDA AMZN GOOGL GOOG META TSLA AVGO BRK.B LLY JPM V UNH XOM MA COST
    HD PG JNJ WMT NFLX BAC ABBV CRM ORCL CVX KO MRK AMD PEP TMO ADBE LIN ACN MCD
    CSCO ABT WFC GE IBM DIS QCOM TXN PM INTU CAT VZ AMGN ISRG NOW GS MS SPGI BKNG
    RTX T AXP UBER PFE NEE LOW HON UNP BLK C DHR AMAT PGR SYK ETN COP BA LMT
    DE ADP MU PANW GILD ADI MDT BMY SBUX INTC MMC FI CB PLTR ANET KLAC LRCX
    UPS NKE MDLZ SO DUK TMUS CMCSA ELV CVS TGT F GM PYPL SCHW BX CI MO""".split()
)

# --------------------------------------------------------------------------- #
# Pre-filtro rápido (antes de gastar tokens)
# --------------------------------------------------------------------------- #
_INCLUIR = [
    r"earnings", r"quarterly results", r"first[- ]quarter", r"second[- ]quarter",
    r"third[- ]quarter", r"fourth[- ]quarter", r"guidance", r"outlook", r"forecast",
    r"beats?", r"miss(?:es|ed)?", r"profit warning", r"revenue",
    r"ceo", r"chief executive", r"cfo", r"chairman", r"steps? down", r"resign\w*",
    r"retire\w*", r"succe\w+", r"appoint\w*", r"names? new", r"ousted?", r"fired",
    r"acqui\w+", r"merger", r"merge\w*", r"buyout", r"takeover", r"to buy", r"deal",
    r"spin[- ]?off", r"divest\w*", r"bid for",
    r"sec\b", r"investigation", r"probe", r"subpoena", r"antitrust", r"doj",
    r"ftc", r"lawsuit", r"settle\w*", r"fraud", r"restat\w+", r"bankruptcy",
    r"ipo", r"initial public offering", r"debut", r"prices? (?:its )?(?:ipo|shares)",
    r"files? to go public", r"direct listing", r"roadshow",
    r"fed\b", r"rate (?:cut|hike|decision)", r"fomc", r"s&p 500", r"recession",
]
_EXCLUIR = [
    r"why is\b", r"why are\b", r"why did\b", r"here'?s why", r"should you buy",
    r"stocks? to buy", r"best stocks?", r"top stocks?", r"motley fool",
    r"is it too late", r"price prediction", r"what to know before", r"cramer",
    r"how to invest", r"millionaire", r"retirement", r"dividend stocks?",
    r"zacks", r"horoscope", r"\bwatchlist\b", r"stocks? making the biggest",
]
RE_INCLUIR = re.compile("|".join(_INCLUIR), re.IGNORECASE)
RE_EXCLUIR = re.compile("|".join(_EXCLUIR), re.IGNORECASE)

# --------------------------------------------------------------------------- #
# Curaduría (LLM)
# --------------------------------------------------------------------------- #
LLM_BATCH_SIZE = 25
MAX_ITEMS_POR_EJECUCION = 75
LLM_TIMEOUT = 90
LLM_MAX_REINTENTOS = 4
LLM_BACKOFF_BASE = 5.0  # segundos; se duplica en cada reintento
CATEGORIAS = ("Earnings", "IPO", "Ejecutivo/M&A", "Macro/S&P500")


def validar_config() -> list[str]:
    """Devuelve la lista de variables obligatorias que faltan."""
    faltan: list[str] = []
    if not DRY_RUN:
        if not TELEGRAM_BOT_TOKEN:
            faltan.append("TELEGRAM_BOT_TOKEN")
        if not TELEGRAM_CHAT_ID:
            faltan.append("TELEGRAM_CHAT_ID")
    clave = _LLM_KEY_ENV.get(LLM_PROVIDER)
    if clave is None:
        faltan.append(f"LLM_PROVIDER válido (recibido: {LLM_PROVIDER!r})")
    elif not _env(clave):
        faltan.append(clave)
    return faltan
