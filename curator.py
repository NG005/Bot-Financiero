"""Curaduría editorial con LLM (Gemini / OpenAI / Anthropic) con salida JSON estructurada."""
from __future__ import annotations

import json
import logging
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import requests

import config

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """Sos el editor jefe de una mesa de noticias financieras de alto impacto. \
Recibís un arreglo JSON de ítems (idx, titulo, descripcion, fuente, fecha) y decidís cuáles \
merecen una alerta para un inversor profesional que sigue el S&P 500 y las IPOs en NASDAQ/NYSE.

SELECCIONÁ SOLO si el ítem trata de:
1. Earnings: resultados trimestrales de empresas del S&P 500 / grandes capitalizaciones (beat/miss \
relevante, cambios bruscos de guidance). Un calendario de reporte próximo solo sirve si es una \
empresa de primera línea.
2. Ejecutivo/M&A: renuncia, despido o sucesión de CEO/CFO/chair; fusiones, adquisiciones, \
desinversiones o spin-offs anunciados o confirmados; investigaciones o sanciones de SEC/DOJ/FTC, \
fraude contable, reexpresión de balances, quiebras.
3. IPO: debuts próximos relevantes, fijación de rango/precio inicial, y resultado del primer día \
de cotización en NASDAQ/NYSE.
4. Macro/S&P500: SOLO eventos con efecto directo y material sobre el S&P 500 en su conjunto \
(decisiones de la Fed, shocks sistémicos, cambios de composición del índice).

DESCARTÁ SIEMPRE:
- Explicaciones de movimientos diarios de precio ("por qué subió/bajó X un 1%").
- Opinión, análisis genérico, recomendaciones de compra/venta, cambios de rating de analistas, \
listas "acciones para comprar", finanzas personales, clickbait, contenido promocional.
- Rumores sin fuente identificable, cripto o commodities sin impacto corporativo directo.
- Duplicados: si varias fuentes cubren el mismo hecho, elegí UN solo ítem (el más completo).
Ante la duda, descartá. Es preferible enviar pocas alertas de calidad.

FORMATO DE SALIDA (únicamente JSON válido, sin texto extra ni markdown):
{"noticias": [{"idx": <int del ítem>, "titulo_en_espanol": "<título claro en español neutro>", \
"categoria": "<Earnings|IPO|Ejecutivo/M&A|Macro/S&P500>", \
"resumen": "<máximo 2 líneas (~220 caracteres), directo al grano, con cifras duras si el ítem las trae>"}]}
Si ningún ítem califica, devolvé {"noticias": []}.

REGLAS: usá exclusivamente datos presentes en el ítem (no inventes cifras ni hechos); mantené \
tickers y nombres propios; no incluyas la URL (se agrega luego)."""

_CODIGOS_REINTENTABLES = {408, 429, 500, 502, 503, 504, 529}
_CANON = {c.lower(): c for c in config.CATEGORIAS}


class ErrorLLM(Exception):
    """Error no recuperable al invocar el LLM."""


class _ErrorTransitorio(Exception):
    """Rate limit o falla temporal: vale la pena reintentar."""

    def __init__(self, mensaje: str, espera: float | None = None) -> None:
        super().__init__(mensaje)
        self.espera = espera


@dataclass
class ResultadoCuracion:
    seleccionadas: list[dict[str, str]] = field(default_factory=list)
    procesados_ids: set[str] = field(default_factory=set)  # lotes evaluados con éxito
    lotes_fallidos: int = 0


# --------------------------------------------------------------------------- #
# Proveedores
# --------------------------------------------------------------------------- #
def _post_json(url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=config.LLM_TIMEOUT)
    except (requests.Timeout, requests.ConnectionError) as exc:
        raise _ErrorTransitorio(f"{type(exc).__name__}") from exc
    if resp.status_code in _CODIGOS_REINTENTABLES:
        try:
            espera = float(resp.headers.get("retry-after", ""))
        except ValueError:
            espera = None
        raise _ErrorTransitorio(f"HTTP {resp.status_code}", espera)
    if not resp.ok:
        raise ErrorLLM(f"HTTP {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def _llamar_gemini(prompt: str) -> str:
    from google import genai
    from google.genai import errors, types

    client = genai.Client(api_key=config.GEMINI_API_KEY)
    try:
        resp = client.models.generate_content(
            model=config.LLM_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                response_mime_type="application/json",
                temperature=0.2,
            ),
        )
    except errors.APIError as exc:
        if getattr(exc, "code", None) in _CODIGOS_REINTENTABLES:
            raise _ErrorTransitorio(f"Gemini {exc.code}") from exc
        raise ErrorLLM(f"Gemini: {exc}") from exc
    return resp.text or ""


def _llamar_openai(prompt: str) -> str:
    data = _post_json(
        "https://api.openai.com/v1/chat/completions",
        {"Authorization": f"Bearer {config.OPENAI_API_KEY}"},
        {
            "model": config.LLM_MODEL,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
        },
    )
    return data["choices"][0]["message"]["content"] or ""


def _llamar_anthropic(prompt: str) -> str:
    data = _post_json(
        "https://api.anthropic.com/v1/messages",
        {"x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"},
        {
            "model": config.LLM_MODEL,
            "max_tokens": 4096,
            "temperature": 0.2,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": prompt}],
        },
    )
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


_PROVEEDORES: dict[str, Callable[[str], str]] = {
    "gemini": _llamar_gemini,
    "openai": _llamar_openai,
    "anthropic": _llamar_anthropic,
}


def _con_reintentos(fn: Callable[[str], str], prompt: str) -> str:
    """Backoff exponencial con jitter ante rate limits / errores transitorios."""
    for intento in range(1, config.LLM_MAX_REINTENTOS + 1):
        try:
            return fn(prompt)
        except _ErrorTransitorio as exc:
            if intento == config.LLM_MAX_REINTENTOS:
                raise ErrorLLM(f"Reintentos agotados ({exc})") from exc
            espera = min(exc.espera or config.LLM_BACKOFF_BASE * 2 ** (intento - 1), 120.0)
            espera += random.uniform(0, 1)
            logger.warning("LLM transitorio (%s). Reintento %d en %.0fs", exc, intento, espera)
            time.sleep(espera)
    raise ErrorLLM("Sin respuesta")  # inalcanzable, satisface al type checker


# --------------------------------------------------------------------------- #
# Parseo seguro
# --------------------------------------------------------------------------- #
def _parsear_json(texto: str) -> list[dict[str, Any]]:
    """Extrae la lista de noticias aunque venga con fences o texto extra."""
    limpio = re.sub(r"^```(?:json)?\s*|\s*```$", "", texto.strip(), flags=re.IGNORECASE)
    candidatos = [limpio]
    for ini, fin in (("{", "}"), ("[", "]")):
        i, j = limpio.find(ini), limpio.rfind(fin)
        if i != -1 and j > i:
            candidatos.append(limpio[i : j + 1])
    for cand in candidatos:
        try:
            data = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            data = data.get("noticias", [])
        if isinstance(data, list):
            return [d for d in data if isinstance(d, dict)]
    raise ValueError("La respuesta del LLM no contiene JSON válido")


def _validar(crudas: list[dict[str, Any]], lote: list[dict[str, Any]]) -> list[dict[str, str]]:
    salida: list[dict[str, str]] = []
    usados: set[int] = set()
    for c in crudas:
        try:
            idx = int(c["idx"])
        except (KeyError, TypeError, ValueError):
            continue
        if not 0 <= idx < len(lote) or idx in usados:
            continue
        titulo = str(c.get("titulo_en_espanol") or "").strip()
        resumen = str(c.get("resumen") or "").strip()
        if not titulo or not resumen:
            continue
        categoria = _CANON.get(str(c.get("categoria") or "").strip().lower(), "Macro/S&P500")
        usados.add(idx)
        salida.append(
            {
                "id": lote[idx]["id"],
                "titulo_en_espanol": titulo[:200],
                "categoria": categoria,
                "resumen": resumen[:350],
                "url": lote[idx]["url"],  # la URL siempre sale del ítem original
            }
        )
    return salida


# --------------------------------------------------------------------------- #
# API pública
# --------------------------------------------------------------------------- #
def _curar_lote(lote: list[dict[str, Any]]) -> list[dict[str, str]]:
    payload = json.dumps(
        [
            {
                "idx": i,
                "titulo": it["titulo"],
                "descripcion": (it.get("descripcion") or "")[:400],
                "fuente": it["fuente"],
                "fecha": it["fecha"],
            }
            for i, it in enumerate(lote)
        ],
        ensure_ascii=False,
    )
    hoy = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    prompt = f"Fecha actual: {hoy}. Evaluá estos {len(lote)} ítems y respondé solo con el JSON:\n{payload}"
    llamar = _PROVEEDORES[config.LLM_PROVIDER]

    ultimo_error: Exception | None = None
    for _ in range(2):  # un segundo intento si el JSON viene corrupto
        texto = _con_reintentos(llamar, prompt)
        try:
            return _validar(_parsear_json(texto), lote)
        except ValueError as exc:
            ultimo_error = exc
            logger.warning("JSON inválido del LLM: %s", exc)
    raise ErrorLLM(f"JSON inválido tras reintento: {ultimo_error}")


def curar_noticias(items: list[dict[str, Any]]) -> ResultadoCuracion:
    """Filtra y resume `items`. Un lote fallido no aborta los demás."""
    resultado = ResultadoCuracion()
    if config.LLM_PROVIDER not in _PROVEEDORES:
        raise ErrorLLM(f"LLM_PROVIDER no soportado: {config.LLM_PROVIDER}")

    for i in range(0, len(items), config.LLM_BATCH_SIZE):
        lote = items[i : i + config.LLM_BATCH_SIZE]
        try:
            elegidas = _curar_lote(lote)
        except ErrorLLM as exc:
            resultado.lotes_fallidos += 1
            logger.error("Lote %d falló (%d items quedan para la próxima corrida): %s", i // config.LLM_BATCH_SIZE + 1, len(lote), exc)
            continue
        resultado.seleccionadas.extend(elegidas)
        resultado.procesados_ids.update(it["id"] for it in lote)
        logger.info("Lote %d: %d/%d seleccionadas", i // config.LLM_BATCH_SIZE + 1, len(elegidas), len(lote))
    return resultado
