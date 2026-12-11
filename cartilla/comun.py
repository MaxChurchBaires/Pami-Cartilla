"""Piezas compartidas: esquema de la base, tabla de provincias y limpieza de texto."""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
DB_POR_DEFECTO = RAIZ / "datos" / "cartilla.db"

# id de provincia en la cartilla de PAMI -> (nombre para mostrar, código INDEC que usa Georef)
PROVINCIAS: dict[int, tuple[str, str]] = {
    1: ("Ciudad Autónoma de Buenos Aires", "02"),
    2: ("Buenos Aires", "06"),
    3: ("Catamarca", "10"),
    4: ("Córdoba", "14"),
    5: ("Corrientes", "18"),
    6: ("Chaco", "22"),
    7: ("Chubut", "26"),
    8: ("Entre Ríos", "30"),
    9: ("Formosa", "34"),
    10: ("Jujuy", "38"),
    11: ("La Pampa", "42"),
    12: ("La Rioja", "46"),
    13: ("Mendoza", "50"),
    14: ("Misiones", "54"),
    15: ("Neuquén", "58"),
    16: ("Río Negro", "62"),
    17: ("Salta", "66"),
    18: ("San Juan", "70"),
    19: ("San Luis", "74"),
    20: ("Santa Cruz", "78"),
    21: ("Santa Fe", "82"),
    22: ("Santiago del Estero", "86"),
    23: ("Tierra del Fuego", "94"),
    24: ("Tucumán", "90"),
}
CABA = 1

# Categorías que muestra el buscador de PAMI (la API no expone un listado de categorías).
CATEGORIAS: dict[int, str] = {
    3: "Médica o médico de cabecera",
    1: "Especialidades médicas",
    2: "Estudios diagnósticos y laboratorio",
    4: "Internación y guardia",
    7: "Traslados y urgencias",
    6: "Salud mental",
    5: "Odontología",
    8: "Oncología",
    11: "Oftalmología",
    10: "Audífonos",
    9: "Óptica",
}


def normalizar(texto: str | None) -> str:
    """Minúsculas, sin tildes ni espacios repetidos: para comparar y buscar."""
    t = unicodedata.normalize("NFD", texto or "")
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", t).strip().lower()


_POR_NOMBRE = {normalizar(n): pid for pid, (n, _) in PROVINCIAS.items()}
_POR_NOMBRE.update({"ciudad autonoma de buenos aires": 1, "tierra del fuego": 23})


def provincia_id(nombre_pami: str | None) -> int | None:
    """'Ciudad Autónoma De Buenos Aires' -> 1, 'Cordoba' -> 4."""
    return _POR_NOMBRE.get(normalizar(nombre_pami))


def separar_direccion(direccion: str | None) -> tuple[str, str]:
    """'Av. Rivadavia 5012 Piso-Depto.: 4° B' -> ('Av. Rivadavia 5012', '4° B')."""
    d = re.sub(r"\s+", " ", direccion or "").strip()
    partes = re.split(r"\s*Piso-Depto\.?:\s*", d, maxsplit=1, flags=re.I)
    calle = partes[0].strip(" ,;")
    piso = partes[1].strip(" ,;-.") if len(partes) > 1 else ""
    return calle, piso


def direccion_para_geocodificar(calle: str) -> str:
    """Limpia lo que confunde a los normalizadores: 'S/N', 'Avda', comas sueltas."""
    t = re.sub(r"\b(s/n|s/nº|sin n[uú]mero|sn)\b\.?", "", calle, flags=re.I)
    # 'Rivadavia, Avda 5125' -> 'Av. Rivadavia 5125'
    t = re.sub(r"^(.+?),\s*(?:Avda|Avenida|Av)\.?\s+(\d+.*)$", r"Av. \1 \2", t.strip(), flags=re.I)
    t = re.sub(r"\bAvda\.?|\bAvenida\b|\bAv\b\.?", "Av.", t, flags=re.I)
    t = re.sub(r"\bPje\.?|\bPasaje\b", "Pasaje", t, flags=re.I)
    t = re.sub(r"\s*,\s*", " ", t)
    return re.sub(r"\s+", " ", t).strip(" .")


def localidad_principal(localidad_pami: str | None) -> str:
    """'25 De Mayo , 25 De Mayo' -> '25 De Mayo'."""
    return (localidad_pami or "").split(",")[0].strip()


ESQUEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS meta(clave TEXT PRIMARY KEY, valor TEXT);
CREATE TABLE IF NOT EXISTS servicios(
  id INTEGER PRIMARY KEY,            -- C_CARTILLA_ALIAS_ID
  nombre TEXT NOT NULL,
  categoria_id INTEGER NOT NULL,
  categoria TEXT NOT NULL,
  capitado INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS lugares(
  id INTEGER PRIMARY KEY,
  c_prestador TEXT NOT NULL,
  n_bate TEXT NOT NULL,              -- boca de atención: una por dirección
  nombre TEXT NOT NULL,              -- D_PRESTADOR (razón social o profesional)
  alias TEXT,                        -- D_BATE (nombre del lugar, si difiere)
  telefono TEXT, email TEXT,
  direccion TEXT NOT NULL,           -- sin piso/depto
  piso TEXT,
  localidad TEXT, departamento TEXT,
  provincia_id INTEGER,
  busqueda TEXT,                     -- texto normalizado para filtrar por nombre
  visto TEXT,                        -- fecha de la última descarga que lo trajo
  UNIQUE(c_prestador, n_bate)
);
CREATE TABLE IF NOT EXISTS lugar_servicio(
  lugar_id INTEGER NOT NULL REFERENCES lugares(id) ON DELETE CASCADE,
  servicio_id INTEGER NOT NULL REFERENCES servicios(id),
  visto TEXT,
  PRIMARY KEY(lugar_id, servicio_id)
);
CREATE TABLE IF NOT EXISTS geo(
  lugar_id INTEGER PRIMARY KEY REFERENCES lugares(id) ON DELETE CASCADE,
  lat REAL, lng REAL,
  precision TEXT NOT NULL,           -- 'direccion' | 'localidad' | 'sin_ubicar'
  fuente TEXT,                       -- 'usig' | 'georef'
  normalizada TEXT,                  -- dirección como la devolvió el normalizador
  barrio TEXT, comuna TEXT,          -- solo CABA (USIG)
  consulta TEXT,                     -- texto consultado: si cambia la dirección se vuelve a ubicar
  actualizado TEXT
);
CREATE TABLE IF NOT EXISTS geocache(clave TEXT PRIMARY KEY, respuesta TEXT, fecha TEXT);
CREATE INDEX IF NOT EXISTS ix_lugares_prov ON lugares(provincia_id);
CREATE INDEX IF NOT EXISTS ix_ls_serv ON lugar_servicio(servicio_id);
CREATE INDEX IF NOT EXISTS ix_geo_latlng ON geo(lat, lng);
"""


def conectar(ruta: Path | str = DB_POR_DEFECTO) -> sqlite3.Connection:
    ruta = Path(ruta)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(ruta, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(ESQUEMA)
    return con
