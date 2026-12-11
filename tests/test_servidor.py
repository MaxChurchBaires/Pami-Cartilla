"""Prueba la API contra la base de demostración (CABA)."""
import importlib
import os

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def cliente(tmp_path_factory):
    ruta = tmp_path_factory.mktemp("db") / "demo.db"
    from cartilla import demo
    demo.cargar(ruta)
    os.environ["CARTILLA_DB"] = str(ruta)
    import cartilla.servidor as s
    importlib.reload(s)
    return TestClient(s.app)


def test_provincias_y_servicios(cliente):
    provs = {p["id"]: p for p in cliente.get("/api/provincias").json()}
    assert len(provs) == 24 and provs[1]["lugares"] > 400 and provs[2]["lugares"] == 0
    cats = cliente.get("/api/servicios", params={"provincia": 1}).json()
    assert cats[0]["nombre"] == "Médica o médico de cabecera"
    assert {s["nombre"] for c in cats for s in c["servicios"]} == {"Médico o médica de cabecera", "Cardiología"}


def test_lista_paginada_y_por_distancia(cliente):
    p1 = cliente.get("/api/prestadores", params={"provincia": 1, "por_pagina": 10}).json()
    p2 = cliente.get("/api/prestadores", params={"provincia": 1, "por_pagina": 10, "pagina": 2}).json()
    assert len(p1["items"]) == 10 and {i["id"] for i in p1["items"]}.isdisjoint({i["id"] for i in p2["items"]})
    cerca = cliente.get("/api/prestadores", params={"provincia": 1, "servicio": 40, "lat": -34.6185,
                                                    "lng": -58.4368, "radio": 2000}).json()
    d = [i["distancia"] for i in cerca["items"]]
    assert cerca["total"] > 0 and d == sorted(d) and max(d) <= 2000
    assert all(any(s["id"] == 40 for s in i["servicios"]) for i in cerca["items"])


def test_zonas_busqueda_y_puntos(cliente):
    z = cliente.get("/api/zonas", params={"provincia": 1}).json()
    assert z["tipo"] == "barrio" and any(x["nombre"] == "Caballito" for x in z["zonas"])
    cab = cliente.get("/api/prestadores", params={"provincia": 1, "zona": "Caballito"}).json()
    assert cab["total"] and all(i["zona"] == "Caballito" for i in cab["items"])
    h = cliente.get("/api/prestadores", params={"provincia": 1, "q": "hospital espanol"}).json()
    assert h["total"] >= 1
    pts = cliente.get("/api/puntos", params={"provincia": 1, "servicio": 40}).json()
    la, ln = pts[0][0], pts[0][1]
    assert cliente.get("/api/en-punto", params={"lat": la, "lng": ln, "provincia": 1}).json()


def test_errores(cliente):
    assert cliente.get("/api/prestadores", params={"provincia": 99}).status_code == 404
    assert cliente.get("/api/prestadores", params={"provincia": 1, "por_pagina": 500}).status_code == 422
    assert cliente.get("/").status_code == 200
