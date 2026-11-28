"""Recolectores: RSS y Finnhub, normalizados a {id, titulo, descripcion, url, fuente, fecha}."""
from __future__ import annotations

import hashlib
import html
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import feedparser
import requests

import config

logger = logging.getLogger(__name__)

Noticia = dict[str, Any]

_TAGS = re.compile(r"<[^>]+>")
_ESPACIOS = re.compile(r"\s+")
_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; BotFinanciero/1.0)"}


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #
def generar_id(url: str, titulo: str) -> str:
    """Hash estable: usa host+path (sin query) o, si no hay URL, el título."""
    partes = urlsplit((url or "").strip())
    base = f"{partes.netloc.lower()}{partes.path.rstrip('/')}" or titulo.strip().lower()
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:32]


def _limpiar(texto: str | None) -> str:
    if not texto:
        return ""
    return _ESPACIOS.sub(" ", html.unescape(_TAGS.sub(" ", texto))).strip()


def _fecha_entry(entry: Any) -> datetime:
    t = entry.get("published_parsed") or entry.get("updated_parsed")
    if t:
        return datetime(*t[:6], tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def _fmt_usd(valor: float | None) -> str:
    if valor is None:
        return "n/d"
    if abs(valor) >= 1e9:
        return f"US$ {valor / 1e9:,.2f} B"
    if abs(valor) >= 1e6:
        return f"US$ {valor / 1e6:,.1f} M"
    return f"US$ {valor:,.0f}"


def _a_float(valor: Any) -> float | None:
    try:
        return None if valor is None else float(valor)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# RSS
# --------------------------------------------------------------------------- #
def _leer_feed(nombre: str, url: str) -> list[Noticia]:
    resp = requests.get(url, headers=_HEADERS, timeout=config.HTTP_TIMEOUT)
    resp.raise_for_status()
    parsed = feedparser.parse(resp.content)
    limite = datetime.now(timezone.utc) - timedelta(hours=config.RSS_MAX_EDAD_HORAS)

    items: list[Noticia] = []
    for entry in parsed.entries:
        titulo = _limpiar(entry.get("title"))
        link = (entry.get("link") or "").strip()
        if not titulo or not link:
            continue
        fecha = _fecha_entry(entry)
        if fecha < limite:
            continue
        items.append(
            {
                "id": generar_id(link, titulo),
                "titulo": titulo,
                "descripcion": _limpiar(entry.get("summary") or entry.get("description")),
                "url": link,
                "fuente": nombre,
                "fecha": fecha.isoformat(),
            }
        )
    return items


def recolectar_rss() -> list[Noticia]:
    """Lee todos los feeds; un feed caído no interrumpe al resto."""
    todas: list[Noticia] = []
    for nombre, url in config.RSS_FEEDS.items():
        try:
            items = _leer_feed(nombre, url)
            logger.info("RSS %-22s -> %d items recientes", nombre, len(items))
            todas.extend(items)
        except Exception as exc:  # noqa: BLE001 - robustez deliberada
            logger.warning("RSS %s falló: %s: %s", nombre, type(exc).__name__, exc)
    return todas


# --------------------------------------------------------------------------- #
# Finnhub
# --------------------------------------------------------------------------- #
def _finnhub_get(endpoint: str, params: dict[str, str]) -> dict[str, Any]:
    resp = requests.get(
        f"{config.FINNHUB_BASE_URL}{endpoint}",
        params=params,
        headers={"X-Finnhub-Token": config.FINNHUB_API_KEY},  # header: el token no queda en URLs/logs
        timeout=config.HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def _veredicto(real: float, estimado: float | None) -> str:
    if estimado is None or estimado == 0:
        return "sin estimado comparable"
    desvio = (real - estimado) / abs(estimado) * 100
    if abs(desvio) < 1:
        return f"en línea ({desvio:+.1f}%)"
    return f"{'beat' if desvio > 0 else 'miss'} ({desvio:+.1f}%)"


def _es_earnings_relevante(fila: dict[str, Any]) -> bool:
    simbolo = (fila.get("symbol") or "").upper()
    if simbolo in config.SP500_REFERENTES:
        return True
    ingresos = _a_float(fila.get("revenueActual")) or _a_float(fila.get("revenueEstimate")) or 0.0
    return ingresos >= config.EARNINGS_MIN_REVENUE_USD


def _earning_a_noticia(fila: dict[str, Any]) -> Noticia | None:
    simbolo = (fila.get("symbol") or "").upper()
    fecha_txt = fila.get("date")
    if not simbolo or not fecha_txt:
        return None
    fecha = datetime.fromisoformat(fecha_txt).replace(tzinfo=timezone.utc)
    q, anio = fila.get("quarter"), fila.get("year")
    periodo = f"Q{q} {anio}" if q and anio else "trimestre"
    eps_real, eps_est = _a_float(fila.get("epsActual")), _a_float(fila.get("epsEstimate"))
    rev_real, rev_est = _a_float(fila.get("revenueActual")), _a_float(fila.get("revenueEstimate"))
    momento = {"bmo": "antes de la apertura", "amc": "después del cierre", "dmh": "durante la rueda"}.get(
        fila.get("hour") or "", "horario n/d"
    )

    if eps_real is not None:
        estado = "reported"
        titulo = f"{simbolo} reports {periodo} earnings: EPS {_veredicto(eps_real, eps_est)}"
        desc = (
            f"{simbolo} ({fecha_txt}) EPS real {eps_real:.2f} vs estimado "
            f"{'n/d' if eps_est is None else f'{eps_est:.2f}'}; ingresos {_fmt_usd(rev_real)} "
            f"vs estimado {_fmt_usd(rev_est)}."
        )
    else:
        estado = "scheduled"
        titulo = f"{simbolo} to report {periodo} earnings on {fecha_txt} ({momento})"
        desc = (
            f"Consenso: EPS {'n/d' if eps_est is None else f'{eps_est:.2f}'}, "
            f"ingresos {_fmt_usd(rev_est)}. Reporta {momento}."
        )
    return {
        "id": f"earn:{simbolo}:{fecha_txt}:{estado}",
        "titulo": titulo,
        "descripcion": desc,
        "url": f"https://finance.yahoo.com/quote/{simbolo}/",
        "fuente": "Finnhub Earnings",
        "fecha": fecha.isoformat(),
    }


def recolectar_earnings() -> list[Noticia]:
    """Calendario de earnings (ayer a +7 días), filtrado a grandes compañías."""
    if not config.FINNHUB_API_KEY:
        logger.info("Sin FINNHUB_API_KEY: se omite el calendario de earnings.")
        return []
    hoy: date = datetime.now(timezone.utc).date()
    params = {
        "from": (hoy - timedelta(days=config.EARNINGS_DIAS_ATRAS)).isoformat(),
        "to": (hoy + timedelta(days=config.EARNINGS_DIAS_ADELANTE)).isoformat(),
    }
    try:
        data = _finnhub_get("/calendar/earnings", params)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Finnhub earnings falló: %s: %s", type(exc).__name__, exc)
        return []

    items: list[Noticia] = []
    for fila in data.get("earningsCalendar") or []:
        try:
            if _es_earnings_relevante(fila):
                noticia = _earning_a_noticia(fila)
                if noticia:
                    items.append(noticia)
        except (ValueError, TypeError) as exc:
            logger.debug("Fila de earnings inválida (%s): %s", exc, fila)
    logger.info("Finnhub earnings -> %d relevantes", len(items))
    return items


def _ipo_a_noticia(fila: dict[str, Any]) -> Noticia | None:
    bolsa = (fila.get("exchange") or "").upper()
    estado = (fila.get("status") or "").lower()
    if estado == "withdrawn" or not any(b in bolsa for b in config.IPO_BOLSAS):
        return None
    valor = _a_float(fila.get("totalSharesValue"))
    if valor is not None and valor < config.IPO_MIN_VALOR_USD:
        return None
    nombre = fila.get("name") or fila.get("symbol")
    fecha_txt = fila.get("date")
    if not nombre or not fecha_txt:
        return None
    simbolo = fila.get("symbol") or "n/d"
    acciones = _a_float(fila.get("numberOfShares"))
    desc = (
        f"IPO en {fila.get('exchange')} ({estado or 'n/d'}), ticker {simbolo}. "
        f"Precio: {fila.get('price') or 'n/d'}; acciones: "
        f"{'n/d' if acciones is None else f'{acciones:,.0f}'}; valor total: {_fmt_usd(valor)}."
    )
    return {
        "id": f"ipo:{simbolo}:{nombre}:{fecha_txt}:{estado}",
        "titulo": f"{nombre} IPO ({simbolo}) set for {fecha_txt} on {fila.get('exchange')} - status: {estado}",
        "descripcion": desc,
        "url": "https://finnhub.io/",
        "fuente": "Finnhub IPO",
        "fecha": datetime.fromisoformat(fecha_txt).replace(tzinfo=timezone.utc).isoformat(),
    }


def recolectar_ipos() -> list[Noticia]:
    """Calendario de IPOs en NASDAQ/NYSE."""
    if not config.FINNHUB_API_KEY:
        logger.info("Sin FINNHUB_API_KEY: se omite el calendario de IPOs.")
        return []
    hoy = datetime.now(timezone.utc).date()
    params = {
        "from": (hoy - timedelta(days=config.IPO_DIAS_ATRAS)).isoformat(),
        "to": (hoy + timedelta(days=config.IPO_DIAS_ADELANTE)).isoformat(),
    }
    try:
        data = _finnhub_get("/calendar/ipo", params)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Finnhub IPO falló: %s: %s", type(exc).__name__, exc)
        return []

    items: list[Noticia] = []
    for fila in data.get("ipoCalendar") or []:
        try:
            noticia = _ipo_a_noticia(fila)
            if noticia:
                items.append(noticia)
        except (ValueError, TypeError) as exc:
            logger.debug("Fila de IPO inválida (%s): %s", exc, fila)
    logger.info("Finnhub IPO -> %d relevantes", len(items))
    return items
