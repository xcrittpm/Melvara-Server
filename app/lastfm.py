"""Last.fm con la clave de API (y el secreto) de quien despliega el servidor.

Así nadie tiene que crearse su propia clave: búsqueda, listas de éxitos y escuchas en el perfil de cada uno.
La clave y el secreto nunca salen del servidor. Solo se usan título, artista y álbum (no imágenes ni
biografías).
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
import unicodedata
from urllib.parse import urlencode

import httpx

log = logging.getLogger("melvara.lastfm")
API = "https://ws.audioscrobbler.com/2.0/"


# Únicos métodos de Last.fm que la app puede pedir firmar (iniciar sesión y escuchas).
SIGNED_METHODS = {"auth.getToken", "auth.getSession", "auth.getMobileSession", "track.updateNowPlaying", "track.scrobble", "track.love", "track.unlove"}
# Los que registran escuchas: gratis también sin Last.fm Pro (anuncio de Last.fm del 26/11/2026). Los demás (leer
# listas, conectar con usuario y contraseña…) pueden fallar sin Pro aunque las escuchas sigan bien.
SCROBBLE_METHODS = {"track.updateNowPlaying", "track.scrobble"}


# ------------------------------------------------------------------ limpieza de la búsqueda
#
# track.search de Last.fm busca en el título y también en el artista, así que «the cure olivia rodrigo»
# devuelve todas las canciones de Olivia Rodrigo, y mezcla vídeos, karaokes y subidas de cuentas raras
# con pocos oyentes. Se limpia antes de dárselo a la app.

# Si aparecen en el título (y no en lo buscado), no es la canción sino otra cosa.
JUNK = ("video", "karaoke", "in the style of", "originally performed", "made famous", "tribute",
        "8 bit", "nightcore", "sped up", "slowed", "instrumental version", "backing track", "lyrics")
# «Canción - Remastered 2011», «Canción (2010 Remaster)»… es la misma canción.
VERSION = re.compile(r"\s*(?:-\s*|[(\[])\s*(?:\d{4}\s+)?(?:remaster(?:ed)?|remasterizad[oa])(?:\s+\d{4})?(?:\s+version)?\s*[)\]]?\s*$",
                     re.IGNORECASE)


def _words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", text)


def clean_search(query: str, items: list[dict], limit: int = 30) -> list[dict]:
    """Quita lo que no es (otras canciones del artista, vídeos, karaokes, subidas raras), junta las
    versiones remasterizadas y pone primero la canción que se llama como lo buscado."""
    wanted = _words(query)
    if not wanted:
        return items[:limit]
    wanted_text = " ".join(wanted)

    def junk(item: dict) -> bool:
        title = " ".join(_words(item["title"]))
        if any(marker in title and marker not in wanted_text for marker in JUNK):
            return True
        # Subidas de cuentas que no son artistas («the cure • Olivia Rodrigo» de «Anúncios limitados…»).
        return "•" in item["title"] or "•" in item["artist"]

    candidates = [i for i in items if not junk(i)]
    top = max((i["listeners"] for i in candidates), default=0)
    candidates = [i for i in candidates if i["listeners"] >= 1000 or i["listeners"] >= top * 0.002]

    # Todas las palabras buscadas tienen que estar en el título o en el artista.
    def relevant(item: dict) -> bool:
        have = set(_words(item["title"])) | set(_words(item["artist"]))
        return all(w in have for w in wanted)

    strict = [i for i in candidates if relevant(i)]
    chosen = strict or candidates

    # Una sola por canción: la versión con más oyentes.
    best: dict[tuple[str, str], dict] = {}
    for item in chosen:
        key = (" ".join(_words(VERSION.sub("", item["title"]))), " ".join(_words(item["artist"])))
        if key not in best or item["listeners"] > best[key]["listeners"]:
            best[key] = item

    def exact(item: dict) -> bool:
        # El título es justo lo buscado (con o sin el nombre del artista).
        title = _words(VERSION.sub("", item["title"]))
        rest = [w for w in wanted if w not in set(_words(item["artist"]))]
        return title == wanted or (bool(rest) and title == rest)

    ordered = sorted(best.values(), key=lambda i: (not exact(i), -i["listeners"]))
    return ordered[:limit]


def key_rejected(code, message: str) -> bool:
    """El error es de la clave del servidor (10: no válida, 13: firma mala, 26: suspendida, o lo que diga Last.fm de
    Pro), no de la sesión de una persona."""
    return code in (10, 13, 26) or bool(re.search(r"\bpro\b|subscri", message or "", re.IGNORECASE))


def read_rejected(code, message: str) -> bool:
    """Esta clave no puede leer datos (sin Last.fm Pro). Leer no lleva sesión: un «sin permiso» (4, 12, 18, 27) es de
    la clave. Last.fm no ha dicho qué código dará."""
    return key_rejected(code, message) or code in (4, 12, 18, 27)


class LastFM:
    def __init__(self, api_key: str, secret: str = ""):
        self.api_key = api_key
        self.secret = secret
        self._rejected_read = False
        self._rejected_sign = False
        # Para la web de administración: cuándo se registró la última escucha y el último error al registrar.
        self.last_scrobble: float | None = None
        self.last_error: tuple[float, str] | None = None
        self._client = httpx.AsyncClient(timeout=15.0, headers={"User-Agent": "MelvaraServer/2"})

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    @property
    def can_sign(self) -> bool:
        return bool(self.api_key and self.secret)

    @property
    def rejected(self) -> bool:
        """Last.fm rechazó la clave al registrar la última escucha: nadie registra (la app avisa al administrador)."""
        return self.enabled and self._rejected_sign

    @property
    def read_rejected(self) -> bool:
        """Last.fm no dejó leer sus listas la última vez (sin Pro). Las escuchas van aparte: pueden seguir bien."""
        return self.enabled and self._rejected_read

    def forget_rejection(self) -> None:
        self._rejected_read = self._rejected_sign = False

    def _noted(self, data: dict, sign: bool) -> dict:
        failed = isinstance(data, dict) and "error" in data
        rejected = key_rejected if sign else read_rejected
        if failed and rejected(data.get("error"), str(data.get("message") or "")):
            value = True
        elif not failed:
            value = False
        else:
            return data  # otro error (sesión caducada, usuario que no existe…): no dice nada de la clave
        if sign:
            if value:
                self.last_error = (time.time(), str(data.get("message") or "")[:200])
            else:
                self.last_scrobble = time.time()
            self._rejected_sign = value
        else:
            self._rejected_read = value
        return data

    async def signed(self, method: str, params: dict[str, str]) -> dict:
        """Llamada firmada en nombre de la app (la sesión del usuario va en `sk`). Devuelve lo que diga Last.fm."""
        if method not in SIGNED_METHODS:
            raise ValueError("Método no permitido")
        if not self.can_sign:
            raise ValueError("Este servidor no tiene configurado el secreto de Last.fm")
        all_params = {k: str(v) for k, v in params.items() if k not in ("api_key", "api_sig", "format", "method")}
        all_params.update({"method": method, "api_key": self.api_key})
        base = "".join(k + all_params[k] for k in sorted(all_params)) + self.secret
        all_params["api_sig"] = hashlib.md5(base.encode()).hexdigest()
        all_params["format"] = "json"
        resp = await self._client.post(API, data=all_params)
        try:
            data = resp.json()
            return self._noted(data, sign=True) if method in SCROBBLE_METHODS else data
        except ValueError:
            return {"error": resp.status_code, "message": "Last.fm no respondió bien"}

    async def web_auth(self) -> dict:
        """Para conectar por la web de Last.fm: un token y la página donde la persona lo autoriza. Después, la app pide
        `auth.getSession`. La contraseña no pasa por aquí (en la página va la clave de API, que no es secreta)."""
        data = await self.signed("auth.getToken", {})
        token = data.get("token")
        if not token:
            raise ValueError(f"Last.fm: {data.get('message') or 'no respondió bien'}")
        return {"token": token, "url": f"https://www.last.fm/api/auth/?{urlencode({'api_key': self.api_key, 'token': token})}"}

    async def charts(self, country: str | None, limit: int = 100, kind: str | None = None,
                     value: str | None = None) -> list[dict]:
        """Lo más escuchado en Last.fm: en el mundo, en un país (nombre en inglés, p. ej. «spain»), con una
        etiqueta (`kind="tag"`), de un usuario de Last.fm (`"user"`, últimos 3 meses) o de un artista."""
        if kind == "tag":
            data = await self._call("tag.gettoptracks", tag=value or "", limit=str(limit))
        elif kind == "user":
            data = await self._call("user.gettoptracks", user=value or "", period="3month", limit=str(limit))
        elif kind == "artist":
            data = await self._call("artist.gettoptracks", artist=value or "", autocorrect="1", limit=str(limit))
        elif country:
            data = await self._call("geo.gettoptracks", country=country, limit=str(limit))
        else:
            data = await self._call("chart.gettoptracks", limit=str(limit))
        if "error" in data:
            raise ValueError(data.get("message") or "Last.fm no encontró esa lista")
        tracks = (data.get("tracks") or data.get("toptracks") or {}).get("track", []) or []
        if isinstance(tracks, dict):  # Last.fm devuelve un objeto suelto si solo hay una
            tracks = [tracks]
        return [{"title": t.get("name", ""), "artist": (t.get("artist") or {}).get("name", "")}
                for t in tracks if t.get("name")][:limit]

    async def _call(self, method: str, **params) -> dict:
        resp = await self._client.get(API, params={"method": method, "api_key": self.api_key, "format": "json", **params})
        # Last.fm responde 4xx con un JSON de error (p. ej. «User not found»): se devuelve para explicarlo.
        if resp.status_code >= 400:
            try:
                return self._noted(resp.json(), sign=False)
            except ValueError:
                resp.raise_for_status()
        return self._noted(resp.json(), sign=False)

    async def search(self, query: str, limit: int = 30) -> list[dict]:
        # Se piden más de las que se dan: la limpieza quita bastantes.
        data = await self._call("track.search", track=query, limit=str(max(limit, 50)))
        items = data.get("results", {}).get("trackmatches", {}).get("track", []) or []
        out = []
        for t in items:
            name, artist = (t.get("name") or "").strip(), (t.get("artist") or "").strip()
            if name and artist:
                out.append({"title": name, "artist": artist, "album": None, "year": None,
                            "listeners": int(t.get("listeners") or 0), "url": t.get("url")})
        out = clean_search(query, out, limit)
        # El álbum solo viene al pedir cada canción: se pide para las primeras.
        for item in out[:10]:
            try:
                info = await self._call("track.getInfo", track=item["title"], artist=item["artist"])
                album = (info.get("track", {}).get("album") or {}).get("title")
                item["album"] = album or None
            except (httpx.HTTPError, ValueError):
                pass
        return out
