"""Pruebas sin red: simulan las respuestas de PAMI, USIG y Georef con el formato real.

    python -m pytest -q
"""
import json

import pytest

from cartilla import descargar as D
from cartilla import geocodificar as G
from cartilla.comun import conectar, direccion_para_geocodificar, separar_direccion


class Resp:
    def __init__(self, datos, status=200):
        self.datos, self.status_code, self.text = datos, status, json.dumps(datos)

    def json(self):
        return self.datos

    def raise_for_status(self):
        if self.status_code >= 400:
            raise D.requests.HTTPError(self.status_code)


def reg(prest, bate, nombre, direccion, prov="Buenos Aires", depto="9 De Julio", loc="9 De Julio , 9 De Julio",
        alias=None, modulo="40"):
    return {"C_CARTILLA_ALIAS_ID": modulo, "C_PRESTADOR": prest, "N_BATE": bate, "D_PRESTADOR": nombre,
            "D_BATE": alias or nombre, "TELEFONO": "02317-423435", "DIRECCION": direccion, "EMAIL": None,
            "LOCALIDAD_BATE": loc, "DEPTO_BATE": depto, "PROV_BATE": prov,
            "LAT": "-34.6036844", "LNG": "-58.3815591"}


class FakePami:
    """Categoría 1 con dos servicios; uno 'capitado'. Pagina según `cantidad`, como la API real."""
    headers = {}

    def __init__(self):
        self.llamadas = []
        self.datos = {
            40: [reg("10", "1", "Circulo Medico De 9 De Julio", "Cavallari 672"),
                 reg("20", "2", "Facturacion Y Cobranza De Los Efectores Publicos S.E", "Pilar 950 Piso-Depto.: Pb",
                     prov="Ciudad Autónoma De Buenos Aires", depto="Ciudad Autónoma De Buenos Aires",
                     loc="Ciudad Autónoma De Buenos Aires", alias="Hospital Santojanni"),
                 reg("30", "3", "Dr. Pérez", "Calle 24 1133", prov="Cordoba", depto="Capital", loc="Cordoba")],
            4: [reg("10", "1", "Circulo Medico De 9 De Julio", "Cavallari 672", modulo="4")],
        }

    def get(self, url, params=None, timeout=None):
        self.llamadas.append((url, dict(params or {})))
        if url.endswith("/modulos/1"):
            return Resp({"modulos": [
                {"C_CARTILLA_ALIAS_ID": "40", "DESC_MODULO_CARTILLA": "Cardiología", "M_CAPITADO": "N"},
                {"C_CARTILLA_ALIAS_ID": "4", "DESC_MODULO_CARTILLA": "Kinesiología", "M_CAPITADO": "S"}]})
        if url.endswith("/prestadores"):
            m = int(params["modulo"])
            filas = self.datos[m] if params["capitado"] == ("true" if m == 4 else "false") else []
            pag, n = int(params["pagina"]), int(params["cantidad"])
            return Resp({"prestadores": filas[(pag - 1) * n: pag * n], "total": len(filas)})
        return Resp({}, 404)


@pytest.fixture
def con(tmp_path):
    return conectar(tmp_path / "t.db")


def test_descarga_pagina_y_une_servicios(con, monkeypatch):
    monkeypatch.setattr(D, "POR_PAGINA", 2)
    fake = FakePami()
    r = D.descargar(con, D.Cliente(pausa=0, sesion=fake), [1], None, podar=False)
    assert r["registros"] == 4 and r["servicios"] == 2
    assert r["lugares"] == 3                       # el Círculo Médico aparece en dos servicios: un solo lugar
    paginas = [p["pagina"] for u, p in fake.llamadas if u.endswith("/prestadores") and p["modulo"] == 40]
    assert paginas == [1, 2]
    kine = [p for u, p in fake.llamadas if u.endswith("/prestadores") and p["modulo"] == 4]
    assert kine[0]["capitado"] == "true"           # respeta M_CAPITADO
    circ = con.execute("SELECT id FROM lugares WHERE c_prestador='10'").fetchone()[0]
    assert {s for (s,) in con.execute("SELECT servicio_id FROM lugar_servicio WHERE lugar_id=?", (circ,))} == {4, 40}
    h = con.execute("SELECT * FROM lugares WHERE c_prestador='20'").fetchone()
    assert (h["direccion"], h["piso"], h["provincia_id"], h["alias"]) == ("Pilar 950", "Pb", 1, "Hospital Santojanni")
    assert con.execute("SELECT provincia_id FROM lugares WHERE c_prestador='30'").fetchone()[0] == 4


def test_podar_borra_lo_que_ya_no_esta(con, monkeypatch):
    monkeypatch.setattr(D, "CATEGORIAS", {1: "Especialidades médicas"})
    fake = FakePami()
    D.descargar(con, D.Cliente(pausa=0, sesion=fake), [1], None, podar=False)
    con.execute("UPDATE lugares SET visto='2000-01-01'"); con.execute("UPDATE lugar_servicio SET visto='2000-01-01'")
    fake.datos[40] = fake.datos[40][:1]
    fake.datos[4] = []
    r = D.descargar(con, D.Cliente(pausa=0, sesion=fake), [1], None, podar=True)
    assert r["lugares"] == 1 and r["vinculos_borrados"] == 3


def test_limpieza_de_direcciones():
    assert separar_direccion("Av. Rivadavia 5012 Piso-Depto.: 4° B") == ("Av. Rivadavia 5012", "4° B")
    assert direccion_para_geocodificar("Rivadavia, Avda 5125") == "Av. Rivadavia 5125"
    assert direccion_para_geocodificar("Calle 37 E/ 1 Y 101 1 Sn") == "Calle 37 E/ 1 Y 101 1"
    assert direccion_para_geocodificar("Avenida Cobo 1378") == "Av. Cobo 1378"


class Reloj:
    """Reloj falso: dormir avanza el tiempo sin esperar de verdad."""
    def __init__(self):
        self.t, self.dormido = 0.0, 0.0

    def __call__(self):
        return self.t

    def dormir(self, s):
        self.t += s
        self.dormido += s


class FakeGeo:
    """USIG para CABA; Georef por lotes para el resto. Puede simular 429."""
    headers = {}

    def __init__(self, limites_429=0):
        self.posts, self.limites_429 = [], limites_429

    def request(self, metodo, url, params=None, json=None, timeout=None):
        if "normalizar" in url:
            if "Pilar 950" in params["direccion"]:
                return Resp({"direccionesNormalizadas": [{"tipo": "calle_altura", "nombre_calle": "PILAR", "altura": 950,
                             "direccion": "PILAR 950, CABA", "coordenadas": {"x": "-58.5158", "y": "-34.649357"}}]})
            return Resp({"direccionesNormalizadas": []})
        if "datos_utiles" in url:
            return Resp({"barrio": "LINIERS", "comuna": "Comuna 9"})
        if url.endswith("/localidades.json"):
            return Resp([{"nombre": "Córdoba", "provincia": {"id": "14"}, "departamento": {"nombre": "Capital"},
                          "centroide": {"lat": -31.42, "lon": -64.19}},
                         {"nombre": "9 de Julio", "provincia": {"id": "06"}, "departamento": {"nombre": "9 de Julio"},
                          "centroide": {"lat": -35.44, "lon": -60.88}}])
        if url.endswith("/direcciones") and metodo == "POST":
            if self.limites_429 > 0:
                self.limites_429 -= 1
                r = Resp({"error": "too many"}, 429); r.headers = {"Retry-After": "61"}
                return r
            self.posts.append(json)
            res = []
            for q in json["direcciones"]:
                if q["direccion"] == "Cavallari 672" and q.get("departamento") == "9 De Julio":
                    res.append({"direcciones": [{"nomenclatura": "CAVALLARI 672, 9 de Julio, Buenos Aires",
                                                 "ubicacion": {"lat": -35.4437, "lon": -60.8768}}]})
                elif q["direccion"] == "Calle 24 1133" and "departamento" not in q:
                    # aparece, pero en otro departamento: no se acepta
                    res.append({"direcciones": [{"nomenclatura": "CALLE 24 1133, Río Cuarto",
                                                 "departamento": {"nombre": "Río Cuarto"},
                                                 "localidad_censal": {"nombre": "Río Cuarto"},
                                                 "ubicacion": {"lat": -33.1, "lon": -64.3}}]})
                else:
                    res.append({"direcciones": []})
            return Resp({"resultados": res})
        return Resp({}, 404)


def preparar(con, tmp_path, monkeypatch, **kw):
    monkeypatch.setattr(D, "POR_PAGINA", 10)
    D.descargar(con, D.Cliente(pausa=0, sesion=FakePami()), [1], None, podar=False)
    fake, reloj = FakeGeo(**kw), Reloj()
    http = G.Http(con, pausa=0, sesion=fake, dormir=reloj.dormir)
    locs = G.Localidades(http, ruta=tmp_path / "locs.json")
    return fake, reloj, http, locs


def test_geocodifica_por_direccion_y_respaldo_por_localidad(con, tmp_path, monkeypatch):
    fake, reloj, http, locs = preparar(con, tmp_path, monkeypatch)
    cupo = G.Cupo(con, reloj=reloj, dormir=reloj.dormir)
    r = G.geocodificar(con, http=http, cupo=cupo, localidades=locs, hilos_usig=2)
    assert r == {"direccion": 2, "localidad": 1, "sin_ubicar": 0, "pendientes": 0}
    g = {row["c_prestador"]: row for row in con.execute(
        "SELECT l.c_prestador, g.* FROM geo g JOIN lugares l ON l.id = g.lugar_id")}
    assert g["20"]["fuente"] == "usig" and g["20"]["barrio"] == "Liniers"
    assert g["10"]["precision"] == "direccion" and round(g["10"]["lat"], 2) == -35.44
    assert g["30"]["precision"] == "localidad" and g["30"]["lat"] == -31.42   # no tomó el Río Cuarto
    assert all(row["lat"] != -34.6036844 for row in g.values())   # nunca las coordenadas de PAMI
    antes = len(fake.posts)
    assert G.geocodificar(con, http=http, cupo=cupo, localidades=locs)["direccion"] == 0
    assert len(fake.posts) == antes                                 # nada que volver a consultar


def test_429_espera_y_reintenta(con, tmp_path, monkeypatch):
    fake, reloj, http, locs = preparar(con, tmp_path, monkeypatch, limites_429=2)
    cupo = G.Cupo(con, reloj=reloj, dormir=reloj.dormir)
    r = G.geocodificar(con, http=http, cupo=cupo, localidades=locs)
    assert r["direccion"] == 2 and r["pendientes"] == 0
    assert reloj.dormido >= 61 + 122                              # respetó Retry-After, cada vez más


def test_cupo_por_minuto_y_por_dia():
    import sqlite3
    from cartilla.comun import ESQUEMA
    con = sqlite3.connect(":memory:"); con.executescript(ESQUEMA)
    reloj = Reloj()
    cupo = G.Cupo(con, por_minuto=36, por_hora=1900, por_dia=100, reloj=reloj, dormir=reloj.dormir)
    cupo.esperar(36)
    assert reloj.dormido == 0
    cupo.esperar(36)                                              # el segundo lote espera a que pase el minuto
    assert 60 <= reloj.dormido <= 61
    cupo.esperar(20)
    with pytest.raises(G.CupoAgotado):                             # 92 usados: no entran 36 más hoy
        cupo.esperar(36)


def test_cupo_agotado_guarda_avance_y_retoma(con, tmp_path, monkeypatch):
    fake, reloj, http, locs = preparar(con, tmp_path, monkeypatch)
    cupo = G.Cupo(con, por_minuto=1, por_dia=1, reloj=reloj, dormir=reloj.dormir)   # alcanza para 1 consulta
    r = G.geocodificar(con, http=http, cupo=cupo, localidades=locs)
    assert r["pendientes"] >= 1 and r["direccion"] >= 1             # CABA (USIG) y la primera dirección quedaron
    cupo2 = G.Cupo(con, por_minuto=36, por_dia=100, reloj=reloj, dormir=reloj.dormir)
    con.execute("DELETE FROM meta WHERE clave LIKE 'georef_%'")    # "al día siguiente"
    r2 = G.geocodificar(con, http=http, cupo=cupo2, localidades=locs)
    assert r2["pendientes"] == 0 and r["direccion"] + r2["direccion"] + r2["localidad"] == 3
