"""Descarga la cartilla de PAMI (todas las categorías y servicios, todo el país) a SQLite.

Uso:
    python -m cartilla.descargar                      # todo el país
    python -m cartilla.descargar --provincia 1        # solo CABA (id de PAMI)
    python -m cartilla.descargar --categoria 3 --categoria 1
    python -m cartilla.descargar --podar              # borra lugares que ya no aparecen

La API es la que usa el buscador de www.pami.org.ar/cartilla. No está documentada para
terceros: el script va despacio (una llamada por vez, con pausa) y se identifica.
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import time

import requests

from .comun import (CATEGORIAS, DB_POR_DEFECTO, PROVINCIAS, conectar, normalizar,
                    provincia_id, separar_direccion)

BASE = "https://www.pami.org.ar/api/cartilla"
POR_PAGINA = 1000
log = logging.getLogger("descargar")


class Cliente:
    def __init__(self, pausa: float = 0.6, reintentos: int = 4, sesion: requests.Session | None = None):
        self.pausa = pausa
        self.reintentos = reintentos
        self.s = sesion or requests.Session()
        self.s.headers.update({
            "User-Agent": "cartilla-geolocalizada/1.0 (prototipo sin fines de lucro)",
            "Accept": "application/json",
            "Referer": "https://www.pami.org.ar/cartilla",
        })
        self._ultima = 0.0

    def get(self, ruta: str, **params) -> dict:
        for intento in range(1, self.reintentos + 1):
            espera = self.pausa - (time.monotonic() - self._ultima)
            if espera > 0:
                time.sleep(espera)
            self._ultima = time.monotonic()
            try:
                r = self.s.get(f"{BASE}{ruta}", params=params, timeout=60)
                if r.status_code in (429, 500, 502, 503, 504):
                    raise requests.HTTPError(f"HTTP {r.status_code}")
                r.raise_for_status()
                return r.json()
            except (requests.RequestException, ValueError) as e:
                if intento == self.reintentos:
                    raise
                log.warning("Falló %s %s (%s); reintento %d", ruta, params, e, intento)
                time.sleep(2 ** intento)
        raise RuntimeError("inalcanzable")

    def modulos(self, categoria: int) -> list[dict]:
        return self.get(f"/modulos/{categoria}", capitado="false").get("modulos") or []

    def prestadores(self, categoria: int, modulo: int, capitado: bool, provincia: int | None):
        """Itera todos los registros de un servicio, página por página."""
        pagina = 1
        while True:
            params = dict(categoria=categoria, modulo=modulo, capitado=str(capitado).lower(),
                          pagina=pagina, cantidad=POR_PAGINA)
            if provincia:
                params["provincia"] = provincia
            datos = self.get("/prestadores", **params)
            filas = datos.get("prestadores") or []
            yield from filas
            total = int(datos.get("total") or 0)
            if not filas or pagina * POR_PAGINA >= total:
                return
            pagina += 1


def guardar_servicio(con, mod: dict, categoria: int) -> int:
    sid = int(mod["C_CARTILLA_ALIAS_ID"])
    con.execute(
        """INSERT INTO servicios(id, nombre, categoria_id, categoria, capitado) VALUES(?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET nombre=excluded.nombre, categoria_id=excluded.categoria_id,
             categoria=excluded.categoria, capitado=excluded.capitado""",
        (sid, mod["DESC_MODULO_CARTILLA"].strip(), categoria, CATEGORIAS.get(categoria, f"Categoría {categoria}"),
         1 if mod.get("M_CAPITADO") == "S" else 0))
    return sid


def guardar_registro(con, p: dict, servicio_id: int, hoy: str) -> int:
    """Un registro de PAMI = (prestador, boca de atención, servicio). Lo guarda como lugar + vínculo.
    Las coordenadas que manda PAMI (LAT/LNG) se ignoran: son el centro de la localidad."""
    calle, piso = separar_direccion(p.get("DIRECCION"))
    nombre = (p.get("D_PRESTADOR") or "").strip()
    alias = (p.get("D_BATE") or "").strip()
    if normalizar(alias) == normalizar(nombre):
        alias = ""
    fila = (str(p.get("C_PRESTADOR")), str(p.get("N_BATE")), nombre, alias or None,
            (p.get("TELEFONO") or "").strip() or None, (p.get("EMAIL") or "").strip() or None,
            calle, piso or None, (p.get("LOCALIDAD_BATE") or "").strip(), (p.get("DEPTO_BATE") or "").strip(),
            provincia_id(p.get("PROV_BATE")), normalizar(f"{nombre} {alias} {calle}"), hoy)
    cur = con.execute(
        """INSERT INTO lugares(c_prestador, n_bate, nombre, alias, telefono, email, direccion, piso,
                               localidad, departamento, provincia_id, busqueda, visto)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(c_prestador, n_bate) DO UPDATE SET
             nombre=excluded.nombre, alias=excluded.alias, telefono=excluded.telefono, email=excluded.email,
             direccion=excluded.direccion, piso=excluded.piso, localidad=excluded.localidad,
             departamento=excluded.departamento, provincia_id=excluded.provincia_id,
             busqueda=excluded.busqueda, visto=excluded.visto
           RETURNING id""", fila)
    lugar_id = cur.fetchone()[0]
    con.execute("""INSERT INTO lugar_servicio(lugar_id, servicio_id, visto) VALUES(?,?,?)
                   ON CONFLICT(lugar_id, servicio_id) DO UPDATE SET visto=excluded.visto""",
                (lugar_id, servicio_id, hoy))
    return lugar_id


def descargar(con, cliente: Cliente, categorias: list[int], provincia: int | None, podar: bool) -> dict:
    hoy = dt.date.today().isoformat()
    resumen = {"servicios": 0, "registros": 0}
    if podar and (provincia or set(categorias) != set(CATEGORIAS)):
        raise SystemExit("--podar solo tiene sentido con una descarga completa (sin --provincia ni --categoria).")
    for cat in categorias:
        for mod in cliente.modulos(cat):
            sid = guardar_servicio(con, mod, cat)
            capitado = mod.get("M_CAPITADO") == "S"  # si no coincide, la API devuelve 0 resultados
            n = 0
            for p in cliente.prestadores(cat, sid, capitado, provincia):
                guardar_registro(con, p, sid, hoy)
                n += 1
            con.commit()
            resumen["servicios"] += 1
            resumen["registros"] += n
            log.info("%-45s %6d registros", f"{CATEGORIAS.get(cat, cat)} › {mod['DESC_MODULO_CARTILLA']}", n)
    if podar:
        resumen["vinculos_borrados"] = con.execute("DELETE FROM lugar_servicio WHERE visto < ?", (hoy,)).rowcount
        resumen["lugares_borrados"] = con.execute("DELETE FROM lugares WHERE visto < ?", (hoy,)).rowcount
    con.execute("INSERT OR REPLACE INTO meta VALUES('descarga', ?)", (dt.datetime.now().isoformat(timespec="minutes"),))
    con.commit()
    resumen["lugares"] = con.execute("SELECT COUNT(*) FROM lugares").fetchone()[0]
    return resumen


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(DB_POR_DEFECTO))
    ap.add_argument("--categoria", type=int, action="append", choices=sorted(CATEGORIAS),
                    help="repetible; por defecto, todas")
    ap.add_argument("--provincia", type=int, choices=sorted(PROVINCIAS), help="id de provincia de PAMI (1 = CABA)")
    ap.add_argument("--pausa", type=float, default=0.6, help="segundos entre llamadas (por defecto 0.6)")
    ap.add_argument("--podar", action="store_true", help="borra lugares que no aparecieron en esta descarga")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    con = conectar(a.db)
    r = descargar(con, Cliente(pausa=a.pausa), a.categoria or list(CATEGORIAS), a.provincia, a.podar)
    log.info("Listo: %s", r)


if __name__ == "__main__":
    main()
