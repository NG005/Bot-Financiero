"""Formateo (HTML) y envío a Telegram respetando el límite de 4096 caracteres."""
from __future__ import annotations

import html
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

import config

logger = logging.getLogger(__name__)

TELEGRAM_LIMITE = 4096
MARGEN = 3900  # holgura para etiquetas HTML y encabezados
_CATEGORIAS: list[tuple[str, str]] = [
    ("Earnings", "📊"),
    ("IPO", "🚀"),
    ("Ejecutivo/M&A", "🏛️"),
    ("Macro/S&P500", "🌐"),
]


def _esc(texto: str) -> str:
    return html.escape(texto, quote=False)


def _entrada(n: dict[str, str]) -> str:
    url = html.escape(n["url"], quote=True)
    return f'▪️ <b><a href="{url}">{_esc(n["titulo_en_espanol"])}</a></b>\n{_esc(n["resumen"])}\n\n'


def formatear_mensajes(noticias: list[dict[str, str]]) -> list[str]:
    """Agrupa por categoría y parte en mensajes <= MARGEN caracteres (sin cortar una noticia)."""
    try:
        ahora = datetime.now(ZoneInfo(config.BOT_TZ))
    except Exception:  # noqa: BLE001 - zona inválida: caemos a hora local del runner
        ahora = datetime.now()
    encabezado = f"<b>📡 Radar financiero</b> · {ahora:%d/%m %H:%M}\n"

    mensajes: list[str] = []
    actual = encabezado
    for categoria, emoji in _CATEGORIAS:
        grupo = [n for n in noticias if n["categoria"] == categoria]
        cab = f"\n<b>{emoji} {_esc(categoria)}</b>\n"
        cab_cont = f"<b>{emoji} {_esc(categoria)}</b> <i>(cont.)</i>\n"
        primero = True
        for n in grupo:
            entrada = _entrada(n)
            bloque = (cab if primero else "") + entrada
            if len(actual) + len(bloque) > MARGEN:
                mensajes.append(actual.rstrip())
                actual, bloque = "", cab_cont + entrada
            actual += bloque
            primero = False
    if actual.strip():
        mensajes.append(actual.rstrip())
    return mensajes


def enviar_telegram(texto: str) -> bool:
    """POST directo a sendMessage. Maneja 429 (retry_after). Nunca loguea el token."""
    url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": config.TELEGRAM_CHAT_ID,
        "text": texto,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    for intento in range(1, 4):
        try:
            resp = requests.post(url, json=payload, timeout=config.HTTP_TIMEOUT)
        except requests.RequestException as exc:
            logger.warning("Telegram intento %d: %s", intento, type(exc).__name__)  # sin URL: contiene el token
            time.sleep(2 * intento)
            continue
        if resp.ok:
            return True
        if resp.status_code == 429:
            try:
                espera = float(resp.json().get("parameters", {}).get("retry_after", 5))
            except (ValueError, AttributeError):
                espera = 5.0
            logger.warning("Telegram 429: espero %.0fs", espera)
            time.sleep(min(espera, 60))
            continue
        logger.error("Telegram HTTP %d: %s", resp.status_code, resp.text[:300])
        return False
    return False


def notificar(noticias: list[dict[str, str]]) -> bool:
    """Envía todas las noticias. True solo si todos los mensajes salieron."""
    if not noticias:
        return True
    mensajes = formatear_mensajes(noticias)
    if config.DRY_RUN:
        for m in mensajes:
            logger.info("[DRY_RUN] Mensaje (%d chars):\n%s", len(m), m)
        return True
    ok = True
    for i, m in enumerate(mensajes, 1):
        enviado = enviar_telegram(m)
        logger.info("Telegram mensaje %d/%d (%d chars): %s", i, len(mensajes), len(m), "OK" if enviado else "FALLÓ")
        ok = ok and enviado
        time.sleep(1)  # cortesía con el rate limit del chat
    return ok
