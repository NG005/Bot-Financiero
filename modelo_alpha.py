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
TARGET_PCT = 10.0          # Take-Profit Tramo 1 (días 1 a 30): +10%
TARGET_PCT_EXT = 13.0      # Take-Profit Tramo 2 (días 31 a 90): +13%
DIAS_TRAMO_1 = 30          # Corte de cambio de objetivo
VENTANA_DIAS = 90          # Plazo máximo total: 90 días corridos (~63 ruedas)
MAX_SENALES_ACTIVAS = 10   # Cupo máximo de señales activas simultáneas en vivo
MAX_TIPO2_POR_CORTE = 2    # Máximo de señales Tipo 2 ultra-robustas por corte/día
MAX_MCAP_TIPO2 = 750e9     # Evita megacaps >750B en Tipo 2

# Parámetros del filtro estructural de Máximos Históricos (ATH) del S&P 500
TECHO_DIST_MAX_PCT = -2.0       # Bloquea siempre que S&P esté a menos de 2% del ATH
TECHO_RECIENTE_DIAS = 15        # Si marcó ATH en los últimos 15 días corridos...
TECHO_RECIENTE_MIN_CORR = -3.5  # ...exige al menos -3.5% de corrección antes de comprar
CUARENTENA_CAIDA_PCT = -4.5     # Si toca ATH reciente y cae >= 4.5% -> cuarentena
CUARENTENA_DIAS = 45            # Duración de cuarentena en días corridos
CAPITULACION_ESCAPE_PCT = -15.0 # Escape de cuarentena si cae >= 15% desde ATH y frena caída

SECTORES_EXCLUIDOS_TIPO2 = {"Utilities", "Consumer Staples", "Real Estate"}

# Revisión cada 3 días corridos sobre el período seleccionado (Jul–Oct 2026)
PERIODO_INICIO_AUDIT = "2026-07-01"
PERIODO_FIN_AUDIT = "2026-10-31"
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
    Evalúa la valuación del S&P 500 contra su Máximo Histórico (ATH):
    1. Zona de techo: dist_ath >= -2.0% -> BLOQUEADO (sin descuento macro, subiendo o girando).
    2. Techo reciente (<= 15d) sin corregir al menos -3.5% -> BLOQUEADO.
    3. Cuarentena post-techo: si cayó >= 4.5% desde un ATH reciente, bloquea 45 días corridos,
       SALVO que caiga >= 15% y frene (ret_3d > 0).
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

    # 1. Bloqueo estricto en zona de techo (< 2% debajo del máximo histórico)
    if dist_ath_pct >= TECHO_DIST_MAX_PCT:
        return {
            "permitir": False,
            "estado": "TECHO_ATH",
            "motivo": f"S&P en techo ({dist_ath_pct:+.1f}% vs ATH, revisar en 3d)",
            "dist_ath": round(dist_ath_pct, 1),
        }

    # 2. Bloqueo tras techo muy reciente (<= 15d) que todavía no corrigió al menos -3.5%
    if dias_desde_ath <= TECHO_RECIENTE_DIAS and dist_ath_pct > TECHO_RECIENTE_MIN_CORR:
        return {
            "permitir": False,
            "estado": "TECHO_RECIENTE",
            "motivo": f"ATH hace {dias_desde_ath}d ({dist_ath_pct:+.1f}% vs ATH, revisar en 3d)",
            "dist_ath": round(dist_ath_pct, 1),
        }

    # 3. Cuarentena de 45 días tras romper -4.5% desde un máximo histórico reciente
    if dist_ath_pct <= CUARENTENA_CAIDA_PCT and dias_desde_ath <= CUARENTENA_DIAS:
        if dist_ath_pct <= CAPITULACION_ESCAPE_PCT and ret_3d_pct > 0.0:
            return {
                "permitir": True,
                "estado": "CAPITULACION_REBOTE",
                "motivo": f"Descuento ATH {dist_ath_pct:.1f}% · Rebote 3d +{ret_3d_pct:.1f}%",
                "dist_ath": round(dist_ath_pct, 1),
            }
        return {
            "permitir": False,
            "estado": "CUARENTENA_45D",
            "motivo": f"Cuarentena post-ATH ({dist_ath_pct:.1f}% vs ATH, día {dias_desde_ath}/{CUARENTENA_DIAS})",
            "dist_ath": round(dist_ath_pct, 1),
        }

    return {
        "permitir": True,
        "estado": "SALUDABLE",
        "motivo": f"S&P {dist_ath_pct:+.1f}% vs ATH · 1m: {ret_1m_pct:+.1f}%",
        "dist_ath": round(dist_ath_pct, 1),
    }


def _simular_trade_con_salida(rets_fut: pd.Series, fechas_fut: pd.DatetimeIndex, fecha_entrada: pd.Timestamp) -> dict:
    """
    Regla escalonada SIN Stop-Loss fijo:
    - Días 1 a 30: Take-Profit en +10%.
    - Días 31 a 90: Take-Profit en +13%.
    - Si no toca ninguno de los dos objetivos, cierra al valor del día 90.
    """
    max_ret = float(rets_fut.max())
    peor_dd = float(rets_fut.min())
    ret_fin_ventana = float(rets_fut.iloc[-1])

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

    return {
        "cumplio": cumplio_tp,
        "dias_obj": dias_obj,
        "target_usado": target_usado,
        "max_ret": max_ret,
        "peor_dd": peor_dd,
        "ret_fin": ret_fin_ventana,
        "ret_estrategia": round(retorno_estrategia, 2),
    }


def _diagnosticar_resultado(sim: dict, ret_sp: float) -> str:
    """Explica en lenguaje claro el resultado con regla +10% (<=30d) / +13% (31-90d) sin SL fijo."""
    if sim["cumplio"]:
        tramo = "Tramo 1 (+10%)" if sim["target_usado"] == TARGET_PCT else "Tramo 2 (+13%)"
        nota_dd = f" · aguantó {sim['peor_dd']:.1f}%" if sim["peor_dd"] <= -8.0 else ""
        return f"✅ {tramo} en {sim['dias_obj']}d{nota_dd} · Pico {sim['max_ret']:+.1f}%"
    if ret_sp <= -5.0 and sim["max_ret"] < 5.0:
        return f"❌ Arrastre mercado (S&P {ret_sp:.1f}% · cierre 90d: {sim['ret_fin']:+.1f}%)"
    if sim["max_ret"] >= 8.0:
        return f"⚠️ Se quedó corta (máx {sim['max_ret']:+.1f}%, cierre 90d: {sim['ret_fin']:+.1f}%)"
    return f"❌ Sin impulso en 90d (máx {sim['max_ret']:+.1f}%, cierre 90d: {sim['ret_fin']:+.1f}%)"


def calibrar_y_simular_cohortes(empresas_sp500: list[dict], guardar_en_db: bool = True) -> dict:
    """
    1. Calibra Tipo 1 y Tipo 2 (backtest 3 años) con el filtro estricto de ATH (< -2.0%) y cuarentena 45d.
    2. Simula cortes cada 3 días sobre el período elegido y guarda tanto el histórico como el resumen real del período.
    """
    tickers_sp500 = [e["ticker"] for e in empresas_sp500]
    sector_map = {e["ticker"]: e["sector"] for e in empresas_sp500}
    nombre_map = {e["ticker"]: e["nombre"] for e in empresas_sp500}

    logging.info("Descargando 3 años de cierres diarios + ^GSPC para calibración y revisión cada 3 días...")
    dl_list = list(set(tickers_sp500 + ["^GSPC"]))
    data = yf.download(dl_list, period="3y", interval="1d", progress=False, threads=True)["Close"]
    data = data.ffill().dropna(axis=1, thresh=450)

    if "^GSPC" not in data.columns:
        logging.warning("No se encontró ^GSPC en la descarga histórica.")
        return {}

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

    ruedas_ventana = 63  # ~90 días corridos
    total_filas = len(df_c)
    if total_filas < 280:
        return {}

    indices_eval = list(range(200, total_filas - ruedas_ventana, 5))

    # --- 1. CALIBRACIÓN HISTÓRICA TIPO 1 (3 AÑOS) ---
    params_t1 = {
        "caida_10d_max": -8.0,
        "rsi_max": 35.0,
        "rebote_1d": True,
        "piso_sma200": 0.85,
        "filtro_ath": "Bloqueo <2% ATH y cuarentena 45d si cae >=4.5% (escape -15%), revisión 3d",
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
            & (ind["ret_1d"].iloc[idx] > 0.0)
            & (df_c.iloc[idx] >= ind["sma200"].iloc[idx] * 0.85)
        )
        for tk in cond[cond].index.tolist():
            p_ent = float(df_c[tk].iloc[idx])
            futuro = df_c[tk].iloc[idx + 1 : idx + 1 + ruedas_ventana]
            if futuro.empty or p_ent <= 0:
                continue
            rets_fut = (futuro / p_ent - 1.0) * 100.0
            sim = _simular_trade_con_salida(rets_fut, futuro.index, fecha_ts)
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

    # --- 2. CALIBRACIÓN HISTÓRICA TIPO 2 (3 AÑOS) ---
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
        fecha_ts = df_c.index[idx]
        sp_pos = int(sp_series.index.get_indexer([fecha_ts], method="nearest")[0])
        salud = _evaluar_salud_indice_ath(sp_series, sp_pos)
        if not salud["permitir"]:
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
            sim = _simular_trade_con_salida(rets_fut, futuro.index, fecha_ts)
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

    # --- 3. SIMULACIÓN DE COHORTES CADA 3 DÍAS SOBRE EL PERÍODO ELEGIDO ---
    registros_cohortes = []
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
        if idx < 200 or idx + 15 >= total_filas:
            continue

        sp_idx_pos = int(sp_series.index.get_indexer([fecha_real_ts], method="nearest")[0])
        salud = _evaluar_salud_indice_ath(sp_series, sp_idx_pos)
        if not salud["permitir"]:
            logging.info(f"Corte {fecha_real_ts.strftime('%Y-%m-%d')} BLOQUEADO (revisa en 3d): {salud['motivo']}")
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

            if r10 <= -8.0 and rsi_v <= 35.0 and r1 > 0.0 and p_hoy >= s200 * 0.85:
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
                sim["ret_estrategia"],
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
            t1_df = df_res[df_res["estrategia"].str.startswith("TIPO 1")]
            t2_df = df_res[df_res["estrategia"].str.startswith("TIPO 2")]

            cur.execute(
                """
                INSERT OR REPLACE INTO resumen_periodo_audit (
                    id, periodo_label, total_picks, aciertos_tp, win_rate_real_pct, retorno_medio_pct,
                    t1_picks, t1_aciertos, t1_win_rate_pct, t1_retorno_medio_pct,
                    t2_picks, t2_aciertos, t2_win_rate_pct, t2_retorno_medio_pct, actualizado_en
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"{PERIODO_INICIO_AUDIT} a {PERIODO_FIN_AUDIT} (revisión cada 3d)",
                    int(len(df_res)),
                    int(df_res["cumplio"].sum()),
                    round(float(df_res["cumplio"].mean() * 100.0), 1),
                    round(float(df_res["ret_regla"].mean()), 2),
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
                f"RESUMEN REAL PERÍODO ({PERIODO_INICIO_AUDIT}..{PERIODO_FIN_AUDIT}): "
                f"{int(df_res['cumplio'].sum())}/{len(df_res)} ({df_res['cumplio'].mean()*100:.1f}% acierto real) "
                f"· Retorno medio: {df_res['ret_regla'].mean():+.2f}%"
            )

        conn.commit()
        conn.close()

    return {"tipo_1": mejor_t1, "tipo_2": mejor_t2}
