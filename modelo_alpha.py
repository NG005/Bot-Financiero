import datetime
import json
import logging
import sqlite3
import numpy as np
import pandas as pd
import yfinance as yf

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

DB_PATH = "noticias_vistas.db"
TARGET_PCT = 10.0          # Benchmark de éxito: +10% de cierre dentro de los 90 días
VENTANA_DIAS = 90          # Plazo máximo en días corridos (~63 ruedas)
MAX_SENALES_SEMANA = 8     # Señales activas en vivo

# Fechas exactas solicitadas para simular (1, 8, 15 y 23 de enero de 2025)
FECHAS_COHORTES_ENERO = ["2025-01-01", "2025-01-08", "2025-01-15", "2025-01-23"]
TOP_N_COHORTE = 20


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


def _diagnosticar_resultado(cumplio: bool, max_ret: float, ret_final: float, peor_dd: float, ret_sp: float, dias_obj: int | None) -> str:
    """Explica por qué cumplió o falló la señal en la ventana de 3 meses."""
    if cumplio:
        return f"✅ Cumplido en {dias_obj}d (pico {max_ret:+.1f}%)"
    if ret_sp <= -6.0 and max_ret < 5.0:
        return f"❌ Arrastre de mercado (S&P 500 {ret_sp:.1f}%)"
    if max_ret >= 6.5:
        return f"⚠️ Se quedó corta (llegó a {max_ret:+.1f}%, faltó impulso)"
    if peor_dd <= -12.0 and max_ret < 3.0:
        return f"❌ Cuchillo cayendo (siguió bajando hasta {peor_dd:.1f}%)"
    if ret_final > 3.0:
        return f"⏳ Rebote tardío (cerró {ret_final:+.1f}% a 3m, sin tocar +10%)"
    return f"❌ Sin catalizador (máx {max_ret:+.1f}%, cierre {ret_final:+.1f}%)"


def calibrar_y_simular_cohortes(empresas_sp500: list[dict], guardar_en_db: bool = True) -> dict:
    """
    1. Calibra Tipo 1 (Sobrerreacción con freno de caída) y Tipo 2 (Tendencia) sobre 3 años.
    2. Simula las Top 20 mejores acciones en el 1, 8, 15 y 23 de enero de 2025
       (sin filtro de repetidos por sector) y evalúa su resultado real 3 meses después.
    """
    tickers_sp500 = [e["ticker"] for e in empresas_sp500]
    sector_map = {e["ticker"]: e["sector"] for e in empresas_sp500}

    logging.info("Descargando 3 años de cierres diarios + ^GSPC para calibración y simulación de Enero...")
    dl_list = list(set(tickers_sp500 + ["^GSPC"]))
    data = yf.download(dl_list, period="3y", interval="1d", progress=False, threads=True)["Close"]
    data = data.ffill().dropna(axis=1, thresh=450)

    if "^GSPC" not in data.columns:
        logging.warning("No se encontró ^GSPC en la descarga histórica.")
        return {}

    sp_series = data["^GSPC"].dropna()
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
        {"caida_10d_max": -8.0, "rsi_max": 36.0, "freno_caida": True},
        {"caida_10d_max": -10.0, "rsi_max": 34.0, "freno_caida": True},
        {"caida_10d_max": -12.0, "rsi_max": 32.0, "freno_caida": True},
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

    # --- 2. CALIBRACIÓN TIPO 2 (TENDENCIA SOSTENIDA) ---
    params_t2 = {"ret_30d_min": 8.0, "ret_30d_max": 22.0, "rsi_min": 55.0, "rsi_max": 68.0}
    eventos_t2 = []
    for idx in indices_eval:
        cond2 = (
            (df_c.iloc[idx] > ind["sma50"].iloc[idx])
            & (ind["sma50"].iloc[idx] > ind["sma200"].iloc[idx])
            & (ind["ret_30d"].iloc[idx] >= params_t2["ret_30d_min"])
            & (ind["ret_30d"].iloc[idx] <= params_t2["ret_30d_max"])
            & (ind["rsi"].iloc[idx] >= params_t2["rsi_min"])
            & (ind["rsi"].iloc[idx] <= params_t2["rsi_max"])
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
            dias_obj = int((rets_fut[rets_fut >= TARGET_PCT].index[0] - df_c.index[idx]).days) if cumplio else None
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

    # --- 3. SIMULACIÓN TOP 20 EN 1, 8, 15 Y 23 DE ENERO (SIN FILTRO DE REPETIDOS) ---
    registros_cohortes = []
    fechas_dt_index = pd.to_datetime(df_c.index)

    for fecha_objetivo_str in FECHAS_COHORTES_ENERO:
        target_ts = pd.Timestamp(fecha_objetivo_str)
        # Buscar la primera rueda hábil en o después de esa fecha (ej. 1 de enero pasa al 2 de enero)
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

            # Tipo 1 (Prioritaria): Caída fuerte en 10d + RSI bajo + Freno de caída (r1 > 0)
            if r10 <= -8.0 and rsi_v <= 38.0 and r1 > 0.0 and p_hoy >= s200 * 0.85:
                conf = min(99.0, 62.0 + abs(r10) + max(0.0, 38.0 - rsi_v) + r1 * 1.5)
                candidatas_corte.append({
                    "ticker": tk,
                    "sector": sector_map.get(tk, "Otros"),
                    "estrategia": "TIPO 1 · Sobrerreacción",
                    "prioridad": 1,
                    "motivo": f"Caída 10d: {r10:.1f}% · Rebote: +{r1:.1f}% · RSI: {rsi_v:.0f}",
                    "confianza": round(conf, 1),
                    "precio": p_hoy,
                })
            # Tipo 2 (Secundaria): Tendencia alcista saludable
            elif p_hoy > s50 > s200 and 7.0 <= r30 <= 24.0 and 54.0 <= rsi_v <= 69.0:
                conf = min(94.0, 55.0 + r30 * 0.9)
                candidatas_corte.append({
                    "ticker": tk,
                    "sector": sector_map.get(tk, "Otros"),
                    "estrategia": "TIPO 2 · Tendencia",
                    "prioridad": 2,
                    "motivo": f"Suba 30d: +{r30:.1f}% · RSI: {rsi_v:.0f} · Sobre SMA50/200",
                    "confianza": round(conf, 1),
                    "precio": p_hoy,
                })

        # Tomar las Top 20 puras por prioridad y score de confianza (sin filtrar repetidos)
        candidatas_corte.sort(key=lambda x: (x["prioridad"], -x["confianza"]))
        elegidas_20 = candidatas_corte[:TOP_N_COHORTE]

        for el in elegidas_20:
            tk = el["ticker"]
            p_ent = el["precio"]
            futuro = df_c[tk].iloc[idx + 1 : idx + 1 + ruedas_ventana]
            if futuro.empty:
                continue
            rets_fut = (futuro / p_ent - 1.0) * 100.0
            max_ret = float(rets_fut.max())
            ret_final = float(rets_fut.iloc[-1])
            peor_dd = float(rets_fut.min())
            cumplio = max_ret >= TARGET_PCT
            dias_obj = int((rets_fut[rets_fut >= TARGET_PCT].index[0] - fecha_real_ts).days) if cumplio else None
            diag = _diagnosticar_resultado(cumplio, max_ret, ret_final, peor_dd, ret_sp_90d, dias_obj)

            registros_cohortes.append((
                fecha_cohorte,
                tk,
                el["sector"],
                el["estrategia"],
                el["motivo"],
                round(p_ent, 2),
                round(max_ret, 2),
                round(ret_final, 2),
                round(peor_dd, 2),
                round(ret_sp_90d, 2),
                dias_obj,
                1 if cumplio else 0,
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
        logging.info(f"Simulación Enero: {len(registros_cohortes)} señales auditadas.")

    return {"tipo_1": mejor_t1, "tipo_2": mejor_t2}


def escanear_y_actualizar_senales_90d(
    empresas_sp500: list[dict],
    fecha_rueda: str,
    cierres_hoy: dict[str, float],
):
    """
    1. Audita las señales EN_CURSO en SQLite verificando si ya tocaron +10% antes de los 90 días.
    2. Detecta nuevas oportunidades puras por score (sin filtro de repetidos por sector).
    """
    if not fecha_rueda or not cierres_hoy:
        return

    tickers_sp500 = [e["ticker"] for e in empresas_sp500]
    sector_map = {e["ticker"]: e["sector"] for e in empresas_sp500}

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
        data_rec = yf.download(tickers_sp500, period="1y", interval="1d", progress=False, threads=True)["Close"]
        data_rec = data_rec.ffill().dropna(axis=1, thresh=180)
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

        candidatas = []
        for tk in data_rec.columns:
            if tk in ya_activas:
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

            # TIPO 1 (Prioritaria): Caída fuerte en 10d + RSI bajo + Primer día de rebote (r1 > 0)
            if r10_hoy <= -9.5 and rsi_hoy <= 35.0 and r1_hoy > 0.0 and p_hoy >= sma200_hoy * 0.88:
                confianza = min(98.0, 62.0 + abs(r10_hoy) + max(0.0, 35.0 - rsi_hoy) + min(15.0, upside * 0.4))
                candidatas.append({
                    "ticker": tk,
                    "sector": sector_map.get(tk, "Otros"),
                    "estrategia": "TIPO 1 · Sobrerreacción",
                    "prioridad": 1,
                    "motivo": f"Caída 10d: {r10_hoy:.1f}% · Rebote: +{r1_hoy:.1f}% · RSI: {rsi_hoy:.0f}",
                    "confianza": round(confianza, 1),
                    "precio": p_hoy,
                })
            # TIPO 2 (Secundaria): Tendencia alcista saludable
            elif p_hoy > sma50_hoy > sma200_hoy and 8.0 <= r30_hoy <= 22.0 and 54.0 <= rsi_hoy <= 67.0:
                confianza = min(92.0, 54.0 + r30_hoy * 0.9 + min(12.0, upside * 0.35))
                candidatas.append({
                    "ticker": tk,
                    "sector": sector_map.get(tk, "Otros"),
                    "estrategia": "TIPO 2 · Tendencia",
                    "prioridad": 2,
                    "motivo": f"Suba 30d: +{r30_hoy:.1f}% · RSI: {rsi_hoy:.0f} · Sobre SMA50/200",
                    "confianza": round(confianza, 1),
                    "precio": p_hoy,
                })

        candidatas.sort(key=lambda x: (x["prioridad"], -x["confianza"]))
        elegidas = candidatas[:cupos_libres]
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
            logging.info(f"Modelo +10% (90d): Agregadas {len(nuevos_reg)} señales nuevas.")

    conn.commit()
    conn.close()
