import datetime
import json
import logging
import re
import sqlite3
import numpy as np
import pandas as pd
import yfinance as yf

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

DB_PATH = "noticias_vistas.db"
TARGET_PCT = 10.0          # Take-Profit objetivo: +10%
STOP_LOSS_PCT = -8.0       # Stop-Loss de protección
VENTANA_DIAS = 35          # Plazo operativo: 35 días corridos (~25 ruedas)
MAX_SENALES_ACTIVAS = 10   # Cupo máximo de señales activas simultáneas en vivo
MAX_TIPO2_POR_CORTE = 2    # Máximo de señales Tipo 2 ultra-robustas por corte/día
MAX_MCAP_TIPO2 = 750e9     # Evita megacaps >750B en Tipo 2
UMBRAL_PANICO_PCT = 75.0   # Bloquea compras si >= 75% del S&P 500 bajó en los últimos 5 días

SECTORES_EXCLUIDOS_TIPO2 = {"Utilities", "Consumer Staples", "Real Estate"}

# 18 ventanas semanales consecutivas (cada 7 días) cubriendo todo Ene–Abr 2025
FECHAS_COHORTES_AUDIT = [
    d.strftime("%Y-%m-%d")
    for d in pd.date_range(start="2025-01-01", end="2025-04-30", freq="7D")
]

CLASES_EMPRESA_MAP = {
    "GOOGL": "ALPHABET",
    "GOOG": "ALPHABET",
    "FOXA": "FOX_CORP",
    "FOX": "FOX_CORP",
    "NWSA": "NEWS_CORP",
    "NWS": "NEWS_CORP",
    "BRK-B": "BERKSHIRE",
    "BRK-A": "BERKSHIRE",
}


def inicializar_tablas_modelo():
    """Crea las tablas de señales, calibración y simulación de cohortes en SQLite."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS senales_90d (
            fecha_senal TEXT NOT NULL,
            fecha_vencimiento TEXT NOT NULL,
            ticker TEXT NOT NULL,
            estrategia TEXT NOT NULL,
            motivo TEXT,
            score_confianza REAL NOT NULL,
            precio_entrada REAL NOT NULL,
            precio_objetivo REAL NOT NULL,
            cierre_actual REAL,
            max_cierre_alcanzado REAL,
            fecha_max_cierre TEXT,
            max_retorno_pct REAL,
            peor_caida_pct REAL,
            dias_transcurridos INTEGER DEFAULT 0,
            estado TEXT DEFAULT 'EN_CURSO',
            PRIMARY KEY (fecha_senal, ticker)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS calibracion_backtest (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ejecutado_en TEXT NOT NULL,
            estrategia TEXT NOT NULL,
            parametros_json TEXT NOT NULL,
            total_senales INTEGER NOT NULL,
            aciertos_10pct INTEGER NOT NULL,
            win_rate_pct REAL NOT NULL,
            mediana_max_ret_pct REAL NOT NULL,
            mediana_drawdown_pct REAL NOT NULL,
            mediana_dias_objetivo INTEGER,
            detalle_ejemplos_json TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS simulacion_cohortes (
            cohorte_fecha TEXT NOT NULL,
            ticker TEXT NOT NULL,
            sector TEXT,
            estrategia TEXT NOT NULL,
            motivo TEXT,
            precio_entrada REAL NOT NULL,
            max_retorno_90d REAL NOT NULL,
            retorno_final_90d REAL NOT NULL,
            peor_caida_90d REAL NOT NULL,
            retorno_sp500_90d REAL NOT NULL,
            dias_al_objetivo INTEGER,
            cumplio INTEGER NOT NULL,
            diagnostico TEXT NOT NULL,
            PRIMARY KEY (cohorte_fecha, ticker)
        )
    """)
    conn.commit()
    conn.close()


def _clave_empresa_unica(ticker: str, nombre_map: dict[str, str]) -> str:
    """Devuelve una clave única por compañía para evitar duplicar clases (ej. GOOG y GOOGL)."""
    if ticker in CLASES_EMPRESA_MAP:
        return CLASES_EMPRESA_MAP[ticker]
    nombre = nombre_map.get(ticker, ticker).lower()
    nombre = re.sub(r"\(class [abc]\)", "", nombre)
    nombre = re.sub(r"\b(inc|corp|corporation|company|co|ltd|plc|holdings|group)\.?\b", "", nombre)
    nombre = re.sub(r"[^a-z0-9]", "", nombre).strip()
    return nombre or ticker


def _calcular_indicadores_tecnicos(df_close: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """Calcula RSI(14), SMA50, SMA200 y retornos de 1, 5, 10 y 30 ruedas."""
    delta = df_close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))

    sma50 = df_close.rolling(50).mean()
    sma200 = df_close.rolling(200).mean()
    ret_1d = (df_close / df_close.shift(1) - 1.0) * 100.0
    ret_5d = (df_close / df_close.shift(5) - 1.0) * 100.0
    ret_10d = (df_close / df_close.shift(10) - 1.0) * 100.0
    ret_30d = (df_close / df_close.shift(30) - 1.0) * 100.0

    return {
        "rsi": rsi,
        "sma50": sma50,
        "sma200": sma200,
        "ret_1d": ret_1d,
        "ret_5d": ret_5d,
        "ret_10d": ret_10d,
        "ret_30d": ret_30d,
    }


def _simular_trade_con_salida(rets_fut: pd.Series, fechas_fut: pd.DatetimeIndex, fecha_entrada: pd.Timestamp) -> dict:
    """Evalúa el trayecto día a día aplicando Take-Profit en +10% y Stop-Loss en -8% en 35 días."""
    max_ret = float(rets_fut.max())
    peor_dd = float(rets_fut.min())
    ret_fin_ventana = float(rets_fut.iloc[-1])

    cumplio_tp = False
    dias_obj = None
    retorno_estrategia = ret_fin_ventana
    toco_sl_antes = False

    for dt, r_val in zip(fechas_fut, rets_fut):
        r_f = float(r_val)
        if r_f <= STOP_LOSS_PCT and not cumplio_tp:
            toco_sl_antes = True
        if r_f >= TARGET_PCT:
            cumplio_tp = True
            dias_obj = int((dt - fecha_entrada).days)
            retorno_estrategia = TARGET_PCT
            break

    if not cumplio_tp and toco_sl_antes:
        retorno_estrategia = STOP_LOSS_PCT

    return {
        "cumplio": cumplio_tp,
        "dias_obj": dias_obj,
        "max_ret": max_ret,
        "peor_dd": peor_dd,
        "ret_fin": ret_fin_ventana,
        "ret_estrategia": round(retorno_estrategia, 2),
        "toco_sl_antes": toco_sl_antes,
    }


def _diagnosticar_resultado(sim: dict, ret_sp: float) -> str:
    """Explica en lenguaje claro el resultado dentro de la ventana de 35 días."""
    if sim["cumplio"]:
        nota_sl = " (aguantó caída previa)" if sim["toco_sl_antes"] else " (limpio)"
        return f"✅ TP +10% en {sim['dias_obj']}d{nota_sl} · Pico {sim['max_ret']:+.1f}%"
    if ret_sp <= -5.0 and sim["max_ret"] < 5.0:
        return f"❌ Arrastre mercado (S&P {ret_sp:.1f}% · Máx {sim['max_ret']:+.1f}%)"
    if sim["max_ret"] >= 6.5:
        return f"⚠️ Se quedó corta en 35d (máx {sim['max_ret']:+.1f}%)"
    if sim["peor_dd"] <= -10.0 and sim["max_ret"] < 3.0:
        return f"❌ Cuchillo cayendo (mín {sim['peor_dd']:.1f}%)"
    return f"❌ Sin impulso en 35d (máx {sim['max_ret']:+.1f}%, cierre 35d: {sim['ret_fin']:+.1f}%)"


def calibrar_y_simular_cohortes(empresas_sp500: list[dict], guardar_en_db: bool = True) -> dict:
    """
    1. Calibra Tipo 1 y Tipo 2 bloqueando días donde >= 75% de las empresas del S&P 500 bajaron en los últimos 5 días.
    2. Simula las 18 ventanas semanales de Ene–Abr 2025 con TP +10% / SL -8% en 35 días.
    """
    tickers_sp500 = [e["ticker"] for e in empresas_sp500]
    sector_map = {e["ticker"]: e["sector"] for e in empresas_sp500}
    nombre_map = {e["ticker"]: e["nombre"] for e in empresas_sp500}

    logging.info("Descargando 3 años de cierres diarios + ^GSPC para calibración y amplitud S&P 500...")
    dl_list = list(set(tickers_sp500 + ["^GSPC"]))
    data = yf.download(dl_list, period="3y", interval="1d", progress=False, threads=True)["Close"]
    data = data.ffill().dropna(axis=1, thresh=450)

    if "^GSPC" not in data.columns:
        logging.warning("No se encontró ^GSPC en la descarga histórica.")
        return {}

    sp_series = data["^GSPC"].dropna()
    df_c_all = data.drop(columns=["^GSPC"], errors="ignore")

    # Amplitud de mercado sobre TODO el universo S&P 500: % de acciones que bajaron en los últimos 5 días
    ret_5d_universo = (df_c_all / df_c_all.shift(5) - 1.0) * 100.0
    pct_bajando_5d = (ret_5d_universo < 0.0).mean(axis=1) * 100.0

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT ticker, datos_json FROM fundamentales_cache")
    tickers_sanos = set()
    mcap_map: dict[str, float] = {}
    for tk, raw in cur.fetchall():
        try:
            f = json.loads(raw)
            roe = f.get("roe")
            margen = f.get("margen")
            if f.get("mcap"):
                mcap_map[tk] = float(f["mcap"])
            if (roe is None or roe > 0.05) and (margen is None or margen > 0.02):
                tickers_sanos.add(tk)
        except Exception:
            continue
    conn.close()

    cols_validas = [c for c in df_c_all.columns if not tickers_sanos or c in tickers_sanos]
    df_c = df_c_all[cols_validas]
    ind = _calcular_indicadores_tecnicos(df_c)

    ruedas_ventana = 25  # ~35 días corridos
    total_filas = len(df_c)
    if total_filas < 250:
        return {}

    indices_eval = list(range(200, total_filas - ruedas_ventana, 5))

    # --- 1. CALIBRACIÓN TIPO 1 (CON FILTRO DE AMPLITUD: BLOQUEA SI >= 75% DEL S&P BAJÓ EN 5D) ---
    params_t1 = {
        "caida_10d_max": -8.0,
        "rsi_max": 35.0,
        "rebote_1d": True,
        "piso_sma200": 0.85,
        "max_pct_sp_bajando_5d": UMBRAL_PANICO_PCT,
    }
    eventos_t1 = []
    for idx in indices_eval:
        if float(pct_bajando_5d.iloc[idx]) >= UMBRAL_PANICO_PCT:
            continue

        cond = (
            (ind["ret_10d"].iloc[idx] <= params_t1["caida_10d_max"])
            & (ind["rsi"].iloc[idx] <= params_t1["rsi_max"])
            & (ind["ret_1d"].iloc[idx] > 0.0)
            & (df_c.iloc[idx] >= ind["sma200"].iloc[idx] * params_t1["piso_sma200"])
        )
        for tk in cond[cond].index.tolist():
            p_ent = float(df_c[tk].iloc[idx])
            futuro = df_c[tk].iloc[idx + 1 : idx + 1 + ruedas_ventana]
            if futuro.empty or p_ent <= 0:
                continue
            rets_fut = (futuro / p_ent - 1.0) * 100.0
            sim = _simular_trade_con_salida(rets_fut, futuro.index, df_c.index[idx])
            eventos_t1.append({
                "max_ret": round(sim["max_ret"], 2),
                "min_ret": round(sim["peor_dd"], 2),
                "cumplio": sim["cumplio"],
                "dias_obj": sim["dias_obj"],
            })

    mejor_t1 = None
    if len(eventos_t1) >= 10:
        df_ev = pd.DataFrame(eventos_t1)
        q05, q95 = df_ev["max_ret"].quantile(0.05), df_ev["max_ret"].quantile(0.95)
        df_so = df_ev[(df_ev["max_ret"] >= q05) & (df_ev["max_ret"] <= q95)]
        dias_v = df_so["dias_obj"].dropna()
        mejor_t1 = {
            "params": params_t1,
            "total": len(df_so),
            "aciertos": int(df_so["cumplio"].sum()),
            "win_rate": round(float(df_so["cumplio"].mean() * 100.0), 1),
            "med_ret": round(float(df_so["max_ret"].median()), 2),
            "med_dd": round(float(df_so["min_ret"].median()), 2),
            "med_dias": int(dias_v.median()) if not dias_v.empty else None,
        }

    # --- 2. CALIBRACIÓN TIPO 2 (FRANCOTIRADOR ULTRA-ROBUSTO) ---
    params_t2 = {
        "ret_30d_min": 9.0,
        "ret_30d_max": 18.0,
        "ret_5d_min": 1.5,
        "rsi_min": 54.0,
        "rsi_max": 59.0,
        "max_mcap_B": 750,
    }
    cols_t2 = [
        c for c in df_c.columns
        if mcap_map.get(c, 0) <= MAX_MCAP_TIPO2 and sector_map.get(c, "") not in SECTORES_EXCLUIDOS_TIPO2
    ]
    eventos_t2 = []
    for idx in indices_eval:
        if float(pct_bajando_5d.iloc[idx]) >= UMBRAL_PANICO_PCT:
            continue

        cond2 = (
            (df_c[cols_t2].iloc[idx] > ind["sma50"][cols_t2].iloc[idx])
            & (ind["sma50"][cols_t2].iloc[idx] > ind["sma200"][cols_t2].iloc[idx])
            & (ind["ret_30d"][cols_t2].iloc[idx] >= params_t2["ret_30d_min"])
            & (ind["ret_30d"][cols_t2].iloc[idx] <= params_t2["ret_30d_max"])
            & (ind["ret_5d"][cols_t2].iloc[idx] >= params_t2["ret_5d_min"])
            & (ind["rsi"][cols_t2].iloc[idx] >= params_t2["rsi_min"])
            & (ind["rsi"][cols_t2].iloc[idx] <= params_t2["rsi_max"])
        )
        for tk in cond2[cond2].index.tolist()[:MAX_TIPO2_POR_CORTE]:
            p_ent = float(df_c[tk].iloc[idx])
            futuro = df_c[tk].iloc[idx + 1 : idx + 1 + ruedas_ventana]
            if futuro.empty or p_ent <= 0:
                continue
            rets_fut = (futuro / p_ent - 1.0) * 100.0
            sim = _simular_trade_con_salida(rets_fut, futuro.index, df_c.index[idx])
            eventos_t2.append({
                "max_ret": round(sim["max_ret"], 2),
                "min_ret": round(sim["peor_dd"], 2),
                "cumplio": sim["cumplio"],
                "dias_obj": sim["dias_obj"],
            })

    mejor_t2 = None
    if len(eventos_t2) >= 10:
        df_ev2 = pd.DataFrame(eventos_t2)
        q05, q95 = df_ev2["max_ret"].quantile(0.05), df_ev2["max_ret"].quantile(0.95)
        df_so2 = df_ev2[(df_ev2["max_ret"] >= q05) & (df_ev2["max_ret"] <= q95)]
        dias_v2 = df_so2["dias_obj"].dropna()
        mejor_t2 = {
            "params": params_t2,
            "total": len(df_so2),
            "aciertos": int(df_so2["cumplio"].sum()),
            "win_rate": round(float(df_so2["cumplio"].mean() * 100.0), 1),
            "med_ret": round(float(df_so2["max_ret"].median()), 2),
            "med_dd": round(float(df_so2["min_ret"].median()), 2),
            "med_dias": int(dias_v2.median()) if not dias_v2.empty else None,
        }

    # --- 3. SIMULACIÓN DE COHORTES (18 SEMANAS ENE–ABR 2025 CON AMPLITUD DE MERCADO) ---
    registros_cohortes = []
    fechas_dt_index = pd.to_datetime(df_c.index)

    for fecha_objetivo_str in FECHAS_COHORTES_AUDIT:
        target_ts = pd.Timestamp(fecha_objetivo_str)
        posibles = fechas_dt_index[fechas_dt_index >= target_ts]
        if posibles.empty:
            continue
        fecha_real_ts = posibles[0]
        idx = int(fechas_dt_index.get_loc(fecha_real_ts))
        if idx < 200 or idx + ruedas_ventana >= total_filas:
            continue

        pct_rojo_sp = float(pct_bajando_5d.iloc[idx])
        if pct_rojo_sp >= UMBRAL_PANICO_PCT:
            logging.info(
                f"Cohorte {fecha_real_ts.strftime('%Y-%m-%d')} BLOQUEADA por amplitud: "
                f"{pct_rojo_sp:.1f}% del S&P 500 bajó en los últimos 5d."
            )
            continue

        fecha_cohorte = fecha_real_ts.strftime("%Y-%m-%d")
        if fecha_cohorte != fecha_objetivo_str:
            fecha_cohorte = f"{fecha_objetivo_str} (rueda {fecha_cohorte[5:]})"

        sp_idx_pos = int(sp_series.index.get_indexer([fecha_real_ts], method="nearest")[0])
        sp_ent = float(sp_series.iloc[sp_idx_pos])
        sp_fin = float(sp_series.iloc[min(len(sp_series) - 1, sp_idx_pos + ruedas_ventana)])
        ret_sp_35d = ((sp_fin - sp_ent) / sp_ent) * 100.0 if sp_ent > 0 else 0.0

        candidatas_t1 = []
        candidatas_t2 = []

        for tk in df_c.columns:
            p_hoy = float(df_c[tk].iloc[idx])
            r1 = float(ind["ret_1d"][tk].iloc[idx])
            r5 = float(ind["ret_5d"][tk].iloc[idx])
            r10 = float(ind["ret_10d"][tk].iloc[idx])
            r30 = float(ind["ret_30d"][tk].iloc[idx])
            rsi_v = float(ind["rsi"][tk].iloc[idx])
            s50 = float(ind["sma50"][tk].iloc[idx])
            s200 = float(ind["sma200"][tk].iloc[idx])

            if any(np.isnan(x) for x in [p_hoy, r1, r5, r10, r30, rsi_v, s50, s200]):
                continue

            sec = sector_map.get(tk, "Otros")

            # TIPO 1: Oportunidad de Sobrerreacción con primer rebote (amplitud S&P < 75% en rojo)
            if r10 <= -8.0 and rsi_v <= 35.0 and r1 > 0.0 and p_hoy >= s200 * 0.85:
                conf = min(98.0, 62.0 + abs(r10) + max(0.0, 35.0 - rsi_v) + r1 * 1.5)
                candidatas_t1.append({
                    "ticker": tk,
                    "empresa_key": _clave_empresa_unica(tk, nombre_map),
                    "sector": sec,
                    "estrategia": "TIPO 1 · Oportunidad",
                    "motivo": f"Caída 10d: {r10:.1f}% · Rebote: +{r1:.1f}% · RSI: {rsi_v:.0f} (S&P rojo 5d: {pct_rojo_sp:.0f}%)",
                    "confianza": round(conf, 1),
                    "precio": p_hoy,
                })
            # TIPO 2: Francotirador Tendencia (máximo 2, sin defensivos, acelerando 5d)
            elif (
                sec not in SECTORES_EXCLUIDOS_TIPO2
                and mcap_map.get(tk, 0) <= MAX_MCAP_TIPO2
                and p_hoy > s50 > s200
                and 9.0 <= r30 <= 18.0
                and r5 >= 1.5
                and 54.0 <= rsi_v <= 59.0
            ):
                conf = min(94.0, 65.0 + r30 * 0.7 + r5 * 0.8 - abs(rsi_v - 56.0) * 1.5)
                candidatas_t2.append({
                    "ticker": tk,
                    "empresa_key": _clave_empresa_unica(tk, nombre_map),
                    "sector": sec,
                    "estrategia": "TIPO 2 · Selectiva",
                    "motivo": f"Suba 30d: +{r30:.1f}% · 5d: +{r5:.1f}% · RSI: {rsi_v:.0f} (S&P rojo 5d: {pct_rojo_sp:.0f}%)",
                    "confianza": round(conf, 1),
                    "precio": p_hoy,
                })

        candidatas_t1.sort(key=lambda x: -x["confianza"])
        candidatas_t2.sort(key=lambda x: -x["confianza"])

        elegidas = []
        empresas_vistas = set()

        for cand in candidatas_t1:
            if cand["empresa_key"] in empresas_vistas:
                continue
            empresas_vistas.add(cand["empresa_key"])
            elegidas.append(cand)

        t2_agregadas = 0
        for cand in candidatas_t2:
            if t2_agregadas >= MAX_TIPO2_POR_CORTE:
                break
            if cand["empresa_key"] in empresas_vistas:
                continue
            empresas_vistas.add(cand["empresa_key"])
            elegidas.append(cand)
            t2_agregadas += 1

        for el in elegidas:
            tk = el["ticker"]
            p_ent = el["precio"]
            futuro = df_c[tk].iloc[idx + 1 : idx + 1 + ruedas_ventana]
            if futuro.empty:
                continue
            rets_fut = (futuro / p_ent - 1.0) * 100.0
            sim = _simular_trade_con_salida(rets_fut, futuro.index, fecha_real_ts)
            diag = _diagnosticar_resultado(sim, ret_sp_35d)

            registros_cohortes.append((
                fecha_cohorte,
                tk,
                el["sector"],
                el["estrategia"],
                el["motivo"],
                round(p_ent, 2),
                round(sim["max_ret"], 2),
                sim["ret_estrategia"],
                round(sim["peor_dd"], 2),
                round(ret_sp_35d, 2),
                sim["dias_obj"],
                1 if sim["cumplio"] else 0,
                diag,
            ))

    if guardar_en_db:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        ahora = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        for nombre_est, res in [("TIPO_1_SOBRERREACCION", mejor_t1), ("TIPO_2_TENDENCIA", mejor_t2)]:
            if not res:
                continue
            cur.execute(
                """
                INSERT INTO calibracion_backtest (
                    ejecutado_en, estrategia, parametros_json, total_senales, aciertos_10pct,
                    win_rate_pct, mediana_max_ret_pct, mediana_drawdown_pct,
                    mediana_dias_objetivo, detalle_ejemplos_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ahora,
                    nombre_est,
                    json.dumps(res["params"]),
                    res["total"],
                    res["aciertos"],
                    res["win_rate"],
                    res["med_ret"],
                    res["med_dd"],
                    res["med_dias"],
                    "[]",
                ),
            )

        if registros_cohortes:
            cur.execute("DELETE FROM simulacion_cohortes")
            cur.executemany(
                """
                INSERT INTO simulacion_cohortes (
                    cohorte_fecha, ticker, sector, estrategia, motivo, precio_entrada,
                    max_retorno_90d, retorno_final_90d, peor_caida_90d, retorno_sp500_90d,
                    dias_al_objetivo, cumplio, diagnostico
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                registros_cohortes,
            )

            df_res = pd.DataFrame(
                registros_cohortes,
                columns=[
                    "cohorte", "ticker", "sector", "estrategia", "motivo", "entrada",
                    "max_ret", "ret_regla", "peor_dd", "sp_35d", "dias_obj", "cumplio", "diag"
                ],
            )
            for est, grp in df_res.groupby("estrategia"):
                wr = grp["cumplio"].mean() * 100.0
                ret_med = grp["ret_regla"].mean()
                dias_med = grp["dias_obj"].dropna().median()
                logging.info(
                    f"RESUMEN 18 VENTANAS | {est}: {int(grp['cumplio'].sum())}/{len(grp)} "
                    f"({wr:.1f}% acierto) · Retorno medio: {ret_med:+.2f}% · Mediana días TP: {dias_med}"
                )

        conn.commit()
        conn.close()
        logging.info(f"Simulación 35d con amplitud S&P 500 (v7): {len(registros_cohortes)} señales auditadas.")

    return {"tipo_1": mejor_t1, "tipo_2": mejor_t2}


def escanear_y_actualizar_senales_90d(
    empresas_sp500: list[dict],
    fecha_rueda: str,
    cierres_hoy: dict[str, float],
):
    """
    1. Audita señales EN_CURSO en ventana de 35 días corridos (TP +10% o vencimiento por tiempo).
    2. Publica nuevas oportunidades solo si < 75% de las empresas del S&P 500 bajaron en los últimos 5 días.
    """
    if not fecha_rueda or not cierres_hoy:
        return

    tickers_sp500 = [e["ticker"] for e in empresas_sp500]
    sector_map = {e["ticker"]: e["sector"] for e in empresas_sp500}
    nombre_map = {e["ticker"]: e["nombre"] for e in empresas_sp500}

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute("""
        SELECT fecha_senal, fecha_vencimiento, ticker, precio_entrada,
               precio_objetivo, max_cierre_alcanzado, fecha_max_cierre, peor_caida_pct
        FROM senales_90d
        WHERE estado = 'EN_CURSO'
    """)
    en_curso = cur.fetchall()
    d_hoy = datetime.date.fromisoformat(fecha_rueda)

    for f_sen, f_venc, tk, p_ent, p_obj, max_c_prev, f_max_prev, peor_dd_prev in en_curso:
        p_act = cierres_hoy.get(tk)
        if not p_act:
            continue

        d_sen = datetime.date.fromisoformat(f_sen)
        d_venc = datetime.date.fromisoformat(f_venc)
        dias = (d_hoy - d_sen).days

        max_c = max(max_c_prev or p_ent, p_act)
        f_max = fecha_rueda if p_act >= (max_c_prev or p_ent) else (f_max_prev or fecha_rueda)
        max_ret = ((max_c - p_ent) / p_ent) * 100.0
        ret_hoy = ((p_act - p_ent) / p_ent) * 100.0
        peor_dd = min(peor_dd_prev if peor_dd_prev is not None else 0.0, ret_hoy)

        if p_act >= p_obj or max_c >= p_obj:
            nuevo_estado = "OBJETIVO_CUMPLIDO"
        elif d_hoy > d_venc or dias >= VENTANA_DIAS:
            nuevo_estado = "VENCIDA_SIN_OBJETIVO"
        else:
            nuevo_estado = "EN_CURSO"

        cur.execute(
            """
            UPDATE senales_90d
            SET cierre_actual = ?, max_cierre_alcanzado = ?, fecha_max_cierre = ?,
                max_retorno_pct = ?, peor_caida_pct = ?, dias_transcurridos = ?, estado = ?
            WHERE fecha_senal = ? AND ticker = ?
            """,
            (
                round(p_act, 2),
                round(max_c, 2),
                f_max,
                round(max_ret, 2),
                round(peor_dd, 2),
                dias,
                nuevo_estado,
                f_sen,
                tk,
            ),
        )

    cur.execute("SELECT COUNT(*) FROM senales_90d WHERE estado = 'EN_CURSO'")
    activas_actuales = cur.fetchone()[0]
    cupos_libres = max(0, MAX_SENALES_ACTIVAS - activas_actuales)

    if cupos_libres > 0:
        data_rec = yf.download(tickers_sp500, period="1y", interval="1d", progress=False, threads=True)["Close"]
        data_rec = data_rec.ffill().dropna(axis=1, thresh=180)

        ret_5d_uni = (data_rec / data_rec.shift(5) - 1.0) * 100.0
        pct_rojo_hoy = float((ret_5d_uni.iloc[-1] < 0.0).mean() * 100.0)

        if pct_rojo_hoy >= UMBRAL_PANICO_PCT:
            logging.info(
                f"Radar en pausa hoy ({fecha_rueda}): {pct_rojo_hoy:.1f}% del S&P 500 bajó en los últimos 5d "
                f"(umbral {UMBRAL_PANICO_PCT:.0f}%)."
            )
            conn.commit()
            conn.close()
            return

        ind = _calcular_indicadores_tecnicos(data_rec)

        cur.execute("SELECT ticker, datos_json FROM fundamentales_cache")
        fund_map = {}
        for tk, raw in cur.fetchall():
            try:
                fund_map[tk] = json.loads(raw)
            except Exception:
                continue

        cur.execute("SELECT ticker FROM senales_90d WHERE estado = 'EN_CURSO'")
        ya_activas = {r[0] for r in cur.fetchall()}
        empresas_activas = {_clave_empresa_unica(tk, nombre_map) for tk in ya_activas}

        candidatas_t1 = []
        candidatas_t2 = []

        for tk in data_rec.columns:
            if tk in ya_activas:
                continue
            emp_key = _clave_empresa_unica(tk, nombre_map)
            if emp_key in empresas_activas:
                continue

            p_hoy = float(data_rec[tk].iloc[-1])
            r1_hoy = float(ind["ret_1d"][tk].iloc[-1])
            r5_hoy = float(ind["ret_5d"][tk].iloc[-1])
            rsi_hoy = float(ind["rsi"][tk].iloc[-1])
            r10_hoy = float(ind["ret_10d"][tk].iloc[-1])
            r30_hoy = float(ind["ret_30d"][tk].iloc[-1])
            sma50_hoy = float(ind["sma50"][tk].iloc[-1])
            sma200_hoy = float(ind["sma200"][tk].iloc[-1])

            if any(np.isnan(x) for x in [p_hoy, r1_hoy, r5_hoy, rsi_hoy, r10_hoy, sma50_hoy, sma200_hoy]):
                continue

            f = fund_map.get(tk, {})
            roe = f.get("roe")
            margen = f.get("margen")
            target = f.get("target")
            mcap = float(f.get("mcap") or 0)
            sec = sector_map.get(tk, "Otros")
            upside = ((target - p_hoy) / p_hoy * 100.0) if (target and p_hoy > 0) else 0.0

            if (roe is not None and roe < 0.05) or (margen is not None and margen < 0.0):
                continue

            # TIPO 1: Oportunidad de Sobrerreacción con primer día de rebote
            if r10_hoy <= -8.0 and rsi_hoy <= 35.0 and r1_hoy > 0.0 and p_hoy >= sma200_hoy * 0.85:
                confianza = min(98.0, 62.0 + abs(r10_hoy) + max(0.0, 35.0 - rsi_hoy) + r1_hoy * 1.5 + min(15.0, upside * 0.4))
                candidatas_t1.append({
                    "ticker": tk,
                    "empresa_key": emp_key,
                    "sector": sec,
                    "estrategia": "TIPO 1 · Oportunidad",
                    "motivo": f"Caída 10d: {r10_hoy:.1f}% · Rebote: +{r1_hoy:.1f}% · RSI: {rsi_hoy:.0f}",
                    "confianza": round(confianza, 1),
                    "precio": p_hoy,
                })
            # TIPO 2: Francotirador Tendencia (máximo 2, sin defensivos, acelerando 5d)
            elif (
                sec not in SECTORES_EXCLUIDOS_TIPO2
                and mcap <= MAX_MCAP_TIPO2
                and p_hoy > sma50_hoy > sma200_hoy
                and 9.0 <= r30_hoy <= 18.0
                and r5_hoy >= 1.5
                and 54.0 <= rsi_hoy <= 59.0
            ):
                confianza = min(94.0, 65.0 + r30_hoy * 0.7 + r5_hoy * 0.8 - abs(rsi_hoy - 56.0) * 1.5 + min(10.0, upside * 0.3))
                candidatas_t2.append({
                    "ticker": tk,
                    "empresa_key": emp_key,
                    "sector": sec,
                    "estrategia": "TIPO 2 · Selectiva",
                    "motivo": f"Suba 30d: +{r30_hoy:.1f}% · 5d: +{r5_hoy:.1f}% · RSI: {rsi_hoy:.0f}",
                    "confianza": round(confianza, 1),
                    "precio": p_hoy,
                })

        candidatas_t1.sort(key=lambda x: -x["confianza"])
        candidatas_t2.sort(key=lambda x: -x["confianza"])

        elegidas = []
        for cand in candidatas_t1:
            if len(elegidas) >= cupos_libres:
                break
            if cand["empresa_key"] in empresas_activas:
                continue
            empresas_activas.add(cand["empresa_key"])
            elegidas.append(cand)

        t2_agregadas = 0
        for cand in candidatas_t2:
            if len(elegidas) >= cupos_libres or t2_agregadas >= MAX_TIPO2_POR_CORTE:
                break
            if cand["empresa_key"] in empresas_activas:
                continue
            empresas_activas.add(cand["empresa_key"])
            elegidas.append(cand)
            t2_agregadas += 1

        f_venc_str = (d_hoy + datetime.timedelta(days=VENTANA_DIAS)).strftime("%Y-%m-%d")
        nuevos_reg = []
        for c in elegidas:
            p_ent = c["precio"]
            p_obj = p_ent * (1.0 + TARGET_PCT / 100.0)
            nuevos_reg.append((
                fecha_rueda,
                f_venc_str,
                c["ticker"],
                c["estrategia"],
                c["motivo"],
                c["confianza"],
                round(p_ent, 2),
                round(p_obj, 2),
                round(p_ent, 2),
                round(p_ent, 2),
                fecha_rueda,
                0.0,
                0.0,
                0,
                "EN_CURSO",
            ))

        if nuevos_reg:
            cur.executemany(
                """
                INSERT OR IGNORE INTO senales_90d (
                    fecha_senal, fecha_vencimiento, ticker, estrategia, motivo, score_confianza,
                    precio_entrada, precio_objetivo, cierre_actual, max_cierre_alcanzado,
                    fecha_max_cierre, max_retorno_pct, peor_caida_pct, dias_transcurridos, estado
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                nuevos_reg,
            )
            logging.info(f"Modelo +10% (35d): Agregadas {len(nuevos_reg)} oportunidades (S&P rojo 5d: {pct_rojo_hoy:.0f}%).")

    conn.commit()
    conn.close()
