import sqlite3
import time
import random
from collections import deque
from typing import Dict, Optional, List, Tuple, Set

import musicbrainzngs as mb
from musicbrainzngs.musicbrainz import NetworkError, ResponseError

# -----------------------------
# Configuración (ajústala)
# -----------------------------
DB_PATH = "artistmesh_cache.sqlite"
MAX_RECORDINGS_PER_ARTIST = 300   # cuánto “profundizas” por artista al expandir vecinos
EVIDENCE_PER_EDGE_PRINT = 3

# MusicBrainz: User-Agent significativo + 1 request/seg
# (obligatorio: contacto real; puede ser URL o email)
mb.set_useragent("ArtistMesh", "0.1", "mailto:tu_email@ejemplo.com")
mb.set_rate_limit(limit_or_interval=1.0, new_requests=1)
# set_hostname existe; el parámetro use_https por defecto es False en musicbrainzngs.
# En la práctica MusicBrainz funciona por HTTPS; esto lo dejamos sin tocar.

# MusicBrainz recomienda browse + inc=artist-credits para créditos de artistas. :contentReference[oaicite:2]{index=2}


# -----------------------------
# Utilidades de red (reintentos)
# -----------------------------
def mb_call(fn, *args, **kwargs):
    delay = 1.0
    for attempt in range(6):
        try:
            return fn(*args, **kwargs)
        except (NetworkError, ResponseError) as e:
            if attempt == 5:
                raise
            time.sleep(delay + random.uniform(0, 0.25))
            delay *= 2


# -----------------------------
# Caché SQLite (edges + evidencias + estado de expansión)
# -----------------------------
def db_connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=NORMAL;")
    return con


def db_init(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS artists (
            mbid TEXT PRIMARY KEY,
            name TEXT
        );

        -- edges no dirigidas: guardamos orden canónico (min, max)
        CREATE TABLE IF NOT EXISTS edges (
            a TEXT NOT NULL,
            b TEXT NOT NULL,
            PRIMARY KEY (a, b)
        );

        CREATE TABLE IF NOT EXISTS evidence (
            a TEXT NOT NULL,
            b TEXT NOT NULL,
            recording_id TEXT,
            recording_title TEXT,
            PRIMARY KEY (a, b, recording_id)
        );

        CREATE TABLE IF NOT EXISTS expanded (
            mbid TEXT PRIMARY KEY,
            done INTEGER NOT NULL DEFAULT 0,
            last_offset INTEGER NOT NULL DEFAULT 0
        );

        CREATE INDEX IF NOT EXISTS idx_edges_a ON edges(a);
        CREATE INDEX IF NOT EXISTS idx_edges_b ON edges(b);
        """
    )
    con.commit()


def canon_edge(u: str, v: str) -> Tuple[str, str]:
    return (u, v) if u < v else (v, u)


def db_mark_artist(con: sqlite3.Connection, mbid: str, name: str) -> None:
    con.execute(
        "INSERT OR REPLACE INTO artists(mbid, name) VALUES (?, ?)",
        (mbid, name),
    )


def db_add_edge(con: sqlite3.Connection, u: str, v: str) -> None:
    a, b = canon_edge(u, v)
    con.execute("INSERT OR IGNORE INTO edges(a, b) VALUES (?, ?)", (a, b))


def db_add_evidence(con: sqlite3.Connection, u: str, v: str, rec_id: str, title: str) -> None:
    a, b = canon_edge(u, v)
    con.execute(
        "INSERT OR IGNORE INTO evidence(a, b, recording_id, recording_title) VALUES (?, ?, ?, ?)",
        (a, b, rec_id, title),
    )


def db_neighbors(con: sqlite3.Connection, u: str) -> List[str]:
    rows1 = con.execute("SELECT b FROM edges WHERE a = ?", (u,)).fetchall()
    rows2 = con.execute("SELECT a FROM edges WHERE b = ?", (u,)).fetchall()
    return [r[0] for r in rows1] + [r[0] for r in rows2]


def db_is_expanded(con: sqlite3.Connection, u: str) -> Tuple[bool, int]:
    row = con.execute("SELECT done, last_offset FROM expanded WHERE mbid = ?", (u,)).fetchone()
    if not row:
        con.execute("INSERT INTO expanded(mbid, done, last_offset) VALUES (?, 0, 0)", (u,))
        con.commit()
        return (False, 0)
    return (row[0] == 1, int(row[1]))


def db_set_expanded(con: sqlite3.Connection, u: str, done: bool, last_offset: int) -> None:
    con.execute(
        "UPDATE expanded SET done = ?, last_offset = ? WHERE mbid = ?",
        (1 if done else 0, int(last_offset), u),
    )


def db_edge_evidence(con: sqlite3.Connection, u: str, v: str, limit: int = 3) -> List[Tuple[str, str]]:
    a, b = canon_edge(u, v)
    rows = con.execute(
        "SELECT recording_id, recording_title FROM evidence WHERE a = ? AND b = ? LIMIT ?",
        (a, b, limit),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def db_artist_name(con: sqlite3.Connection, mbid: str) -> str:
    row = con.execute("SELECT name FROM artists WHERE mbid = ?", (mbid,)).fetchone()
    return row[0] if row and row[0] else mbid


# -----------------------------
# MusicBrainz: expansión de vecinos
# -----------------------------
def extract_credit_artists(credits) -> List[Tuple[str, str]]:
    """
    credits suele ser una lista con dicts (artist + joinphrase) y, a veces,
    strings intercalados (join phrases). Nos quedamos sólo con artistas.
    """
    out = []
    for c in credits or []:
        if not isinstance(c, dict):
            continue
        a = c.get("artist")
        if not isinstance(a, dict):
            continue
        mbid = a.get("id")
        name = a.get("name") or mbid
        if mbid:
            out.append((mbid, name))
    return out


def expand_artist(con: sqlite3.Connection, artist_mbid: str) -> None:
    """
    Descarga recordings asociados al artista (browse_recordings) y añade edges por co-créditos.
    Usa includes=["artist-credits"] para tener créditos de artistas. :contentReference[oaicite:3]{index=3}
    """
    done, offset = db_is_expanded(con, artist_mbid)
    if done:
        return

    limit = 100
    fetched = 0

    while fetched < MAX_RECORDINGS_PER_ARTIST:
        res = mb_call(
            mb.browse_recordings,
            artist=artist_mbid,
            includes=["artist-credits"],
            limit=limit,
            offset=offset,
        )

        recs = res.get("recording-list", []) or []
        total = int(res.get("recording-count", 0) or 0)

        if not recs:
            db_set_expanded(con, artist_mbid, True, offset)
            con.commit()
            return

        for r in recs:
            rec_id = r.get("id")
            title = r.get("title") or ""
            credits = r.get("artist-credit", [])
            artists = extract_credit_artists(credits)

            # guarda nombres en caché
            for mbid, name in artists:
                db_mark_artist(con, mbid, name)

            # crea conexiones entre el artista base y los co-artistas del crédito
            for other_mbid, other_name in artists:
                if other_mbid == artist_mbid:
                    continue
                db_add_edge(con, artist_mbid, other_mbid)
                if rec_id:
                    db_add_evidence(con, artist_mbid, other_mbid, rec_id, title)

        offset += len(recs)
        fetched += len(recs)

        db_set_expanded(con, artist_mbid, False, offset)
        con.commit()

        if offset >= total:
            db_set_expanded(con, artist_mbid, True, offset)
            con.commit()
            return


# -----------------------------
# Búsqueda de ruta (sin límite de saltos)
# Bidirectional BFS + expansión lazy + caché en disco
# -----------------------------
def bidir_bfs_path(con: sqlite3.Connection, start: str, goal: str) -> Optional[List[str]]:
    if start == goal:
        return [start]

    # parents: child -> parent
    parents_f: Dict[str, Optional[str]] = {start: None}
    parents_b: Dict[str, Optional[str]] = {goal: None}

    qf = deque([start])
    qb = deque([goal])

    seen_f: Set[str] = {start}
    seen_b: Set[str] = {goal}

    meet: Optional[str] = None

    while qf and qb and meet is None:
        # expande el lado con la cola más pequeña (reduce explosión)
        if len(qf) <= len(qb):
            meet = step_expand(con, qf, seen_f, parents_f, seen_b)
        else:
            meet = step_expand(con, qb, seen_b, parents_b, seen_f)

    if meet is None:
        return None

    # reconstruye start -> meet
    path_f = []
    cur = meet
    while cur is not None:
        path_f.append(cur)
        cur = parents_f.get(cur)
    path_f.reverse()

    # reconstruye meet -> goal (desde atrás)
    path_b = []
    cur = parents_b.get(meet)
    while cur is not None:
        path_b.append(cur)
        cur = parents_b.get(cur)

    return path_f + path_b


def step_expand(
    con: sqlite3.Connection,
    q: deque,
    seen_this: Set[str],
    parents_this: Dict[str, Optional[str]],
    seen_other: Set[str],
) -> Optional[str]:
    u = q.popleft()

    # Expande vecinos de u si no está expandido
    expand_artist(con, u)
    neigh = db_neighbors(con, u)

    for v in neigh:
        if v in seen_this:
            continue
        seen_this.add(v)
        parents_this[v] = u
        if v in seen_other:
            return v
        q.append(v)

    return None


# -----------------------------
# Búsqueda de MBID por nombre (simple)
# -----------------------------
def search_artist(name: str):
    # 1) Intento “exacto”: artista como frase completa
    q = f'artist:"{name}"'
    res = mb_call(mb.search_artists, query=q, limit=10)
    items = res.get("artist-list", []) or []

    # 2) Si no hay resultados, fallback: búsqueda estricta por tokens
    # (musicbrainzngs permite strict=True para exigir que todos los términos aparezcan) :contentReference[oaicite:2]{index=2}
    if not items:
        res = mb_call(mb.search_artists, artist=name, limit=10, strict=True)
        items = res.get("artist-list", []) or []

    if not items:
        raise ValueError(f"No se encontró artista: {name}")

    # 3) Prioriza match exacto de nombre (case-insensitive)
    for a in items:
        if (a.get("name") or "").casefold() == name.casefold():
            return a["id"], a.get("name", name)

    # 4) Si no hay match exacto, usa el primero (mejor score según Lucene)
    return items[0]["id"], items[0].get("name", name)



def main():
    con = db_connect()
    db_init(con)

    a_name = input("Artista origen: ").strip()
    b_name = input("Artista destino: ").strip()

    a_id, a_real = search_artist(a_name)
    b_id, b_real = search_artist(b_name)

    db_mark_artist(con, a_id, a_real)
    db_mark_artist(con, b_id, b_real)
    con.commit()

    path = bidir_bfs_path(con, a_id, b_id)
    if not path:
        print("No se encontró conexión con los datos explorados.")
        return

    names = [db_artist_name(con, x) for x in path]
    print("\nCadena encontrada:")
    print(" -> ".join(names))
    print(f"\nSaltos: {len(path)-1}")

    print("\nEvidencias (por salto):")
    for i in range(len(path) - 1):
        u, v = path[i], path[i + 1]
        un, vn = names[i], names[i + 1]
        ev = db_edge_evidence(con, u, v, limit=EVIDENCE_PER_EDGE_PRINT)
        print(f"\n{un} <-> {vn}")
        if not ev:
            print("  (sin evidencia almacenada)")
        for rec_id, title in ev:
            print(f"  - {title} (recording_id={rec_id})")


if __name__ == "__main__":
    main()
