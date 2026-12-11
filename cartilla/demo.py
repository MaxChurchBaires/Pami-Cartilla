"""Carga una base de demostración (CABA: médico de cabecera y cardiología, ya ubicados con USIG)
para probar el backend y la página sin descargar todo el país.

    python -m cartilla.demo            # crea datos/demo.db
    CARTILLA_DB=datos/demo.db python -m cartilla.servidor
"""
from __future__ import annotations

import argparse
import hashlib
import json

from .comun import RAIZ, conectar, direccion_para_geocodificar, normalizar, separar_direccion

SERVICIOS = {"cab": (1, "Médico o médica de cabecera", 3, "Médica o médico de cabecera", 1),
             "card": (40, "Cardiología", 1, "Especialidades médicas", 0)}


def cargar(ruta_db, ruta_json=RAIZ / "datos" / "demo_caba.json"):
    con = conectar(ruta_db)
    for s in SERVICIOS.values():
        con.execute("INSERT OR REPLACE INTO servicios VALUES(?,?,?,?,?)", s)
    filas = json.loads(open(ruta_json, encoding="utf-8").read())
    for nombre, alias, tel, direccion, mail, lat, lng, barrio, comuna, sv in filas:
        if sv == "card" and alias:  # en el JSON de demo, cardiología quedó con el lugar primero
            nombre, alias = alias, nombre
            if nombre == "Hospital público de la Ciudad":
                nombre = "Facturacion Y Cobranza De Los Efectores Publicos S.E"
        calle, piso = separar_direccion(direccion)
        clave = hashlib.md5(f"{nombre}|{calle}".encode()).hexdigest()[:10]
        lid = con.execute(
            """INSERT INTO lugares(c_prestador, n_bate, nombre, alias, telefono, email, direccion, piso, localidad,
                                   departamento, provincia_id, busqueda, visto)
               VALUES(?,?,?,?,?,?,?,?,?,?,1,?,date('now'))
               ON CONFLICT(c_prestador, n_bate) DO UPDATE SET nombre=excluded.nombre RETURNING id""",
            ("demo-" + clave, clave, nombre, alias or None, tel or None, mail or None, calle, piso or None,
             "Ciudad Autónoma De Buenos Aires", "Ciudad Autónoma De Buenos Aires",
             normalizar(f"{nombre} {alias} {calle}"))).fetchone()[0]
        con.execute("INSERT OR IGNORE INTO lugar_servicio(lugar_id, servicio_id, visto) VALUES(?,?,date('now'))",
                    (lid, SERVICIOS[sv][0]))
        con.execute("INSERT OR REPLACE INTO geo VALUES(?,?,?,?,?,?,?,?,?,date('now'))",
                    (lid, lat, lng, "direccion" if lat is not None else "sin_ubicar", "usig" if lat else None, None,
                     barrio or None, comuna or None, direccion_para_geocodificar(calle)))
    con.execute("INSERT OR REPLACE INTO meta VALUES('descarga', '2026-12-07T12:00 (demo CABA)')")
    con.commit()
    return con.execute("SELECT COUNT(*) FROM lugares").fetchone()[0]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(RAIZ / "datos" / "demo.db"))
    a = ap.parse_args(argv)
    print(f"Base de demo con {cargar(a.db)} lugares en {a.db}")


if __name__ == "__main__":
    main()
