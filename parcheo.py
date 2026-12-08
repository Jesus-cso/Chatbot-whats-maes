import re

RUTA = "asistente_core.py"
s = open(RUTA, encoding="utf-8", newline="").read()
crlf = "\r\n" in s
s = s.replace("\r\n", "\n")

if "GOOGLE_DOC_REF" in s:
    raise SystemExit("Este archivo ya tiene el parche.")

def reemplazar(viejo, nuevo):
    global s
    if viejo not in s:
        raise SystemExit("No encontré este fragmento:\n" + viejo[:80])
    s = s.replace(viejo, nuevo, 1)

# 1. imports
reemplazar("import re\nimport time\n", "import re\nimport threading\nimport time\n")
reemplazar("from dotenv import load_dotenv\n", "import requests\nfrom dotenv import load_dotenv\n")

# 2. configuración
reemplazar('CARPETA_BASE = BASE_DIR / "documentos"\n', r'''CARPETA_BASE = BASE_DIR / "documentos"

# Documento de Google Docs que sirve como fuente principal de información.
# Debe estar compartido como "Cualquier persona con el enlace -> Lector".
GOOGLE_DOC_REF = (
    os.getenv("GOOGLE_DOC_ID")
    or os.getenv("GOOGLE_DOC_URL")
    or "1WS26qNtVI_WlHdN2zy525d_-qILWe7fS3fX-AAuratQ"
).strip()
GOOGLE_DOC_TTL = _env_int("GOOGLE_DOC_TTL", 300, 0, 86400)  # segundos entre relecturas
''')

# 3. funciones del Google Doc y caché con caducidad
bloque = r'''def _id_google_doc(referencia):
    """Acepta el ID solo o la URL completa del documento."""
    m = re.search(r"/d/([A-Za-z0-9_-]+)", referencia or "")
    return m.group(1) if m else (referencia or "").strip()


_doc_lock = threading.Lock()
_doc_cache = {"texto": "", "momento": 0.0}


def _descargar_google_doc():
    """Descarga el Google Doc como texto plano. Devuelve '' si falla."""
    doc_id = _id_google_doc(GOOGLE_DOC_REF)
    if not doc_id:
        return ""
    url = f"https://docs.google.com/document/d/{doc_id}/export?format=txt"
    try:
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        tipo = r.headers.get("Content-Type", "").lower()
        texto = r.content.decode("utf-8-sig", errors="replace")
        if "text/html" in tipo or texto.lstrip().lower().startswith("<!doctype"):
            log.error(
                "El Google Doc no es público: compártelo como "
                "'Cualquier persona con el enlace' (Lector)."
            )
            return ""
        return texto
    except Exception:
        log.exception("No se pudo descargar el Google Doc")
        return ""


def obtener_texto_google_doc():
    """Texto del Google Doc con caché temporal; si falla usa la última copia buena."""
    ahora = time.time()
    with _doc_lock:
        vigente = _doc_cache["texto"] and ahora - _doc_cache["momento"] < GOOGLE_DOC_TTL
        if vigente:
            return _doc_cache["texto"]
        nuevo = _descargar_google_doc()
        if nuevo.strip():
            _doc_cache["texto"], _doc_cache["momento"] = nuevo, ahora
        elif _doc_cache["texto"]:
            log.warning("Se usa la última copia buena del Google Doc.")
            _doc_cache["momento"] = ahora - GOOGLE_DOC_TTL + 30  # reintenta en ~30 s
        return _doc_cache["texto"]


def _cache_ttl(segundos):
    """Como lru_cache, pero cada resultado caduca; así los cambios del Doc se aplican solos."""
    def decorador(fn):
        guardado = {}
        lock = threading.Lock()

        def envoltura(*args):
            ahora = time.time()
            with lock:
                if args in guardado and ahora - guardado[args][0] < segundos:
                    return guardado[args][1]
            valor = fn(*args)
            with lock:
                guardado[args] = (ahora, valor)
            return valor

        def limpiar():
            with lock:
                guardado.clear()

        envoltura.cache_clear = limpiar
        return envoltura
    return decorador


def _leer_documento(ruta):'''
reemplazar("def _leer_documento(ruta):", bloque)

# 4. cargar_contexto con el Google Doc primero
reemplazar("@lru_cache(maxsize=4)\ndef cargar_contexto_documentos(rol):",
           "@_cache_ttl(max(GOOGLE_DOC_TTL, 1))\ndef cargar_contexto_documentos(rol):")
reemplazar("    documentos = []\n    for subcarpeta in CARPETAS_POR_ROL[rol]:",
           r'''    documentos = []
    texto_doc = obtener_texto_google_doc()
    if texto_doc.strip():
        documentos.append(f"\n[Documento: Información oficial MGIE (Google Docs)]\n{texto_doc}")

    for subcarpeta in CARPETAS_POR_ROL[rol]:''')

# 5. instrucciones con caducidad
reemplazar("@lru_cache(maxsize=4)\ndef construir_instrucciones(rol):",
           "@_cache_ttl(max(GOOGLE_DOC_TTL, 1))\ndef construir_instrucciones(rol):")

if crlf:
    s = s.replace("\n", "\r\n")
open(RUTA, "w", encoding="utf-8", newline="").write(s)
print("Parche aplicado correctamente.")