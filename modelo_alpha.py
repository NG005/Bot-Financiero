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
TARGET_PCT = 10.0          # Take-Profit objetivo: +10% dentro de los 90 días
STOP_LOSS_PCT = -8.0       # Stop-Loss de protección para la simulación de estrategia
VENTANA_DIAS = 90          # Plazo máximo en días corridos (~63 ruedas)
MAX_SENALES_SEMANA = 8     # Señales activas en vivo

FECHAS_COHORTES_ENERO = ["2025-01-01", "2025-01-08", "2025-01-15", "2025-01-23"]
TOP_N_COHORTE = 20

# Mapa explícito de clases múltiples de la misma compañía en S&P 500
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
    """Crea las tablas de señales 90d, calibración y simulación de cohortes en SQLite."""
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
    """Calcula RSI(14), SMA50, SMA200 y retornos de 1, 10 y 30 ruedas."""
    delta = df_close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))

    sma50 = df_close.rolling(50).mean()
    sma200 = df_close.rolling(200).mean()
    ret_1d = (df_close / df_close.shift(1) - 1.0) * 100.0
    ret_10d = (df_close / df_close.shift(10) - 1.0) * 100.0
    ret_30d = (df_close / df_close.shift(30) - 1.0) * 100.0

    return {
        "rsi": rsi,
        "sma50": sma50,
        "sma200": sma200,
        "ret_1d": ret_1d,
        "ret_10d": ret_10d,
        "ret_30d": ret_30d,
    }


def _evaluar_regimen_mercado(sp_close: pd.Series, sp_sma200: pd.Series, sp_rsi: pd.Series, idx_pos: int) -> dict:
    """
    Mide si el S&P 500 está sobreextendido ('CARO / SOBRECOMPRADO'), 'NEUTRAL' o 'CORREGIDO / BARATO'.
    Ajusta dinámicamente el techo de RSI permitido para Tipo 2 y la sensibilidad de Tipo 1.
    """
    p_sp = float(sp_close.iloc[idx_pos])
    s200_sp = float(sp_sma200.iloc[idx_pos]) if not np.isnan(sp_sma200.iloc[idx_pos]) else p_sp
    rsi_sp = float(sp_rsi.iloc[idx_pos]) if not np.isnan(sp_rsi.iloc[idx_pos]) else 55.0
    dist_sma200 = ((p_sp - s200_sp) / s200_sp) * 100.0 if s200_sp > 0 else 0.0

    if rsi_sp >= 62.0 or dist_sma200 >= 7.5:
        return {
            "regimen": "SOBREEXTENDIDO",
            "etiqueta": f"S&P Extendido (+{dist_sma200:.1f}% vs SMA200 · RSI {rsi_sp:.0f})",
            "t2_rsi_max": 59.0,      # Muy estricto: evita comprar techos de corto plazo
            "t2_ret30_max": 16.0,    # No persigue subas ya agotadas
            "t1_caida_min": -7.5,    # Abre más espacio a Tipo 1
            "t1_rsi_max": 38.0,
        }
    if p_sp < s200_sp or rsi_sp <= 45.0:
        return {
            "regimen": "CORREGIDO",
            "etiqueta": f"S&P Corregido ({dist_sma200:+.1f}% vs SMA200 · RSI {rsi_sp:.0f})",
            "t2_rsi_max": 63.0,
            "t2_ret30_max": 22.0,
            "t1_caida_min": -7.5,    # Mercado barato: prioriza rebotes Tipo 1
            "t1_rsi_max": 39.0,
        }
    return {
        "regimen": "NEUTRAL",
        "etiqueta": f"S&P Neutral ({dist_sma200:+.1f}% vs SMA200 · RSI {rsi_sp:.0f})",
        "t2_rsi_max": 61.5,
        "t2_ret30_max": 19.0,
        "t1_caida_min": -8.0,
        "t1_rsi_max": 37.0,
    }


def _simular_trade_con_salida(rets_fut: pd.Series, fechas_fut: pd.DatetimeIndex, fecha_entrada: pd.Timestamp) -> dict:
    """
    Evalúa el trayecto día a día aplicando Take-Profit en +10% y registrando si tocó +10%
    antes de caer a Stop-Loss (-8%), además del retorno final si se dejaba correr hasta el día 90.
    """
    max_ret = float(rets_fut.max())
    peor_dd = float(rets_fut.min())
    ret_dia_90 = float(rets_fut.iloc[-1])

    cumplio_tp = False
    dias_obj = None
    retorno_estrategia = ret_dia_90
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
        "ret_dia_90": ret_dia_90,
        "ret_estrategia": round(retorno_estrategia, 2),
        "toco_sl_antes": toco_sl_antes,
    }


def _diagnosticar_resultado(sim: dict, ret_sp: float) -> str:
    """Explica en lenguaje claro el resultado con regla de Take-Profit +10% / Stop-Loss -8%."""
    if sim["cumplio"]:
        nota_sl = " (aguantó caída previa)" if sim["toco_sl_antes"] else " (limpio)"
        return f"✅ TP +10% en {sim['dias_obj']}d{nota_sl} · Pico {sim['max_ret']:+.1f}%"
    if ret_sp <= -6.0 and sim["max_ret"] < 5.0:
        return f"❌ Arrastre mercado (S&P {ret_sp:.1f}% · Máx {sim['max_ret']:+.1f}%)"
    if sim["max_ret"] >= 6.5:
        return f"⚠️ Se quedó corta (máx {sim['max_ret']:+.1f}%, no llegó a +10%)"
    if sim["peor_dd"] <= -12.0 and sim["max_ret"] < 3.0:
        return f"❌ Cuchillo cayendo (mín {sim['peor_dd']:.1f}%)"
    return f"❌ Sin impulso (máx {sim['max_ret']:+.1f}%, día 90: {sim['ret_dia_90']:+.1f}%)"


def calibrar_y_simular_cohortes(empresas_sp500: list[dict], guardar_en_db: bool = True) -> dict:
    """
    1. Calibra Tipo 1 (Sobrerreacción) y Tipo 2 (Tendencia con filtro de régimen S&P 500).
    2. Simula las Top 20 empresas únicas en el 1, 8, 15 y 23 de enero de 2025 y audita 3 meses después.
    """
    tickers_sp500 = [e["ticker"] for e in empresas_sp500]
    sector_map = {e["ticker"]: e["sector"] for e in empresas_sp500}
    nombre_map = {e["ticker"]: e["nombre"] for e in empresas_sp500}

    logging.info("Descargando 3 años de cierres diarios + ^GSPC para calibración y simulación...")
    dl_list = list(set(tickers_sp500 + ["^GSPC"]))
    data = yf.download(dl_list, period="3y", interval="1d", progress=False, threads=True)["Close"]
    data = data.ffill().dropna(axis=1, thresh=450)

    if "^GSPC" not in data.columns:
        logging.warning("No se encontró ^GSPC en la descarga histórica.")
        return {}

    sp_series = data["^GSPC"].dropna()
    sp_ind = _calcular_indicadores_tecnicos(sp_series.to_frame("SP"))
    sp_sma200 = sp_ind["sma200"]["SP"]
    sp_rsi = sp_ind["rsi"]["SP"]

    df_c = data.drop(columns=["^GSPC"], errors="ignore")

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT ticker, datos_json FROM fundamentales_cache")
    tickers_sanos = set()
    for tk, raw in cur.fetchall():
        try:
            f = json.loads(raw)
            roe = f.get("roe")
            margen = f.get("margen")
            if (roe is None or roe > 0.05) and (margen is None or margen > 0.02):
                tickers_sanos.add(tk)
        except Exception:
            continue
    conn.close()

    cols_validas = [c for c in df_c.columns if not tickers_sanos or c in tickers_sanos]
    df_c = df_c[cols_validas]
    ind = _calcular_indicadores_tecnicos(df_c)

    ruedas_ventana = 63  # ~3 meses (90 días corridos)
    total_filas = len(df_c)
    if total_filas < 280:
        return {}

    indices_eval = list(range(200, total_filas - ruedas_ventana, 5))

    # --- 1. CALIBRACIÓN TIPO 1 (SOBRERREACCIÓN CON FRENO DE CAÍDA) ---
    grilla_t1 = [
        {"caida_10d_max": -8.0, "rsi_max": 37.0, "freno_caida": True},
        {"caida_10d_max": -9.5, "rsi_max": 35.0, "freno_caida": True},
        {"caida_10d_max": -11.0, "rsi_max": 33.0, "freno_caida": True},
    ]

    mejor_t1 = None
    for params in grilla_t1:
        eventos = []
        for idx in indices_eval:
            cond = (
                (ind["ret_10d"].iloc[idx] <= params["caida_10d_max"])
                & (ind["rsi"].iloc[idx] <= params["rsi_max"])
                & (ind["ret_1d"].iloc[idx] > 0.0)
                & (df_c.iloc[idx] > ind["sma200"].iloc[idx] * 0.88)
            )
            for tk in cond[cond].index.tolist()[:8]:
                p_ent = float(df_c[tk].iloc[idx])
                futuro = df_c[tk].iloc[idx + 1 : idx + 1 + ruedas_ventana]
                if futuro.empty or p_ent <= 0:
                    continue
                rets_fut = (futuro / p_ent - 1.0) * 100.0
                max_ret = float(rets_fut.max())
                min_ret = float(rets_fut.min())
                cumplio = max_ret >= TARGET_PCT
                dias_obj = int((rets_fut[rets_fut >= TARGET_PCT].index[0] - df_c.index[idx]).days) if cumplio else None
                eventos.append({
                    "max_ret": round(max_ret, 2),
                    "min_ret": round(min_ret, 2),
                    "cumplio": cumplio,
                    "dias_obj": dias_obj,
                })

        if len(eventos) < 10:
            continue

        df_ev = pd.DataFrame(eventos)
        q05, q95 = df_ev["max_ret"].quantile(0.05), df_ev["max_ret"].quantile(0.95)
        df_so = df_ev[(df_ev["max_ret"] >= q05) & (df_ev["max_ret"] <= q95)]
        dias_v = df_so["dias_obj"].dropna()

        resumen = {
            "params": params,
            "total": len(df_so),
            "aciertos": int(df_so["cumplio"].sum()),
            "win_rate": round(float(df_so["cumplio"].mean() * 100.0), 1),
            "med_ret": round(float(df_so["max_ret"].median()), 2),
            "med_dd": round(float(df_so["min_ret"].median()), 2),
            "med_dias": int(dias_v.median()) if not dias_v.empty else None,
        }
        if not mejor_t1 or resumen["win_rate"] > mejor_t1["win_rate"]:
            mejor_t1 = resumen

    # --- 2. CALIBRACIÓN TIPO 2 (TENDENCIA CON DETECTOR DE SOBREEXTENSIÓN DEL S&P 500) ---
    params_t2 = {"ret_30d_min": 7.5, "ret_30d_max": 19.0, "rsi_min": 53.0, "rsi_max": 61.5, "filtro_sp500": True}
    eventos_t2 = []
    for idx in indices_eval:
        fecha_ts = df_c.index[idx]
        sp_pos = int(sp_series.index.get_indexer([fecha_ts], method="nearest")[0])
        reg = _evaluar_regimen_mercado(sp_series, sp_sma200, sp_rsi, sp_pos)

        cond2 = (
            (df_c.iloc[idx] > ind["sma50"].iloc[idx])
            & (ind["sma50"].iloc[idx] > ind["sma200"].iloc[idx])
            & (ind["ret_30d"].iloc[idx] >= params_t2["ret_30d_min"])
            & (ind["ret_30d"].iloc[idx] <= reg["t2_ret30_max"])
            & (ind["rsi"].iloc[idx] >= params_t2["rsi_min"])
            & (ind["rsi"].iloc[idx] <= reg["t2_rsi_max"])
        )
        for tk in cond2[cond2].index.tolist()[:8]:
            p_ent = float(df_c[tk].iloc[idx])
            futuro = df_c[tk].iloc[idx + 1 : idx + 1 + ruedas_ventana]
            if futuro.empty or p_ent <= 0:
                continue
            rets_fut = (futuro / p_ent - 1.0) * 100.0
            max_ret = float(rets_fut.max())
            min_ret = float(rets_fut.min())
            cumplio = max_ret >= TARGET_PCT
            dias_obj = int((rets_fut[rets_fut >= TARGET_PCT].index[0] - fecha_ts).days) if cumplio else None
            eventos_t2.append({
                "max_ret": round(max_ret, 2),
                "min_ret": round(min_ret, 2),
                "cumplio": cumplio,
                "dias_obj": dias_obj,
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

    # --- 3. SIMULACIÓN TOP 20 EMPRESAS ÚNICAS EN 1, 8, 15 Y 23 DE ENERO ---
    registros_cohortes = []
    fechas_dt_index = pd.to_datetime(df_c.index)

    for fecha_objetivo_str in FECHAS_COHORTES_ENERO:
        target_ts = pd.Timestamp(fecha_objetivo_str)
        posibles = fechas_dt_index[fechas_dt_index >= target_ts]
        if posibles.empty:
            continue
        fecha_real_ts = posibles[0]
        idx = int(fechas_dt_index.get_loc(fecha_real_ts))
        if idx < 200 or idx + ruedas_ventana >= total_filas:
            continue

        fecha_cohorte = fecha_real_ts.strftime("%Y-%m-%d")
        if fecha_cohorte != fecha_objetivo_str:
            fecha_cohorte = f"{fecha_objetivo_str} (rueda {fecha_cohorte[5:]})"

        sp_idx_pos = int(sp_series.index.get_indexer([fecha_real_ts], method="nearest")[0])
        sp_ent = float(sp_series.iloc[sp_idx_pos])
        sp_fin = float(sp_series.iloc[min(len(sp_series) - 1, sp_idx_pos + ruedas_ventana)])
        ret_sp_90d = ((sp_fin - sp_ent) / sp_ent) * 100.0 if sp_ent > 0 else 0.0

        # Evaluar si el S&P 500 estaba sobreextendido o corregido en esa fecha exacta
        reg = _evaluar_regimen_mercado(sp_series, sp_sma200, sp_rsi, sp_idx_pos)

        candidatas_corte = []
        for tk in df_c.columns:
            p_hoy = float(df_c[tk].iloc[idx])
            r1 = float(ind["ret_1d"][tk].iloc[idx])
            r10 = float(ind["ret_10d"][tk].iloc[idx])
            r30 = float(ind["ret_30d"][tk].iloc[idx])
            rsi_v = float(ind["rsi"][tk].iloc[idx])
            s50 = float(ind["sma50"][tk].iloc[idx])
            s200 = float(ind["sma200"][tk].iloc[idx])

            if any(np.isnan(x) for x in [p_hoy, r1, r10, r30, rsi_v, s50, s200]):
                continue

            # TIPO 1 (Prioritaria): Sobrerreacción con freno de caída (sensibilidad adaptada al régimen)
            if r10 <= reg["t1_caida_min"] and rsi_v <= reg["t1_rsi_max"] and r1 > 0.0 and p_hoy >= s200 * 0.86:
                conf = min(99.0, 65.0 + abs(r10) + max(0.0, reg["t1_rsi_max"] - rsi_v) + r1 * 1.5)
                candidatas_corte.append({
                    "ticker": tk,
                    "empresa_key": _clave_empresa_unica(tk, nombre_map),
                    "sector": sector_map.get(tk, "Otros"),
                    "estrategia": "TIPO 1 · Sobrerreacción",
                    "prioridad": 1,
                    "motivo": f"Caída 10d: {r10:.1f}% · Rebote: +{r1:.1f}% · RSI: {rsi_v:.0f}",
                    "confianza": round(conf, 1),
                    "precio": p_hoy,
                })
            # TIPO 2 (Secundaria): Tendencia con techo de RSI dinámico según valuación del S&P 500
            elif p_hoy > s50 > s200 and 7.5 <= r30 <= reg["t2_ret30_max"] and 53.0 <= rsi_v <= reg["t2_rsi_max"]:
                # Premia las que están más cerca de RSI 54-56 y penaliza las cercanas a 60+
                penalizacion_rsi = max(0.0, (rsi_v - 55.0) * 1.8)
                conf = min(94.0, 62.0 + r30 * 0.8 - penalizacion_rsi)
                candidatas_corte.append({
                    "ticker": tk,
                    "empresa_key": _clave_empresa_unica(tk, nombre_map),
                    "sector": sector_map.get(tk, "Otros"),
                    "estrategia": "TIPO 2 · Tendencia",
                    "prioridad": 2,
                    "motivo": f"Suba 30d: +{r30:.1f}% · RSI: {rsi_v:.0f} (tope {reg['t2_rsi_max']:.0f}) · {reg['regimen']}",
                    "confianza": round(conf, 1),
                    "precio": p_hoy,
                })

        # Ordenar y deduplicar clases múltiples (ej. GOOG/GOOGL o FOX/FOXA) antes de cortar en Top 20
        candidatas_corte.sort(key=lambda x: (x["prioridad"], -x["confianza"]))
        elegidas_20 = []
        empresas_vistas = set()
        for cand in candidatas_corte:
            if cand["empresa_key"] in empresas_vistas:
                continue
            empresas_vistas.add(cand["empresa_key"])
            elegidas_20.append(cand)
            if len(elegidas_20) >= TOP_N_COHORTE:
                break

        for el in elegidas_20:
            tk = el["ticker"]
            p_ent = el["precio"]
            futuro = df_c[tk].iloc[idx + 1 : idx + 1 + ruedas_ventana]
            if futuro.empty:
                continue
            rets_fut = (futuro / p_ent - 1.0) * 100.0
            sim = _simular_trade_con_salida(rets_fut, futuro.index, fecha_real_ts)
            diag = _diagnosticar_resultado(sim, ret_sp_90d)

            registros_cohortes.append((
                fecha_cohorte,
                tk,
                el["sector"],
                el["estrategia"],
                el["motivo"],
                round(p_ent, 2),
                round(sim["max_ret"], 2),
                sim["ret_estrategia"],  # Retorno ejecutando TP +10% / SL -8% (en vez de dejar caer al día 90)
                round(sim["peor_dd"], 2),
                round(ret_sp_90d, 2),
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
        conn.commit()
        conn.close()
        logging.info(f"Simulación Enero (v2): {len(registros_cohortes)} señales únicas auditadas.")

    return {"tipo_1": mejor_t1, "tipo_2": mejor_t2}


def escanear_y_actualizar_senales_90d(
    empresas_sp500: list[dict],
    fecha_rueda: str,
    cierres_hoy: dict[str, float],
):
    """
    1. Audita las señales EN_CURSO en SQLite verificando si ya tocaron +10% antes de los 90 días.
    2. Detecta nuevas oportunidades únicas por empresa aplicando el sensor de régimen del S&P 500.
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
        elif d_hoy > d_venc:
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
    cupos_libres = max(0, MAX_SENALES_SEMANA - activas_actuales)

    if cupos_libres > 0:
        dl_rec = list(set(tickers_sp500 + ["^GSPC"]))
        data_rec = yf.download(dl_rec, period="1y", interval="1d", progress=False, threads=True)["Close"]
        data_rec = data_rec.ffill().dropna(axis=1, thresh=180)

        reg = {"regimen": "NEUTRAL", "t2_rsi_max": 61.5, "t2_ret30_max": 19.0, "t1_caida_min": -8.0, "t1_rsi_max": 37.0}
        if "^GSPC" in data_rec.columns:
            sp_rec = data_rec["^GSPC"].dropna()
            sp_ind_rec = _calcular_indicadores_tecnicos(sp_rec.to_frame("SP"))
            reg = _evaluar_regimen_mercado(sp_rec, sp_ind_rec["sma200"]["SP"], sp_ind_rec["rsi"]["SP"], len(sp_rec) - 1)
            data_rec = data_rec.drop(columns=["^GSPC"], errors="ignore")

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

        candidatas = []
        for tk in data_rec.columns:
            if tk in ya_activas:
                continue
            emp_key = _clave_empresa_unica(tk, nombre_map)
            if emp_key in empresas_activas:
                continue

            p_hoy = float(data_rec[tk].iloc[-1])
            r1_hoy = float(ind["ret_1d"][tk].iloc[-1])
            rsi_hoy = float(ind["rsi"][tk].iloc[-1])
            r10_hoy = float(ind["ret_10d"][tk].iloc[-1])
            r30_hoy = float(ind["ret_30d"][tk].iloc[-1])
            sma50_hoy = float(ind["sma50"][tk].iloc[-1])
            sma200_hoy = float(ind["sma200"][tk].iloc[-1])

            if any(np.isnan(x) for x in [p_hoy, r1_hoy, rsi_hoy, r10_hoy, sma50_hoy, sma200_hoy]):
                continue

            f = fund_map.get(tk, {})
            roe = f.get("roe")
            margen = f.get("margen")
            target = f.get("target")
            upside = ((target - p_hoy) / p_hoy * 100.0) if (target and p_hoy > 0) else 0.0

            if (roe is not None and roe < 0.05) or (margen is not None and margen < 0.0):
                continue

            # TIPO 1 (Prioritaria): Caída fuerte en 10d + RSI bajo + Primer día de rebote
            if r10_hoy <= reg["t1_caida_min"] and rsi_hoy <= reg["t1_rsi_max"] and r1_hoy > 0.0 and p_hoy >= sma200_hoy * 0.86:
                confianza = min(98.0, 65.0 + abs(r10_hoy) + max(0.0, reg["t1_rsi_max"] - rsi_hoy) + min(15.0, upside * 0.4))
                candidatas.append({
                    "ticker": tk,
                    "empresa_key": emp_key,
                    "sector": sector_map.get(tk, "Otros"),
                    "estrategia": "TIPO 1 · Sobrerreacción",
                    "prioridad": 1,
                    "motivo": f"Caída 10d: {r10_hoy:.1f}% · Rebote: +{r1_hoy:.1f}% · RSI: {rsi_hoy:.0f}",
                    "confianza": round(confianza, 1),
                    "precio": p_hoy,
                })
            # TIPO 2 (Secundaria): Tendencia filtrada por régimen de valuación/temperatura del S&P 500
            elif p_hoy > sma50_hoy > sma200_hoy and 7.5 <= r30_hoy <= reg["t2_ret30_max"] and 53.0 <= rsi_hoy <= reg["t2_rsi_max"]:
                penalizacion_rsi = max(0.0, (rsi_hoy - 55.0) * 1.8)
                confianza = min(94.0, 60.0 + r30_hoy * 0.8 - penalizacion_rsi + min(12.0, upside * 0.35))
                candidatas.append({
                    "ticker": tk,
                    "empresa_key": emp_key,
                    "sector": sector_map.get(tk, "Otros"),
                    "estrategia": "TIPO 2 · Tendencia",
                    "prioridad": 2,
                    "motivo": f"Suba 30d: +{r30_hoy:.1f}% · RSI: {rsi_hoy:.0f} (tope {reg['t2_rsi_max']:.0f}) · {reg['regimen']}",
                    "confianza": round(confianza, 1),
                    "precio": p_hoy,
                })

        candidatas.sort(key=lambda x: (x["prioridad"], -x["confianza"]))
        elegidas = []
        for cand in candidatas:
            if cand["empresa_key"] in empresas_activas:
                continue
            empresas_activas.add(cand["empresa_key"])
            elegidas.append(cand)
            if len(elegidas) >= cupos_libres:
                break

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
            logging.info(f"Modelo +10% (90d): Agregadas {len(nuevos_reg)} señales únicas.")

    conn.commit()
    conn.close()
