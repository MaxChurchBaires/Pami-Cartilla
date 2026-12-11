"""Ubica en el mapa cada lugar de la cartilla a partir de su dirección (no usa las coordenadas de PAMI).

- CABA: normalizador de la Ciudad (USIG). Además devuelve barrio y comuna.
- Resto del país: API Georef del Estado nacional, por lotes chicos y respetando su cupo
  (40 consultas por minuto, 2000 por hora, 10000 por día para usuarios fuera de la APN;
  cada dirección de un lote cuenta como una consulta).
- Si la dirección no se encuentra, se usa el centro de la localidad, buscado en la base completa
  de localidades de Georef (se descarga una vez y no consume cupo de consultas por dirección).
  Queda marcado como 'localidad' (ubicación aproximada). Si tampoco, 'sin_ubicar'.

El avance se guarda después de cada lote: si se corta o se agota el cupo del día,
volver a correr el comando sigue desde donde quedó.

Uso:
    python -m cartilla.geocodificar                 # solo lo que falta o cambió
    python -m cartilla.geocodificar --provincia 4   # solo Córdoba
    python -m cartilla.geocodificar --reintentar    # vuelve a probar lo aproximado o sin ubicar
    python -m cartilla.geocodificar --sin-georef    # solo USIG (CABA) y centro de localidad
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import difflib
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from .comun import (CABA, DB_POR_DEFECTO, PROVINCIAS, RAIZ, conectar, direccion_para_geocodificar,
                    localidad_principal, normalizar)

GEOREF = "https://apis.datos.gob.ar/georef/api/v2.0"
USIG_NORMALIZAR = "https://servicios.usig.buenosaires.gob.ar/normalizar/"
USIG_DATOS_UTILES = "https://ws.usig.buenosaires.gob.ar/datos_utiles"
LOCALIDADES_CACHE = RAIZ / "datos" / "georef_localidades.json"
log = logging.getLogger("geocodificar")


class Limite(Exception):
    """El servicio respondió 429 (demasiadas consultas)."""

    def __init__(self, espera: float):
        super().__init__(f"429, reintentar en {espera:.0f} s")
        self.espera = espera


class CupoAgotado(Exception):
    pass


class Cupo:
    """Lleva la cuenta de consultas a Georef por minuto, hora y día, con un margen de seguridad.
    El conteo del día se guarda en la base, así sobrevive si se corta el proceso."""

    def __init__(self, con, por_minuto=36, por_hora=1900, por_dia=9500, reloj=time.monotonic, dormir=time.sleep):
        self.con, self.lim = con, {"minuto": (60, por_minuto), "hora": (3600, por_hora)}
        self.por_dia, self.reloj, self.dormir = por_dia, reloj, dormir
        self.hist: collections.deque[tuple[float, int]] = collections.deque()

    def _clave_dia(self):
        return "georef_" + dt.date.today().isoformat()

    def usado_hoy(self) -> int:
        f = self.con.execute("SELECT valor FROM meta WHERE clave=?", (self._clave_dia(),)).fetchone()
        return int(f[0]) if f else 0

    def tamano_lote(self) -> int:
        return self.lim["minuto"][1]

    def esperar(self, n: int):
        if self.usado_hoy() + n > self.por_dia:
            raise CupoAgotado(f"Se usaron {self.usado_hoy()} de {self.por_dia} consultas de hoy.")
        for ventana, maximo in self.lim.values():
            while True:
                ahora = self.reloj()
                usados = [(ts, k) for ts, k in self.hist if ahora - ts < ventana]
                if not usados or sum(k for _, k in usados) + n <= maximo:
                    break
                espera = ventana - (ahora - usados[0][0]) + 0.5   # hasta que salga el más viejo
                if espera > 30:
                    log.info("Respetando el cupo de Georef: espero %.0f s", espera)
                self.dormir(espera)
        self.hist.append((self.reloj(), n))
        while self.hist and self.reloj() - self.hist[0][0] > 3600:
            self.hist.popleft()
        self.con.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)", (self._clave_dia(), str(self.usado_hoy() + n)))
        self.con.commit()


class Http:
    """requests con caché en la base, reintentos y una pausa mínima entre llamadas."""

    def __init__(self, con, pausa: float = 0.2, sesion: requests.Session | None = None, dormir=time.sleep):
        self.con, self.pausa, self.dormir = con, pausa, dormir
        self.s = sesion or requests.Session()
        self.s.headers["User-Agent"] = "cartilla-geolocalizada/1.1 (prototipo sin fines de lucro)"
        self._lock = threading.Lock()   # la conexión SQLite se comparte entre hilos

    def _cache(self, clave):
        with self._lock:
            fila = self.con.execute("SELECT respuesta FROM geocache WHERE clave=?", (clave,)).fetchone()
        return json.loads(fila[0]) if fila else None

    def _guardar(self, clave, datos):
        with self._lock:
            self.con.execute("INSERT OR REPLACE INTO geocache VALUES(?,?,?)",
                             (clave, json.dumps(datos, ensure_ascii=False), dt.date.today().isoformat()))

    def en_cache(self, metodo, url, params=None, cuerpo=None):
        return self._cache(json.dumps([metodo, url, params, cuerpo], sort_keys=True, ensure_ascii=False))

    def pedir(self, metodo: str, url: str, *, params=None, cuerpo=None, cachear=True, timeout=90):
        """Devuelve el JSON. Con 429 lanza Limite (quien llama decide cuánto esperar)."""
        clave = json.dumps([metodo, url, params, cuerpo], sort_keys=True, ensure_ascii=False)
        if cachear and (c := self._cache(clave)) is not None:
            return c
        for intento in range(1, 5):
            try:
                self.dormir(self.pausa)
                r = self.s.request(metodo, url, params=params, json=cuerpo, timeout=timeout)
                if r.status_code == 429:
                    try:
                        espera = float(r.headers.get("Retry-After", 65))
                    except ValueError:
                        espera = 65.0
                    raise Limite(espera)
                if r.status_code in (500, 502, 503, 504):
                    raise requests.HTTPError(f"HTTP {r.status_code}")
                if r.status_code == 400:
                    return {"error": r.text[:500], "status": 400}
                r.raise_for_status()
                try:
                    datos = r.json()
                except ValueError:
                    datos = {"error": r.text[:200]}
                if cachear:
                    self._guardar(clave, datos)
                return datos
            except requests.RequestException as e:
                if intento == 4:
                    log.warning("Sin respuesta de %s: %s", url, e)
                    return {"error": str(e)}
                self.dormir(2 ** intento)


def parecido(a: str, b: str) -> bool:
    a, b = normalizar(a), normalizar(b)
    return bool(a and b) and (a in b or b in a or difflib.SequenceMatcher(None, a, b).ratio() > 0.75)


# ---------- CABA: USIG (sin cupo publicado; igual va con pausa) ----------

def usig(http: Http, texto: str) -> dict | None:
    datos = _con_reintento_429(lambda: http.pedir("GET", USIG_NORMALIZAR, params={
        "direccion": f"{texto}, caba", "geocodificar": "TRUE", "srid": "4326", "maxOptions": "1"}), http)
    cand = [d for d in (datos or {}).get("direccionesNormalizadas") or [] if d.get("coordenadas")]
    if not cand:
        return None
    d = cand[0]
    res = {"lat": float(d["coordenadas"]["y"]), "lng": float(d["coordenadas"]["x"]), "precision": "direccion",
           "fuente": "usig", "normalizada": d.get("direccion"), "barrio": None, "comuna": None}
    if d.get("tipo") == "calle_altura":
        du = _con_reintento_429(lambda: http.pedir("GET", USIG_DATOS_UTILES, params={
            "calle": d["nombre_calle"], "altura": d["altura"]}), http)
        if isinstance(du, dict) and du.get("barrio"):
            res["barrio"], res["comuna"] = du["barrio"].title().replace(" Del ", " del "), du.get("comuna")
    return res


def _con_reintento_429(fn, http: Http, intentos: int = 5):
    for i in range(intentos):
        try:
            return fn()
        except Limite as e:
            if i == intentos - 1:
                raise
            log.info("Servicio saturado (429): espero %.0f s", e.espera)
            http.dormir(e.espera)


# ---------- Resto del país: Georef por lotes chicos ----------

def georef_lote(http: Http, cupo: Cupo, consultas: list[dict]) -> list[list[dict]]:
    """POST /direcciones. Cada consulta del lote cuenta para el cupo."""
    cuerpo = {"direcciones": consultas}
    if (c := http.en_cache("POST", f"{GEOREF}/direcciones", None, cuerpo)) is not None and "resultados" in c:
        return [r.get("direcciones") or [] for r in c["resultados"]]
    for intento in range(1, 6):
        cupo.esperar(len(consultas))
        try:
            datos = http.pedir("POST", f"{GEOREF}/direcciones", cuerpo=cuerpo)
        except Limite as e:
            # El servidor cuenta distinto que nosotros (u otro proceso usa la misma IP): esperar y reintentar.
            espera = max(e.espera, 60) * intento
            log.warning("Georef respondió 429; espero %.0f s (intento %d de 5)", espera, intento)
            http.dormir(espera)
            continue
        if isinstance(datos, dict) and "resultados" in datos:
            return [r.get("direcciones") or [] for r in datos["resultados"]]
        if isinstance(datos, dict) and datos.get("status") == 400 and len(consultas) > 1:
            # Una consulta inválida tumba el lote: se parte en dos para aislarla.
            m = len(consultas) // 2
            return georef_lote(http, cupo, consultas[:m]) + georef_lote(http, cupo, consultas[m:])
        log.warning("Georef no devolvió resultados para un lote: %s", str(datos)[:200])
        return [[] for _ in consultas]
    raise CupoAgotado("Georef sigue respondiendo 429 después de 5 intentos.")


def _punto(r: dict) -> tuple[float, float] | None:
    u = r.get("ubicacion") or r.get("centroide") or {}
    if u.get("lat") is None or u.get("lon") is None:
        return None
    return float(u["lat"]), float(u["lon"])


def _resultado(r: dict, p) -> dict:
    return {"lat": p[0], "lng": p[1], "precision": "direccion", "fuente": "georef",
            "normalizada": r.get("nomenclatura"), "barrio": None, "comuna": None}


def georef_direcciones(http: Http, cupo: Cupo, claves: list[tuple], al_terminar) -> None:
    """claves: (consulta, indec, departamento, localidad). Para cada lote:
    1) con el partido/departamento de PAMI como filtro;
    2) lo que falta, sin ese filtro, aceptado solo si cae en un partido o localidad parecidos
       (en el interior hay muchas 'Calle 9 829' en pueblos distintos de la misma provincia).
    al_terminar(clave, resultado|None) se llama apenas cada clave queda resuelta, para guardar el avance."""
    n = cupo.tamano_lote()
    segunda: list[tuple] = []

    def q(k, con_depto):
        d = {"direccion": k[0], "provincia": k[1], "max": 1}
        if con_depto and k[2] and k[1] != "02":   # en CABA los "departamentos" de Georef son comunas
            d["departamento"] = k[2]
        return d

    def vaciar_segunda(forzar=False):
        while len(segunda) >= n or (forzar and segunda):
            lote = [segunda.pop(0) for _ in range(min(n, len(segunda)))]
            for k, res in zip(lote, georef_lote(http, cupo, [q(k, False) for k in lote])):
                ok = None
                if res and (p := _punto(res[0])):
                    r = res[0]
                    donde = f"{(r.get('departamento') or {}).get('nombre', '')} {(r.get('localidad_censal') or {}).get('nombre', '')}"
                    if k[1] == "02" or parecido(k[2], donde) or parecido(k[3], donde):
                        ok = _resultado(r, p)
                al_terminar(k, ok)

    for i in range(0, len(claves), n):
        lote = claves[i:i + n]
        for k, res in zip(lote, georef_lote(http, cupo, [q(k, True) for k in lote])):
            if res and (p := _punto(res[0])):
                al_terminar(k, _resultado(res[0], p))
            elif k[2] and k[1] != "02":
                segunda.append(k)          # vale la pena probar sin el filtro de partido
            else:
                al_terminar(k, None)
        vaciar_segunda()
        hechas = min(i + n, len(claves))
        if hechas % (n * 10) < n or hechas == len(claves):
            log.info("Georef: %d/%d direcciones (cupo usado hoy: %d)", hechas, len(claves), cupo.usado_hoy())
    vaciar_segunda(forzar=True)


# ---------- Centro de la localidad (base completa de Georef, una sola descarga) ----------

class Localidades:
    def __init__(self, http: Http, ruta=LOCALIDADES_CACHE):
        self.indice: dict[str, list[dict]] = collections.defaultdict(list)
        datos = None
        if ruta.exists() and (time.time() - ruta.stat().st_mtime) < 90 * 86400:
            datos = json.loads(ruta.read_text(encoding="utf-8"))
        if datos is None:
            log.info("Descargando la base de localidades de Georef (una vez)…")
            d = _con_reintento_429(lambda: http.pedir("GET", f"{GEOREF}/localidades.json", cachear=False, timeout=300), http)
            datos = d.get("localidades") if isinstance(d, dict) else d
            if not isinstance(datos, list) or not datos:
                log.info("La descarga completa no respondió; pido las localidades provincia por provincia.")
                datos = []
                for _, indec in PROVINCIAS.values():
                    d = _con_reintento_429(lambda: http.pedir("GET", f"{GEOREF}/localidades", cachear=False, params={
                        "provincia": indec, "max": 5000, "campos": "id,nombre,centroide,departamento,provincia"}), http)
                    datos += (d or {}).get("localidades") or []
            if datos:
                ruta.parent.mkdir(parents=True, exist_ok=True)
                ruta.write_text(json.dumps(datos, ensure_ascii=False), encoding="utf-8")
        for loc in datos or []:
            prov = str((loc.get("provincia") or {}).get("id", ""))
            p = _punto(loc)
            if prov and p:
                self.indice[prov].append({"n": normalizar(loc.get("nombre")), "nombre": loc.get("nombre"),
                                          "depto": normalizar((loc.get("departamento") or {}).get("nombre")), "p": p})
        log.info("Localidades cargadas: %d", sum(len(v) for v in self.indice.values()))

    def buscar(self, indec: str, localidad: str, departamento: str) -> dict | None:
        cands = self.indice.get(indec) or []
        nl, nd = normalizar(localidad), normalizar(departamento)
        if not nl or not cands:
            return None
        exactos = [c for c in cands if c["n"] == nl]
        if not exactos:
            cerca = difflib.get_close_matches(nl, list({c["n"] for c in cands}), n=3, cutoff=0.85)
            exactos = [c for c in cands if c["n"] in cerca]
        if not exactos:
            return None
        mejor = next((c for c in exactos if nd and parecido(nd, c["depto"])), exactos[0])
        return {"lat": mejor["p"][0], "lng": mejor["p"][1], "precision": "localidad", "fuente": "georef",
                "normalizada": mejor["nombre"], "barrio": None, "comuna": None}


# ---------- Orquestación ----------

def pendientes(con, provincia: int | None, reintentar: bool) -> list[dict]:
    sql = """SELECT l.id, l.direccion, l.localidad, l.departamento, l.provincia_id, g.consulta, g.precision
             FROM lugares l LEFT JOIN geo g ON g.lugar_id = l.id WHERE l.provincia_id IS NOT NULL"""
    args = []
    if provincia:
        sql += " AND l.provincia_id = ?"
        args.append(provincia)
    filas = []
    for r in con.execute(sql, args):
        consulta = direccion_para_geocodificar(r["direccion"])
        if r["consulta"] == consulta and not (reintentar and r["precision"] != "direccion"):
            continue  # ya ubicado con esta misma dirección
        filas.append({"id": r["id"], "consulta": consulta, "provincia_id": r["provincia_id"],
                      "indec": PROVINCIAS[r["provincia_id"]][1], "departamento": r["departamento"] or "",
                      "localidad": localidad_principal(r["localidad"])})
    return filas


def guardar(con, filas: list[dict], g: dict | None):
    hoy = dt.date.today().isoformat()
    g = g or {"lat": None, "lng": None, "precision": "sin_ubicar", "fuente": None,
              "normalizada": None, "barrio": None, "comuna": None}
    con.executemany("""INSERT OR REPLACE INTO geo(lugar_id, lat, lng, precision, fuente, normalizada, barrio,
                       comuna, consulta, actualizado) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    [(f["id"], g["lat"], g["lng"], g["precision"], g["fuente"], g["normalizada"], g["barrio"],
                      g["comuna"], f["consulta"], hoy) for f in filas])


def geocodificar(con, provincia: int | None = None, reintentar: bool = False, hilos_usig: int = 3,
                 http: Http | None = None, cupo: Cupo | None = None, usar_georef: bool = True,
                 localidades: Localidades | None = None) -> dict:
    http = http or Http(con)
    cupo = cupo or Cupo(con)
    filas = pendientes(con, provincia, reintentar)
    conteo = {"direccion": 0, "localidad": 0, "sin_ubicar": 0, "pendientes": 0}
    if not filas:
        return conteo
    # Muchos lugares comparten dirección (hospitales, centros): se consulta una vez por dirección.
    grupos: dict[tuple, list[dict]] = collections.defaultdict(list)
    for f in filas:
        grupos[(f["consulta"], f["indec"], f["departamento"], f["localidad"])].append(f)
    caba = [k for k in grupos if k[1] == "02"]
    resto = [k for k in grupos if k[1] != "02"]
    log.info("Por ubicar: %d lugares (%d direcciones distintas en CABA, %d en el resto del país)",
             len(filas), len(caba), len(resto))
    _loc: list[Localidades] = [localidades] if localidades else []

    def locs():
        if not _loc:
            _loc.append(Localidades(http))
        return _loc[0]

    def cerrar(k, g):
        """Resuelve una dirección: si no se encontró, centro de la localidad. Guarda enseguida."""
        if g is None:
            g = locs().buscar(k[1], k[3], k[2])
        guardar(con, grupos[k], g)
        conteo[g["precision"] if g else "sin_ubicar"] += len(grupos[k])

    sin_usig = []
    if caba:
        def una(k):
            try:
                return k, usig(http, k[0])
            except Exception as e:  # una dirección rara no frena el resto
                log.warning("USIG falló con %r: %s", k[0], e)
                return k, None
        with ThreadPoolExecutor(hilos_usig) as ex:
            for n, (k, g) in enumerate(ex.map(una, caba), 1):
                if g:
                    cerrar(k, g)
                else:
                    sin_usig.append(k)
                if n % 200 == 0:
                    con.commit()
                    log.info("CABA: %d/%d", n, len(caba))
        con.commit()

    por_georef = sin_usig + resto
    try:
        if usar_georef and por_georef:
            hoy_libre = cupo.por_dia - cupo.usado_hoy()
            log.info("Georef: %d direcciones; cupo disponible hoy ≈ %d consultas (la segunda pasada suma más).",
                     len(por_georef), hoy_libre)
            georef_direcciones(http, cupo, por_georef, lambda k, g: (cerrar(k, g), con.commit()))
        else:
            for k in por_georef:
                cerrar(k, None)
            con.commit()
    except CupoAgotado as e:
        con.commit()
        faltan = sum(len(v) for k, v in grupos.items()
                     if not con.execute("SELECT 1 FROM geo WHERE lugar_id=? AND consulta=?",
                                        (v[0]["id"], k[0])).fetchone())
        conteo["pendientes"] = faltan
        log.warning("%s Quedan %d lugares: volvé a correr el comando más tarde (mañana, si se agotó el cupo diario). "
                    "Lo ya ubicado quedó guardado.", e, faltan)
    return conteo


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(DB_POR_DEFECTO))
    ap.add_argument("--provincia", type=int, choices=sorted(PROVINCIAS))
    ap.add_argument("--reintentar", action="store_true", help="vuelve a probar lo aproximado o sin ubicar")
    ap.add_argument("--sin-georef", action="store_true",
                    help="no consulta direcciones en Georef: fuera de CABA usa el centro de la localidad")
    ap.add_argument("--por-minuto", type=int, default=36, help="consultas a Georef por minuto (límite oficial: 40)")
    ap.add_argument("--por-dia", type=int, default=9500, help="consultas a Georef por día (límite oficial: 10000)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    con = conectar(a.db)
    cupo = Cupo(con, por_minuto=a.por_minuto, por_dia=a.por_dia)
    log.info("Resultado: %s", geocodificar(con, a.provincia, a.reintentar, cupo=cupo, usar_georef=not a.sin_georef))


if __name__ == "__main__":
    main()
