import datetime
import html
import io
import logging
import os
import re
import sqlite3
import pandas as pd
import requests
import yfinance as yf

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

DB_PATH = "noticias_vistas.db"
OUTPUT_HTML = "index.html"
THRESHOLD_PCT = 6.0  # Umbral +-6%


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
        ticker = str(row["Symbol"]).strip().replace(".", "-")  # Ej: BRK.B -> BRK-B para Yahoo
        empresas.append({
            "ticker": ticker,
            "nombre": str(row["Security"]).strip(),
            "sector": str(row["GICS Sector"]).strip(),
        })
    return empresas

def obtener_noticias_recientes(dias: int = 7) -> list[dict]:
    """Lee las últimas noticias guardadas en noticias_vistas.db para cruzarlas con movimientos."""
    if not os.path.exists(DB_PATH):
        return []
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT titulo, url, insertado_en FROM noticias_vistas ORDER BY insertado_en DESC LIMIT 250"
    )
    rows = cur.fetchall()
    conn.close()
    return [{"titulo": r[0] or "", "url": r[1] or "#", "fecha": r[2] or ""} for r in rows]


def buscar_noticia_relacionada(ticker: str, nombre: str, noticias: list[dict]) -> dict | None:
    """Busca si el ticker o la empresa apareció recientemente en tu radar."""
    palabra_clave = nombre.split()[0].replace(",", "").replace(".", "")
    patron_ticker = re.compile(rf"\b{re.escape(ticker)}\b", re.IGNORECASE)
    for n in noticias:
        titulo = n["titulo"]
        if patron_ticker.search(titulo) or (len(palabra_clave) >= 4 and palabra_clave.lower() in titulo.lower()):
            return n
    return None


def generar_dashboard():
    logging.info("Descargando listado del S&P 500...")
    empresas = obtener_tickers_sp500()
    tickers = [e["ticker"] for e in empresas]
    meta_por_ticker = {e["ticker"]: e for e in empresas}

    logging.info(f"Descargando cotizaciones diarias de {len(tickers)} acciones via yfinance...")
    data = yf.download(tickers, period="5d", interval="1d", group_by="ticker", progress=False, threads=True)

    noticias = obtener_noticias_recientes()
    resultados = []
    fecha_rueda = ""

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
            noticia = buscar_noticia_relacionada(t, info["nombre"], noticias)
            resultados.append({
                "ticker": t,
                "nombre": info["nombre"],
                "sector": info["sector"],
                "cierre": cierre_actual,
                "var_pct": var_pct,
                "noticia": noticia,
            })
        except Exception:
            continue

    resultados.sort(key=lambda x: x["var_pct"], reverse=True)
    movers_6 = [r for r in resultados if abs(r["var_pct"]) >= THRESHOLD_PCT]
    movers_6.sort(key=lambda x: abs(x["var_pct"]), reverse=True)

    logging.info(f"Procesadas {len(resultados)} acciones. Con variación >= +-6%: {len(movers_6)}")
    renderizar_html(resultados, movers_6, fecha_rueda)


def renderizar_html(todos: list[dict], movers_6: list[dict], fecha_rueda: str):
    ahora_ar = (datetime.datetime.utcnow() - datetime.timedelta(hours=3)).strftime("%d/%m/%Y %H:%M ART")

    # Tarjetas destacadas (+- 6% o más)
    if movers_6:
        cards_html = ""
        for item in movers_6:
            es_suba = item["var_pct"] >= 0
            clase = "up" if es_suba else "down"
            signo = "+" if es_suba else ""
            noticia_html = ""
            if item["noticia"]:
                tit = html.escape(item["noticia"]["titulo"])
                url = html.escape(item["noticia"]["url"])
                noticia_html = f'<a class="news-pill" href="{url}" target="_blank">📰 {tit}</a>'
            cards_html += f"""
            <div class="alert-card {clase}">
                <div class="card-top">
                    <span class="ticker">{html.escape(item['ticker'])}</span>
                    <span class="pct {clase}">{signo}{item['var_pct']:.2f}%</span>
                </div>
                <div class="company">{html.escape(item['nombre'])}</div>
                <div class="meta">Cierre: US$ {item['cierre']:.2f} · {html.escape(item['sector'])}</div>
                {noticia_html}
            </div>
            """
    else:
        cards_html = '<div class="empty-box">Ninguna acción del S&P 500 varió ±6% o más en la última rueda.</div>'

    # Filas de tabla completa
    filas_html = ""
    for item in todos:
        es_suba = item["var_pct"] >= 0
        clase = "up" if es_suba else "down"
        signo = "+" if es_suba else ""
        destacada = "row-highlight" if abs(item["var_pct"]) >= THRESHOLD_PCT else ""
        noticia_celda = "—"
        if item["noticia"]:
            tit = html.escape(item["noticia"]["titulo"])
            url = html.escape(item["noticia"]["url"])
            noticia_celda = f'<a href="{url}" target="_blank">{tit}</a>'

        filas_html += f"""
        <tr class="{destacada}" data-change="{item['var_pct']:.4f}">
            <td><strong>{html.escape(item['ticker'])}</strong></td>
            <td>{html.escape(item['nombre'])}</td>
            <td class="sector-col">{html.escape(item['sector'])}</td>
            <td class="num">US$ {item['cierre']:.2f}</td>
            <td class="num {clase}"><strong>{signo}{item['var_pct']:.2f}%</strong></td>
            <td class="news-col">{noticia_celda}</td>
        </tr>
        """

    pagina = f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Radar S&P 500 · Movers</title>
<style>
  :root {{
    --bg: #0d1117; --card: #161b22; --border: #30363d;
    --text: #e6edf3; --muted: #8b949e;
    --green: #3fb950; --green-bg: rgba(63,185,80,0.12);
    --red: #f85149; --red-bg: rgba(248,81,73,0.12);
  }}
  * {{ box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
  body {{ background: var(--bg); color: var(--text); margin: 0; padding: 20px; }}
  .container {{ max-width: 1150px; margin: 0 auto; }}
  header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; border-bottom: 1px solid var(--border); padding-bottom: 12px; margin-bottom: 24px; }}
  h1 {{ font-size: 1.5rem; margin: 0; }}
  .subtitle {{ color: var(--muted); font-size: 0.9rem; }}
  h2 {{ font-size: 1.15rem; margin: 0 0 14px 0; display: flex; align-items: center; gap: 8px; }}
  .badge {{ background: #21262d; border: 1px solid var(--border); padding: 2px 10px; border-radius: 12px; font-size: 0.85rem; }}
  .alerts-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 14px; margin-bottom: 32px; }}
  .alert-card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; border-left: 4px solid var(--border); }}
  .alert-card.up {{ border-left-color: var(--green); background: linear-gradient(135deg, var(--green-bg), var(--card) 60%); }}
  .alert-card.down {{ border-left-color: var(--red); background: linear-gradient(135deg, var(--red-bg), var(--card) 60%); }}
  .card-top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }}
  .ticker {{ font-size: 1.2rem; font-weight: 700; }}
  .pct {{ font-size: 1.15rem; font-weight: 700; }}
  .up {{ color: var(--green); }}
  .down {{ color: var(--red); }}
  .company {{ font-weight: 500; margin-bottom: 4px; }}
  .meta {{ color: var(--muted); font-size: 0.82rem; }}
  .news-pill {{ display: block; margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--border); color: #58a6ff; text-decoration: none; font-size: 0.82rem; line-height: 1.3; }}
  .empty-box {{ background: var(--card); border: 1px solid var(--border); padding: 16px; border-radius: 8px; color: var(--muted); }}
  .controls {{ display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; }}
  input, select {{ background: var(--card); color: var(--text); border: 1px solid var(--border); padding: 8px 12px; border-radius: 6px; font-size: 0.9rem; }}
  input {{ flex: 1; min-width: 200px; }}
  .table-wrap {{ overflow-x: auto; background: var(--card); border: 1px solid var(--border); border-radius: 10px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; }}
  th, td {{ padding: 10px 14px; text-align: left; border-bottom: 1px solid var(--border); }}
  th {{ background: #1c2128; color: var(--muted); font-weight: 600; }}
  td.num, th.num {{ text-align: right; white-space: nowrap; }}
  tr.row-highlight {{ background: rgba(255, 255, 255, 0.03); }}
  .news-col a {{ color: #58a6ff; text-decoration: none; }}
  .news-col a:hover {{ text-decoration: underline; }}
  @media (max-width: 700px) {{ .sector-col {{ display: none; }} }}
</style>
</head>
<body>
<div class="container">
  <header>
    <h1>Radar S&amp;P 500 · Movimientos Diarios</h1>
    <div class="subtitle">Rueda: <strong>{fecha_rueda}</strong> · Actualizado: {ahora_ar}</div>
  </header>

  <h2>Movimientos extremos (±6% o más) <span class="badge">{len(movers_6)}</span></h2>
  <div class="alerts-grid">{cards_html}</div>

  <h2>Todas las acciones del S&amp;P 500 <span class="badge">{len(todos)}</span></h2>
  <div class="controls">
    <input type="text" id="search" placeholder="Filtrar por ticker, empresa o sector..." onkeyup="filtrar()">
    <select id="filterMode" onchange="filtrar()">
      <option value="all">Todas ({len(todos)})</option>
      <option value="up">Solo subas (&gt; 0%)</option>
      <option value="down">Solo bajas (&lt; 0%)</option>
      <option value="ext">Solo ±6% o más ({len(movers_6)})</option>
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
          <th>Noticia en tu Radar</th>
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
    let matchMode = true;
    if (mode === 'up') matchMode = chg > 0;
    else if (mode === 'down') matchMode = chg < 0;
    else if (mode === 'ext') matchMode = Math.abs(chg) >= 6.0;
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
