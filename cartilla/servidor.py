"""Backend chico (FastAPI) que sirve la cartilla por partes y la página.

    uvicorn cartilla.servidor:app --port 8000
    # o:  python -m cartilla.servidor

Variables de entorno: CARTILLA_DB (ruta a la base), CARTILLA_CORS (orígenes permitidos, separados por coma).
"""
from __future__ import annotations

import math
import os
import sqlite3
import threading
from functools import lru_cache
from pathlib import Path

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .comun import CABA, DB_POR_DEFECTO, PROVINCIAS, RAIZ, conectar, normalizar

WEB = RAIZ / "web"
DB = Path(os.environ.get("CARTILLA_DB", DB_POR_DEFECTO))
POR_PAGINA_MAX = 100
PUNTOS_MAX = 20000

app = FastAPI(title="Cartilla PAMI geolocalizada", docs_url="/api/docs", openapi_url="/api/openapi.json")
if os.environ.get("CARTILLA_CORS"):
    app.add_middleware(CORSMiddleware, allow_origins=os.environ["CARTILLA_CORS"].split(","), allow_methods=["GET"])

_local = threading.local()


def _haversine(lat1, lng1, lat2, lng2):
    if None in (lat1, lng1, lat2, lng2):
        return None
    r = math.radians
    h = math.sin(r(lat2 - lat1) / 2) ** 2 + math.cos(r(lat1)) * math.cos(r(lat2)) * math.sin(r(lng2 - lng1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def db() -> sqlite3.Connection:
    """Una conexión de solo lectura por hilo."""
    con = getattr(_local, "con", None)
    if con is None:
        if not DB.exists():
            conectar(DB).close()  # crea una base vacía para que la API responda
        con = sqlite3.connect(DB, check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only = ON")
        con.create_function("dist", 4, _haversine, deterministic=True)
        _local.con = con
    return con


ZONA = "CASE WHEN l.provincia_id = 1 THEN g.barrio ELSE l.departamento END"


def _filtros(provincia: int, servicio: int | None, categoria: int | None, zona: str | None, q: str | None,
             lat: float | None, lng: float | None, radio: int | None):
    where = ["l.provincia_id = ?"]
    args: list = [provincia]
    if servicio:
        where.append("EXISTS (SELECT 1 FROM lugar_servicio x WHERE x.lugar_id = l.id AND x.servicio_id = ?)")
        args.append(servicio)
    elif categoria:
        where.append("""EXISTS (SELECT 1 FROM lugar_servicio x JOIN servicios s ON s.id = x.servicio_id
                        WHERE x.lugar_id = l.id AND s.categoria_id = ?)""")
        args.append(categoria)
    else:
        where.append("EXISTS (SELECT 1 FROM lugar_servicio x WHERE x.lugar_id = l.id)")
    if zona:
        where.append(f"{ZONA} = ?")
        args.append(zona)
    if q and q.strip():
        for palabra in normalizar(q).split()[:5]:
            where.append("l.busqueda LIKE ?")
            args.append(f"%{palabra}%")
    if lat is not None and lng is not None and radio:
        dlat = radio / 111_320
        dlng = radio / (111_320 * max(math.cos(math.radians(lat)), 0.2))
        where.append("g.lat BETWEEN ? AND ? AND g.lng BETWEEN ? AND ? AND dist(?, ?, g.lat, g.lng) <= ?")
        args += [lat - dlat, lat + dlat, lng - dlng, lng + dlng, lat, lng, radio]
    return " AND ".join(where), args


def _provincia_valida(provincia: int):
    if provincia not in PROVINCIAS:
        raise HTTPException(404, "Provincia desconocida")


@app.get("/api/meta")
def meta():
    con = db()
    fila = con.execute("SELECT valor FROM meta WHERE clave='descarga'").fetchone()
    prec = dict(con.execute("SELECT precision, COUNT(*) FROM geo GROUP BY precision").fetchall())
    return {"descarga": fila[0] if fila else None,
            "lugares": con.execute("SELECT COUNT(*) FROM lugares").fetchone()[0],
            "servicios": con.execute("SELECT COUNT(*) FROM servicios").fetchone()[0],
            "ubicacion": prec}


@app.get("/api/provincias")
def provincias():
    cuenta = dict(db().execute("""SELECT provincia_id, COUNT(*) FROM lugares l
                                  WHERE EXISTS (SELECT 1 FROM lugar_servicio x WHERE x.lugar_id = l.id)
                                  GROUP BY provincia_id""").fetchall())
    return [{"id": pid, "nombre": nombre, "lugares": cuenta.get(pid, 0)}
            for pid, (nombre, _) in sorted(PROVINCIAS.items(), key=lambda kv: normalizar(kv[1][0]))]


@app.get("/api/servicios")
def servicios(provincia: int):
    """Servicios agrupados por categoría, con cuántos lugares los ofrecen en la provincia."""
    _provincia_valida(provincia)
    filas = db().execute("""SELECT s.id, s.nombre, s.categoria_id, s.categoria, COUNT(l.id) AS lugares
                            FROM servicios s JOIN lugar_servicio x ON x.servicio_id = s.id
                            JOIN lugares l ON l.id = x.lugar_id AND l.provincia_id = ?
                            GROUP BY s.id ORDER BY s.categoria_id = 3 DESC, s.categoria, s.nombre""",
                         (provincia,)).fetchall()
    cats: dict[int, dict] = {}
    for f in filas:
        c = cats.setdefault(f["categoria_id"], {"id": f["categoria_id"], "nombre": f["categoria"], "servicios": []})
        c["servicios"].append({"id": f["id"], "nombre": f["nombre"], "lugares": f["lugares"]})
    return list(cats.values())


@app.get("/api/zonas")
def zonas(provincia: int, servicio: int | None = None, categoria: int | None = None):
    """Barrios (CABA) o partidos/departamentos (resto), con cantidad de lugares."""
    _provincia_valida(provincia)
    where, args = _filtros(provincia, servicio, categoria, None, None, None, None, None)
    filas = db().execute(f"""SELECT {ZONA} AS zona, COUNT(*) AS n FROM lugares l LEFT JOIN geo g ON g.lugar_id = l.id
                             WHERE {where} AND {ZONA} IS NOT NULL AND {ZONA} != ''
                             GROUP BY zona""", args).fetchall()
    return {"tipo": "barrio" if provincia == CABA else "partido o departamento",
            "zonas": sorted(({"nombre": f["zona"], "lugares": f["n"]} for f in filas),
                            key=lambda z: normalizar(z["nombre"]))}


def _items(filas, con) -> list[dict]:
    ids = [f["id"] for f in filas]
    servs: dict[int, list] = {i: [] for i in ids}
    if ids:
        marcas = ",".join("?" * len(ids))
        for r in con.execute(f"""SELECT x.lugar_id, s.id, s.nombre, s.categoria_id FROM lugar_servicio x
                                 JOIN servicios s ON s.id = x.servicio_id WHERE x.lugar_id IN ({marcas})
                                 ORDER BY s.categoria_id = 3 DESC, s.nombre""", ids):
            servs[r["lugar_id"]].append({"id": r["id"], "nombre": r["nombre"], "categoria": r["categoria_id"]})
    out = []
    for f in filas:
        d = dict(f)
        d["servicios"] = servs[f["id"]]
        if d.get("distancia") is not None:
            d["distancia"] = round(d["distancia"])
        out.append(d)
    return out


COLUMNAS = """l.id, l.nombre, l.alias, l.telefono, l.email, l.direccion, l.piso, l.localidad, l.departamento,
              g.lat, g.lng, g.precision, g.normalizada, g.barrio, {ZONA} AS zona""".format(ZONA=ZONA)


@app.get("/api/prestadores")
def prestadores(provincia: int, servicio: int | None = None, categoria: int | None = None, zona: str | None = None,
                q: str | None = None, lat: float | None = None, lng: float | None = None,
                radio: int | None = Query(None, ge=100, le=200_000), pagina: int = Query(1, ge=1),
                por_pagina: int = Query(30, ge=1, le=POR_PAGINA_MAX)):
    """Lista paginada. Con lat/lng ordena por distancia (en línea recta); sin ubicación, al final."""
    _provincia_valida(provincia)
    con = db()
    where, args = _filtros(provincia, servicio, categoria, zona, q, lat, lng, radio)
    total = con.execute(f"SELECT COUNT(*) FROM lugares l LEFT JOIN geo g ON g.lugar_id = l.id WHERE {where}",
                        args).fetchone()[0]
    if lat is not None and lng is not None:
        orden, extra, eargs = "distancia IS NULL, distancia, l.nombre", ", dist(?, ?, g.lat, g.lng) AS distancia", [lat, lng]
    else:
        orden, extra, eargs = "l.nombre COLLATE NOCASE", ", NULL AS distancia", []
    filas = con.execute(f"""SELECT {COLUMNAS}{extra} FROM lugares l LEFT JOIN geo g ON g.lugar_id = l.id
                            WHERE {where} ORDER BY {orden} LIMIT ? OFFSET ?""",
                        eargs + args + [por_pagina, (pagina - 1) * por_pagina]).fetchall()
    return {"total": total, "pagina": pagina, "por_pagina": por_pagina, "items": _items(filas, con)}


@app.get("/api/puntos")
def puntos(provincia: int, servicio: int | None = None, categoria: int | None = None, zona: str | None = None,
           q: str | None = None, lat: float | None = None, lng: float | None = None,
           radio: int | None = Query(None, ge=100, le=200_000)):
    """Puntos del mapa para los filtros actuales, agrupados por coordenada: [lat, lng, cantidad, id, precisión]."""
    _provincia_valida(provincia)
    where, args = _filtros(provincia, servicio, categoria, zona, q, lat, lng, radio)
    filas = db().execute(f"""SELECT round(g.lat, 6) AS la, round(g.lng, 6) AS ln, COUNT(*) AS n, MIN(l.id) AS id,
                                    MIN(g.precision) AS p
                             FROM lugares l JOIN geo g ON g.lugar_id = l.id
                             WHERE {where} AND g.lat IS NOT NULL GROUP BY la, ln LIMIT ?""",
                         args + [PUNTOS_MAX]).fetchall()
    return [[f["la"], f["ln"], f["n"], f["id"], f["p"]] for f in filas]


@app.get("/api/en-punto")
def en_punto(lat: float, lng: float, provincia: int, servicio: int | None = None, categoria: int | None = None):
    """Todo lo que hay en una coordenada (para el globo del mapa)."""
    con = db()
    where, args = _filtros(provincia, servicio, categoria, None, None, None, None, None)
    filas = con.execute(f"""SELECT {COLUMNAS}, NULL AS distancia FROM lugares l JOIN geo g ON g.lugar_id = l.id
                            WHERE {where} AND round(g.lat, 6) = round(?, 6) AND round(g.lng, 6) = round(?, 6)
                            ORDER BY l.nombre LIMIT 50""", args + [lat, lng]).fetchall()
    return _items(filas, con)


# ---- Búsqueda de la dirección del usuario (el navegador no puede llamar a USIG/Georef por CORS) ----

@lru_cache(maxsize=2000)
def _buscar(texto: str, provincia: int) -> tuple:
    s = requests.Session()
    s.headers["User-Agent"] = "cartilla-geolocalizada/1.0"
    if provincia == CABA:
        r = s.get("https://servicios.usig.buenosaires.gob.ar/normalizar/", timeout=15,
                  params={"direccion": f"{texto}, caba", "geocodificar": "TRUE", "srid": "4326", "maxOptions": "6"})
        j = r.json()
        cands = j.get("direccionesNormalizadas") or []
        if cands and not any(c.get("coordenadas") for c in cands):
            return ("falta_altura", cands[0].get("nombre_calle"))
        return tuple((c["direccion"], float(c["coordenadas"]["y"]), float(c["coordenadas"]["x"]))
                     for c in cands if c.get("coordenadas"))
    r = s.get("https://apis.datos.gob.ar/georef/api/v2.0/direcciones", timeout=15,
              params={"direccion": texto, "provincia": PROVINCIAS[provincia][1], "max": 6})
    out = []
    for d in r.json().get("direcciones") or []:
        u = d.get("ubicacion") or {}
        if u.get("lat") is not None:
            out.append((d.get("nomenclatura"), float(u["lat"]), float(u["lon"])))
    return tuple(out)


@app.get("/api/geocodificar")
def geocodificar(direccion: str = Query(..., min_length=3, max_length=200), provincia: int = CABA):
    _provincia_valida(provincia)
    try:
        res = _buscar(direccion.strip(), provincia)
    except (requests.RequestException, ValueError):
        raise HTTPException(502, "El servicio de direcciones no respondió. Probá de nuevo o tocá el mapa.")
    if res and res[0] == "falta_altura":
        return {"candidatos": [], "falta_altura": res[1]}
    return {"candidatos": [{"direccion": d, "lat": la, "lng": ln} for d, la, ln in res]}


# ---- Página ----

@app.get("/", include_in_schema=False)
def inicio():
    return FileResponse(WEB / "index.html")


app.mount("/", StaticFiles(directory=WEB), name="web")


def main():
    import uvicorn
    uvicorn.run("cartilla.servidor:app", host=os.environ.get("HOST", "127.0.0.1"),
                port=int(os.environ.get("PORT", 8000)))


if __name__ == "__main__":
    main()
