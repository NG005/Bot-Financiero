import datetime
import json
import logging
import sqlite3
import numpy as np
import pandas as pd
import yfinance as yf

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

DB_PATH = "noticias_vistas.db"
TARGET_PCT = 10.0       # Benchmark de éxito: +10% de cierre dentro de la ventana
VENTANA_DIAS = 90       # Plazo máximo en días corridos (aprox. 63 ruedas)
MAX_SENALES_SEMANA = 8  # Máximo de sugerencias activas nuevas por semana


def inicializar_tablas_modelo():
    """Crea las tablas de señales 90d y calibración histórica en SQLite."""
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
    conn.commit()
    conn.close()


def _calcular_indicadores_tecnicos(df_close: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """Calcula RSI(14), SMA50, SMA200 y retornos de 10 y 30 ruedas sobre matriz de cierres."""
    delta = df_close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))

    sma50 = df_close.rolling(50).mean()
    sma200 = df_close.rolling(200).mean()
    ret_10d = (df_close / df_close.shift(10) - 1.0) * 100.0
    ret_30d = (df_close / df_close.shift(30) - 1.0) * 100.0

    return {
        "rsi": rsi,
        "sma50": sma50,
        "sma200": sma200,
        "ret_10d": ret_10d,
        "ret_30d": ret_30d,
    }


def calibrar_y_backtestear(tickers_sp500: list[str], guardar_en_db: bool = True) -> dict:
    """
    Descarga 2.5 años de historial diario del S&P 500, prueba combinaciones de parámetros
    para Tipo 1 (Sobrerreacción en empresa sólida) y Tipo 2 (Tendencia sostenida),
    mide si alcanzaron +10% en los siguientes 90 días corridos (63 ruedas)
    y recorta outliers (percentiles 5%-95%) para encontrar la configuración más fiable.
    """
    logging.info("Descargando 2.5 años de cierres diarios para calibración del modelo (+10% en 90d)...")
    data = yf.download(tickers_sp500, period="30mo", interval="1d", progress=False, threads=True)["Close"]
    data = data.ffill().dropna(axis=1, thresh=400)

    # Cargar filtro fundamental actual para exigir empresas con negocio sano (sin balance roto)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT ticker, datos_json FROM fundamentales_cache")
    tickers_sanos = set()
    for tk, raw in cur.fetchall():
        try:
            f = json.loads(raw)
            roe = f.get("roe")
            margen = f.get("margen")
            # Exigir rentabilidad positiva si hay datos cargados
            if (roe is None or roe > 0.05) and (margen is None or margen > 0.02):
                tickers_sanos.add(tk)
        except Exception:
            continue
    conn.close()

    cols_validas = [c for c in data.columns if not tickers_sanos or c in tickers_sanos]
    df_c = data[cols_validas]
    ind = _calcular_indicadores_tecnicos(df_c)

    ruedas_ventana = 63  # ~90 días corridos
    total_filas = len(df_c)
    if total_filas < 270:
        logging.warning("Historial insuficiente para calibrar.")
        return {}

    # Evaluar señales cada 5 ruedas (semanal) desde la rueda 200 hasta dejar 63 ruedas libres al final
    indices_eval = list(range(200, total_filas - ruedas_ventana, 5))

    # --- GRILLA DE CALIBRACIÓN TIPO 1 (SOBRERREACCIÓN / REVERSIÓN) ---
    grilla_t1 = [
        {"caida_10d_max": -8.0, "rsi_max": 35.0},
        {"caida_10d_max": -10.0, "rsi_max": 32.0},
        {"caida_10d_max": -12.0, "rsi_max": 30.0},
    ]

    mejor_t1 = None
    for params in grilla_t1:
        eventos = []
        for idx in indices_eval:
            fecha_t = df_c.index[idx].strftime("%Y-%m-%d")
            cond = (
                (ind["ret_10d"].iloc[idx] <= params["caida_10d_max"])
                & (ind["rsi"].iloc[idx] <= params["rsi_max"])
                & (df_c.iloc[idx] > ind["sma200"].iloc[idx] * 0.88)  # Evitar colapsos estructurales
            )
            candidatas = cond[cond].index.tolist()
            for tk in candidatas[:5]:
                p_ent = float(df_c[tk].iloc[idx])
                futuro = df_c[tk].iloc[idx + 1 : idx + 1 + ruedas_ventana]
                if futuro.empty or p_ent <= 0:
                    continue
                rets_fut = (futuro / p_ent - 1.0) * 100.0
                max_ret = float(rets_fut.max())
                min_ret = float(rets_fut.min())
                cumplio = max_ret >= TARGET_PCT
                dias_obj = None
                if cumplio:
                    primer_hit = rets_fut[rets_fut >= TARGET_PCT].index[0]
                    dias_obj = int((primer_hit - df_c.index[idx]).days)
                eventos.append({
                    "ticker": tk,
                    "fecha": fecha_t,
                    "max_ret": round(max_ret, 2),
                    "min_ret": round(min_ret, 2),
                    "cumplio": cumplio,
                    "dias_obj": dias_obj,
                })

        if len(eventos) < 10:
            continue

        # Ignorar outliers (recortar 5% inferior y 5% superior de retornos)
        df_ev = pd.DataFrame(eventos)
        q05, q95 = df_ev["max_ret"].quantile(0.05), df_ev["max_ret"].quantile(0.95)
        df_sin_outliers = df_ev[(df_ev["max_ret"] >= q05) & (df_ev["max_ret"] <= q95)]

        win_rate = float(df_sin_outliers["cumplio"].mean() * 100.0)
        med_ret = float(df_sin_outliers["max_ret"].median())
        med_dd = float(df_sin_outliers["min_ret"].median())
        dias_validos = df_sin_outliers["dias_obj"].dropna()
        med_dias = int(dias_validos.median()) if not dias_validos.empty else None

        resumen = {
            "params": params,
            "total": len(df_sin_outliers),
            "aciertos": int(df_sin_outliers["cumplio"].sum()),
            "win_rate": round(win_rate, 1),
            "med_ret": round(med_ret, 2),
            "med_dd": round(med_dd, 2),
            "med_dias": med_dias,
            "ejemplos": df_sin_outliers.tail(6).to_dict(orient="records"),
        }
        if not mejor_t1 or resumen["win_rate"] > mejor_t1["win_rate"]:
            mejor_t1 = resumen

    # --- CALIBRACIÓN TIPO 2 (TENDENCIA SOSTENIDA CON CALIDAD) ---
    params_t2 = {"ret_30d_min": 8.0, "ret_30d_max": 22.0, "rsi_min": 55.0, "rsi_max": 68.0}
    eventos_t2 = []
    for idx in indices_eval:
        fecha_t = df_c.index[idx].strftime("%Y-%m-%d")
        cond2 = (
            (df_c.iloc[idx] > ind["sma50"].iloc[idx])
            & (ind["sma50"].iloc[idx] > ind["sma200"].iloc[idx])
            & (ind["ret_30d"].iloc[idx] >= params_t2["ret_30d_min"])
            & (ind["ret_30d"].iloc[idx] <= params_t2["ret_30d_max"])
            & (ind["rsi"].iloc[idx] >= params_t2["rsi_min"])
            & (ind["rsi"].iloc[idx] <= params_t2["rsi_max"])
        )
        candidatas2 = cond2[cond2].index.tolist()
        for tk in candidatas2[:5]:
            p_ent = float(df_c[tk].iloc[idx])
            futuro = df_c[tk].iloc[idx + 1 : idx + 1 + ruedas_ventana]
            if futuro.empty or p_ent <= 0:
                continue
            rets_fut = (futuro / p_ent - 1.0) * 100.0
            max_ret = float(rets_fut.max())
            min_ret = float(rets_fut.min())
            cumplio = max_ret >= TARGET_PCT
            dias_obj = None
            if cumplio:
                primer_hit = rets_fut[rets_fut >= TARGET_PCT].index[0]
                dias_obj = int((primer_hit - df_c.index[idx]).days)
            eventos_t2.append({
                "ticker": tk,
                "fecha": fecha_t,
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
            "ejemplos": df_so2.tail(6).to_dict(orient="records"),
        }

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
                    json.dumps(res["ejemplos"], ensure_ascii=False),
                ),
            )
        conn.commit()
        conn.close()

    return {"tipo_1": mejor_t1, "tipo_2": mejor_t2}


def escanear_y_actualizar_senales_90d(
    tickers_sp500: list[str],
    fecha_rueda: str,
    cierres_hoy: dict[str, float],
):
    """
    1. Actualiza todas las señales EN_CURSO en SQLite verificando si ya tocaron +10%
       antes de sus 90 días corridos (marca 'OBJETIVO_CUMPLIDO' en el momento que lo logra).
    2. Detecta nuevas oportunidades Tipo 1 (prioritarias) y Tipo 2 en la rueda actual
       y las congela para testearlas contra resultados reales.
    """
    if not fecha_rueda or not cierres_hoy:
        return

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    # --- 1. AUDITAR SEÑALES EN CURSO CONTRA LA REALIDAD ---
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

    # --- 2. DETECTAR NUEVAS CANDIDATAS TIPO 1 Y TIPO 2 ---
    # Cargar últimos 220 días de cierres para calcular RSI(14), SMA50 y SMA200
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

    # Evitar duplicar alertas si ya está EN_CURSO
    cur.execute("SELECT ticker FROM senales_90d WHERE estado = 'EN_CURSO'")
    ya_activas = {r[0] for r in cur.fetchall()}

    candidatas = []
    for tk in data_rec.columns:
        if tk in ya_activas:
            continue
        p_hoy = float(data_rec[tk].iloc[-1])
        rsi_hoy = float(ind["rsi"][tk].iloc[-1])
        r10_hoy = float(ind["ret_10d"][tk].iloc[-1])
        r30_hoy = float(ind["ret_30d"][tk].iloc[-1])
        sma50_hoy = float(ind["sma50"][tk].iloc[-1])
        sma200_hoy = float(ind["sma200"][tk].iloc[-1])

        if any(np.isnan(x) for x in [p_hoy, rsi_hoy, r10_hoy, sma50_hoy, sma200_hoy]):
            continue

        f = fund_map.get(tk, {})
        roe = f.get("roe")
        margen = f.get("margen")
        target = f.get("target")
        upside = ((target - p_hoy) / p_hoy * 100.0) if (target and p_hoy > 0) else 0.0

        # Exigir calidad fundamental mínima (empresa rentable, no empresa quebrada)
        if (roe is not None and roe < 0.05) or (margen is not None and margen < 0.0):
            continue

        # TIPO 1 (Prioritaria): Caída fuerte en 10 ruedas + RSI sobrevendido + respaldo fundamental
        if r10_hoy <= -9.5 and rsi_hoy <= 35.0 and p_hoy >= sma200_hoy * 0.85:
            confianza = min(98.0, 60.0 + abs(r10_hoy) * 1.1 + max(0.0, 35.0 - rsi_hoy) + min(15.0, upside * 0.4))
            candidatas.append({
                "ticker": tk,
                "estrategia": "TIPO 1 · Sobrerreacción",
                "prioridad": 1,
                "motivo": f"Caída 10d: {r10_hoy:.1f}% · RSI: {rsi_hoy:.0f} · Upside target: {upside:+.0f}%",
                "confianza": round(confianza, 1),
                "precio": p_hoy,
            })
        # TIPO 2 (Secundaria): Tendencia alcista saludable sin sobrecompra extrema
        elif p_hoy > sma50_hoy > sma200_hoy and 8.0 <= r30_hoy <= 22.0 and 54.0 <= rsi_hoy <= 67.0:
            confianza = min(92.0, 52.0 + r30_hoy * 0.9 + min(12.0, upside * 0.35))
            candidatas.append({
                "ticker": tk,
                "estrategia": "TIPO 2 · Tendencia",
                "prioridad": 2,
                "motivo": f"Suba 30d: +{r30_hoy:.1f}% · RSI: {rsi_hoy:.0f} · Sobre SMA50/200",
                "confianza": round(confianza, 1),
                "precio": p_hoy,
            })

    # Ordenar priorizando Tipo 1 primero y mayor confianza después
    candidatas.sort(key=lambda x: (x["prioridad"], -x["confianza"]))
    f_venc_str = (d_hoy + datetime.timedelta(days=VENTANA_DIAS)).strftime("%Y-%m-%d")

    nuevos_reg = []
    for c in candidatas[:MAX_SENALES_SEMANA]:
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
        logging.info(f"Modelo +10% (90d): Registradas {len(nuevos_reg)} nuevas señales para seguimiento.")

    conn.commit()
    conn.close()
