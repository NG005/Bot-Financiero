import datetime
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import time
import urllib.parse
import feedparser
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

DB_PATH = "noticias_vistas.db"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

MODELO_PRINCIPAL = "gemini-3.8-flash"
MODELO_FALLBACK = "gemini-3.8-flash-lite"

HEADERS_WEB = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

# Búsquedas dirigidas vía Google News RSS (acotadas a últimos 4 días)
QUERIES_GOOGLE_NEWS = [
    '("FIUBA" OR "Facultad de Ingeniería" UBA) (proyecto OR competencia OR club OR robótica OR aeroespacial OR intercambio OR beca OR charla OR seminario) when:4d',
    '("Centro Argentino de Ingenieros" OR "CAI") (ingeniería OR evento OR congreso OR charla OR visita OR premio) when:4d',
    '("feria de empleo" OR "feria laboral" OR "pasantías" OR "jóvenes profesionales") ("FIUBA" OR "UBA" OR "ingeniería" OR "ciencias económicas") when:4d',
    '("visita a planta" OR "visita técnica" OR "recorrida técnica" OR "charla técnica") ("ingeniería" OR "FIUBA" OR "UBA" OR "CAI") when:4d',
]

# Sitios institucionales a raspar directamente
SITIOS_DIRECTOS = [
    {"nombre": "FIUBA Noticias", "url": "https://www.fi.uba.ar/noticias", "base": "https://www.fi.uba.ar"},
    {"nombre": "FIUBA Internacionales", "url": "https://www.fi.uba.ar/investigacion/relaciones-internacionales", "base": "https://www.fi.uba.ar"},
    {"nombre": "FIUBA Bolsa Laboral", "url": "https://www.fi.uba.ar/graduados/bolsa-de-trabajo", "base": "https://www.fi.uba.ar"},
    {"nombre": "CAI Noticias", "url": "https://cai.org.ar/noticias/", "base": "https://cai.org.ar"},
]

def utc_now_str(delta_days: int = 0) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=delta_days)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

def inicializar_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS noticias_fiuba (
            id TEXT PRIMARY KEY,
            url TEXT,
            titulo TEXT,
            insertado_en TEXT NOT NULL
        )
    """)
    limite = utc_now_str(delta_days=-90)
    cur.execute("DELETE FROM noticias_fiuba WHERE insertado_en < ?", (limite,))
    conn.commit()
    conn.close()


def obtener_ids_vistos() -> set[str]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id FROM noticias_fiuba")
    ids = {row[0] for row in cur.fetchall()}
    conn.close()
    return ids


def guardar_vistas(items: list[dict]):
    if not items:
        return
    ahora = utc_now_str()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.executemany(
        "INSERT OR IGNORE INTO noticias_fiuba (id, url, titulo, insertado_en) VALUES (?, ?, ?, ?)",
        [(i["id"], i["url"], i["titulo"], ahora) for i in items],
    )
    conn.commit()
    conn.close()


def generar_id(url: str, titulo: str) -> str:
    base = (url.strip() or titulo.strip().lower()).encode("utf-8")
    return hashlib.sha256(base).hexdigest()[:32]


def recolectar_google_news() -> list[dict]:
    items = []
    for q in QUERIES_GOOGLE_NEWS:
        rss_url = f"https://news.google.com/rss/search?q={urllib.parse.quote(q)}&hl=es-419&gl=AR&ceid=AR:es-419"
        try:
            feed = feedparser.parse(rss_url)
            for entry in feed.entries[:12]:
                titulo = re.sub(r"\s+-\s+[^-]+$", "", entry.title).strip()
                fuente = entry.get("source", {}).get("title", "Noticias")
                items.append({
                    "id": generar_id(entry.link, titulo),
                    "titulo": titulo,
                    "resumen": BeautifulSoup(entry.get("summary", ""), "html.parser").get_text(" ", strip=True)[:280],
                    "url": entry.link,
                    "fuente": fuente,
                })
        except Exception as e:
            logging.warning(f"Error en Google News RSS ({q[:35]}...): {e}")
    return items


def recolectar_sitios_institucionales() -> list[dict]:
    items = []
    for sitio in SITIOS_DIRECTOS:
        try:
            resp = requests.get(sitio["url"], headers=HEADERS_WEB, timeout=20)
            if resp.status_code != 200:
                logging.warning(f"{sitio['nombre']} devolvió HTTP {resp.status_code}")
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            enlaces_vistos = set()

            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                texto = a.get_text(" ", strip=True)
                if len(texto) < 22 or len(texto) > 220:
                    continue
                if any(skip in href.lower() for skip in ("#", "javascript:", "mailto:", "login", "campus", "facebook", "instagram", "twitter", "linkedin", "youtube")):
                    continue

                url_completa = urllib.parse.urljoin(sitio["base"], href)
                if url_completa in enlaces_vistos or url_completa.rstrip("/") == sitio["url"].rstrip("/"):
                    continue
                enlaces_vistos.add(url_completa)

                # Buscar contexto cercano (párrafo o tarjeta contenedora)
                contenedor = a.find_parent(["article", "div", "li"])
                contexto = contenedor.get_text(" ", strip=True)[:300] if contenedor else texto

                items.append({
                    "id": generar_id(url_completa, texto),
                    "titulo": texto,
                    "resumen": contexto,
                    "url": url_completa,
                    "fuente": sitio["nombre"],
                })
        except Exception as e:
            logging.warning(f"Error scrapeando {sitio['nombre']}: {e}")
    return items


def curar_con_gemini(candidatas: list[dict]) -> list[dict]:
    if not candidatas or not GEMINI_API_KEY:
        return []

    client = genai.Client(api_key=GEMINI_API_KEY)
    payload_noticias = [
        {
            "idx": idx,
            "fuente": c["fuente"],
            "titulo": c["titulo"],
            "resumen": c["resumen"],
        }
        for idx, c in enumerate(candidatas)
    ]

   prompt = f"""Sos un curador de oportunidades y novedades para un estudiante de ingeniería de la FIUBA (UBA, Argentina).
Evaluá la siguiente lista de noticias/avisos y seleccioná ÚNICAMENTE los que encajen con alguno de estos 5 ejes:
1. "Clubes & Proyectos" -> Clubes estudiantiles, competencias, equipos de desarrollo (robótica, cohetería, racing, aeroespacial, IEEE, hackathons, proyectos FIUBA).
2. "CAI & Ingeniería" -> Eventos, charlas técnicas, seminarios abiertos, jornadas departamentales, congresos o premios del Centro Argentino de Ingenieros (CAI) o ingeniería argentina.
3. "Ferias & Pasantías" -> Ferias laborales, convocatorias de pasantías, programas de jóvenes profesionales o encuentros con empresas orientados a estudiantes de ingeniería o ciencias económicas en Argentina.
4. "Visitas a Plantas" -> Visitas técnicas a fábricas, centrales energéticas, obras de infraestructura o industrias.
5. "Intercambios & Becas" -> Convocatorias de movilidad internacional, intercambios (ARFITEC, ESCALA, convenios), doble titulación o becas académicas.

DESCARTÁ estrictamente:
- Trámites burocráticos internos (cortes de luz, cambio de horario de ventanilla, actas del Consejo Directivo, paros).
- Noticias políticas generales o policiales que solo mencionan "UBA" o "ingeniería" de pasada.
- Publicidades genéricas o cursos arancelados sin relación universitaria/institucional.

Devolvé ÚNICAMENTE un JSON válido con esta estructura (si ninguna sirve, devolvé {{"seleccionadas": []}}):
{{
  "seleccionadas": [
    {{
      "idx": 0,
      "categoria": "Ferias & Pasantías",
      "titulo_limpio": "Título claro y conciso en español",
      "bajada": "Resumen de 1 a 2 oraciones con fechas clave, requisitos o por qué importa."
    }}
  ]
}}

Candidatas:
{json.dumps(payload_noticias, ensure_ascii=False)}
"""

    for modelo in (MODELO_PRINCIPAL, MODELO_FALLBACK):
        for intento in range(1, 3):
            try:
                resp = client.models.generate_content(
                    model=modelo,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                    ),
                )
                data = json.loads(resp.text)
                seleccionadas = data.get("seleccionadas", [])
                resultado = []
                for s in seleccionadas:
                    idx = s.get("idx")
                    if isinstance(idx, int) and 0 <= idx < len(candidatas):
                        orig = candidatas[idx]
                        resultado.append({
                            "categoria": s.get("categoria", "Novedades FIUBA"),
                            "titulo": s.get("titulo_limpio", orig["titulo"]),
                            "bajada": s.get("bajada", ""),
                            "url": orig["url"],
                            "fuente": orig["fuente"],
                        })
                return resultado
            except Exception as e:
                logging.warning(f"Gemini ({modelo}) intento {intento} falló: {e}")
                time.sleep(5)
    return []


def enviar_telegram(noticias: list[dict]):
    if not noticias or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    iconos = {
        "Clubes & Proyectos": "🛠️",
        "CAI & Ingeniería": "🏛️",
        "Ferias de Empleo": "💼",
        "Visitas a Plantas": "🏭",
        "Intercambios & Becas": "✈️",
    }

    ahora_ar = (datetime.datetime.utcnow() - datetime.timedelta(hours=3)).strftime("%d/%m %H:%M")
    lineas = [f"🎓 <b>Radar FIUBA &amp; Ingeniería · {ahora_ar}</b>\n"]

    for n in noticias:
        cat = n["categoria"]
        ico = iconos.get(cat, "📌")
        tit = html.escape(n["titulo"])
        baj = html.escape(n["bajada"])
        fuente = html.escape(n["fuente"])
        url = html.escape(n["url"])
        lineas.append(
            f"{ico} <b>{html.escape(cat)}</b>\n"
            f"▪️ <a href=\"{url}\">{tit}</a> <i>({fuente})</i>\n"
            f"{baj}\n"
        )

    mensaje = "\n".join(lineas)
    # Telegram admite hasta 4096 caracteres por mensaje
    if len(mensaje) > 4000:
        mensaje = mensaje[:3990] + "\n..."

    url_tg = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(
        url_tg,
        json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": mensaje,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=20,
    )
    if resp.status_code == 200:
        logging.info(f"Mensaje enviado a Telegram con {len(noticias)} novedades FIUBA.")
    else:
        logging.error(f"Error Telegram HTTP {resp.status_code}: {resp.text}")


def main():
    inicializar_db()
    vistas = obtener_ids_vistos()

    recolectadas = recolectar_google_news() + recolectar_sitios_institucionales()
    # Deduplicar dentro de la misma corrida
    unicas = {}
    for item in recolectadas:
        if item["id"] not in vistas and item["id"] not in unicas:
            unicas[item["id"]] = item

    nuevas = list(unicas.values())
    logging.info(f"FIUBA | Recolectadas: {len(recolectadas)} | Nuevas sin ver: {len(nuevas)}")

    if not nuevas:
        return

    # Limitamos a 35 candidatas por corrida para mantener el prompt liviano
    lote = nuevas[:35]
    seleccionadas = curar_con_gemini(lote)
    logging.info(f"FIUBA | Curaduría Gemini: {len(seleccionadas)} relevantes de {len(lote)}")

    if seleccionadas:
        enviar_telegram(seleccionadas)

    # Guardamos todo el lote evaluado como visto para no re-evaluar ruido en la próxima corrida
    guardar_vistas(lote)


if __name__ == "__main__":
    main()
