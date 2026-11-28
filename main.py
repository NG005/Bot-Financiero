"""Orquestador: recolecta -> deduplica -> pre-filtra -> cura (LLM) -> notifica -> persiste."""
from __future__ import annotations

import logging
import sys
from typing import Any

import collectors
import config
import curator
import database
import notifier

logger = logging.getLogger("bot_financiero")


def prefiltrar(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Descarta ruido obvio con regex antes de gastar tokens."""
    pasan: list[dict[str, Any]] = []
    for it in items:
        if it["fuente"] in config.FUENTES_SIN_PREFILTRO:
            pasan.append(it)
            continue
        texto = f"{it['titulo']} {it.get('descripcion', '')[:300]}"
        if config.RE_EXCLUIR.search(it["titulo"]):
            continue
        if config.RE_INCLUIR.search(texto):
            pasan.append(it)
    return pasan


def recolectar_todo() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for nombre, fn in (
        ("RSS", collectors.recolectar_rss),
        ("Finnhub Earnings", collectors.recolectar_earnings),
        ("Finnhub IPO", collectors.recolectar_ipos),
    ):
        try:
            items.extend(fn())
        except Exception:  # noqa: BLE001 - ninguna fuente debe romper la corrida
            logger.exception("Colector %s falló inesperadamente", nombre)
    # Deduplicación dentro de la corrida (misma URL en varios feeds)
    unicos = {it["id"]: it for it in items}
    return list(unicos.values())


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )
    faltan = config.validar_config()
    if faltan:
        logger.error("Faltan variables de entorno: %s", ", ".join(faltan))
        return 1
    if config.DRY_RUN:
        logger.warning("DRY_RUN activo: no se enviará a Telegram ni se escribirá la base.")

    database.init_db()
    if not config.DRY_RUN:
        logger.info("Purga: %d registros >%d días eliminados", database.purgar_viejos(), config.DB_RETENCION_DIAS)

    crudas = recolectar_todo()
    vistos = database.ids_vistos(it["id"] for it in crudas)
    nuevas = [it for it in crudas if it["id"] not in vistos]
    logger.info("Recolectadas: %d | nuevas (no vistas): %d", len(crudas), len(nuevas))

    candidatas = prefiltrar(nuevas)
    # Orden estable: lo más reciente primero y, encima, las fuentes estructuradas (Finnhub)
    candidatas.sort(key=lambda it: it["fecha"], reverse=True)
    candidatas.sort(key=lambda it: it["fuente"] not in config.FUENTES_SIN_PREFILTRO)
    if len(candidatas) > config.MAX_ITEMS_POR_EJECUCION:
        logger.warning("Se recortan %d -> %d candidatas (el resto queda para la próxima corrida)",
                       len(candidatas), config.MAX_ITEMS_POR_EJECUCION)
        candidatas = candidatas[: config.MAX_ITEMS_POR_EJECUCION]
    logger.info("Tras pre-filtro: %d candidatas para el LLM", len(candidatas))

    if not candidatas:
        logger.info("Nada nuevo que evaluar. Fin.")
        return 0

    try:
        resultado = curator.curar_noticias(candidatas)
    except curator.ErrorLLM as exc:
        logger.error("Curaduría abortada: %s", exc)
        return 1

    logger.info("Curaduría: %d seleccionadas de %d evaluadas (%d lotes fallidos)",
                len(resultado.seleccionadas), len(resultado.procesados_ids), resultado.lotes_fallidos)

    por_id = {it["id"]: it for it in candidatas}
    enviadas_ids = {n["id"] for n in resultado.seleccionadas}
    descartadas = [por_id[i] for i in resultado.procesados_ids - enviadas_ids]

    notificado = notifier.notificar(resultado.seleccionadas)

    if not config.DRY_RUN:
        # Descartadas: ya evaluadas, no se reprocesan. Seleccionadas: solo si Telegram confirmó.
        guardados = database.guardar(descartadas)
        if notificado:
            guardados += database.guardar(por_id[i] for i in enviadas_ids)
        else:
            logger.error("Telegram falló: las seleccionadas NO se marcan como vistas y se reintentarán.")
        logger.info("Base actualizada: %d registros nuevos", guardados)

    return 0 if notificado else 1


if __name__ == "__main__":
    sys.exit(main())
