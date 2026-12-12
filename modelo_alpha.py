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
TARGET_PCT = 17.0          # Take-Profit Tramo 1 (días 1 a 30): +17%
TARGET_PCT_EXT = 9.0       # Take-Profit Tramo 2 (días 31 a 90): +9%
DIAS_TRAMO_1 = 30          # Corte de cambio de objetivo
VENTANA_DIAS = 90          # Plazo máximo total: 90 días corridos (~63 ruedas)
MAX_SENALES_ACTIVAS = 10   # Cupo máximo de señales activas simultáneas en vivo
MAX_TIPO2_POR_CORTE = 2    # Máximo de señales Tipo 2 ultra-robustas por corte/día
MAX_MCAP_TIPO2 = 750e9     # Evita megacaps >750B en Tipo 2
REBOTE_MIN_TIPO1 = 0.5     # Rebote diario mínimo >= +0.5% para confirmar giro en Tipo 1

# Parámetros calibrados de Tipo 2 (Selectiva / Continuación)
TIPO2_RET_5D_MIN = 1.5     # Impulso semanal mínimo: +1.5%
TIPO2_RET_5D_MAX = 4.5     # Tope semanal: +4.5% (evita entrar tras picos verticales)
TIPO2_RSI_MIN = 54.0       # RSI mínimo
TIPO2_RSI_MAX = 57.5       # RSI máximo (entra antes de agotar el tramo)
TIPO2_SP_1M_MIN = 1.5      # Exige que el S&P 500 suba >= +1.5% en el último mes

# Parámetros del filtro estructural de Máximos Históricos (ATH) del S&P 500
TECHO_DIST_MAX_PCT = -2.0       # Bloquea siempre que S&P esté a menos de 2% del ATH
TECHO_RECIENTE_DIAS = 15        # Si marcó ATH en los últimos 15 días corridos...
TECHO_RECIENTE_MIN_CORR = -3.5  # ...exige al menos -3.5% de corrección antes de comprar
CUARENTENA_CAIDA_PCT = -4.5     # Si toca ATH reciente y cae >= 4.5% -> cuarentena
CUARENTENA_DIAS = 45            # Duración de cuarentena en días corridos
CAPITULACION_ESCAPE_PCT = -15.0 # Escape de cuarentena si cae >= 15% desde ATH y frena caída

SECTORES_EXCLUIDOS_TIPO2 = {"Utilities", "Consumer Staples", "Real Estate"}

# Revisión cada 3 días corridos sobre el período seleccionado (cambiá a "2026-07-01".."2026-10-31" para probar el segundo tramo)
PERIODO_INICIO_AUDIT = "2025-01-01"
PERIODO_FIN_AUDIT = "2025-05-31"
FECHAS_COHORTES_AUDIT = [
    d.strftime("%Y-%m-%d")
    for d in pd.date_range(start=PERIODO_INICIO_AUDIT, end=PERIODO_FIN_AUDIT, freq="3D")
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
    cur.execute("""
        CREATE TABLE IF NOT EXISTS resumen_periodo_audit (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            periodo_label TEXT NOT NULL,
            total_picks INTEGER NOT NULL,
            aciertos_tp INTEGER NOT NULL,
            win_rate_real_pct REAL NOT NULL,
            retorno_medio_pct REAL NOT NULL,
            t1_picks INTEGER NOT NULL,
            t1_aciertos INTEGER NOT NULL,
            t1_win_rate_pct REAL NOT NULL,
            t1_retorno_medio_pct REAL NOT NULL,
            t2_picks INTEGER NOT NULL,
            t2_aciertos INTEGER NOT NULL,
            t2_win_rate_pct REAL NOT NULL,
            t2_retorno_medio_pct REAL NOT NULL,
            actualizado_en TEXT NOT NULL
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


def _evaluar_salud_indice_ath(sp_series: pd.Series, idx_pos: int) -> dict:
    """
    Evalúa la valuación del S&P 500 contra su Máximo Histórico (ATH) y su retorno mensual:
    1. Zona de techo: dist_ath >= -2.0% -> BLOQUEADO.
    2. Techo reciente (<= 15d) sin corregir al menos -3.5% -> BLOQUEADO.
    3. Cuarentena post-techo: si cayó >= 4.5% desde un ATH reciente, bloquea 45 días corridos,
       SALVO que caiga >= 15% y frene (ret_3d > 0).
    Habilita Tipo 2 únicamente cuando S&P 1m >= +1.5%.
    """
    p_hoy = float(sp_series.iloc[idx_pos])
    fecha_hoy = pd.Timestamp(sp_series.index[idx_pos])

    serie_hasta_hoy = sp_series.iloc[: idx_pos + 1]
    ath_val = float(serie_hasta_hoy.max())
    ath_fecha = pd.Timestamp(serie_hasta_hoy.idxmax())
    dist_ath_pct = ((p_hoy - ath_val) / ath_val) * 100.0 if ath_val > 0 else 0.0
    dias_desde_ath = int((fecha_hoy - ath_fecha).days)

    idx_1m = max(0, idx_pos - 21)
    p_1m = float(sp_series.iloc[idx_1m])
    ret_1m_pct = ((p_hoy - p_1m) / p_1m) * 100.0 if p_1m > 0 else 0.0

    idx_3d = max(0, idx_pos - 3)
    p_3d = float(sp_series.iloc[idx_3d])
    ret_3d_pct = ((p_hoy - p_3d) / p_3d) * 100.0 if p_3d > 0 else 0.0

    if dist_ath_pct >= TECHO_DIST_MAX_PCT:
        return {
            "permitir": False,
            "permitir_t2": False,
            "estado": "TECHO_ATH",
            "motivo": f"S&P en techo ({dist_ath_pct:+.1f}% vs ATH, revisar en 3d)",
            "dist_ath": round(dist_ath_pct, 1),
            "ret_1m": round(ret_1m_pct, 2),
        }

    if dias_desde_ath <= TECHO_RECIENTE_DIAS and dist_ath_pct > TECHO_RECIENTE_MIN_CORR:
        return {
            "permitir": False,
            "permitir_t2": False,
            "estado": "TECHO_RECIENTE",
            "motivo": f"ATH hace {dias_desde_ath}d ({dist_ath_pct:+.1f}% vs ATH, revisar en 3d)",
            "dist_ath": round(dist_ath_pct, 1),
            "ret_1m": round(ret_1m_pct, 2),
        }

    if dist_ath_pct <= CUARENTENA_CAIDA_PCT and dias_desde_ath <= CUARENTENA_DIAS:
        if dist_ath_pct <= CAPITULACION_ESCAPE_PCT and ret_3d_pct > 0.0:
            return {
                "permitir": True,
                "permitir_t2": ret_1m_pct >= TIPO2_SP_1M_MIN,
                "estado": "CAPITULACION_REBOTE",
                "motivo": f"Descuento ATH {dist_ath_pct:.1f}% · Rebote 3d +{ret_3d_pct:.1f}%",
                "dist_ath": round(dist_ath_pct, 1),
                "ret_1m": round(ret_1m_pct, 2),
            }
        return {
            "permitir": False,
            "permitir_t2": False,
            "estado": "CUARENTENA_45D",
            "motivo": f"Cuarentena post-ATH ({dist_ath_pct:.1f}% vs ATH, día {dias_desde_ath}/{CUARENTENA_DIAS})",
            "dist_ath": round(dist_ath_pct, 1),
            "ret_1m": round(ret_1m_pct, 2),
        }

    return {
        "permitir": True,
        "permitir_t2": ret_1m_pct >= TIPO2_SP_1M_MIN,
        "estado": "SALUDABLE",
        "motivo": f"S&P {dist_ath_pct:+.1f}% vs ATH · 1m: {ret_1m_pct:+.1f}%",
        "dist_ath": round(dist_ath_pct, 1),
        "ret_1m": round(ret_1m_pct, 2),
    }


def _simular_trade_con_salida(
    rets_fut: pd.Series,
    fechas_fut: pd.DatetimeIndex,
    fecha_entrada: pd.Timestamp,
    ultima_fecha_datos: pd.Timestamp,
) -> dict:
    """
    Regla escalonada invertida SIN Stop-Loss fijo:
    - Días 1 a 30: Take-Profit en +17%.
    - Días 31 a 90: Take-Profit en +9%.
    - Si aún no pasaron 90 días corridos y no tocó el TP, queda marcada como EN_CURSO.
    """
    max_ret = float(rets_fut.max())
    peor_dd = float(rets_fut.min())
    ret_fin_ventana = float(rets_fut.iloc[-1])
    dias_disponibles = int((ultima_fecha_datos - fecha_entrada).days)

    cumplio_tp = False
    dias_obj = None
    target_usado = TARGET_PCT
    retorno_estrategia = ret_fin_ventana

    for dt, r_val in zip(fechas_fut, rets_fut):
        r_f = float(r_val)
        dias_transc = int((dt - fecha_entrada).days)
        target_vigente = TARGET_PCT if dias_transc <= DIAS_TRAMO_1 else TARGET_PCT_EXT

        if r_f >= target_vigente:
            cumplio_tp = True
            dias_obj = dias_transc
            target_usado = target_vigente
            retorno_estrategia = target_vigente
            break

    en_curso = (not cumplio_tp) and (dias_disponibles < VENTANA_DIAS)

    return {
        "cumplio": cumplio_tp,
        "en_curso": en_curso,
        "dias_disp": dias_disponibles,
        "dias_obj": dias_obj,
        "target_usado": target_usado,
        "max_ret": max_ret,
        "peor_dd": peor_dd,
        "ret_fin": ret_fin_ventana,
        "ret_estrategia": round(retorno_estrategia, 2),
    }


def _diagnosticar_resultado(sim: dict, ret_sp: float) -> str:
    """Explica en lenguaje claro el resultado con regla +17% (<=30d) / +9% (31-90d) sin SL fijo."""
    if sim["cumplio"]:
        tramo = "Tramo 1 (+17%)" if sim["target_usado"] == TARGET_PCT else "Tramo 2 (+9%)"
        nota_dd = f" · aguantó {sim['peor_dd']:.1f}%" if sim["peor_dd"] <= -8.0 else ""
        return f"✅ {tramo} en {sim['dias_obj']}d{nota_dd} · Pico {sim['max_ret']:+.1f}%"
    if sim["en_curso"]:
        return f"⏳ En curso ({sim['dias_disp']}/90d · actual: {sim['ret_fin']:+.1f}% · máx: {sim['max_ret']:+.1f}%)"
    if ret_sp <= -5.0 and sim["max_ret"] < 5.0:
        return f"❌ Arrastre mercado (S&P {ret_sp:.1f}% · cierre 90d: {sim['ret_fin']:+.1f}%)"
    if sim["max_ret"] >= 7.0:
        return f"⚠️ Se quedó corta (máx {sim['max_ret']:+.1f}%, cierre 90d: {sim['ret_fin']:+.1f}%)"
    return f"❌ Sin impulso en 90d (máx {sim['max_ret']:+.1f}%, cierre 90d: {sim['ret_fin']:+.1f}%)"


def calibrar_y_simular_cohortes(empresas_sp500: list[dict], guardar_en_db: bool = True) -> dict:
    """
    1. Calibra Tipo 1 (rebote >= +0.5%) y Tipo 2 (ret_5d 1.5..4.5%, RSI 54..57.5, S&P 1m >= +1.5%).
    2. Simula cortes cada 3 días sobre el período elegido separando operaciones cerradas de EN_CURSO.
    """
    tickers_sp500 = [e["ticker"] for e in empresas_sp500]
    sector_map = {e["ticker"]: e["sector"] for e in empresas_sp500}
    nombre_map = {e["ticker"]: e["nombre"] for e in empresas_sp500}

    logging.info("Descargando 3 años de cierres diarios + ^GSPC para calibración final (+17% / +9%)...")
    dl_list = list(set(tickers_sp500 + ["^GSPC"]))
    data = yf.download(dl_list, period="3y", interval="1d", progress=False, threads=True)["Close"]
    data = data.ffill().dropna(axis=1, thresh=450)

    if "^GSPC" not in data.columns:
        logging.warning("No se encontró ^GSPC en la descarga histórica.")
        return {}

    sp_series = data["^GSPC"].dropna()
    df_c_all = data.drop(columns=["^GSPC"], errors="ignore")
    ultima_fecha_datos = pd.Timestamp(df_c_all.index[-1])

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

    ruedas_ventana = 63  # ~90 días corridos
    total_filas = len(df_c)
    if total_filas < 280:
        return {}

    indices_eval = list(range(200, total_filas - ruedas_ventana, 5))

    # --- 1. CALIBRACIÓN HISTÓRICA TIPO 1 (3 AÑOS) ---
    params_t1 = {
        "caida_10d_max": -8.0,
        "rsi_max": 35.0,
        "rebote_1d_min": REBOTE_MIN_TIPO1,
        "piso_sma200": 0.85,
        "filtro_ath": "Bloqueo <2% ATH y cuarentena 45d si cae >=4.5% (escape -15%)",
        "tp_30d": TARGET_PCT,
        "tp_90d": TARGET_PCT_EXT,
    }
    eventos_t1 = []
    for idx in indices_eval:
        fecha_ts = df_c.index[idx]
        sp_pos = int(sp_series.index.get_indexer([fecha_ts], method="nearest")[0])
        salud = _evaluar_salud_indice_ath(sp_series, sp_pos)
        if not salud["permitir"]:
            continue

        cond = (
            (ind["ret_10d"].iloc[idx] <= -8.0)
            & (ind["rsi"].iloc[idx] <= 35.0)
            & (ind["ret_1d"].iloc[idx] >= REBOTE_MIN_TIPO1)
            & (df_c.iloc[idx] >= ind["sma200"].iloc[idx] * 0.85)
        )
        for tk in cond[cond].index.tolist():
            p_ent = float(df_c[tk].iloc[idx])
            futuro = df_c[tk].iloc[idx + 1 : idx + 1 + ruedas_ventana]
            if futuro.empty or p_ent <= 0:
                continue
            rets_fut = (futuro / p_ent - 1.0) * 100.0
            sim = _simular_trade_con_salida(rets_fut, futuro.index, fecha_ts, ultima_fecha_datos)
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

    # --- 2. CALIBRACIÓN HISTÓRICA TIPO 2 (REFINADA) ---
    params_t2 = {
        "ret_30d_min": 9.0,
        "ret_30d_max": 18.0,
        "ret_5d_min": TIPO2_RET_5D_MIN,
        "ret_5d_max": TIPO2_RET_5D_MAX,
        "rsi_min": TIPO2_RSI_MIN,
        "rsi_max": TIPO2_RSI_MAX,
        "sp_1m_min": TIPO2_SP_1M_MIN,
        "tp_30d": TARGET_PCT,
        "tp_90d": TARGET_PCT_EXT,
    }
    cols_t2 = [
        c for c in df_c.columns
        if mcap_map.get(c, 0) <= MAX_MCAP_TIPO2 and sector_map.get(c, "") not in SECTORES_EXCLUIDOS_TIPO2
    ]
    eventos_t2 = []
    for idx in indices_eval:
        fecha_ts = df_c.index[idx]
        sp_pos = int(sp_series.index.get_indexer([fecha_ts], method="nearest")[0])
        salud = _evaluar_salud_indice_ath(sp_series, sp_pos)
        if not salud["permitir"] or not salud["permitir_t2"]:
            continue

        cond2 = (
            (df_c[cols_t2].iloc[idx] > ind["sma50"][cols_t2].iloc[idx])
            & (ind["sma50"][cols_t2].iloc[idx] > ind["sma200"][cols_t2].iloc[idx])
            & (ind["ret_30d"][cols_t2].iloc[idx] >= params_t2["ret_30d_min"])
            & (ind["ret_30d"][cols_t2].iloc[idx] <= params_t2["ret_30d_max"])
            & (ind["ret_5d"][cols_t2].iloc[idx] >= TIPO2_RET_5D_MIN)
            & (ind["ret_5d"][cols_t2].iloc[idx] <= TIPO2_RET_5D_MAX)
            & (ind["rsi"][cols_t2].iloc[idx] >= TIPO2_RSI_MIN)
            & (ind["rsi"][cols_t2].iloc[idx] <= TIPO2_RSI_MAX)
        )
        for tk in cond2[cond2].index.tolist()[:MAX_TIPO2_POR_CORTE]:
            p_ent = float(df_c[tk].iloc[idx])
            futuro = df_c[tk].iloc[idx + 1 : idx + 1 + ruedas_ventana]
            if futuro.empty or p_ent <= 0:
                continue
            rets_fut = (futuro / p_ent - 1.0) * 100.0
            sim = _simular_trade_con_salida(rets_fut, futuro.index, fecha_ts, ultima_fecha_datos)
            eventos_t2.append({
                "max_ret": round(sim["max_ret"], 2),
                "min_ret": round(sim["peor_dd"], 2),
                "cumplio": sim["cumplio"],
                "dias_obj": sim["dias_obj"],
            })

    mejor_t2 = None
    if len(eventos_t2) >= 5:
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

    # --- 3. SIMULACIÓN DE COHORTES CADA 3 DÍAS SOBRE EL PERÍODO ELEGIDO ---
    registros_cohortes = []
    estados_en_curso = []
    fechas_dt_index = pd.to_datetime(df_c.index)
    ultima_rueda_procesada = None

    for fecha_objetivo_str in FECHAS_COHORTES_AUDIT:
        target_ts = pd.Timestamp(fecha_objetivo_str)
        posibles = fechas_dt_index[fechas_dt_index >= target_ts]
        if posibles.empty:
            continue
        fecha_real_ts = posibles[0]
        if ultima_rueda_procesada == fecha_real_ts:
            continue
        ultima_rueda_procesada = fecha_real_ts

        idx = int(fechas_dt_index.get_loc(fecha_real_ts))
        if idx < 200 or idx + 10 >= total_filas:
            continue

        sp_idx_pos = int(sp_series.index.get_indexer([fecha_real_ts], method="nearest")[0])
        salud = _evaluar_salud_indice_ath(sp_series, sp_idx_pos)
        if not salud["permitir"]:
            continue

        fecha_cohorte = fecha_real_ts.strftime("%Y-%m-%d")
        if fecha_cohorte != fecha_objetivo_str:
            fecha_cohorte = f"{fecha_objetivo_str} (rueda {fecha_cohorte[5:]})"

        sp_ent = float(sp_series.iloc[sp_idx_pos])
        sp_fin = float(sp_series.iloc[min(len(sp_series) - 1, sp_idx_pos + ruedas_ventana)])
        ret_sp_90d = ((sp_fin - sp_ent) / sp_ent) * 100.0 if sp_ent > 0 else 0.0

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

            if r10 <= -8.0 and rsi_v <= 35.0 and r1 >= REBOTE_MIN_TIPO1 and p_hoy >= s200 * 0.85:
                conf = min(98.0, 62.0 + abs(r10) + max(0.0, 35.0 - rsi_v) + r1 * 1.5)
                candidatas_t1.append({
                    "ticker": tk,
                    "empresa_key": _clave_empresa_unica(tk, nombre_map),
                    "sector": sec,
                    "estrategia": "TIPO 1 · Oportunidad",
                    "motivo": f"Caída 10d: {r10:.1f}% · Rebote: +{r1:.1f}% · RSI: {rsi_v:.0f} ({salud['motivo']})",
                    "confianza": round(conf, 1),
                    "precio": p_hoy,
                })
            elif (
                salud["permitir_t2"]
                and sec not in SECTORES_EXCLUIDOS_TIPO2
                and mcap_map.get(tk, 0) <= MAX_MCAP_TIPO2
                and p_hoy > s50 > s200
                and 9.0 <= r30 <= 18.0
                and TIPO2_RET_5D_MIN <= r5 <= TIPO2_RET_5D_MAX
                and TIPO2_RSI_MIN <= rsi_v <= TIPO2_RSI_MAX
            ):
                conf = min(94.0, 65.0 + r30 * 0.7 + r5 * 0.8 - abs(rsi_v - 55.5) * 1.5)
                candidatas_t2.append({
                    "ticker": tk,
                    "empresa_key": _clave_empresa_unica(tk, nombre_map),
                    "sector": sec,
                    "estrategia": "TIPO 2 · Selectiva",
                    "motivo": f"Suba 30d: +{r30:.1f}% · 5d: +{r5:.1f}% · RSI: {rsi_v:.0f} ({salud['motivo']})",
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
            sim = _simular_trade_con_salida(rets_fut, futuro.index, fecha_real_ts, ultima_fecha_datos)
            diag = _diagnosticar_resultado(sim, ret_sp_90d)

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
                round(ret_sp_90d, 2),
                sim["dias_obj"],
                1 if sim["cumplio"] else 0,
                diag,
            ))
            estados_en_curso.append(sim["en_curso"])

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

        cur.execute("DELETE FROM simulacion_cohortes")
        if registros_cohortes:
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
                    "max_ret", "ret_regla", "peor_dd", "sp_90d", "dias_obj", "cumplio", "diag"
                ],
            )
            df_res["en_curso"] = estados_en_curso
            df_cerradas = df_res[~df_res["en_curso"]]
            base_calc = df_cerradas if not df_cerradas.empty else df_res
            t1_df = base_calc[base_calc["estrategia"].str.startswith("TIPO 1")]
            t2_df = base_calc[base_calc["estrategia"].str.startswith("TIPO 2")]

            cur.execute(
                """
                INSERT OR REPLACE INTO resumen_periodo_audit (
                    id, periodo_label, total_picks, aciertos_tp, win_rate_real_pct, retorno_medio_pct,
                    t1_picks, t1_aciertos, t1_win_rate_pct, t1_retorno_medio_pct,
                    t2_picks, t2_aciertos, t2_win_rate_pct, t2_retorno_medio_pct, actualizado_en
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"{PERIODO_INICIO_AUDIT} a {PERIODO_FIN_AUDIT} (+17% 30d / +9% 90d)",
                    int(len(base_calc)),
                    int(base_calc["cumplio"].sum()),
                    round(float(base_calc["cumplio"].mean() * 100.0), 1),
                    round(float(base_calc["ret_regla"].mean()), 2),
                    int(len(t1_df)),
                    int(t1_df["cumplio"].sum()) if not t1_df.empty else 0,
                    round(float(t1_df["cumplio"].mean() * 100.0), 1) if not t1_df.empty else 0.0,
                    round(float(t1_df["ret_regla"].mean()), 2) if not t1_df.empty else 0.0,
                    int(len(t2_df)),
                    int(t2_df["cumplio"].sum()) if not t2_df.empty else 0,
                    round(float(t2_df["cumplio"].mean() * 100.0), 1) if not t2_df.empty else 0.0,
                    round(float(t2_df["ret_regla"].mean()), 2) if not t2_df.empty else 0.0,
                    ahora,
                ),
            )

            logging.info(
                f"RESUMEN CERRADAS ({PERIODO_INICIO_AUDIT}..{PERIODO_FIN_AUDIT}): "
                f"{int(base_calc['cumplio'].sum())}/{len(base_calc)} ({base_calc['cumplio'].mean()*100:.1f}% acierto) "
                f"· Retorno medio: {base_calc['ret_regla'].mean():+.2f}% · En curso: {int(df_res['en_curso'].sum())}"
            )

        conn.commit()
        conn.close()

    return {"tipo_1": mejor_t1, "tipo_2": mejor_t2}


def escanear_y_actualizar_senales_90d(
    empresas_sp500: list[dict],
    fecha_rueda: str,
    cierres_hoy: dict[str, float],
):
    """
    1. Audita señales EN_CURSO en 90d (+17% <=30d, +9% 31-90d, sin SL fijo).
    2. Publica nuevas oportunidades aplicando filtro ATH, rebote >= +0.5% en Tipo 1 y filtros refinados en Tipo 2.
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

        target_pct_hoy = TARGET_PCT if dias <= DIAS_TRAMO_1 else TARGET_PCT_EXT
        p_obj_dinamico = p_ent * (1.0 + target_pct_hoy / 100.0)

        max_c = max(max_c_prev or p_ent, p_act)
        f_max = fecha_rueda if p_act >= (max_c_prev or p_ent) else (f_max_prev or fecha_rueda)
        max_ret = ((max_c - p_ent) / p_ent) * 100.0
        ret_hoy = ((p_act - p_ent) / p_ent) * 100.0
        peor_dd = min(peor_dd_prev if peor_dd_prev is not None else 0.0, ret_hoy)

        if p_act >= p_obj_dinamico:
            nuevo_estado = "OBJETIVO_CUMPLIDO"
        elif d_hoy > d_venc or dias >= VENTANA_DIAS:
            nuevo_estado = "VENCIDA_SIN_OBJETIVO"
        else:
            nuevo_estado = "EN_CURSO"

        cur.execute(
            """
            UPDATE senales_90d
            SET precio_objetivo = ?, cierre_actual = ?, max_cierre_alcanzado = ?, fecha_max_cierre = ?,
                max_retorno_pct = ?, peor_caida_pct = ?, dias_transcurridos = ?, estado = ?
            WHERE fecha_senal = ? AND ticker = ?
            """,
            (
                round(p_obj_dinamico, 2),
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
        dl_rec = list(set(tickers_sp500 + ["^GSPC"]))
        data_rec = yf.download(dl_rec, period="2y", interval="1d", progress=False, threads=True)["Close"]
        data_rec = data_rec.ffill().dropna(axis=1, thresh=180)

        if "^GSPC" in data_rec.columns:
            sp_rec = data_rec["^GSPC"].dropna()
            salud_hoy = _evaluar_salud_indice_ath(sp_rec, len(sp_rec) - 1)
            if not salud_hoy["permitir"]:
                logging.info(f"Radar en PAUSA ({fecha_rueda}): {salud_hoy['motivo']}.")
                conn.commit()
                conn.close()
                return
            data_rec = data_rec.drop(columns=["^GSPC"], errors="ignore")
        else:
            salud_hoy = {"motivo": "S&P normal", "permitir_t2": True}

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

            if r10_hoy <= -8.0 and rsi_hoy <= 35.0 and r1_hoy >= REBOTE_MIN_TIPO1 and p_hoy >= sma200_hoy * 0.85:
                confianza = min(98.0, 62.0 + abs(r10_hoy) + max(0.0, 35.0 - rsi_hoy) + r1_hoy * 1.5 + min(15.0, upside * 0.4))
                candidatas_t1.append({
                    "ticker": tk,
                    "empresa_key": emp_key,
                    "sector": sec,
                    "estrategia": "TIPO 1 · Oportunidad",
                    "motivo": f"Caída 10d: {r10_hoy:.1f}% · Rebote: +{r1_hoy:.1f}% · RSI: {rsi_hoy:.0f} ({salud_hoy['motivo']})",
                    "confianza": round(confianza, 1),
                    "precio": p_hoy,
                })
            elif (
                salud_hoy.get("permitir_t2", True)
                and sec not in SECTORES_EXCLUIDOS_TIPO2
                and mcap <= MAX_MCAP_TIPO2
                and p_hoy > sma50_hoy > sma200_hoy
                and 9.0 <= r30_hoy <= 18.0
                and TIPO2_RET_5D_MIN <= r5_hoy <= TIPO2_RET_5D_MAX
                and TIPO2_RSI_MIN <= rsi_hoy <= TIPO2_RSI_MAX
            ):
                confianza = min(94.0, 65.0 + r30_hoy * 0.7 + r5_hoy * 0.8 - abs(rsi_hoy - 55.5) * 1.5 + min(10.0, upside * 0.3))
                candidatas_t2.append({
                    "ticker": tk,
                    "empresa_key": emp_key,
                    "sector": sec,
                    "estrategia": "TIPO 2 · Selectiva",
                    "motivo": f"Suba 30d: +{r30_hoy:.1f}% · 5d: +{r5_hoy:.1f}% · RSI: {rsi_hoy:.0f} ({salud_hoy['motivo']})",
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
            logging.info(f"Modelo final +17%/+9% (90d): Agregadas {len(nuevos_reg)} oportunidades ({salud_hoy['motivo']}).")

    def simular_cartera_anual(
    empresas_sp500: list[dict],
    capital_inicial: float = 1000.0,
    fecha_inicio: str = "2025-01-01",
    fecha_fin: str = "2025-12-31",
    max_cupos: int = 10,
) -> dict:
    """
    Simula rueda por rueda una cartera real con capital compuesto entre fecha_inicio y fecha_fin:
    - Administra hasta `max_cupos` posiciones simultáneas sin superponer empresas.
    - Cobra +17% (<=30d) o +9% (31-90d) y reinvierte el capital liberado en los siguientes cortes.
    - Devuelve el capital final al cierre del período, retorno total %, cantidad de trades y curva mensual.
    """
    tickers_sp500 = [e["ticker"] for e in empresas_sp500]
    sector_map = {e["ticker"]: e["sector"] for e in empresas_sp500}
    nombre_map = {e["ticker"]: e["nombre"] for e in empresas_sp500}

    dl_list = list(set(tickers_sp500 + ["^GSPC"]))
    data = yf.download(dl_list, period="3y", interval="1d", progress=False, threads=True)["Close"]
    data = data.ffill().dropna(axis=1, thresh=450)

    sp_series = data["^GSPC"].dropna()
    df_c_all = data.drop(columns=["^GSPC"], errors="ignore")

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

    fechas_dt = pd.to_datetime(df_c.index)
    ts_ini = pd.Timestamp(fecha_inicio)
    ts_fin = pd.Timestamp(fecha_fin)

    efectivo = float(capital_inicial)
    posiciones_abiertas = []  # lista de dicts con monto, precio_entrada, fecha_entrada, ticker, empresa_key
    historial_cerradas = []
    curva_mensual = {}
    ultimo_corte_eval = None

    for idx, fecha_ts in enumerate(fechas_dt):
        if fecha_ts < ts_ini or idx < 200:
            continue
        if fecha_ts > ts_fin:
            break

        # 1. Revisar cierres de posiciones abiertas en esta rueda
        siguientes_abiertas = []
        for pos in posiciones_abiertas:
            p_act = float(df_c[pos["ticker"]].iloc[idx])
            dias = int((fecha_ts - pos["fecha_entrada"]).days)
            ret_pct = ((p_act - pos["precio_entrada"]) / pos["precio_entrada"]) * 100.0
            target_hoy = TARGET_PCT if dias <= DIAS_TRAMO_1 else TARGET_PCT_EXT

            if ret_pct >= target_hoy:
                # Cobra exactamente al target (+17% o +9%)
                monto_final = pos["monto"] * (1.0 + target_hoy / 100.0)
                efectivo += monto_final
                historial_cerradas.append((pos["ticker"], pos["estrategia"], target_hoy, dias))
            elif dias >= VENTANA_DIAS or fecha_ts == fechas_dt[fechas_dt <= ts_fin][-1]:
                # Cierra al vencimiento de 90 días o al 31/12 al valor de mercado
                monto_final = pos["monto"] * (1.0 + ret_pct / 100.0)
                efectivo += monto_final
                historial_cerradas.append((pos["ticker"], pos["estrategia"], round(ret_pct, 2), dias))
            else:
                siguientes_abiertas.append(pos)

        posiciones_abiertas = siguientes_abiertas

        # 2. Evaluar nuevas entradas cada 3 días corridos si hay cupos libres
        cupos_libres = max_cupos - len(posiciones_abiertas)
        puede_evaluar = (ultimo_corte_eval is None) or ((fecha_ts - ultimo_corte_eval).days >= 3)

        if cupos_libres > 0 and puede_evaluar and fecha_ts < ts_fin - pd.Timedelta(days=5):
            ultimo_corte_eval = fecha_ts
            sp_pos = int(sp_series.index.get_indexer([fecha_ts], method="nearest")[0])
            salud = _evaluar_salud_indice_ath(sp_series, sp_pos)

            if salud["permitir"]:
                empresas_en_cartera = {p["empresa_key"] for p in posiciones_abiertas}
                candidatas_t1 = []
                candidatas_t2 = []

                for tk in df_c.columns:
                    emp_key = _clave_empresa_unica(tk, nombre_map)
                    if emp_key in empresas_en_cartera:
                        continue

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
                    if r10 <= -8.0 and rsi_v <= 35.0 and r1 >= REBOTE_MIN_TIPO1 and p_hoy >= s200 * 0.85:
                        conf = min(98.0, 62.0 + abs(r10) + max(0.0, 35.0 - rsi_v) + r1 * 1.5)
                        candidatas_t1.append((conf, tk, emp_key, "TIPO 1", p_hoy))
                    elif (
                        salud["permitir_t2"]
                        and sec not in SECTORES_EXCLUIDOS_TIPO2
                        and mcap_map.get(tk, 0) <= MAX_MCAP_TIPO2
                        and p_hoy > s50 > s200
                        and 9.0 <= r30 <= 18.0
                        and TIPO2_RET_5D_MIN <= r5 <= TIPO2_RET_5D_MAX
                        and TIPO2_RSI_MIN <= rsi_v <= TIPO2_RSI_MAX
                    ):
                        conf = min(94.0, 65.0 + r30 * 0.7 + r5 * 0.8 - abs(rsi_v - 55.5) * 1.5)
                        candidatas_t2.append((conf, tk, emp_key, "TIPO 2", p_hoy))

                candidatas_t1.sort(key=lambda x: -x[0])
                candidatas_t2.sort(key=lambda x: -x[0])

                elegidas = []
                for item in candidatas_t1:
                    if len(elegidas) >= cupos_libres:
                        break
                    if item[2] not in empresas_en_cartera:
                        empresas_en_cartera.add(item[2])
                        elegidas.append(item)

                t2_cnt = 0
                for item in candidatas_t2:
                    if len(elegidas) >= cupos_libres or t2_cnt >= MAX_TIPO2_POR_CORTE:
                        break
                    if item[2] not in empresas_en_cartera:
                        empresas_en_cartera.add(item[2])
                        elegidas.append(item)
                        t2_cnt += 1

                for _, tk, emp_key, est, p_hoy in elegidas:
                    cupos_restantes = max_cupos - len(posiciones_abiertas)
                    if cupos_restantes <= 0 or efectivo <= 1.0:
                        break
                    monto_asignado = efectivo / cupos_restantes
                    efectivo -= monto_asignado
                    posiciones_abiertas.append({
                        "ticker": tk,
                        "empresa_key": emp_key,
                        "estrategia": est,
                        "precio_entrada": p_hoy,
                        "fecha_entrada": fecha_ts,
                        "monto": monto_asignado,
                    })

        # 3. Valuación diaria de la cartera total (efectivo + posiciones abiertas)
        valor_abiertas = sum(
            p["monto"] * (float(df_c[p["ticker"]].iloc[idx]) / p["precio_entrada"])
            for p in posiciones_abiertas
        )
        patrimonio_hoy = efectivo + valor_abiertas
        curva_mensual[fecha_ts.strftime("%Y-%m")] = round(patrimonio_hoy, 2)

    capital_final = round(efectivo, 2)
    retorno_total_pct = round(((capital_final - capital_inicial) / capital_inicial) * 100.0, 2)
    aciertos = sum(1 for _, _, r, _ in historial_cerradas if r >= TARGET_PCT_EXT - 0.01)

    resumen = {
        "capital_inicial": capital_inicial,
        "capital_final": capital_final,
        "retorno_total_pct": retorno_total_pct,
        "total_operaciones": len(historial_cerradas),
        "aciertos": aciertos,
        "win_rate_pct": round((aciertos / len(historial_cerradas)) * 100.0, 1) if historial_cerradas else 0.0,
        "curva_mensual": curva_mensual,
    }
    logging.info(
        f"SIMULACIÓN CARTERA ({fecha_inicio} a {fecha_fin} · {max_cupos} cupos): "
        f"US$ {capital_inicial:,.2f} -> US$ {capital_final:,.2f} ({retorno_total_pct:+.2f}%) · "
        f"{aciertos}/{len(historial_cerradas)} aciertos ({resumen['win_rate_pct']}%)"
    )
    return resumen

    conn.commit()
    conn.close()
