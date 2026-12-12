import datetime
import html
import io
import json
import logging
import math
import os
import re
import sqlite3
import urllib.parse
import feedparser
import pandas as pd
import requests
import yfinance as yf

import modelo_alpha

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

DB_PATH = "noticias_vistas.db"
OUTPUT_HTML = "index.html"
THRESHOLD_SP500 = 6.0  # Umbral +-6% para S&P 500
THRESHOLD_ARG = 5.0    # Umbral +-5% para ADRs y Merval
DIAS_HISTORICO = 30
MAX_FUNDAMENTALES_POR_CORRIDA = 140

PARES_CCL = [
    {"adr": "GGAL", "local": "GGAL.BA", "factor": 10},
    {"adr": "YPF", "local": "YPFD.BA", "factor": 1},
    {"adr": "BMA", "local": "BMA.BA", "factor": 10},
    {"adr": "PAM", "local": "PAMP.BA", "factor": 25},
    {"adr": "BBAR", "local": "BBAR.BA", "factor": 3},
    {"adr": "CEPU", "local": "CEPU.BA", "factor": 10},
    {"adr": "TGS", "local": "TGSU2.BA", "factor": 5},
    {"adr": "EDN", "local": "EDN.BA", "factor": 20},
    {"adr": "LOMA", "local": "LOMA.BA", "factor": 5},
    {"adr": "SUPV", "local": "SUPV.BA", "factor": 5},
    {"adr": "TEO", "local": "TECO2.BA", "factor": 5},
    {"adr": "CRESY", "local": "CRES.BA", "factor": 10},
    {"adr": "IRS", "local": "IRSA.BA", "factor": 10},
]

ACCIONES_ARGENTINA = [
    # ADRs en Wall Street (USD)
    {"ticker": "GGAL", "nombre": "Grupo Financiero Galicia (ADR)", "mercado": "ADR (USD)", "sector": "Bancos"},
    {"ticker": "BMA", "nombre": "Banco Macro (ADR)", "mercado": "ADR (USD)", "sector": "Bancos"},
    {"ticker": "BBAR", "nombre": "BBVA Argentina (ADR)", "mercado": "ADR (USD)", "sector": "Bancos"},
    {"ticker": "SUPV", "nombre": "Grupo Supervielle (ADR)", "mercado": "ADR (USD)", "sector": "Bancos"},
    {"ticker": "YPF", "nombre": "YPF S.A. (ADR)", "mercado": "ADR (USD)", "sector": "Energía"},
    {"ticker": "VIST", "nombre": "Vista Energy (ADR)", "mercado": "ADR (USD)", "sector": "Energía"},
    {"ticker": "PAM", "nombre": "Pampa Energía (ADR)", "mercado": "ADR (USD)", "sector": "Energía"},
    {"ticker": "CEPU", "nombre": "Central Puerto (ADR)", "mercado": "ADR (USD)", "sector": "Energía"},
    {"ticker": "TGS", "nombre": "Transportadora de Gas del Sur (ADR)", "mercado": "ADR (USD)", "sector": "Energía"},
    {"ticker": "EDN", "nombre": "Edenor (ADR)", "mercado": "ADR (USD)", "sector": "Utilities"},
    {"ticker": "MELI", "nombre": "MercadoLibre", "mercado": "ADR (USD)", "sector": "Tech & Software"},
    {"ticker": "GLOB", "nombre": "Globant", "mercado": "ADR (USD)", "sector": "Tech & Software"},
    {"ticker": "LOMA", "nombre": "Loma Negra (ADR)", "mercado": "ADR (USD)", "sector": "Materiales"},
    {"ticker": "CRESY", "nombre": "Cresud (ADR)", "mercado": "ADR (USD)", "sector": "Agro & Real Estate"},
    {"ticker": "IRS", "nombre": "IRSA (ADR)", "mercado": "ADR (USD)", "sector": "Agro & Real Estate"},
    {"ticker": "TEO", "nombre": "Telecom Argentina (ADR)", "mercado": "ADR (USD)", "sector": "Telecom"},
    {"ticker": "BIOX", "nombre": "Bioceres Crop Solutions", "mercado": "ADR (USD)", "sector": "Agro & Real Estate"},
    # Panel Líder BYMA / Merval (ARS)
    {"ticker": "GGAL.BA", "nombre": "Grupo Financiero Galicia", "mercado": "Merval (ARS)", "sector": "Bancos"},
    {"ticker": "BMA.BA", "nombre": "Banco Macro", "mercado": "Merval (ARS)", "sector": "Bancos"},
    {"ticker": "BBAR.BA", "nombre": "BBVA Argentina", "mercado": "Merval (ARS)", "sector": "Bancos"},
    {"ticker": "SUPV.BA", "nombre": "Grupo Supervielle", "mercado": "Merval (ARS)", "sector": "Bancos"},
    {"ticker": "VALO.BA", "nombre": "Grupo Financiero Valores", "mercado": "Merval (ARS)", "sector": "Financiero"},
    {"ticker": "BYMA.BA", "nombre": "Bolsas y Mercados Argentinos", "mercado": "Merval (ARS)", "sector": "Financiero"},
    {"ticker": "YPFD.BA", "nombre": "YPF S.A.", "mercado": "Merval (ARS)", "sector": "Energía"},
    {"ticker": "PAMP.BA", "nombre": "Pampa Energía", "mercado": "Merval (ARS)", "sector": "Energía"},
    {"ticker": "CEPU.BA", "nombre": "Central Puerto", "mercado": "Merval (ARS)", "sector": "Energía"},
    {"ticker": "TGSU2.BA", "nombre": "Transportadora de Gas del Sur", "mercado": "Merval (ARS)", "sector": "Energía"},
    {"ticker": "TGNO4.BA", "nombre": "Transportadora de Gas del Norte", "mercado": "Merval (ARS)", "sector": "Energía"},
    {"ticker": "EDN.BA", "nombre": "Edenor", "mercado": "Merval (ARS)", "sector": "Utilities"},
    {"ticker": "TRAN.BA", "nombre": "Transener", "mercado": "Merval (ARS)", "sector": "Utilities"},
    {"ticker": "ALUA.BA", "nombre": "Aluar Aluminio Argentino", "mercado": "Merval (ARS)", "sector": "Materiales"},
    {"ticker": "TXAR.BA", "nombre": "Ternium Argentina", "mercado": "Merval (ARS)", "sector": "Materiales"},
    {"ticker": "LOMA.BA", "nombre": "Loma Negra", "mercado": "Merval (ARS)", "sector": "Materiales"},
    {"ticker": "COME.BA", "nombre": "Sociedad Comercial del Plata", "mercado": "Merval (ARS)", "sector": "Holding"},
    {"ticker": "CRES.BA", "nombre": "Cresud", "mercado": "Merval (ARS)", "sector": "Agro & Real Estate"},
    {"ticker": "IRSA.BA", "nombre": "IRSA", "mercado": "Merval (ARS)", "sector": "Agro & Real Estate"},
    {"ticker": "TECO2.BA", "nombre": "Telecom Argentina", "mercado": "Merval (ARS)", "sector": "Telecom"},
    {"ticker": "MIRG.BA", "nombre": "Mirgor", "mercado": "Merval (ARS)", "sector": "Tech & Software"},
]


def inicializar_db_historico():
    """Crea las tablas historico_diario y fundamentales_cache dentro de noticias_vistas.db."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS historico_diario (
            fecha TEXT NOT NULL,
            ticker TEXT NOT NULL,
            cierre REAL NOT NULL,
            var_pct REAL NOT NULL,
            var_sp500 REAL NOT NULL,
            alpha REAL NOT NULL,
            PRIMARY KEY (fecha, ticker)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_hist_fecha ON historico_diario(fecha)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS fundamentales_cache (
            ticker TEXT PRIMARY KEY,
            datos_json TEXT NOT NULL,
            actualizado_en TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()


def obtener_fundamentales_con_cache(tickers: list[str]) -> dict[str, dict]:
    """Lee fundamentales desde SQLite y descarga en lote los que falten (incluyendo 52W High/Low)."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT ticker, datos_json FROM fundamentales_cache")
    cache: dict[str, dict] = {}
    for tk, raw in cur.fetchall():
        try:
            parsed = json.loads(raw)
            if any(v is not None and v != "" for v in parsed.values()) and "w52_high" in parsed:
                cache[tk] = parsed
        except Exception:
            continue

    faltantes = [t for t in tickers if t not in cache][:MAX_FUNDAMENTALES_POR_CORRIDA]
    if faltantes:
        logging.info(f"Descargando fundamentales de {len(faltantes)} empresas (caché actualizado: {len(cache)})...")
        ahora = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        nuevos_registros = []
        for t in faltantes:
            try:
                info = yf.Ticker(t).info or {}
                f_data = {
                    "mcap": info.get("marketCap"),
                    "pe": info.get("trailingPE"),
                    "fpe": info.get("forwardPE"),
                    "pb": info.get("priceToBook"),
                    "roe": info.get("returnOnEquity"),
                    "margen": info.get("profitMargins"),
                    "deuda_eq": info.get("debtToEquity"),
                    "div_yield": info.get("dividendYield"),
                    "target": info.get("targetMeanPrice"),
                    "w52_high": info.get("fiftyTwoWeekHigh"),
                    "w52_low": info.get("fiftyTwoWeekLow"),
                    "industria": info.get("industry", ""),
                }
            except Exception:
                f_data = {}
            cache[t] = f_data
            if any(v is not None and v != "" for v in f_data.values()):
                nuevos_registros.append((t, json.dumps(f_data, ensure_ascii=False), ahora))

        if nuevos_registros:
            cur.executemany(
                "INSERT OR REPLACE INTO fundamentales_cache (ticker, datos_json, actualizado_en) VALUES (?, ?, ?)",
                nuevos_registros,
            )
            conn.commit()

    conn.close()
    return cache


def obtener_tickers_sp500() -> list[dict]:
    """Obtiene la lista actualizada de empresas del S&P 500 desde Wikipedia."""
    url = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
    headers = {"User-Agent": "Mozilla/5.0 (compatible; RadarFinanciero/1.0)"}
    resp = requests.get(url, headers=headers, timeout=20)
    resp.raise_for_status()
    tablas = pd.read_html(io.StringIO(resp.text))
    df = tablas[0]
    empresas = []
    for _, row in df.iterrows():
        ticker = str(row["Symbol"]).strip().replace(".", "-")
        empresas.append({
            "ticker": ticker,
            "nombre": str(row["Security"]).strip(),
            "sector": str(row["GICS Sector"]).strip(),
        })
    return empresas


def obtener_noticias_recientes() -> list[dict]:
    """Lee las últimas noticias guardadas en noticias_vistas.db."""
    if not os.path.exists(DB_PATH):
        return []
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='noticias_vistas'")
    if not cur.fetchone():
        conn.close()
        return []
    cur.execute(
        "SELECT titulo, url, insertado_en FROM noticias_vistas ORDER BY insertado_en DESC LIMIT 300"
    )
    rows = cur.fetchall()
    conn.close()
    return [{"titulo": r[0] or "", "url": r[1] or "#", "fecha": r[2] or ""} for r in rows]


def limpiar_nombre_empresa(nombre: str) -> str:
    """Quita sufijos societarios para buscar coincidencias limpias de empresa."""
    sufijos = r"\b(Inc|Corp|Corporation|Company|Co|Ltd|PLC|Holdings|Group|Technologies|Systems|International|Class [ABC]|ADR|S\.A\.)\.?\b"
    limpio = re.sub(sufijos, "", nombre, flags=re.IGNORECASE)
    limpio = re.sub(r"[,.()]", "", limpio).strip()
    return re.sub(r"\s+", " ", limpio)


def buscar_noticia_en_db(ticker: str, nombre: str, noticias: list[dict]) -> dict | None:
    """Busca coincidencia estricta por ticker (palabra completa) o nombre de empresa."""
    ticker_base = ticker.replace(".BA", "")
    patron_ticker = re.compile(rf"\b{re.escape(ticker_base)}\b")
    nombre_limpio = limpiar_nombre_empresa(nombre)
    patron_nombre = (
        re.compile(rf"\b{re.escape(nombre_limpio)}\b", re.IGNORECASE)
        if len(nombre_limpio) >= 5
        else None
    )

    for n in noticias:
        titulo = n["titulo"]
        if patron_ticker.search(titulo):
            return n
        if patron_nombre and patron_nombre.search(titulo):
            return n
    return None


def buscar_noticia_google_rss(ticker: str, nombre: str, idioma: str = "en") -> dict | None:
    """Consulta el RSS público de Google News para explicar movimientos fuertes."""
    nombre_corto = limpiar_nombre_empresa(nombre)
    ticker_limpio = ticker.replace(".BA", "")
    if idioma == "es":
        query = f'("{nombre_corto}" OR "{ticker_limpio}") (acción OR acciones OR bolsa OR Merval OR ADR) when:3d'
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=es-419&gl=AR&ceid=AR:es-419"
        medios_top = ("ambito", "cronista", "infobae", "bloomberg", "reuters", "iprofesional", "perfil", "lanacion")
    else:
        query = f'("{ticker_limpio}" OR "{nombre_corto}") stock when:2d'
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=en-US&gl=US&ceid=US:en"
        medios_top = ("yahoo", "cnbc", "reuters", "bloomberg", "marketwatch", "barron", "wsj", "seeking alpha")

    try:
        feed = feedparser.parse(url)
        if not feed.entries:
            return None
        elegida = feed.entries[0]
        for entry in feed.entries[:5]:
            titulo_low = entry.title.lower()
            if any(m in titulo_low for m in medios_top):
                elegida = entry
                break
        titulo_limpio = re.sub(r"\s+-\s+[^-]+$", "", elegida.title).strip()
        fuente = elegida.get("source", {}).get("title", "Google News")
        return {
            "titulo": f"{titulo_limpio} ({fuente})",
            "url": elegida.link,
            "fecha": "",
        }
    except Exception as e:
        logging.warning(f"No se pudo consultar Google News RSS para {ticker}: {e}")
        return None


def guardar_historico_y_calcular_rankings(
    fecha_rueda: str, resultados: list[dict], var_sp500: float
) -> tuple[dict[str, int], list[dict], list[dict], dict[str, float], dict[str, list[dict]], dict[str, float]]:
    """Guarda la rueda en SQLite y devuelve volatilidad, rankings compuestos, series de precios y serie benchmark."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    registros = [
        (
            fecha_rueda,
            r["ticker"],
            round(r["cierre"], 4),
            round(r["var_pct"], 4),
            round(var_sp500, 4),
            round(r["var_pct"] - var_sp500, 4),
        )
        for r in resultados
    ]
    cur.executemany(
        """
        INSERT OR REPLACE INTO historico_diario (fecha, ticker, cierre, var_pct, var_sp500, alpha)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        registros,
    )

    cur.execute("""
        DELETE FROM historico_diario
        WHERE fecha NOT IN (
            SELECT DISTINCT fecha FROM historico_diario ORDER BY fecha DESC LIMIT 45
        )
    """)
    conn.commit()

    cur.execute(
        "SELECT DISTINCT fecha FROM historico_diario ORDER BY fecha DESC LIMIT ?",
        (DIAS_HISTORICO,),
    )
    fechas = [row[0] for row in cur.fetchall()]
    num_ruedas = len(fechas)

    if not fechas:
        conn.close()
        return {}, [], [], {}, {}, {}

    placeholders = ",".join("?" for _ in fechas)

    cur.execute(
        f"""
        SELECT ticker, COUNT(*) as veces
        FROM historico_diario
        WHERE fecha IN ({placeholders}) AND ABS(var_pct) >= ?
        GROUP BY ticker
        """,
        (*fechas, THRESHOLD_SP500),
    )
    volatilidad_map = {row[0]: row[1] for row in cur.fetchall()}

    cur.execute(
        f"""
        SELECT fecha, ticker, cierre, var_pct, var_sp500
        FROM historico_diario
        WHERE fecha IN ({placeholders})
        ORDER BY fecha ASC
        """,
        tuple(fechas),
    )
    series_por_ticker: dict[str, list[dict]] = {}
    sp_var_por_fecha: dict[str, float] = {}
    for f_str, tk, c_val, v_pct, v_sp in cur.fetchall():
        sp_var_por_fecha[f_str] = v_sp
        series_por_ticker.setdefault(tk, []).append({
            "f": f_str,
            "c": round(c_val, 2),
            "v": round(v_pct, 2),
            "sp": round(v_sp, 2),
        })

    conn.close()

    sp_idx_por_fecha: dict[str, float] = {}
    nivel_sp = 100.0
    for f_ord in sorted(sp_var_por_fecha.keys()):
        nivel_sp *= (1.0 + sp_var_por_fecha[f_ord] / 100.0)
        sp_idx_por_fecha[f_ord] = round(nivel_sp, 4)

    min_ruedas = max(1, num_ruedas // 2)
    ranking = []
    retorno_compuesto_map: dict[str, float] = {}

    for tk, puntos in series_por_ticker.items():
        if len(puntos) < min_ruedas:
            continue
        ret_comp = (math.prod(1.0 + (p["v"] / 100.0) for p in puntos) - 1.0) * 100.0
        sp_comp = (math.prod(1.0 + (p["sp"] / 100.0) for p in puntos) - 1.0) * 100.0
        alpha_comp = ret_comp - sp_comp
        retorno_compuesto_map[tk] = ret_comp

        ranking.append({
            "ticker": tk,
            "ruedas": len(puntos),
            "ret_comp": ret_comp,
            "alpha_comp": alpha_comp,
            "volatil_veces": volatilidad_map.get(tk, 0),
        })

    overperformers = sorted(ranking, key=lambda x: x["alpha_comp"], reverse=True)[:10]
    underperformers = sorted(ranking, key=lambda x: x["alpha_comp"])[:10]
    return volatilidad_map, overperformers, underperformers, retorno_compuesto_map, series_por_ticker, sp_idx_por_fecha


def obtener_datos_modelo_para_html() -> tuple[list[dict], list[dict], list[dict]]:
    """Lee la última calibración histórica, las señales 90d en vivo y las cohortes simuladas."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute("""
        SELECT estrategia, ejecutado_en, parametros_json, total_senales, aciertos_10pct,
               win_rate_pct, mediana_max_ret_pct, mediana_drawdown_pct, mediana_dias_objetivo
        FROM calibracion_backtest
        WHERE id IN (
            SELECT MAX(id) FROM calibracion_backtest GROUP BY estrategia
        )
        ORDER BY estrategia ASC
    """)
    calibracion = []
    for row in cur.fetchall():
        calibracion.append({
            "estrategia": row[0],
            "ejecutado_en": row[1],
            "params": json.loads(row[2] or "{}"),
            "total": row[3],
            "aciertos": row[4],
            "win_rate": row[5],
            "med_ret": row[6],
            "med_dd": row[7],
            "med_dias": row[8],
        })

    cur.execute("""
        SELECT fecha_senal, fecha_vencimiento, ticker, estrategia, motivo, score_confianza,
               precio_entrada, precio_objetivo, cierre_actual, max_cierre_alcanzado,
               max_retorno_pct, peor_caida_pct, dias_transcurridos, estado
        FROM senales_90d
        ORDER BY
            CASE estado
                WHEN 'EN_CURSO' THEN 1
                WHEN 'OBJETIVO_CUMPLIDO' THEN 2
                ELSE 3
            END ASC,
            fecha_senal DESC,
            score_confianza DESC
        LIMIT 80
    """)
    senales = []
    for r in cur.fetchall():
        senales.append({
            "fecha_senal": r[0],
            "fecha_vencimiento": r[1],
            "ticker": r[2],
            "estrategia": r[3],
            "motivo": r[4] or "",
            "confianza": r[5],
            "p_entrada": r[6],
            "p_objetivo": r[7],
            "cierre_actual": r[8],
            "max_cierre": r[9],
            "max_ret": r[10] if r[10] is not None else 0.0,
            "peor_dd": r[11] if r[11] is not None else 0.0,
            "dias": r[12] or 0,
            "estado": r[13],
        })

    cur.execute("""
        SELECT cohorte_fecha, ticker, sector, estrategia, motivo, precio_entrada,
               max_retorno_90d, retorno_final_90d, peor_caida_90d, retorno_sp500_90d,
               dias_al_objetivo, cumplio, diagnostico
        FROM simulacion_cohortes
        ORDER BY cohorte_fecha ASC, cumplio DESC, max_retorno_90d DESC
    """)
    cohortes = []
    for r in cur.fetchall():
        cohortes.append({
            "fecha": r[0],
            "ticker": r[1],
            "sector": r[2] or "",
            "estrategia": r[3],
            "motivo": r[4] or "",
            "p_entrada": r[5],
            "max_ret": r[6],
            "ret_final": r[7],
            "peor_dd": r[8],
            "ret_sp": r[9],
            "dias_obj": r[10],
            "cumplio": bool(r[11]),
            "diagnostico": r[12],
        })

    conn.close()
    return calibracion, senales, cohortes


def agrupar_por_sector(items: list[dict], campo_valor: str = "var_pct") -> list[dict]:
    """Agrupa las acciones por sector/industria según el campo elegido."""
    grupos: dict[str, list[dict]] = {}
    for it in items:
        if campo_valor not in it:
            continue
        sec = it.get("sector") or "Otros"
        grupos.setdefault(sec, []).append(it)

    resumen_sectores = []
    for sec, lista in grupos.items():
        promedio = sum(x[campo_valor] for x in lista) / len(lista)
        subas = sum(1 for x in lista if x[campo_valor] > 0)
        bajas = sum(1 for x in lista if x[campo_valor] < 0)
        neutras = len(lista) - subas - bajas
        mejor = max(lista, key=lambda x: x[campo_valor])
        peor = min(lista, key=lambda x: x[campo_valor])
        resumen_sectores.append({
            "sector": sec,
            "cantidad": len(lista),
            "promedio": promedio,
            "subas": subas,
            "bajas": bajas,
            "neutras": neutras,
            "mejor": {"ticker": mejor["ticker"], "val": mejor[campo_valor]},
            "peor": {"ticker": peor["ticker"], "val": peor[campo_valor]},
        })

    resumen_sectores.sort(key=lambda x: x["promedio"], reverse=True)
    return resumen_sectores


def procesar_argentina(noticias_db: list[dict]) -> tuple[list[dict], list[dict], float, float, str, dict[str, list[dict]], dict[str, float], float, dict[str, dict]]:
    """Descarga cotizaciones de los últimos 15 días de ADRs + Merval + ARGT y calcula Dólar CCL implícito."""
    tickers_arg = [a["ticker"] for a in ACCIONES_ARGENTINA]
    meta_arg = {a["ticker"]: a for a in ACCIONES_ARGENTINA}
    logging.info(f"Descargando cotizaciones de {len(tickers_arg)} activos argentinos + ARGT...")

    data = yf.download(
        tickers_arg + ["ARGT"],
        period="15d",
        interval="1d",
        group_by="ticker",
        progress=False,
        threads=True,
    )

    cierre_argt = 0.0
    var_argt = 0.0
    fecha_arg = ""
    argt_por_fecha: dict[str, float] = {}
    try:
        df_argt = data["ARGT"].dropna(subset=["Close"])
        for idx_dt, row_dt in df_argt.tail(10).iterrows():
            argt_por_fecha[idx_dt.strftime("%Y-%m-%d")] = round(float(row_dt["Close"]), 4)
        if len(df_argt) >= 2:
            cierre_argt = float(df_argt["Close"].iloc[-1])
            prev_argt = float(df_argt["Close"].iloc[-2])
            var_argt = ((cierre_argt - prev_argt) / prev_argt) * 100.0
            fecha_arg = df_argt.index[-1].strftime("%Y-%m-%d")
    except Exception as e:
        logging.warning(f"No se pudo calcular ARGT: {e}")

    resultados_arg = []
    series_arg: dict[str, list[dict]] = {}
    cierres_arg: dict[str, float] = {}

    for t in tickers_arg:
        try:
            df_t = data[t].dropna(subset=["Close"])
            if len(df_t) < 2:
                continue
            cierre_actual = float(df_t["Close"].iloc[-1])
            cierre_previo = float(df_t["Close"].iloc[-2])
            if cierre_previo == 0:
                continue
            cierres_arg[t] = cierre_actual
            var_pct = ((cierre_actual - cierre_previo) / cierre_previo) * 100.0
            if not fecha_arg:
                fecha_arg = df_t.index[-1].strftime("%Y-%m-%d")

            puntos = []
            for idx_dt, row_dt in df_t.tail(10).iterrows():
                puntos.append({"f": idx_dt.strftime("%Y-%m-%d"), "c": round(float(row_dt["Close"]), 2)})
            series_arg[t] = puntos

            cierre_ini = float(df_t["Close"].iloc[0])
            ret_periodo = ((cierre_actual - cierre_ini) / cierre_ini) * 100.0 if cierre_ini else var_pct

            info = meta_arg[t]
            noticia = buscar_noticia_en_db(t, info["nombre"], noticias_db)
            if abs(var_pct) >= THRESHOLD_ARG and not noticia:
                noticia = buscar_noticia_google_rss(t, info["nombre"], idioma="es")

            resultados_arg.append({
                "ticker": t,
                "nombre": info["nombre"],
                "mercado": info["mercado"],
                "sector": info["sector"],
                "moneda": "ARS $" if t.endswith(".BA") else "US$",
                "cierre": cierre_actual,
                "var_pct": var_pct,
                "ret_periodo": ret_periodo,
                "noticia": noticia,
            })
        except Exception:
            continue

    ccl_valores = []
    ccl_por_ticker: dict[str, dict] = {}
    for par in PARES_CCL:
        adr_t = par["adr"]
        loc_t = par["local"]
        fac = par["factor"]
        if adr_t in cierres_arg and loc_t in cierres_arg and cierres_arg[adr_t] > 0:
            ccl_implicito = (cierres_arg[loc_t] * fac) / cierres_arg[adr_t]
            if 500 < ccl_implicito < 5000:
                ccl_valores.append(ccl_implicito)
                ccl_por_ticker[adr_t] = {"ccl": round(ccl_implicito, 2), "par": loc_t}
                ccl_por_ticker[loc_t] = {"ccl": round(ccl_implicito, 2), "par": adr_t}

    ccl_promedio = (sum(ccl_valores) / len(ccl_valores)) if ccl_valores else 0.0
    if ccl_promedio > 0:
        for tk, info_ccl in ccl_por_ticker.items():
            info_ccl["brecha_pct"] = round(((info_ccl["ccl"] - ccl_promedio) / ccl_promedio) * 100.0, 2)

    resultados_arg.sort(key=lambda x: x["var_pct"], reverse=True)
    movers_arg = [r for r in resultados_arg if abs(r["var_pct"]) >= THRESHOLD_ARG]
    movers_arg.sort(key=lambda x: abs(x["var_pct"]), reverse=True)

    logging.info(f"Argentina | ARGT: {var_argt:+.2f}% | CCL implícito: ${ccl_promedio:,.2f} | Procesados: {len(resultados_arg)}")
    return resultados_arg, movers_arg, cierre_argt, var_argt, fecha_arg, series_arg, argt_por_fecha, ccl_promedio, ccl_por_ticker


def generar_dashboard():
    inicializar_db_historico()
    modelo_alpha.inicializar_tablas_modelo()

    logging.info("Descargando listado del S&P 500...")
    empresas = obtener_tickers_sp500()
    tickers = [e["ticker"] for e in empresas]
    meta_por_ticker = {e["ticker"]: e for e in empresas}

    tickers_descarga = tickers + ["^GSPC"]
    logging.info(f"Descargando cotizaciones diarias de {len(tickers)} acciones + ^GSPC...")
    data = yf.download(
        tickers_descarga, period="5d", interval="1d", group_by="ticker", progress=False, threads=True
    )

    cierre_sp500 = 0.0
    var_sp500 = 0.0
    fecha_rueda = ""
    try:
        df_idx = data["^GSPC"].dropna(subset=["Close"])
        if len(df_idx) >= 2:
            cierre_sp500 = float(df_idx["Close"].iloc[-1])
            prev_sp500 = float(df_idx["Close"].iloc[-2])
            var_sp500 = ((cierre_sp500 - prev_sp500) / prev_sp500) * 100.0
            fecha_rueda = df_idx.index[-1].strftime("%Y-%m-%d")
    except Exception as e:
        logging.warning(f"No se pudo calcular ^GSPC: {e}")

    noticias = obtener_noticias_recientes()
    resultados = []
    cierres_hoy_map: dict[str, float] = {}

    for t in tickers:
        try:
            df_t = data[t].dropna(subset=["Close"])
            if len(df_t) < 2:
                continue
            cierre_actual = float(df_t["Close"].iloc[-1])
            cierre_previo = float(df_t["Close"].iloc[-2])
            if cierre_previo == 0:
                continue
            cierres_hoy_map[t] = cierre_actual
            var_pct = ((cierre_actual - cierre_previo) / cierre_previo) * 100.0
            if not fecha_rueda:
                fecha_rueda = df_t.index[-1].strftime("%Y-%m-%d")

            info = meta_por_ticker[t]
            noticia = buscar_noticia_en_db(t, info["nombre"], noticias)
            if abs(var_pct) >= THRESHOLD_SP500 and not noticia:
                noticia = buscar_noticia_google_rss(t, info["nombre"], idioma="en")

            resultados.append({
                "ticker": t,
                "nombre": info["nombre"],
                "sector": info["sector"],
                "cierre": cierre_actual,
                "var_pct": var_pct,
                "alpha": var_pct - var_sp500,
                "noticia": noticia,
            })
        except Exception:
            continue

    volatilidad_map, overperformers, underperformers, retorno_compuesto_map, series_sp, sp_idx_por_fecha = (
        guardar_historico_y_calcular_rankings(fecha_rueda, resultados, var_sp500)
    )

    for r in resultados:
        r["volatil_veces"] = volatilidad_map.get(r["ticker"], 0)
        r["ret_comp"] = retorno_compuesto_map.get(r["ticker"], r["var_pct"])

    resultados.sort(key=lambda x: x["var_pct"], reverse=True)
    movers_6 = [r for r in resultados if abs(r["var_pct"]) >= THRESHOLD_SP500]
    movers_6.sort(key=lambda x: abs(x["var_pct"]), reverse=True)

    (
        resultados_arg,
        movers_arg,
        cierre_argt,
        var_argt,
        fecha_arg,
        series_arg,
        argt_por_fecha,
        ccl_promedio,
        ccl_por_ticker,
    ) = procesar_argentina(noticias)

    todos_los_tickers = tickers + [a["ticker"] for a in ACCIONES_ARGENTINA]
    fundamentales_map = obtener_fundamentales_con_cache(todos_los_tickers)

    # --- EJECUTAR MODELO +10% (90D) Y SIMULACIÓN DE COHORTES ---
    try:
        calibracion_actual, _, cohortes_actuales = obtener_datos_modelo_para_html()
        es_lunes = datetime.datetime.now(datetime.timezone.utc).weekday() == 0
        # Si todavía no se generó la simulación de 80 filas (4 fechas x 20), la ejecuta ahora
        if True:
            modelo_alpha.calibrar_y_simular_cohortes(empresas, guardar_en_db=True)
            modelo_alpha.simular_cartera_anual(empresas, capital_inicial=1000.0, fecha_inicio="2023-01-01", fecha_fin="2026-12-12", max_cupos=10)
            modelo_alpha.simular_cartera_anual(empresas, capital_inicial=1000.0, fecha_inicio="2023-01-01", fecha_fin="2026-12-12", max_cupos=6)
        modelo_alpha.escanear_y_actualizar_senales_90d(empresas, fecha_rueda, cierres_hoy_map)
    except Exception as e:
        logging.error(f"Error ejecutando modelo_alpha: {e}")

    calibracion_modelo, senales_90d, cohortes_sim = obtener_datos_modelo_para_html()

    sectores_sp_hoy = agrupar_por_sector(resultados, campo_valor="var_pct")
    sectores_sp_hist = agrupar_por_sector(resultados, campo_valor="ret_comp")
    sectores_arg_hoy = agrupar_por_sector(resultados_arg, campo_valor="var_pct")

    detalle_empresas: dict[str, dict] = {}
    for r in resultados:
        tk = r["ticker"]
        serie_tk = series_sp.get(tk, [])
        serie_bench = [sp_idx_por_fecha.get(p["f"]) for p in serie_tk]
        detalle_empresas[tk] = {
            "ticker": tk,
            "nombre": r["nombre"],
            "sector": r["sector"],
            "mercado": "S&P 500 (NYSE/NASDAQ)",
            "moneda": "US$",
            "cierre": round(r["cierre"], 2),
            "var_dia": round(r["var_pct"], 2),
            "alpha_dia": round(r["alpha"], 2),
            "ret_acum": round(r["ret_comp"], 2),
            "volatil": r["volatil_veces"],
            "serie": serie_tk,
            "bench_nombre": "S&P 500",
            "bench_serie": serie_bench,
            "fund": fundamentales_map.get(tk, {}),
            "ccl_info": None,
            "noticia": r["noticia"],
        }

    for r in resultados_arg:
        tk = r["ticker"]
        serie_tk = series_arg.get(tk, [])
        serie_bench = [argt_por_fecha.get(p["f"]) for p in serie_tk]
        detalle_empresas[tk] = {
            "ticker": tk,
            "nombre": r["nombre"],
            "sector": r["sector"],
            "mercado": r["mercado"],
            "moneda": r["moneda"],
            "cierre": round(r["cierre"], 2),
            "var_dia": round(r["var_pct"], 2),
            "alpha_dia": None,
            "ret_acum": round(r["ret_periodo"], 2),
            "volatil": 0,
            "serie": serie_tk,
            "bench_nombre": "ETF ARGT",
            "bench_serie": serie_bench,
            "fund": fundamentales_map.get(tk, {}),
            "ccl_info": ccl_por_ticker.get(tk),
            "noticia": r["noticia"],
        }

    logging.info(
        f"S&P 500: {var_sp500:+.2f}% | Procesadas: {len(resultados)} | Movers >= +-6%: {len(movers_6)}"
    )
    renderizar_html(
        resultados,
        movers_6,
        fecha_rueda,
        cierre_sp500,
        var_sp500,
        overperformers,
        underperformers,
        meta_por_ticker,
        resultados_arg,
        movers_arg,
        cierre_argt,
        var_argt,
        fecha_arg,
        ccl_promedio,
        sectores_sp_hoy,
        sectores_sp_hist,
        sectores_arg_hoy,
        detalle_empresas,
        calibracion_modelo,
        senales_90d,
        cohortes_sim,
    )


def renderizar_html(
    todos: list[dict],
    movers_6: list[dict],
    fecha_rueda: str,
    cierre_sp500: float,
    var_sp500: float,
    overperformers: list[dict],
    underperformers: list[dict],
    meta_por_ticker: dict,
    todos_arg: list[dict],
    movers_arg: list[dict],
    cierre_argt: float,
    var_argt: float,
    fecha_arg: str,
    ccl_promedio: float,
    sectores_sp_hoy: list[dict],
    sectores_sp_hist: list[dict],
    sectores_arg_hoy: list[dict],
    detalle_empresas: dict[str, dict],
    calibracion_modelo: list[dict],
    senales_90d: list[dict],
    cohortes_sim: list[dict],
):
    ahora_ar = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=3)).strftime("%d/%m/%Y %H:%M ART")
    sp_clase = "up" if var_sp500 >= 0 else "down"
    sp_signo = "+" if var_sp500 >= 0 else ""

    argt_clase = "up" if var_argt >= 0 else "down"
    argt_signo = "+" if var_argt >= 0 else ""

    ccl_pill_html = ""
    if ccl_promedio > 0:
        ccl_pill_html = f"""
        <div class="sp500-pill">
          <div>
            <div class="sp-label">Dólar CCL Implícito</div>
            <div class="sp-pts">Promedio ADRs</div>
          </div>
          <div class="sp-val" style="color:var(--blue);">$ {ccl_promedio:,.2f}</div>
        </div>
        """

    # --- TARJETAS S&P 500 ---
    if movers_6:
        cards_html = ""
        for item in movers_6:
            es_suba = item["var_pct"] >= 0
            clase = "up" if es_suba else "down"
            signo = "+" if es_suba else ""
            tk_esc = html.escape(item["ticker"])
            vol_badge = (
                f'<span class="vol-badge" title="Veces con ±6% en últimos {DIAS_HISTORICO} registros">⚡ Volátil ({item["volatil_veces"]}x)</span>'
                if item["volatil_veces"] >= 2
                else ""
            )
            noticia_html = ""
            if item["noticia"]:
                tit = html.escape(item["noticia"]["titulo"])
                url = html.escape(item["noticia"]["url"])
                noticia_html = f'<a class="news-pill" href="{url}" target="_blank" onclick="event.stopPropagation()">📰 {tit}</a>'
            cards_html += f"""
            <div class="alert-card {clase} clickable" onclick="abrirFicha('{tk_esc}')">
                <div class="card-top">
                    <div>
                        <span class="ticker">{tk_esc}</span>
                        {vol_badge}
                    </div>
                    <span class="pct {clase}">{signo}{item['var_pct']:.2f}%</span>
                </div>
                <div class="company">{html.escape(item['nombre'])}</div>
                <div class="meta">Cierre: US$ {item['cierre']:.2f} · Alpha: {item['alpha']:+.2f}% · {html.escape(item['sector'])}</div>
                {noticia_html}
            </div>
            """
    else:
        cards_html = '<div class="empty-box">Ninguna acción del S&P 500 varió ±6% o más en la última rueda.</div>'

    def render_ranking_rows(lista: list[dict]) -> str:
        html_rows = ""
        for idx, r in enumerate(lista, 1):
            t = r["ticker"]
            t_esc = html.escape(t)
            nombre = meta_por_ticker.get(t, {}).get("nombre", t)
            ret_clase = "up" if r["ret_comp"] >= 0 else "down"
            alpha_clase = "up" if r["alpha_comp"] >= 0 else "down"
            vol_tag = f' <span class="vol-mini">⚡{r["volatil_veces"]}x</span>' if r["volatil_veces"] >= 2 else ""
            html_rows += f"""
            <tr class="clickable-row" onclick="abrirFicha('{t_esc}')">
                <td class="num muted">{idx}</td>
                <td><strong>{t_esc}</strong>{vol_tag}<div class="sub-company">{html.escape(nombre)}</div></td>
                <td class="num {ret_clase}">{r['ret_comp']:+.2f}%</td>
                <td class="num {alpha_clase}"><strong>{r['alpha_comp']:+.2f}%</strong></td>
            </tr>
            """
        return html_rows

    ruedas_registradas = overperformers[0]["ruedas"] if overperformers else 1
    over_html = render_ranking_rows(overperformers)
    under_html = render_ranking_rows(underperformers)

    # --- SECCIÓN MODELO +10% EN 90 DÍAS (CALIBRACIÓN + COHORTES ENERO + SEÑALES EN VIVO) ---
    calibracion_cards_html = ""
    if calibracion_modelo:
        for cal in calibracion_modelo:
            es_t1 = "TIPO_1" in cal["estrategia"]
            titulo_est = "🛡️ Tipo 1 · Sobrerreacción en Empresa Sólida (Prioritaria)" if es_t1 else "🚀 Tipo 2 · Continuación de Tendencia Sostenida"
            win_cls = "up" if cal["win_rate"] >= 60 else ("muted" if cal["win_rate"] >= 45 else "down")
            dias_txt = f"{cal['med_dias']} días" if cal["med_dias"] else "—"
            params_txt = ", ".join(f"{k}: {v}" for k, v in cal["params"].items())
            calibracion_cards_html += f"""
            <div class="alert-card {'up' if es_t1 else ''}">
                <div class="card-top">
                    <span style="font-weight:700; font-size:0.98rem;">{titulo_est}</span>
                    <span class="pct {win_cls}">{cal['win_rate']:.1f}% Acierto</span>
                </div>
                <div class="meta" style="margin-bottom:8px;">Muestra sin outliers (P5–P95): <strong>{cal['aciertos']}/{cal['total']}</strong> señales alcanzaron +10% en ≤90d</div>
                <div style="display:grid; grid-template-columns:repeat(3, 1fr); gap:8px; background:#0d1117; border:1px solid var(--border); border-radius:8px; padding:8px 10px; font-size:0.8rem;">
                    <div><div class="muted">Med. Máx Retorno</div><strong class="up">{cal['med_ret']:+.2f}%</strong></div>
                    <div><div class="muted">Peor Caída Med.</div><strong class="down">{cal['med_dd']:+.2f}%</strong></div>
                    <div><div class="muted">Tiempo al +10%</div><strong>{dias_txt}</strong></div>
                </div>
                <div class="meta" style="margin-top:8px;">Parámetros calibrados: <code>{html.escape(params_txt)}</code></div>
            </div>
            """
    else:
        calibracion_cards_html = '<div class="empty-box">La calibración histórica de 3 años se ejecutará en la próxima corrida del workflow.</div>'

    # Filas de simulación de Enero (1, 8, 15 y 23 de Enero · Top 20 por fecha)
    cohortes_fechas_unicas = sorted({c["fecha"] for c in cohortes_sim})
    cohortes_options_html = '<option value="all">Todas las fechas (' + str(len(cohortes_sim)) + ' picks)</option>'
    for cf in cohortes_fechas_unicas:
        total_cf = sum(1 for c in cohortes_sim if c["fecha"] == cf)
        ok_cf = sum(1 for c in cohortes_sim if c["fecha"] == cf and c["cumplio"])
        cohortes_options_html += f'<option value="{html.escape(cf)}">{html.escape(cf)} · Cumplieron {ok_cf}/{total_cf}</option>'

    cohortes_rows_html = ""
    for c in cohortes_sim:
        tk_esc = html.escape(c["ticker"])
        fecha_esc = html.escape(c["fecha"])
        nombre_emp = meta_por_ticker.get(c["ticker"], {}).get("nombre", c["ticker"])
        max_cls = "up" if c["max_ret"] >= 10.0 else ("up" if c["max_ret"] > 0 else "down")
        fin_cls = "up" if c["ret_final"] >= 0 else "down"
        cumplio_flag = "ok" if c["cumplio"] else "fail"
        cohortes_rows_html += f"""
        <tr class="clickable-row" onclick="abrirFicha('{tk_esc}')" data-cohorte="{fecha_esc}" data-cumplio="{cumplio_flag}">
            <td><strong>{fecha_esc}</strong><div class="sub-company">S&amp;P 3m: {c['ret_sp']:+.1f}%</div></td>
            <td><strong>{tk_esc}</strong><div class="sub-company">{html.escape(nombre_emp)} · {html.escape(c['sector'])}</div></td>
            <td><div style="font-size:0.82rem;">{html.escape(c['estrategia'])}</div><div class="sub-company">{html.escape(c['motivo'])}</div></td>
            <td class="num">US$ {c['p_entrada']:.2f}</td>
            <td class="num {max_cls}"><strong>{c['max_ret']:+.2f}%</strong></td>
            <td class="num {fin_cls}">{c['ret_final']:+.2f}%</td>
            <td class="num down">{c['peor_dd']:+.2f}%</td>
            <td><strong>{html.escape(c['diagnostico'])}</strong></td>
        </tr>
        """

    senales_activas_count = sum(1 for s in senales_90d if s["estado"] == "EN_CURSO")
    senales_cumplidas_count = sum(1 for s in senales_90d if s["estado"] == "OBJETIVO_CUMPLIDO")
    senales_rows_html = ""
    for s in senales_90d:
        tk_esc = html.escape(s["ticker"])
        nombre_emp = meta_por_ticker.get(s["ticker"], {}).get("nombre", s["ticker"])
        es_t1 = "TIPO 1" in s["estrategia"]
        est_badge = (
            '<span class="vol-badge" style="margin-left:0;">🛡️ Tipo 1</span>'
            if es_t1
            else '<span class="mkt-badge" style="margin-left:0;">🚀 Tipo 2</span>'
        )
        max_cls = "up" if s["max_ret"] >= 10.0 else ("up" if s["max_ret"] > 0 else "down")
        if s["estado"] == "OBJETIVO_CUMPLIDO":
            estado_badge = '<span class="badge" style="background:var(--green-bg); color:var(--green); border-color:rgba(63,185,80,0.4);">✅ +10% Cumplido</span>'
        elif s["estado"] == "VENCIDA_SIN_OBJETIVO":
            estado_badge = '<span class="badge" style="background:var(--red-bg); color:var(--red); border-color:rgba(248,81,73,0.4);">⏱ Vencida (90d)</span>'
        else:
            estado_badge = f'<span class="badge" style="color:var(--blue);">⏳ Día {s["dias"]}/90</span>'

        senales_rows_html += f"""
        <tr class="clickable-row" onclick="abrirFicha('{tk_esc}')">
            <td><strong>{tk_esc}</strong><div class="sub-company">{html.escape(nombre_emp)}</div></td>
            <td>{est_badge}<div class="sub-company">{html.escape(s['motivo'])}</div></td>
            <td class="num"><strong>{s['confianza']:.0f}/100</strong></td>
            <td class="num">{s['fecha_senal']}<div class="sub-company">Vence: {s['fecha_vencimiento']}</div></td>
            <td class="num">US$ {s['p_entrada']:.2f}<div class="sub-company">Obj: US$ {s['p_objetivo']:.2f}</div></td>
            <td class="num {max_cls}"><strong>{s['max_ret']:+.2f}%</strong><div class="sub-company">Hoy: US$ {s['cierre_actual']:.2f}</div></td>
            <td class="num down">{s['peor_dd']:+.2f}%</td>
            <td>{estado_badge}</td>
        </tr>
        """

    filas_html = ""
    for item in todos:
        es_suba = item["var_pct"] >= 0
        clase = "up" if es_suba else "down"
        alpha_clase = "up" if item["alpha"] >= 0 else "down"
        acum_clase = "up" if item["ret_comp"] >= 0 else "down"
        signo = "+" if es_suba else ""
        tk_esc = html.escape(item["ticker"])
        destacada = "row-highlight" if abs(item["var_pct"]) >= THRESHOLD_SP500 else ""
        vol_tag = (
            f' <span class="vol-mini" title="Volátil ({item["volatil_veces"]}x)">⚡{item["volatil_veces"]}x</span>'
            if item["volatil_veces"] >= 2
            else ""
        )
        noticia_celda = "—"
        if item["noticia"]:
            tit = html.escape(item["noticia"]["titulo"])
            url = html.escape(item["noticia"]["url"])
            noticia_celda = f'<a href="{url}" target="_blank" onclick="event.stopPropagation()">{tit}</a>'

        filas_html += f"""
        <tr class="{destacada} clickable-row" onclick="abrirFicha('{tk_esc}')" data-ticker="{tk_esc}" data-change="{item['var_pct']:.4f}" data-vol="{item['volatil_veces']}">
            <td style="width:32px; text-align:center;" onclick="toggleWatchlist(event, '{tk_esc}')"><span class="star-btn" data-star="{tk_esc}" title="Agregar/Quitar de Watchlist">☆</span></td>
            <td data-sort="{tk_esc}"><strong>{tk_esc}</strong>{vol_tag}</td>
            <td data-sort="{html.escape(item['nombre'])}">{html.escape(item['nombre'])}</td>
            <td class="sector-col" data-sort="{html.escape(item['sector'])}">{html.escape(item['sector'])}</td>
            <td class="num" data-sort="{item['cierre']:.4f}">US$ {item['cierre']:.2f}</td>
            <td class="num {clase}" data-sort="{item['var_pct']:.4f}"><strong>{signo}{item['var_pct']:.2f}%</strong></td>
            <td class="num {acum_clase}" data-sort="{item['ret_comp']:.4f}">{item['ret_comp']:+.2f}%</td>
            <td class="num {alpha_clase}" data-sort="{item['alpha']:.4f}">{item['alpha']:+.2f}%</td>
            <td class="news-col">{noticia_celda}</td>
        </tr>
        """

    # --- TARJETAS Y TABLA ARGENTINA ---
    if movers_arg:
        cards_arg_html = ""
        for item in movers_arg:
            es_suba = item["var_pct"] >= 0
            clase = "up" if es_suba else "down"
            signo = "+" if es_suba else ""
            tk_esc = html.escape(item["ticker"])
            mkt_badge = f'<span class="mkt-badge">{html.escape(item["mercado"])}</span>'
            noticia_html = ""
            if item["noticia"]:
                tit = html.escape(item["noticia"]["titulo"])
                url = html.escape(item["noticia"]["url"])
                noticia_html = f'<a class="news-pill" href="{url}" target="_blank" onclick="event.stopPropagation()">📰 {tit}</a>'
            cards_arg_html += f"""
            <div class="alert-card {clase} clickable" onclick="abrirFicha('{tk_esc}')">
                <div class="card-top">
                    <div>
                        <span class="ticker">{tk_esc}</span>
                        {mkt_badge}
                    </div>
                    <span class="pct {clase}">{signo}{item['var_pct']:.2f}%</span>
                </div>
                <div class="company">{html.escape(item['nombre'])}</div>
                <div class="meta">Cierre: {item['moneda']} {item['cierre']:,.2f} · {html.escape(item['sector'])}</div>
                {noticia_html}
            </div>
            """
    else:
        cards_arg_html = '<div class="empty-box">Ningún ADR ni acción líder del Merval varió ±5% o más en la última rueda.</div>'

    filas_arg_html = ""
    for item in todos_arg:
        es_suba = item["var_pct"] >= 0
        clase = "up" if es_suba else "down"
        signo = "+" if es_suba else ""
        tk_esc = html.escape(item["ticker"])
        destacada = "row-highlight" if abs(item["var_pct"]) >= THRESHOLD_ARG else ""
        mkt_tipo = "adr" if "ADR" in item["mercado"] else "merval"
        noticia_celda = "—"
        if item["noticia"]:
            tit = html.escape(item["noticia"]["titulo"])
            url = html.escape(item["noticia"]["url"])
            noticia_celda = f'<a href="{url}" target="_blank" onclick="event.stopPropagation()">{tit}</a>'

        filas_arg_html += f"""
        <tr class="{destacada} clickable-row" onclick="abrirFicha('{tk_esc}')" data-ticker="{tk_esc}" data-change="{item['var_pct']:.4f}" data-mkt="{mkt_tipo}">
            <td style="width:32px; text-align:center;" onclick="toggleWatchlist(event, '{tk_esc}')"><span class="star-btn" data-star="{tk_esc}" title="Agregar/Quitar de Watchlist">☆</span></td>
            <td data-sort="{tk_esc}"><strong>{tk_esc}</strong></td>
            <td data-sort="{html.escape(item['nombre'])}">{html.escape(item['nombre'])}</td>
            <td data-sort="{html.escape(item['mercado'])}"><span class="mkt-badge">{html.escape(item['mercado'])}</span></td>
            <td class="sector-col" data-sort="{html.escape(item['sector'])}">{html.escape(item['sector'])}</td>
            <td class="num" data-sort="{item['cierre']:.4f}">{item['moneda']} {item['cierre']:,.2f}</td>
            <td class="num {clase}" data-sort="{item['var_pct']:.4f}"><strong>{signo}{item['var_pct']:.2f}%</strong></td>
            <td class="news-col">{noticia_celda}</td>
        </tr>
        """

    def render_sectores_grid(lista_sectores: list[dict], mercado_destino: str) -> str:
        if not lista_sectores:
            return '<div class="empty-box">Sin datos sectoriales disponibles.</div>'
        max_abs = max((abs(s["promedio"]) for s in lista_sectores), default=1.0) or 1.0
        html_cards = ""
        for s in lista_sectores:
            es_suba = s["promedio"] >= 0
            clase = "up" if es_suba else "down"
            signo = "+" if es_suba else ""
            ancho_barra = min(100, int((abs(s["promedio"]) / max_abs) * 100))
            mejor = s["mejor"]
            peor = s["peor"]
            sec_esc = html.escape(s["sector"])
            neutras_txt = f' · <span class="muted">{s["neutras"]} sin cambio</span>' if s["neutras"] > 0 else ""

            if s["cantidad"] == 1:
                extremos_html = f"""
                <div class="sector-extremes">
                    <div>Única acción: <strong>{html.escape(mejor['ticker'])}</strong> <span class="{'up' if mejor['val'] >= 0 else 'down'}">({mejor['val']:+.2f}%)</span></div>
                    <div class="muted">Ver en tabla →</div>
                </div>
                """
            else:
                extremos_html = f"""
                <div class="sector-extremes">
                    <div>🏆 Líder: <strong>{html.escape(mejor['ticker'])}</strong> <span class="{'up' if mejor['val'] >= 0 else 'down'}">({mejor['val']:+.2f}%)</span></div>
                    <div>📉 Rezagada: <strong>{html.escape(peor['ticker'])}</strong> <span class="{'up' if peor['val'] >= 0 else 'down'}">({peor['val']:+.2f}%)</span></div>
                </div>
                """

            html_cards += f"""
            <div class="sector-card {clase} clickable" onclick="irASector('{mercado_destino}', '{sec_esc}')" title="Clic para ver las acciones de {sec_esc} en la tabla">
                <div class="card-top">
                    <span class="sector-title">{sec_esc}</span>
                    <span class="pct {clase}">{signo}{s['promedio']:.2f}%</span>
                </div>
                <div class="meta">{s['cantidad']} empresas · <span class="up">{s['subas']} suben</span> / <span class="down">{s['bajas']} bajan</span>{neutras_txt}</div>
                <div class="bar-track">
                    <div class="bar-fill {clase}" style="width: {ancho_barra}%"></div>
                </div>
                {extremos_html}
            </div>
            """
        return html_cards

    sectores_sp_hoy_html = render_sectores_grid(sectores_sp_hoy, "sp500")
    sectores_sp_hist_html = render_sectores_grid(sectores_sp_hist, "sp500")
    sectores_arg_hoy_html = render_sectores_grid(sectores_arg_hoy, "argentina")

    detalle_json = json.dumps(detalle_empresas, ensure_ascii=False).replace("</", "<\\/")

    pagina = f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Radar Mercados · S&amp;P 500 &amp; Argentina</title>
<style>
  :root {{
    --bg: #0d1117; --card: #161b22; --border: #30363d;
    --text: #e6edf3; --muted: #8b949e;
    --green: #3fb950; --green-bg: rgba(63,185,80,0.12);
    --red: #f85149; --red-bg: rgba(248,81,73,0.12);
    --amber: #d29922; --amber-bg: rgba(210,153,34,0.15);
    --blue: #58a6ff;
  }}
  * {{ box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
  body {{ background: var(--bg); color: var(--text); margin: 0; padding: 20px; }}
  .container {{ max-width: 1200px; margin: 0 auto; }}
  .tabs-bar {{ display: flex; gap: 10px; border-bottom: 1px solid var(--border); padding-bottom: 12px; margin-bottom: 18px; flex-wrap: wrap; }}
  .tab-btn {{ background: var(--card); color: var(--muted); border: 1px solid var(--border); padding: 9px 18px; border-radius: 8px; font-size: 0.95rem; font-weight: 600; cursor: pointer; transition: all 0.15s; }}
  .tab-btn:hover {{ color: var(--text); border-color: #8b949e; }}
  .tab-btn.active {{ background: #1f6feb; color: #ffffff; border-color: #388bfd; }}
  .sub-nav {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 20px; background: var(--card); border: 1px solid var(--border); padding: 6px; border-radius: 10px; }}
  .sub-btn {{ background: transparent; color: var(--muted); border: 1px solid transparent; padding: 8px 14px; border-radius: 7px; font-size: 0.88rem; font-weight: 600; cursor: pointer; transition: all 0.15s; display: inline-flex; align-items: center; gap: 6px; }}
  .sub-btn:hover {{ color: var(--text); background: rgba(255,255,255,0.04); }}
  .sub-btn.active {{ background: #21262d; color: #ffffff; border-color: var(--border); }}
  .mode-bar {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; }}
  .mode-toggle {{ display: inline-flex; background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 3px; gap: 4px; }}
  .mode-btn {{ background: transparent; color: var(--muted); border: none; padding: 6px 12px; border-radius: 6px; font-size: 0.84rem; font-weight: 600; cursor: pointer; }}
  .mode-btn.active {{ background: #21262d; color: var(--text); }}
  .tab-panel, .sub-panel, .sec-mode-panel {{ display: none; }}
  .tab-panel.active, .sub-panel.active, .sec-mode-panel.active {{ display: block; }}
  header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; border-bottom: 1px solid var(--border); padding-bottom: 14px; margin-bottom: 16px; }}
  h1 {{ font-size: 1.45rem; margin: 0 0 4px 0; }}
  .subtitle {{ color: var(--muted); font-size: 0.88rem; }}
  .pills-group {{ display: flex; gap: 10px; flex-wrap: wrap; }}
  .sp500-pill {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 10px 16px; display: flex; align-items: center; gap: 12px; }}
  .sp500-pill.up {{ border-color: rgba(63,185,80,0.45); background: var(--green-bg); }}
  .sp500-pill.down {{ border-color: rgba(248,81,73,0.45); background: var(--red-bg); }}
  .sp-label {{ font-size: 0.78rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.5px; }}
  .sp-val {{ font-size: 1.2rem; font-weight: 700; }}
  .sp-pts {{ font-size: 0.88rem; color: var(--muted); }}
  .badge {{ background: #21262d; border: 1px solid var(--border); padding: 1px 8px; border-radius: 10px; font-size: 0.78rem; color: var(--text); }}
  .mkt-badge {{ background: #21262d; color: var(--blue); border: 1px solid var(--border); font-size: 0.72rem; font-weight: 600; padding: 2px 7px; border-radius: 8px; margin-left: 4px; white-space: nowrap; }}
  .vol-badge {{ background: var(--amber-bg); color: var(--amber); border: 1px solid rgba(210,153,34,0.4); font-size: 0.72rem; font-weight: 600; padding: 2px 7px; border-radius: 10px; margin-left: 6px; vertical-align: middle; }}
  .vol-mini {{ color: var(--amber); font-size: 0.78rem; font-weight: 600; }}
  .star-btn {{ font-size: 1.1rem; color: var(--muted); cursor: pointer; user-select: none; transition: color 0.12s, transform 0.12s; display: inline-block; }}
  .star-btn:hover {{ transform: scale(1.2); color: #e3b341; }}
  .star-btn.fav {{ color: #e3b341; }}
  .alerts-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(270px, 1fr)); gap: 14px; }}
  .sectors-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(310px, 1fr)); gap: 14px; }}
  .alert-card, .sector-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; border-left: 4px solid var(--border); transition: transform 0.12s, border-color 0.12s; }}
  .clickable {{ cursor: pointer; }}
  .clickable:hover {{ transform: translateY(-2px); border-color: #8b949e; }}
  .clickable-row {{ cursor: pointer; }}
  .clickable-row:hover {{ background: rgba(88, 166, 255, 0.08) !important; }}
  .alert-card.up, .sector-card.up {{ border-left-color: var(--green); background: linear-gradient(135deg, var(--green-bg), var(--card) 60%); }}
  .alert-card.down, .sector-card.down {{ border-left-color: var(--red); background: linear-gradient(135deg, var(--red-bg), var(--card) 60%); }}
  .card-top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; gap: 8px; }}
  .ticker, .sector-title {{ font-size: 1.12rem; font-weight: 700; }}
  .pct {{ font-size: 1.15rem; font-weight: 700; white-space: nowrap; }}
  .up {{ color: var(--green); }}
  .down {{ color: var(--red); }}
  .muted {{ color: var(--muted); }}
  .company {{ font-weight: 500; margin-bottom: 4px; }}
  .sub-company {{ font-size: 0.78rem; color: var(--muted); }}
  .meta {{ color: var(--muted); font-size: 0.8rem; }}
  .bar-track {{ width: 100%; height: 6px; background: #21262d; border-radius: 4px; margin: 10px 0; overflow: hidden; }}
  .bar-fill.up {{ height: 100%; background: var(--green); }}
  .bar-fill.down {{ height: 100%; background: var(--red); }}
  .sector-extremes {{ display: flex; justify-content: space-between; font-size: 0.8rem; color: var(--muted); border-top: 1px solid var(--border); padding-top: 8px; margin-top: 6px; gap: 8px; }}
  .news-pill {{ display: block; margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--border); color: var(--blue); text-decoration: none; font-size: 0.82rem; line-height: 1.35; }}
  .news-pill:hover {{ text-decoration: underline; }}
  .empty-box {{ background: var(--card); border: 1px solid var(--border); padding: 16px; border-radius: 8px; color: var(--muted); }}
  .rankings-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 16px; }}
  .rank-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }}
  .rank-header {{ padding: 12px 14px; background: #1c2128; border-bottom: 1px solid var(--border); font-weight: 600; font-size: 0.95rem; display: flex; justify-content: space-between; }}
  .controls {{ display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; }}
  input, select {{ background: var(--card); color: var(--text); border: 1px solid var(--border); padding: 8px 12px; border-radius: 6px; font-size: 0.9rem; }}
  input {{ flex: 1; min-width: 200px; }}
  .table-wrap {{ overflow-x: auto; background: var(--card); border: 1px solid var(--border); border-radius: 10px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.88rem; }}
  th, td {{ padding: 9px 12px; text-align: left; border-bottom: 1px solid var(--border); }}
  th {{ background: #1c2128; color: var(--muted); font-weight: 600; }}
  th.sortable {{ cursor: pointer; user-select: none; }}
  th.sortable:hover {{ color: var(--text); }}
  td.num, th.num {{ text-align: right; white-space: nowrap; }}
  tr.row-highlight {{ background: rgba(255, 255, 255, 0.03); }}
  .news-col a {{ color: var(--blue); text-decoration: none; }}
  .news-col a:hover {{ text-decoration: underline; }}
  code {{ background: #21262d; padding: 2px 6px; border-radius: 4px; font-size: 0.78rem; color: var(--blue); }}

  /* MODAL FICHA EMPRESA */
  .modal-backdrop {{ display: none; position: fixed; inset: 0; background: rgba(1, 4, 9, 0.78); z-index: 999; align-items: center; justify-content: center; padding: 16px; }}
  .modal-backdrop.open {{ display: flex; }}
  .modal-box {{ background: var(--card); border: 1px solid var(--border); border-radius: 14px; max-width: 700px; width: 100%; max-height: 90vh; overflow-y: auto; padding: 22px; box-shadow: 0 18px 48px rgba(0,0,0,0.65); }}
  .modal-head {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 1px solid var(--border); padding-bottom: 14px; margin-bottom: 16px; gap: 12px; }}
  .modal-close {{ background: #21262d; border: 1px solid var(--border); color: var(--text); border-radius: 8px; padding: 6px 12px; cursor: pointer; font-weight: 700; }}
  .modal-close:hover {{ background: #30363d; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(135px, 1fr)); gap: 10px; margin-bottom: 16px; }}
  .kpi-item {{ background: #0d1117; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; }}
  .kpi-lbl {{ font-size: 0.74rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.4px; margin-bottom: 4px; }}
  .kpi-val {{ font-size: 1.05rem; font-weight: 700; }}
  .chart-box {{ background: #0d1117; border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; margin-bottom: 16px; }}
  .chart-head {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 6px; font-size: 0.82rem; color: var(--muted); margin-bottom: 8px; }}
  .w52-box {{ background: #0d1117; border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; margin-bottom: 16px; }}
  .w52-bar {{ position: relative; width: 100%; height: 8px; background: #21262d; border-radius: 6px; margin: 10px 0 6px 0; }}
  .w52-fill {{ height: 100%; background: linear-gradient(90deg, var(--red), var(--amber), var(--green)); border-radius: 6px; }}
  .w52-pin {{ position: absolute; top: -4px; width: 4px; height: 16px; background: #ffffff; border-radius: 2px; box-shadow: 0 0 6px rgba(255,255,255,0.8); }}
  .ext-links {{ display: flex; gap: 8px; flex-wrap: wrap; margin-top: 14px; padding-top: 14px; border-top: 1px solid var(--border); }}
  .ext-btn {{ background: #21262d; color: var(--blue); border: 1px solid var(--border); padding: 7px 12px; border-radius: 7px; text-decoration: none; font-size: 0.83rem; font-weight: 600; }}
  .ext-btn:hover {{ background: #30363d; }}

  @media (max-width: 760px) {{ .sector-col {{ display: none; }} }}
</style>
</head>
<body>
<div class="container">
  <nav class="tabs-bar">
    <button class="tab-btn active" onclick="cambiarMercado('sp500', this)">🇺🇸 S&amp;P 500</button>
    <button class="tab-btn" onclick="cambiarMercado('argentina', this)">🇦🇷 Argentina (ADRs &amp; Merval)</button>
  </nav>

  <!-- ==================== MERCADO 1: S&P 500 ==================== -->
  <section id="tab-sp500" class="tab-panel active">
    <header>
      <div>
        <h1>Radar S&amp;P 500 · Movimientos &amp; Alpha</h1>
        <div class="subtitle">Rueda: <strong>{fecha_rueda}</strong> · Actualizado: {ahora_ar} · <em>Tocá ☆ para Watchlist o clic en una empresa para su ficha</em></div>
      </div>
      <div class="pills-group">
        <div class="sp500-pill {sp_clase}">
          <div>
            <div class="sp-label">Benchmark S&amp;P 500</div>
            <div class="sp-pts">{cierre_sp500:,.2f} pts</div>
          </div>
          <div class="sp-val {sp_clase}">{sp_signo}{var_sp500:.2f}%</div>
        </div>
      </div>
    </header>

    <div class="sub-nav" id="subnav-sp500">
      <button class="sub-btn active" data-target="sp-extremos" onclick="cambiarVista('sp500', 'sp-extremos', this)">⚡ Movimientos extremos <span class="badge">{len(movers_6)}</span></button>
      <button class="sub-btn" data-target="sp-historico" onclick="cambiarVista('sp500', 'sp-historico', this)">🏆 Histórico Over / Under <span class="badge">{ruedas_registradas}d</span></button>
      <button class="sub-btn" data-target="sp-sectores" onclick="cambiarVista('sp500', 'sp-sectores', this)">📊 Por Industria <span class="badge">{len(sectores_sp_hoy)}</span></button>
      <button class="sub-btn" data-target="sp-modelo" onclick="cambiarVista('sp500', 'sp-modelo', this)">🎯 Modelo +10% (90d) <span class="badge">{senales_activas_count} activas</span></button>
      <button class="sub-btn" data-target="sp-todas" onclick="cambiarVista('sp500', 'sp-todas', this)">📋 S&amp;P 500 Completo <span class="badge">{len(todos)}</span></button>
    </div>

    <div id="sp-extremos" class="sub-panel active">
      <div class="alerts-grid">{cards_html}</div>
    </div>

    <div id="sp-historico" class="sub-panel">
      <div class="rankings-grid">
        <div class="rank-card">
          <div class="rank-header"><span class="up">🚀 Top Overperformers vs S&amp;P 500</span><span class="muted">Compuesto ({ruedas_registradas} ruedas)</span></div>
          <table>
            <thead><tr><th class="num">#</th><th>Acción</th><th class="num">Retorno Real</th><th class="num">Alpha</th></tr></thead>
            <tbody>{over_html}</tbody>
          </table>
        </div>
        <div class="rank-card">
          <div class="rank-header"><span class="down">🔻 Top Underperformers vs S&amp;P 500</span><span class="muted">Compuesto ({ruedas_registradas} ruedas)</span></div>
          <table>
            <thead><tr><th class="num">#</th><th>Acción</th><th class="num">Retorno Real</th><th class="num">Alpha</th></tr></thead>
            <tbody>{under_html}</tbody>
          </table>
        </div>
      </div>
    </div>

    <div id="sp-sectores" class="sub-panel">
      <div class="mode-bar">
        <span class="subtitle">Hacé clic en un sector para filtrar sus acciones en la tabla completa.</span>
        <div class="mode-toggle">
          <button class="mode-btn active" onclick="cambiarModoSector('hoy', this)">📅 Rueda de hoy</button>
          <button class="mode-btn" onclick="cambiarModoSector('hist', this)">📈 Acumulado ({ruedas_registradas} ruedas)</button>
        </div>
      </div>
      <div id="sec-mode-hoy" class="sec-mode-panel active">
        <div class="sectors-grid">{sectores_sp_hoy_html}</div>
      </div>
      <div id="sec-mode-hist" class="sec-mode-panel">
        <div class="sectors-grid">{sectores_sp_hist_html}</div>
      </div>
    </div>

    <div id="sp-modelo" class="sub-panel">
      <div style="margin-bottom:14px;">
        <div style="font-weight:700; font-size:1.05rem; margin-bottom:4px;">📐 Calibración Histórica (Backtest 3 años · Objetivo +10% en ≤90 días)</div>
        <div class="subtitle">Evalúa cuántas señales tocaron un cierre ≥ +10% dentro de los 90 días corridos posteriores, recortando el 5% superior e inferior de outliers.</div>
      </div>
      <div class="rankings-grid" style="margin-bottom:22px;">
        {calibracion_cards_html}
      </div>

      <div style="display:flex; justify-content:space-between; align-items:flex-end; flex-wrap:wrap; gap:10px; margin:26px 0 12px 0;">
        <div>
          <div style="font-weight:700; font-size:1.05rem;">🕰️ Auditoría Enero · Top 20 por fecha (1, 8, 15 y 23 de Enero · 3 meses después)</div>
          <div class="subtitle">Simula estar parado en cada fecha de Enero usando solo datos previos, elige las 20 mejores sin filtrar repetidos y verifica qué pasó 3 meses después.</div>
        </div>
        <div style="display:flex; gap:8px; flex-wrap:wrap;">
          <select id="filterCohorteFecha" onchange="filtrarCohortes()">
            {cohortes_options_html}
          </select>
          <select id="filterCohorteEstado" onchange="filtrarCohortes()">
            <option value="all">Todos los resultados</option>
            <option value="ok">✅ Solo cumplidos (+10%)</option>
            <option value="fail">❌ Solo fallidos</option>
          </select>
        </div>
      </div>
      <div class="table-wrap" style="margin-bottom:26px;">
        <table id="cohortesTable">
          <thead>
            <tr>
              <th>Cohorte</th>
              <th>Acción</th>
              <th>Señal en ese día</th>
              <th class="num">Entrada</th>
              <th class="num">Máx 3m</th>
              <th class="num">Cierre 3m</th>
              <th class="num">Peor Caída</th>
              <th>Diagnóstico Real (Por qué cumplió o falló)</th>
            </tr>
          </thead>
          <tbody>
            {cohortes_rows_html if cohortes_rows_html else '<tr><td colspan="8" class="muted" style="text-align:center; padding:18px;">Se generará al correr el workflow.</td></tr>'}
          </tbody>
        </table>
      </div>

      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:12px;">
        <div>
          <div style="font-weight:700; font-size:1.05rem;">🧪 Auditoría en Vivo · Señales Congeladas (Paper Trading 90d)</div>
          <div class="subtitle">Activas: <strong>{senales_activas_count}</strong> · Objetivos +10% cumplidos: <strong class="up">{senales_cumplidas_count}</strong> · <em>Clic en una fila para ver la ficha completa</em></div>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Acción</th>
              <th>Estrategia &amp; Disparador</th>
              <th class="num">Confianza</th>
              <th class="num">Entrada / Vence</th>
              <th class="num">Entrada / Obj (+10%)</th>
              <th class="num">Máx Retorno 90d</th>
              <th class="num">Peor Caída</th>
              <th>Estado</th>
            </tr>
          </thead>
          <tbody>
            {senales_rows_html if senales_rows_html else '<tr><td colspan="8" class="muted" style="text-align:center; padding:18px;">Aún no hay señales congeladas. Se generarán automáticamente al correr el workflow.</td></tr>'}
          </tbody>
        </table>
      </div>
    </div>

    <div id="sp-todas" class="sub-panel">
      <div class="controls">
        <input type="text" id="searchSP" placeholder="Filtrar por ticker, empresa o sector..." onkeyup="filtrarSP()">
        <select id="filterModeSP" onchange="filtrarSP()">
          <option value="all">Todas ({len(todos)})</option>
          <option value="fav">⭐ Mi Watchlist</option>
          <option value="up">Solo subas (&gt; 0%)</option>
          <option value="down">Solo bajas (&lt; 0%)</option>
          <option value="ext">Solo ±6% o más ({len(movers_6)})</option>
          <option value="vol">Solo volátiles (⚡ 2x o más)</option>
        </select>
      </div>
      <div class="table-wrap">
        <table id="stocksTableSP">
          <thead>
            <tr>
              <th style="width:32px; text-align:center;">★</th>
              <th class="sortable" onclick="ordenarTabla('stocksTableSP', 1, 'str')">Ticker ⇅</th>
              <th class="sortable" onclick="ordenarTabla('stocksTableSP', 2, 'str')">Empresa ⇅</th>
              <th class="sector-col sortable" onclick="ordenarTabla('stocksTableSP', 3, 'str')">Sector ⇅</th>
              <th class="num sortable" onclick="ordenarTabla('stocksTableSP', 4, 'num')">Cierre ⇅</th>
              <th class="num sortable" onclick="ordenarTabla('stocksTableSP', 5, 'num')">Hoy ⇅</th>
              <th class="num sortable" onclick="ordenarTabla('stocksTableSP', 6, 'num')">Acum. ({ruedas_registradas}d) ⇅</th>
              <th class="num sortable" onclick="ordenarTabla('stocksTableSP', 7, 'num')">Alpha Hoy ⇅</th>
              <th>Noticia / Explicación</th>
            </tr>
          </thead>
          <tbody>{filas_html}</tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- ==================== MERCADO 2: ARGENTINA ==================== -->
  <section id="tab-argentina" class="tab-panel">
    <header>
      <div>
        <h1>Radar Argentina · ADRs &amp; Panel Merval</h1>
        <div class="subtitle">Rueda: <strong>{fecha_arg}</strong> · Actualizado: {ahora_ar} · <em>Tocá ☆ para Watchlist o clic en una empresa para su ficha</em></div>
      </div>
      <div class="pills-group">
        {ccl_pill_html}
        <div class="sp500-pill {argt_clase}">
          <div>
            <div class="sp-label">ETF MSCI Argentina (ARGT)</div>
            <div class="sp-pts">US$ {cierre_argt:,.2f}</div>
          </div>
          <div class="sp-val {argt_clase}">{argt_signo}{var_argt:.2f}%</div>
        </div>
      </div>
    </header>

    <div class="sub-nav" id="subnav-argentina">
      <button class="sub-btn active" data-target="arg-extremos" onclick="cambiarVista('argentina', 'arg-extremos', this)">⚡ Movimientos destacados (±5%) <span class="badge">{len(movers_arg)}</span></button>
      <button class="sub-btn" data-target="arg-sectores" onclick="cambiarVista('argentina', 'arg-sectores', this)">📊 Por Industria <span class="badge">{len(sectores_arg_hoy)}</span></button>
      <button class="sub-btn" data-target="arg-todas" onclick="cambiarVista('argentina', 'arg-todas', this)">📋 ADRs &amp; Merval Completo <span class="badge">{len(todos_arg)}</span></button>
    </div>

    <div id="arg-extremos" class="sub-panel active">
      <div class="alerts-grid">{cards_arg_html}</div>
    </div>

    <div id="arg-sectores" class="sub-panel">
      <div class="mode-bar">
        <span class="subtitle">Hacé clic en un sector para filtrar sus acciones en la tabla completa.</span>
      </div>
      <div class="sectors-grid">{sectores_arg_hoy_html}</div>
    </div>

    <div id="arg-todas" class="sub-panel">
      <div class="controls">
        <input type="text" id="searchARG" placeholder="Filtrar por ticker, empresa o sector..." onkeyup="filtrarARG()">
        <select id="filterMktARG" onchange="filtrarARG()">
          <option value="all">Todos los mercados ({len(todos_arg)})</option>
          <option value="adr">Solo ADRs (USD)</option>
          <option value="merval">Solo Merval Local (ARS)</option>
        </select>
        <select id="filterDirARG" onchange="filtrarARG()">
          <option value="all">Subas y bajas</option>
          <option value="fav">⭐ Mi Watchlist</option>
          <option value="up">Solo subas (&gt; 0%)</option>
          <option value="down">Solo bajas (&lt; 0%)</option>
          <option value="ext">Solo ±5% o más ({len(movers_arg)})</option>
        </select>
      </div>
      <div class="table-wrap">
        <table id="stocksTableARG">
          <thead>
            <tr>
              <th style="width:32px; text-align:center;">★</th>
              <th class="sortable" onclick="ordenarTabla('stocksTableARG', 1, 'str')">Ticker ⇅</th>
              <th class="sortable" onclick="ordenarTabla('stocksTableARG', 2, 'str')">Empresa ⇅</th>
              <th class="sortable" onclick="ordenarTabla('stocksTableARG', 3, 'str')">Mercado ⇅</th>
              <th class="sector-col sortable" onclick="ordenarTabla('stocksTableARG', 4, 'str')">Sector ⇅</th>
              <th class="num sortable" onclick="ordenarTabla('stocksTableARG', 5, 'num')">Cierre ⇅</th>
              <th class="num sortable" onclick="ordenarTabla('stocksTableARG', 6, 'num')">Variación ⇅</th>
              <th>Noticia / Explicación</th>
            </tr>
          </thead>
          <tbody>{filas_arg_html}</tbody>
        </table>
      </div>
    </div>
  </section>
</div>

<!-- MODAL FICHA DETALLADA -->
<div id="modalFicha" class="modal-backdrop" onclick="cerrarFichaBackdrop(event)">
  <div class="modal-box" id="modalContent"></div>
</div>

<script>
const EMPRESAS_DATA = {detalle_json};
const WATCHLIST_KEY = 'radar_mercados_watchlist_v1';

function getWatchlist() {{
  try {{
    return new Set(JSON.parse(localStorage.getItem(WATCHLIST_KEY) || '[]'));
  }} catch (e) {{
    return new Set();
  }}
}}

function saveWatchlist(setObj) {{
  localStorage.setItem(WATCHLIST_KEY, JSON.stringify(Array.from(setObj)));
}}

function aplicarEstrellasWatchlist() {{
  const wl = getWatchlist();
  document.querySelectorAll('[data-star]').forEach(el => {{
    const tk = el.getAttribute('data-star');
    if (wl.has(tk)) {{
      el.textContent = '★';
      el.classList.add('fav');
    }} else {{
      el.textContent = '☆';
      el.classList.remove('fav');
    }}
  }});
}}

function toggleWatchlist(e, ticker) {{
  if (e) e.stopPropagation();
  const wl = getWatchlist();
  if (wl.has(ticker)) wl.delete(ticker);
  else wl.add(ticker);
  saveWatchlist(wl);
  aplicarEstrellasWatchlist();
  const modalStar = document.getElementById('modalStarBtn');
  if (modalStar && modalStar.getAttribute('data-tk') === ticker) {{
    modalStar.textContent = wl.has(ticker) ? '★ En Watchlist' : '☆ Seguir';
  }}
}}

function fmtNum(v, dec = 2) {{
  if (v === null || v === undefined || isNaN(v)) return '—';
  return Number(v).toLocaleString('es-AR', {{ minimumFractionDigits: dec, maximumFractionDigits: dec }});
}}

function fmtMult(v, dec = 1) {{
  if (v === null || v === undefined || isNaN(v)) return '—';
  return fmtNum(v, dec) + 'x';
}}

function fmtCap(v) {{
  if (!v) return '—';
  if (v >= 1e12) return 'US$ ' + (v / 1e12).toFixed(2) + ' T';
  if (v >= 1e9) return 'US$ ' + (v / 1e9).toFixed(1) + ' B';
  if (v >= 1e6) return 'US$ ' + (v / 1e6).toFixed(0) + ' M';
  return 'US$ ' + v;
}}

function fmtPctRatio(v) {{
  if (v === null || v === undefined || isNaN(v)) return '—';
  return (v * 100).toFixed(2) + '%';
}}

function fmtFechaCorta(fStr) {{
  if (!fStr) return '';
  const p = fStr.split('-');
  return p.length === 3 ? `${{p[2]}}/${{p[1]}}` : fStr;
}}

function renderSvgChart(serie, moneda, benchNombre, benchSerie) {{
  if (!serie || serie.length < 2) {{
    return '<div class="muted" style="font-size:0.82rem;">Se necesitan al menos 2 ruedas registradas para trazar el gráfico.</div>';
  }}
  const vals = serie.map(p => p.c);
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  const mid = (min + max) / 2;
  const rango = (max - min) || 1;

  const w = 600, h = 160;
  const padL = 74, padR = 16, padT = 14, padB = 26;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;

  const subio = vals[vals.length - 1] >= vals[0];
  const color = subio ? '#3fb950' : '#f85149';

  const puntos = serie.map((p, idx) => {{
    const x = padL + (idx / (serie.length - 1)) * plotW;
    const y = padT + plotH - ((p.c - min) / rango) * plotH;
    return {{ x, y, c: p.c, f: p.f }};
  }});

  const polyCoords = puntos.map(pt => `${{pt.x.toFixed(1)}},${{pt.y.toFixed(1)}}`).join(' ');

  let benchPolyHtml = '';
  let benchLegendHtml = '';
  if (benchSerie && benchSerie.length === serie.length && benchSerie[0] && benchSerie.every(v => v !== null && v !== undefined)) {{
    const b0 = benchSerie[0];
    const p0 = vals[0];
    const benchEscalados = benchSerie.map(bv => p0 * (bv / b0));
    const benchCoords = benchEscalados.map((valEsc, idx) => {{
      const x = padL + (idx / (serie.length - 1)) * plotW;
      const yClamped = Math.max(padT, Math.min(padT + plotH, padT + plotH - ((valEsc - min) / rango) * plotH));
      return `${{x.toFixed(1)}},${{yClamped.toFixed(1)}}`;
    }}).join(' ');
    const retBench = ((benchSerie[benchSerie.length - 1] - b0) / b0) * 100;
    benchPolyHtml = `<polyline fill="none" stroke="#8b949e" stroke-dasharray="4,4" stroke-width="1.6" points="${{benchCoords}}" />`;
    benchLegendHtml = `<span style="color:#8b949e;">--- ${{benchNombre}} (${{retBench >= 0 ? '+' : ''}}${{retBench.toFixed(2)}}%)</span>`;
  }}

  const nivelesY = [
    {{ val: max, y: padT }},
    {{ val: mid, y: padT + plotH / 2 }},
    {{ val: min, y: padT + plotH }}
  ];

  const gridYHtml = nivelesY.map(lv => `
    <line x1="${{padL}}" y1="${{lv.y.toFixed(1)}}" x2="${{w - padR}}" y2="${{lv.y.toFixed(1)}}" stroke="#30363d" stroke-dasharray="3,3" stroke-width="1" />
    <text x="${{padL - 8}}" y="${{(lv.y + 4).toFixed(1)}}" fill="#8b949e" font-size="10.5" text-anchor="end">${{fmtNum(lv.val, 2)}}</text>
  `).join('');

  const midIdx = Math.floor((puntos.length - 1) / 2);
  const indicesX = puntos.length >= 3 ? [0, midIdx, puntos.length - 1] : [0, puntos.length - 1];
  const labelsXHtml = indicesX.map(i => `
    <text x="${{puntos[i].x.toFixed(1)}}" y="${{h - 6}}" fill="#8b949e" font-size="10.5" text-anchor="middle">${{fmtFechaCorta(puntos[i].f)}}</text>
  `).join('');

  const dotsHtml = puntos.map(pt => `
    <circle cx="${{pt.x.toFixed(1)}}" cy="${{pt.y.toFixed(1)}}" r="3.5" fill="${{color}}" stroke="#0d1117" stroke-width="1.5">
      <title>${{pt.f}}: ${{moneda}} ${{fmtNum(pt.c)}}</title>
    </circle>
  `).join('');

  return `
    <div class="chart-head">
      <span>Evolución (${{moneda}}) · <strong style="color:${{color}};">— Acción</strong> ${{benchLegendHtml}}</span>
      <span>Rango: ${{moneda}} ${{fmtNum(min)}} – ${{moneda}} ${{fmtNum(max)}}</span>
    </div>
    <svg viewBox="0 0 ${{w}} ${{h}}" style="width:100%; height:160px; display:block;">
      ${{gridYHtml}}
      ${{labelsXHtml}}
      ${{benchPolyHtml}}
      <polyline fill="none" stroke="${{color}}" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" points="${{polyCoords}}" />
      ${{dotsHtml}}
    </svg>
  `;
}}

function render52WeekBar(cierre, low, high, moneda) {{
  if (!low || !high || high <= low || !cierre) return '';
  const posPct = Math.max(0, Math.min(100, ((cierre - low) / (high - low)) * 100));
  const distHigh = ((cierre - high) / high) * 100;
  const distLow = ((cierre - low) / low) * 100;
  return `
    <div class="w52-box">
      <div style="display:flex; justify-content:space-between; font-size:0.8rem; color:var(--muted);">
        <span>📏 Rango 52 Semanas</span>
        <span>Posición: <strong>${{posPct.toFixed(0)}}%</strong> (${{distHigh.toFixed(1)}}% vs Máx · +${{distLow.toFixed(1)}}% vs Mín)</span>
      </div>
      <div class="w52-bar">
        <div class="w52-fill" style="width:${{posPct.toFixed(1)}}%"></div>
        <div class="w52-pin" style="left:calc(${{posPct.toFixed(1)}}% - 2px)"></div>
      </div>
      <div style="display:flex; justify-content:space-between; font-size:0.78rem; color:var(--muted);">
        <span>Mín 52s: ${{moneda}} ${{fmtNum(low)}}</span>
        <span>Máx 52s: ${{moneda}} ${{fmtNum(high)}}</span>
      </div>
    </div>
  `;
}}

function abrirFicha(ticker) {{
  const d = EMPRESAS_DATA[ticker];
  if (!d) return;
  const f = d.fund || {{}};
  const wl = getWatchlist();
  const esFav = wl.has(ticker);
  const claseDia = d.var_dia >= 0 ? 'up' : 'down';
  const claseAcum = d.ret_acum >= 0 ? 'up' : 'down';

  let upsideHtml = '—';
  if (f.target && d.cierre && d.moneda === 'US$') {{
    const upPct = ((f.target - d.cierre) / d.cierre) * 100;
    const upCls = upPct >= 0 ? 'up' : 'down';
    upsideHtml = `US$ ${{fmtNum(f.target)}} <span class="${{upCls}}">(${{upPct >= 0 ? '+' : ''}}${{upPct.toFixed(1)}}%)</span>`;
  }}

  let cclHtml = '';
  if (d.ccl_info && d.ccl_info.ccl) {{
    const bPct = d.ccl_info.brecha_pct;
    const bCls = bPct <= 0 ? 'up' : 'down';
    cclHtml = `
      <div style="margin-bottom:14px; padding:9px 12px; background:#0d1117; border:1px solid var(--border); border-radius:8px; font-size:0.83rem; display:flex; justify-content:space-between; flex-wrap:wrap; gap:8px;">
        <span>💵 <strong>CCL Implícito (${{d.ticker}} / ${{d.ccl_info.par}}):</strong> $ ${{fmtNum(d.ccl_info.ccl)}}</span>
        <span>Brecha vs CCL Promedio: <strong class="${{bCls}}">${{bPct >= 0 ? '+' : ''}}${{fmtNum(bPct)}}%</strong></span>
      </div>
    `;
  }}

  const noticiaHtml = d.noticia
    ? `<div style="margin-top:12px; padding:10px 12px; background:#0d1117; border:1px solid var(--border); border-radius:8px; font-size:0.84rem;">
         📰 <a href="${{d.noticia.url}}" target="_blank" style="color:var(--blue); text-decoration:none;">${{d.noticia.titulo}}</a>
       </div>`
    : '';

  const tvTicker = d.ticker.endsWith('.BA') ? 'BCBA:' + d.ticker.replace('.BA', '') : d.ticker;

  document.getElementById('modalContent').innerHTML = `
    <div class="modal-head">
      <div>
        <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
          <span style="font-size:1.45rem; font-weight:800;">${{d.ticker}}</span>
          <span class="mkt-badge">${{d.mercado}}</span>
          <span class="badge">${{d.sector}}</span>
        </div>
        <div style="font-size:1.05rem; font-weight:500; margin-top:4px;">${{d.nombre}}</div>
        ${{f.industria ? `<div class="muted" style="font-size:0.8rem; margin-top:2px;">Industria: ${{f.industria}}</div>` : ''}}
      </div>
      <div style="display:flex; gap:8px;">
        <button id="modalStarBtn" data-tk="${{d.ticker}}" class="modal-close" style="color:#e3b341;" onclick="toggleWatchlist(event, '${{d.ticker}}')">${{esFav ? '★ En Watchlist' : '☆ Seguir'}}</button>
        <button class="modal-close" onclick="cerrarFicha()">✕ Cerrar</button>
      </div>
    </div>

    ${{cclHtml}}

    <div class="kpi-grid">
      <div class="kpi-item">
        <div class="kpi-lbl">Último Cierre</div>
        <div class="kpi-val">${{d.moneda}} ${{fmtNum(d.cierre)}}</div>
      </div>
      <div class="kpi-item">
        <div class="kpi-lbl">Variación Rueda</div>
        <div class="kpi-val ${{claseDia}}">${{d.var_dia >= 0 ? '+' : ''}}${{fmtNum(d.var_dia)}}%</div>
      </div>
      <div class="kpi-item">
        <div class="kpi-lbl">Retorno Acumulado</div>
        <div class="kpi-val ${{claseAcum}}">${{d.ret_acum >= 0 ? '+' : ''}}${{fmtNum(d.ret_acum)}}%</div>
      </div>
      <div class="kpi-item">
        <div class="kpi-lbl">Market Cap</div>
        <div class="kpi-val">${{fmtCap(f.mcap)}}</div>
      </div>
    </div>

    ${{render52WeekBar(d.cierre, f.w52_low, f.w52_high, d.moneda)}}

    <div class="chart-box">
      ${{renderSvgChart(d.serie, d.moneda, d.bench_nombre, d.bench_serie)}}
    </div>

    <div style="font-weight:700; font-size:0.95rem; margin-bottom:10px;">📐 Valuación &amp; Análisis Fundamental</div>
    <div class="kpi-grid">
      <div class="kpi-item">
        <div class="kpi-lbl">P/E (Trailing)</div>
        <div class="kpi-val">${{fmtMult(f.pe, 1)}}</div>
      </div>
      <div class="kpi-item">
        <div class="kpi-lbl">Forward P/E</div>
        <div class="kpi-val">${{fmtMult(f.fpe, 1)}}</div>
      </div>
      <div class="kpi-item">
        <div class="kpi-lbl">Price / Book</div>
        <div class="kpi-val">${{fmtMult(f.pb, 2)}}</div>
      </div>
      <div class="kpi-item">
        <div class="kpi-lbl">Target Consenso</div>
        <div class="kpi-val" style="font-size:0.92rem;">${{upsideHtml}}</div>
      </div>
      <div class="kpi-item">
        <div class="kpi-lbl">ROE</div>
        <div class="kpi-val">${{fmtPctRatio(f.roe)}}</div>
      </div>
      <div class="kpi-item">
        <div class="kpi-lbl">Margen Neto</div>
        <div class="kpi-val">${{fmtPctRatio(f.margen)}}</div>
      </div>
      <div class="kpi-item">
        <div class="kpi-lbl">Deuda / Equity</div>
        <div class="kpi-val">${{f.deuda_eq !== null && f.deuda_eq !== undefined ? fmtNum(f.deuda_eq, 1) + '%' : '—'}}</div>
      </div>
      <div class="kpi-item">
        <div class="kpi-lbl">Dividend Yield</div>
        <div class="kpi-val">${{f.div_yield ? fmtNum(f.div_yield, 2) + '%' : '—'}}</div>
      </div>
    </div>

    ${{noticiaHtml}}

    <div class="ext-links">
      <a class="ext-btn" href="https://finance.yahoo.com/quote/${{encodeURIComponent(d.ticker)}}" target="_blank">📈 Yahoo Finance</a>
      <a class="ext-btn" href="https://www.tradingview.com/chart/?symbol=${{encodeURIComponent(tvTicker)}}" target="_blank">📊 TradingView</a>
      ${{!d.ticker.endsWith('.BA') ? `<a class="ext-btn" href="https://finviz.com/quote.ashx?t=${{encodeURIComponent(d.ticker)}}" target="_blank">🔎 Finviz</a>` : ''}}
    </div>
  `;

  document.getElementById('modalFicha').classList.add('open');
}}

function cerrarFicha() {{
  document.getElementById('modalFicha').classList.remove('open');
}}

function cerrarFichaBackdrop(e) {{
  if (e.target.id === 'modalFicha') cerrarFicha();
}}

document.addEventListener('keydown', (e) => {{
  if (e.key === 'Escape') cerrarFicha();
}});

function cambiarMercado(tabId, btn) {{
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  document.getElementById('tab-' + tabId).classList.add('active');
  btn.classList.add('active');
}}

function cambiarVista(mercado, panelId, btn) {{
  const contenedor = document.getElementById('tab-' + mercado);
  contenedor.querySelectorAll('.sub-panel').forEach(p => p.classList.remove('active'));
  contenedor.querySelectorAll('.sub-btn').forEach(b => b.classList.remove('active'));
  document.getElementById(panelId).classList.add('active');
  if (btn) {{
    btn.classList.add('active');
  }} else {{
    const targetBtn = contenedor.querySelector('.sub-btn[data-target="' + panelId + '"]');
    if (targetBtn) targetBtn.classList.add('active');
  }}
}}

function cambiarModoSector(modo, btn) {{
  document.querySelectorAll('.sec-mode-panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.mode-btn').forEach(b => b.classList.remove('active'));
  document.getElementById('sec-mode-' + modo).classList.add('active');
  btn.classList.add('active');
}}

function irASector(mercado, sector) {{
  if (mercado === 'sp500') {{
    cambiarVista('sp500', 'sp-todas', null);
    const inp = document.getElementById('searchSP');
    inp.value = sector;
    document.getElementById('filterModeSP').value = 'all';
    filtrarSP();
  }} else {{
    cambiarVista('argentina', 'arg-todas', null);
    const inp = document.getElementById('searchARG');
    inp.value = sector;
    document.getElementById('filterMktARG').value = 'all';
    document.getElementById('filterDirARG').value = 'all';
    filtrarARG();
  }}
}}

function filtrarCohortes() {{
  const fSel = document.getElementById('filterCohorteFecha').value;
  const eSel = document.getElementById('filterCohorteEstado').value;
  const rows = document.querySelectorAll('#cohortesTable tbody tr');
  rows.forEach(row => {{
    const rFecha = row.getAttribute('data-cohorte');
    const rEstado = row.getAttribute('data-cumplio');
    if (!rFecha) return;
    const matchF = (fSel === 'all') || (rFecha === fSel);
    const matchE = (eSel === 'all') || (rEstado === eSel);
    row.style.display = (matchF && matchE) ? '' : 'none';
  }});
}}

const sortState = {{}};
function ordenarTabla(tableId, colIdx, tipo) {{
  const table = document.getElementById(tableId);
  const tbody = table.querySelector('tbody');
  const rows = Array.from(tbody.querySelectorAll('tr'));
  const key = tableId + '_' + colIdx;
  const asc = !sortState[key];
  sortState[key] = asc;

  rows.sort((a, b) => {{
    const va = a.children[colIdx].getAttribute('data-sort') || a.children[colIdx].innerText.trim();
    const vb = b.children[colIdx].getAttribute('data-sort') || b.children[colIdx].innerText.trim();
    if (tipo === 'num') {{
      return asc ? (parseFloat(va) - parseFloat(vb)) : (parseFloat(vb) - parseFloat(va));
    }}
    return asc ? va.localeCompare(vb) : vb.localeCompare(va);
  }});
  rows.forEach(r => tbody.appendChild(r));
}}

function filtrarSP() {{
  const q = document.getElementById('searchSP').value.toLowerCase();
  const mode = document.getElementById('filterModeSP').value;
  const wl = getWatchlist();
  const rows = document.querySelectorAll('#stocksTableSP tbody tr');
  rows.forEach(row => {{
    const text = row.innerText.toLowerCase();
    const tk = row.getAttribute('data-ticker');
    const chg = parseFloat(row.getAttribute('data-change'));
    const vol = parseInt(row.getAttribute('data-vol') || '0', 10);
    let matchMode = true;
    if (mode === 'fav') matchMode = wl.has(tk);
    else if (mode === 'up') matchMode = chg > 0;
    else if (mode === 'down') matchMode = chg < 0;
    else if (mode === 'ext') matchMode = Math.abs(chg) >= 6.0;
    else if (mode === 'vol') matchMode = vol >= 2;
    row.style.display = (text.includes(q) && matchMode) ? '' : 'none';
  }});
}}

function filtrarARG() {{
  const q = document.getElementById('searchARG').value.toLowerCase();
  const mkt = document.getElementById('filterMktARG').value;
  const dir = document.getElementById('filterDirARG').value;
  const wl = getWatchlist();
  const rows = document.querySelectorAll('#stocksTableARG tbody tr');
  rows.forEach(row => {{
    const text = row.innerText.toLowerCase();
    const tk = row.getAttribute('data-ticker');
    const chg = parseFloat(row.getAttribute('data-change'));
    const rowMkt = row.getAttribute('data-mkt');
    let matchMkt = (mkt === 'all') || (rowMkt === mkt);
    let matchDir = true;
    if (dir === 'fav') matchDir = wl.has(tk);
    else if (dir === 'up') matchDir = chg > 0;
    else if (dir === 'down') matchDir = chg < 0;
    else if (dir === 'ext') matchDir = Math.abs(chg) >= 5.0;
    row.style.display = (text.includes(q) && matchMkt && matchDir) ? '' : 'none';
  }});
}}

document.addEventListener('DOMContentLoaded', aplicarEstrellasWatchlist);
</script>
</body>
</html>
"""
    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(pagina)
    logging.info(f"Dashboard generado en {OUTPUT_HTML}")


if __name__ == "__main__":
    generar_dashboard()
