import datetime
import html
import io
import logging
import os
import re
import sqlite3
import urllib.parse
import feedparser
import pandas as pd
import requests
import yfinance as yf

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

DB_PATH = "noticias_vistas.db"
OUTPUT_HTML = "index.html"
THRESHOLD_PCT = 6.0  # Umbral +-6%
DIAS_HISTORICO = 30


def inicializar_db_historico():
    """Crea la tabla historico_diario dentro de noticias_vistas.db si no existe."""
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
    conn.commit()
    conn.close()


def obtener_tickers_sp500() -> list[dict]:
    """Obtiene la lista actualizada de empresas del S&P 500 desde Wikipedia con User-Agent."""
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
    sufijos = r"\b(Inc|Corp|Corporation|Company|Co|Ltd|PLC|Holdings|Group|Technologies|Systems|International|Class [ABC])\.?\b"
    limpio = re.sub(sufijos, "", nombre, flags=re.IGNORECASE)
    limpio = re.sub(r"[,.()]", "", limpio).strip()
    return re.sub(r"\s+", " ", limpio)


def buscar_noticia_en_db(ticker: str, nombre: str, noticias: list[dict]) -> dict | None:
    """Busca coincidencia estricta por ticker (palabra completa) o nombre de empresa."""
    patron_ticker = re.compile(rf"\b{re.escape(ticker)}\b")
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


def buscar_noticia_google_rss(ticker: str, nombre: str) -> dict | None:
    """Consulta el RSS público de Google News solo para explicar movimientos >= +-6%."""
    nombre_corto = limpiar_nombre_empresa(nombre)
    query = f'("{ticker}" OR "{nombre_corto}") stock when:2d'
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=en-US&gl=US&ceid=US:en"
    try:
        feed = feedparser.parse(url)
        if not feed.entries:
            return None
        # Priorizar medios financieros conocidos si aparecen en los primeros 5 resultados
        medios_top = ("yahoo", "cnbc", "reuters", "bloomberg", "marketwatch", "barron", "wsj", "seeking alpha")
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
) -> tuple[dict[str, int], list[dict], list[dict]]:
    """Guarda la rueda en SQLite y devuelve conteo de volatilidad + top over/under performers."""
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

    # Purga registros viejos (> 45 días de ruedas)
    cur.execute("""
        DELETE FROM historico_diario
        WHERE fecha NOT IN (
            SELECT DISTINCT fecha FROM historico_diario ORDER BY fecha DESC LIMIT 45
        )
    """)
    conn.commit()

    # Obtener últimas N ruedas disponibles (hasta DIAS_HISTORICO)
    cur.execute(
        "SELECT DISTINCT fecha FROM historico_diario ORDER BY fecha DESC LIMIT ?",
        (DIAS_HISTORICO,),
    )
    fechas = [row[0] for row in cur.fetchall()]
    num_ruedas = len(fechas)

    if not fechas:
        conn.close()
        return {}, [], []

    placeholders = ",".join("?" for _ in fechas)

    # Conteo de ruedas con |var_pct| >= 6% en el período (reincidencia volátil)
    cur.execute(
        f"""
        SELECT ticker, COUNT(*) as veces
        FROM historico_diario
        WHERE fecha IN ({placeholders}) AND ABS(var_pct) >= ?
        GROUP BY ticker
        """,
        (*fechas, THRESHOLD_PCT),
    )
    volatilidad_map = {row[0]: row[1] for row in cur.fetchall()}

    # Ranking acumulado de alpha y retorno compuesto aproximado
    cur.execute(
        f"""
        SELECT
            ticker,
            COUNT(*) as ruedas,
            SUM(var_pct) as suma_var,
            SUM(alpha) as suma_alpha,
            SUM(CASE WHEN alpha > 0 THEN 1 ELSE 0 END) as ruedas_ganadoras
        FROM historico_diario
        WHERE fecha IN ({placeholders})
        GROUP BY ticker
        HAVING ruedas >= ?
        """,
        (*fechas, max(1, num_ruedas // 2)),
    )
    rows = cur.fetchall()
    conn.close()

    ranking = [
        {
            "ticker": r[0],
            "ruedas": r[1],
            "suma_var": r[2],
            "suma_alpha": r[3],
            "ruedas_ganadoras": r[4],
            "volatil_veces": volatilidad_map.get(r[0], 0),
        }
        for r in rows
    ]

    overperformers = sorted(ranking, key=lambda x: x["suma_alpha"], reverse=True)[:10]
    underperformers = sorted(ranking, key=lambda x: x["suma_alpha"])[:10]
    return volatilidad_map, overperformers, underperformers


def generar_dashboard():
    inicializar_db_historico()
    logging.info("Descargando listado del S&P 500...")
    empresas = obtener_tickers_sp500()
    tickers = [e["ticker"] for e in empresas]
    meta_por_ticker = {e["ticker"]: e for e in empresas}

    tickers_descarga = tickers + ["^GSPC"]
    logging.info(f"Descargando cotizaciones diarias de {len(tickers)} acciones + ^GSPC...")
    data = yf.download(
        tickers_descarga, period="5d", interval="1d", group_by="ticker", progress=False, threads=True
    )

    # Calcular variación del índice S&P 500 (^GSPC)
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

    for t in tickers:
        try:
            df_t = data[t].dropna(subset=["Close"])
            if len(df_t) < 2:
                continue
            cierre_actual = float(df_t["Close"].iloc[-1])
            cierre_previo = float(df_t["Close"].iloc[-2])
            if cierre_previo == 0:
                continue
            var_pct = ((cierre_actual - cierre_previo) / cierre_previo) * 100.0
            if not fecha_rueda:
                fecha_rueda = df_t.index[-1].strftime("%Y-%m-%d")

            info = meta_por_ticker[t]
            noticia = buscar_noticia_en_db(t, info["nombre"], noticias)

            # Si varió +-6% o más y no había noticia en DB, buscar explicación puntual en Google News RSS
            if abs(var_pct) >= THRESHOLD_PCT and not noticia:
                noticia = buscar_noticia_google_rss(t, info["nombre"])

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

    volatilidad_map, overperformers, underperformers = guardar_historico_y_calcular_rankings(
        fecha_rueda, resultados, var_sp500
    )

    for r in resultados:
        r["volatil_veces"] = volatilidad_map.get(r["ticker"], 0)

    resultados.sort(key=lambda x: x["var_pct"], reverse=True)
    movers_6 = [r for r in resultados if abs(r["var_pct"]) >= THRESHOLD_PCT]
    movers_6.sort(key=lambda x: abs(x["var_pct"]), reverse=True)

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
):
    ahora_ar = (datetime.datetime.utcnow() - datetime.timedelta(hours=3)).strftime("%d/%m/%Y %H:%M ART")
    sp_clase = "up" if var_sp500 >= 0 else "down"
    sp_signo = "+" if var_sp500 >= 0 else ""

    # Tarjetas destacadas (+- 6% o más)
    if movers_6:
        cards_html = ""
        for item in movers_6:
            es_suba = item["var_pct"] >= 0
            clase = "up" if es_suba else "down"
            signo = "+" if es_suba else ""
            vol_badge = (
                f'<span class="vol-badge" title="Veces con ±6% en últimos {DIAS_HISTORICO} registros">⚡ Volátil ({item["volatil_veces"]}x)</span>'
                if item["volatil_veces"] >= 2
                else ""
            )
            noticia_html = ""
            if item["noticia"]:
                tit = html.escape(item["noticia"]["titulo"])
                url = html.escape(item["noticia"]["url"])
                noticia_html = f'<a class="news-pill" href="{url}" target="_blank">📰 {tit}</a>'
            cards_html += f"""
            <div class="alert-card {clase}">
                <div class="card-top">
                    <div>
                        <span class="ticker">{html.escape(item['ticker'])}</span>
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

    # Filas de Over / Under Performers
    def render_ranking_rows(lista: list[dict]) -> str:
        html_rows = ""
        for idx, r in enumerate(lista, 1):
            t = r["ticker"]
            nombre = meta_por_ticker.get(t, {}).get("nombre", t)
            clase = "up" if r["suma_alpha"] >= 0 else "down"
            vol_tag = f' <span class="vol-mini">⚡{r["volatil_veces"]}x</span>' if r["volatil_veces"] >= 2 else ""
            html_rows += f"""
            <tr>
                <td class="num muted">{idx}</td>
                <td><strong>{html.escape(t)}</strong>{vol_tag}<div class="sub-company">{html.escape(nombre)}</div></td>
                <td class="num">{r['suma_var']:+.2f}%</td>
                <td class="num {clase}"><strong>{r['suma_alpha']:+.2f}%</strong></td>
            </tr>
            """
        return html_rows

    ruedas_registradas = overperformers[0]["ruedas"] if overperformers else 1
    over_html = render_ranking_rows(overperformers)
    under_html = render_ranking_rows(underperformers)

    # Filas de tabla completa
    filas_html = ""
    for item in todos:
        es_suba = item["var_pct"] >= 0
        clase = "up" if es_suba else "down"
        alpha_clase = "up" if item["alpha"] >= 0 else "down"
        signo = "+" if es_suba else ""
        destacada = "row-highlight" if abs(item["var_pct"]) >= THRESHOLD_PCT else ""
        vol_tag = (
            f' <span class="vol-mini" title="Volátil ({item["volatil_veces"]}x)">⚡{item["volatil_veces"]}x</span>'
            if item["volatil_veces"] >= 2
            else ""
        )
        noticia_celda = "—"
        if item["noticia"]:
            tit = html.escape(item["noticia"]["titulo"])
            url = html.escape(item["noticia"]["url"])
            noticia_celda = f'<a href="{url}" target="_blank">{tit}</a>'

        filas_html += f"""
        <tr class="{destacada}" data-change="{item['var_pct']:.4f}" data-vol="{item['volatil_veces']}">
            <td><strong>{html.escape(item['ticker'])}</strong>{vol_tag}</td>
            <td>{html.escape(item['nombre'])}</td>
            <td class="sector-col">{html.escape(item['sector'])}</td>
            <td class="num">US$ {item['cierre']:.2f}</td>
            <td class="num {clase}"><strong>{signo}{item['var_pct']:.2f}%</strong></td>
            <td class="num {alpha_clase}">{item['alpha']:+.2f}%</td>
            <td class="news-col">{noticia_celda}</td>
        </tr>
        """

    pagina = f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Radar S&P 500 · Movers &amp; Alpha</title>
<style>
  :root {{
    --bg: #0d1117; --card: #161b22; --border: #30363d;
    --text: #e6edf3; --muted: #8b949e;
    --green: #3fb950; --green-bg: rgba(63,185,80,0.12);
    --red: #f85149; --red-bg: rgba(248,81,73,0.12);
    --amber: #d29922; --amber-bg: rgba(210,153,34,0.15);
  }}
  * {{ box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
  body {{ background: var(--bg); color: var(--text); margin: 0; padding: 20px; }}
  .container {{ max-width: 1200px; margin: 0 auto; }}
  header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; border-bottom: 1px solid var(--border); padding-bottom: 14px; margin-bottom: 24px; }}
  h1 {{ font-size: 1.5rem; margin: 0 0 4px 0; }}
  .subtitle {{ color: var(--muted); font-size: 0.88rem; }}
  .sp500-pill {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 10px 16px; display: flex; align-items: center; gap: 12px; }}
  .sp500-pill.up {{ border-color: rgba(63,185,80,0.45); background: var(--green-bg); }}
  .sp500-pill.down {{ border-color: rgba(248,81,73,0.45); background: var(--red-bg); }}
  .sp-label {{ font-size: 0.8rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.5px; }}
  .sp-val {{ font-size: 1.25rem; font-weight: 700; }}
  .sp-pts {{ font-size: 0.9rem; color: var(--muted); }}
  h2 {{ font-size: 1.12rem; margin: 0 0 14px 0; display: flex; align-items: center; gap: 8px; }}
  .badge {{ background: #21262d; border: 1px solid var(--border); padding: 2px 10px; border-radius: 12px; font-size: 0.82rem; }}
  .vol-badge {{ background: var(--amber-bg); color: var(--amber); border: 1px solid rgba(210,153,34,0.4); font-size: 0.72rem; font-weight: 600; padding: 2px 7px; border-radius: 10px; margin-left: 6px; vertical-align: middle; }}
  .vol-mini {{ color: var(--amber); font-size: 0.78rem; font-weight: 600; }}
  .alerts-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(270px, 1fr)); gap: 14px; margin-bottom: 32px; }}
  .alert-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; border-left: 4px solid var(--border); }}
  .alert-card.up {{ border-left-color: var(--green); background: linear-gradient(135deg, var(--green-bg), var(--card) 60%); }}
  .alert-card.down {{ border-left-color: var(--red); background: linear-gradient(135deg, var(--red-bg), var(--card) 60%); }}
  .card-top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }}
  .ticker {{ font-size: 1.18rem; font-weight: 700; }}
  .pct {{ font-size: 1.15rem; font-weight: 700; }}
  .up {{ color: var(--green); }}
  .down {{ color: var(--red); }}
  .muted {{ color: var(--muted); }}
  .company {{ font-weight: 500; margin-bottom: 4px; }}
  .sub-company {{ font-size: 0.78rem; color: var(--muted); }}
  .meta {{ color: var(--muted); font-size: 0.8rem; }}
  .news-pill {{ display: block; margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--border); color: #58a6ff; text-decoration: none; font-size: 0.82rem; line-height: 1.35; }}
  .news-pill:hover {{ text-decoration: underline; }}
  .empty-box {{ background: var(--card); border: 1px solid var(--border); padding: 16px; border-radius: 8px; color: var(--muted); margin-bottom: 28px; }}
  .rankings-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 16px; margin-bottom: 32px; }}
  .rank-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }}
  .rank-header {{ padding: 12px 14px; background: #1c2128; border-bottom: 1px solid var(--border); font-weight: 600; font-size: 0.95rem; display: flex; justify-content: space-between; }}
  .controls {{ display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; }}
  input, select {{ background: var(--card); color: var(--text); border: 1px solid var(--border); padding: 8px 12px; border-radius: 6px; font-size: 0.9rem; }}
  input {{ flex: 1; min-width: 200px; }}
  .table-wrap {{ overflow-x: auto; background: var(--card); border: 1px solid var(--border); border-radius: 10px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.88rem; }}
  th, td {{ padding: 9px 12px; text-align: left; border-bottom: 1px solid var(--border); }}
  th {{ background: #1c2128; color: var(--muted); font-weight: 600; }}
  td.num, th.num {{ text-align: right; white-space: nowrap; }}
  tr.row-highlight {{ background: rgba(255, 255, 255, 0.03); }}
  .news-col a {{ color: #58a6ff; text-decoration: none; }}
  .news-col a:hover {{ text-decoration: underline; }}
  @media (max-width: 760px) {{ .sector-col {{ display: none; }} }}
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>Radar S&amp;P 500 · Movimientos &amp; Alpha</h1>
      <div class="subtitle">Rueda: <strong>{fecha_rueda}</strong> · Actualizado: {ahora_ar}</div>
    </div>
    <div class="sp500-pill {sp_clase}">
      <div>
        <div class="sp-label">Benchmark S&amp;P 500</div>
        <div class="sp-pts">{cierre_sp500:,.2f} pts</div>
      </div>
      <div class="sp-val {sp_clase}">{sp_signo}{var_sp500:.2f}%</div>
    </div>
  </header>

  <h2>Movimientos extremos (±6% o más) <span class="badge">{len(movers_6)}</span></h2>
  <div class="alerts-grid">{cards_html}</div>

  <h2>Histórico Over / Under Performers <span class="badge">Acumulado {ruedas_registradas} rueda(s)</span></h2>
  <div class="rankings-grid">
    <div class="rank-card">
      <div class="rank-header"><span class="up">🚀 Top Overperformers vs S&amp;P 500</span><span class="muted">Alpha acum.</span></div>
      <table>
        <thead><tr><th class="num">#</th><th>Acción</th><th class="num">Retorno</th><th class="num">Alpha</th></tr></thead>
        <tbody>{over_html}</tbody>
      </table>
    </div>
    <div class="rank-card">
      <div class="rank-header"><span class="down">🔻 Top Underperformers vs S&amp;P 500</span><span class="muted">Alpha acum.</span></div>
      <table>
        <thead><tr><th class="num">#</th><th>Acción</th><th class="num">Retorno</th><th class="num">Alpha</th></tr></thead>
        <tbody>{under_html}</tbody>
      </table>
    </div>
  </div>

  <h2>Todas las acciones del S&amp;P 500 <span class="badge">{len(todos)}</span></h2>
  <div class="controls">
    <input type="text" id="search" placeholder="Filtrar por ticker, empresa o sector..." onkeyup="filtrar()">
    <select id="filterMode" onchange="filtrar()">
      <option value="all">Todas ({len(todos)})</option>
      <option value="up">Solo subas (&gt; 0%)</option>
      <option value="down">Solo bajas (&lt; 0%)</option>
      <option value="ext">Solo ±6% o más ({len(movers_6)})</option>
      <option value="vol">Solo volátiles (⚡ 2x o más)</option>
    </select>
  </div>

  <div class="table-wrap">
    <table id="stocksTable">
      <thead>
        <tr>
          <th>Ticker</th>
          <th>Empresa</th>
          <th class="sector-col">Sector</th>
          <th class="num">Cierre</th>
          <th class="num">Variación</th>
          <th class="num">Alpha</th>
          <th>Noticia / Explicación</th>
        </tr>
      </thead>
      <tbody>{filas_html}</tbody>
    </table>
  </div>
</div>

<script>
function filtrar() {{
  const q = document.getElementById('search').value.toLowerCase();
  const mode = document.getElementById('filterMode').value;
  const rows = document.querySelectorAll('#stocksTable tbody tr');
  rows.forEach(row => {{
    const text = row.innerText.toLowerCase();
    const chg = parseFloat(row.getAttribute('data-change'));
    const vol = parseInt(row.getAttribute('data-vol') || '0', 10);
    let matchMode = true;
    if (mode === 'up') matchMode = chg > 0;
    else if (mode === 'down') matchMode = chg < 0;
    else if (mode === 'ext') matchMode = Math.abs(chg) >= 6.0;
    else if (mode === 'vol') matchMode = vol >= 2;
    row.style.display = (text.includes(q) && matchMode) ? '' : 'none';
  }});
}}
</script>
</body>
</html>
"""
    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(pagina)
    logging.info(f"Dashboard generado en {OUTPUT_HTML}")


if __name__ == "__main__":
    generar_dashboard()
