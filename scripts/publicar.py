#!/usr/bin/env python3
"""
Sincroniza los artículos de articulos/ con WordPress.

- Artículo nuevo        -> crea la entrada: programada (status=future) si su fecha es futura,
                           publicada si ya pasó.
- Artículo modificado   -> actualiza la entrada existente (texto, título, extracto, Yoast, FAQ),
                           sin tocar su fecha ni su estado. Así se añaden enlaces a artículos anteriores.
- Imagen destacada      -> una distinta en cada entrada, nunca repetida. Primero, la elegida para el tema en
                           fotos.json; si no hay, un banco de imágenes (Pexels con PEXELS_API_KEY; si no,
                           Openverse, que no pide clave); si falla, una foto de la empresa que no se haya usado.
                           Si se cambia la foto en fotos.json, solo se actualiza la imagen de la entrada.
- Enlaces [ancla](articulo:slug) -> se convierten en la URL real del artículo.
- Preguntas frecuentes  -> se guardan como datos estructurados FAQPage (los imprime el mu-plugin).
- Artículos en inglés (articulos/en/) -> se envían con jfg_lang=en: el mu-plugin les pone el idioma
                           inglés de Polylang y la categoría «Gardening tips». Enlace: /en/<slug>/.

- Bloqueo del hosting («One moment, please...») -> reintenta con esperas crecientes (unos 15 min)
                           antes de dar error; la repesca diaria cubre lo que aún falle.

Variables de entorno: WP_USER, WP_APP_PASSWORD, PEXELS_API_KEY (opcional), WP_URL (opcional).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
import time

import markdown
import requests

from articulos import (DIR_ARTICULOS, RAIZ, RE_ENLACE_ARTICULO, SITE, cargar_todos, errores_de, fotos_elegidas,
                       preguntas_frecuentes)

ESTADO = RAIZ / "publicados.json"
CATEGORIA = "Consejos de jardinería"  # la de inglés («Gardening tips») la asigna el mu-plugin
WP_URL = os.getenv("WP_URL", SITE).rstrip("/")
API = f"{WP_URL}/wp-json/wp/v2"
# Estructura de enlaces permanentes /%postname%/; Polylang pone /en/ delante en las entradas en inglés
PERMALINKS = {"es": WP_URL + "/{slug}/", "en": WP_URL + "/en/{slug}/"}
VERSION_FORMATO = "2"  # cambiarlo fuerza a reenviar todos los artículos

# Fotos reales de la empresa, ya subidas a la biblioteca de medios de WordPress (id de adjunto).
# Último recurso si no responde ningún banco de imágenes; cada una se usa una sola vez.
FOTOS_PROPIAS = [10167, 10190, 10178, 10179, 10180, 10163]
MAX_FOTO = 8 * 1024 * 1024  # bytes

resumen: list[str] = []


def salir(msg: str) -> None:
    print(f"::error::{msg}")
    escribir_resumen([f"**Error:** {msg}"])
    sys.exit(1)


def escribir_resumen(lineas: list[str]) -> None:
    ruta = os.getenv("GITHUB_STEP_SUMMARY")
    if ruta:
        with open(ruta, "a", encoding="utf-8") as f:
            f.write("\n".join(lineas) + "\n")


def cargar_estado() -> dict:
    e = json.loads(ESTADO.read_text(encoding="utf-8")) if ESTADO.exists() else {}
    e.setdefault("entradas", {})
    e.setdefault("fotos_usadas", [])
    return e


def guardar_estado(e: dict) -> None:
    ESTADO.write_text(json.dumps(e, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def huella(ruta) -> str:
    return hashlib.sha256((VERSION_FORMATO + ruta.read_text(encoding="utf-8")).encode()).hexdigest()[:16]


def enlace(a: dict, slug: str | None = None) -> str:
    """URL pública de un artículo (o de otro artículo del mismo idioma, por su slug)."""
    return PERMALINKS[a["idioma"]].format(slug=slug or a["slug"])


def html_de(a: dict) -> str:
    # Los enlaces articulo:slug solo apuntan a artículos del mismo idioma (lo comprueba el validador)
    cuerpo = RE_ENLACE_ARTICULO.sub(lambda m: f"]({enlace(a, m.group(1))})", a["cuerpo"])
    return markdown.markdown(cuerpo, extensions=["extra", "sane_lists"])


def faq_schema(a: dict) -> str:
    pares = preguntas_frecuentes(a["cuerpo"], a["idioma"])
    if not pares:
        return ""
    url = enlace(a)
    datos = {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "@id": f"{url}#faq",
        "mainEntity": [
            {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": r}}
            for q, r in pares
        ],
    }
    if a["idioma"] == "en":
        datos["inLanguage"] = "en-GB"
    return json.dumps(datos, ensure_ascii=False)


class _Bloqueo(Exception):
    """El hosting ha contestado con su página antibots o está saturado: la petición no ha llegado a WordPress."""


# Esperas entre reintentos cuando el hosting bloquea (segundos): en total, unos 15 minutos.
ESPERAS_BLOQUEO = [30, 60, 120, 240, 450]


def _es_bloqueo(r: requests.Response) -> bool:
    """Página «One moment, please...» del hosting, o respuesta de saturación (429/502/503/504) sin JSON."""
    tipo = r.headers.get("Content-Type", "")
    if "json" in tipo:
        return False
    if r.status_code in (403, 429, 502, 503, 504):
        return True
    return r.status_code < 400 and "html" in tipo


class _Sesion(requests.Session):
    """Session que reintenta con esperas crecientes cuando el hosting bloquea la petición.

    Solo se reintenta si la respuesta no viene de WordPress (página antibots o error de saturación
    sin JSON) o si falla la conexión antes de enviar nada, así que repetir un POST no crea duplicados.
    """

    def request(self, method, url, *args, **kwargs):
        for intento, espera in enumerate([*ESPERAS_BLOQUEO, None], start=1):
            try:
                r = super().request(method, url, *args, **kwargs)
                if not _es_bloqueo(r):
                    return r
                motivo = f"{r.status_code} {r.headers.get('Content-Type')} ({' '.join(r.text[:80].split())!r})"
            except requests.ConnectionError as ex:
                if method.upper() != "GET" and not isinstance(ex, requests.exceptions.ConnectTimeout):
                    raise
                r, motivo = None, f"sin conexión ({ex.__class__.__name__})"
            if espera is None:
                if r is not None:
                    return r  # que ok() muestre el error con el contenido de la respuesta
                raise requests.ConnectionError(f"WordPress sigue sin responder tras {intento} intentos: {motivo}")
            print(f"::warning::El hosting ha bloqueado {method} {url} [{motivo}]. "
                  f"Reintento {intento}/{len(ESPERAS_BLOQUEO)} dentro de {espera} s.")
            time.sleep(espera)
            # Cookies nuevas: algunas protecciones marcan la sesión que ya han bloqueado
            self.cookies.clear()
        raise AssertionError("inalcanzable")


class WP:
    def __init__(self, usuario: str, clave: str):
        self.s = _Sesion()
        self.s.auth = (usuario, clave)
        self.s.headers["User-Agent"] = "blog-jardineria-github/1.0"
        self.s.headers["Accept"] = "application/json"

    def ok(self, r: requests.Response):
        if r.status_code >= 400:
            raise RuntimeError(f"WordPress {r.status_code} en {r.request.method} {r.url}: {r.text[:400]}")
        try:
            return r.json()
        except ValueError:
            raise RuntimeError(f"WordPress no ha devuelto JSON ({r.status_code}, {r.headers.get('Content-Type')}) "
                               f"en {r.request.method} {r.url}: {' '.join(r.text[:400].split())!r}") from None

    def yo(self):
        return self.ok(self.s.get(f"{API}/users/me", timeout=30))

    def categoria(self, nombre: str) -> int:
        for c in self.ok(self.s.get(f"{API}/categories", params={"search": nombre, "per_page": 100}, timeout=30)):
            if c["name"].strip().lower() == nombre.lower():
                return c["id"]
        return self.ok(self.s.post(f"{API}/categories", json={"name": nombre}, timeout=30))["id"]

    def por_slug(self, slug: str):
        r = self.ok(self.s.get(f"{API}/posts", params={
            "slug": slug, "status": "publish,future,draft,pending,private",
            "_fields": "id,link,status,featured_media"}, timeout=30))
        return r[0] if r else None

    def entrada(self, post_id: int):
        r = self.s.get(f"{API}/posts/{post_id}", params={"context": "edit", "_fields": "id,link,status,featured_media"}, timeout=30)
        return None if r.status_code == 404 else self.ok(r)

    def subir_imagen(self, datos: bytes, nombre: str, alt: str, pie: str) -> int:
        m = self.ok(self.s.post(f"{API}/media", data=datos, timeout=120, headers={
            "Content-Disposition": f'attachment; filename="{nombre}"', "Content-Type": "image/jpeg"}))
        self.ok(self.s.post(f"{API}/media/{m['id']}", json={"alt_text": alt, "caption": pie, "title": alt}, timeout=30))
        return m["id"]

    def crear(self, payload: dict) -> dict:
        return self.ok(self.s.post(f"{API}/posts", json=payload, timeout=60))

    def actualizar(self, post_id: int, payload: dict) -> dict:
        return self.ok(self.s.post(f"{API}/posts/{post_id}", json=payload, timeout=60))


def descargar(url: str) -> bytes:
    r = requests.get(url, timeout=60, headers={"User-Agent": "blog-jardineria-github/1.0"})
    r.raise_for_status()
    if not r.content.startswith(b"\xff\xd8") or len(r.content) > MAX_FOTO:
        raise ValueError(f"no es un JPEG válido o pesa demasiado ({len(r.content)} bytes): {url}")
    return r.content


def foto_por_id_pexels(num: str) -> dict:
    url = f"https://images.pexels.com/photos/{num}/pexels-photo-{num}.jpeg?auto=compress&cs=tinysrgb&w=1600"
    return {"foto": f"pexels:{num}", "datos": descargar(url), "pie": "Foto: Pexels"}


def buscar_pexels(consulta: str):
    """Candidatas de Pexels: (referencia, url, pie). Vacío si no hay clave."""
    clave = os.getenv("PEXELS_API_KEY", "").strip()
    if not clave:
        return []
    r = requests.get("https://api.pexels.com/v1/search", timeout=30, headers={"Authorization": clave},
                     params={"query": consulta, "per_page": 40, "orientation": "landscape"})
    r.raise_for_status()
    return [(f"pexels:{p['id']}", p["src"]["large2x"], f"Foto: {p['photographer']} en Pexels")
            for p in r.json().get("photos", [])]


def buscar_openverse(consulta: str):
    """Candidatas de Openverse con licencia CC0 o dominio público (uso comercial sin atribución). No pide clave."""
    r = requests.get("https://api.openverse.org/v1/images/", timeout=30,
                     headers={"User-Agent": "blog-jardineria-github/1.0"},
                     params={"q": consulta, "license": "cc0,pdm", "category": "photograph", "extension": "jpg",
                             "aspect_ratio": "wide", "page_size": 20})
    r.raise_for_status()
    return [(f"openverse:{p['id']}", p["url"], "Foto: Openverse (CC0)")
            for p in r.json().get("results", []) if (p.get("width") or 0) >= 1000]


def foto_de_banco(consulta: str, usadas: set[str]) -> dict | None:
    """Primera foto no usada de los bancos de imágenes, por orden de relevancia."""
    for q in (consulta, "mediterranean garden", "gardening"):
        for buscar in (buscar_pexels, buscar_openverse):
            try:
                candidatas = [c for c in buscar(q) if c[0] not in usadas]
            except (requests.RequestException, ValueError, KeyError) as ex:
                print(f"::warning::{buscar.__name__}({q!r}) ha fallado: {ex}")
                continue
            for ref, url, pie in candidatas[:5]:
                try:
                    return {"foto": ref, "datos": descargar(url), "pie": pie}
                except (requests.RequestException, ValueError) as ex:
                    print(f"::warning::No se puede descargar {ref}: {ex}")
    return None


def fotos_usadas(estado: dict, salvo: str = "") -> set[str]:
    """Fotos que no se pueden usar: las de otras entradas y las reservadas para otros temas en fotos.json."""
    usadas = {r["foto"] for ruta, r in estado["entradas"].items() if r.get("foto") and ruta != salvo}
    return usadas | {f["foto"] for f in fotos_elegidas().values()} | set(estado["fotos_usadas"])


def elegir_foto(a: dict, estado: dict) -> dict | None:
    """Foto para una entrada: {"foto": referencia, "alt": …} y, si hay que subirla, "datos" y "pie"."""
    elegida = fotos_elegidas().get(a["tema"])
    if elegida:
        tipo, num = elegida["foto"].split(":", 1)
        if tipo == "medio":
            return {"foto": elegida["foto"]}
        try:
            return {**foto_por_id_pexels(num), "alt": elegida["alt"]}
        except (requests.RequestException, ValueError) as ex:
            print(f"::warning::{a['ruta']}: no se puede descargar la foto elegida {elegida['foto']}: {ex}")
    usadas = fotos_usadas(estado, a["ruta"])
    foto = foto_de_banco(a["imagen_busqueda"], usadas)
    if foto:
        return {**foto, "alt": a["imagen_alt"]}
    for num in FOTOS_PROPIAS:
        if f"medio:{num}" not in usadas:
            return {"foto": f"medio:{num}"}
    print(f"::warning::{a['ruta']}: no hay ninguna foto nueva; la entrada va sin imagen y se reintenta mañana")
    return None


def id_de_medio(wp: WP, a: dict, foto: dict) -> int:
    if "datos" in foto:
        return wp.subir_imagen(foto["datos"], f"{a['slug']}.jpg", foto["alt"], foto["pie"])
    return int(foto["foto"].split(":", 1)[1])


def payload_de(a: dict, cat: int) -> dict:
    """Campos de la entrada que se envían siempre (al crearla y al actualizarla)."""
    payload = {
        "title": a["titulo"],
        "content": html_de(a),
        "excerpt": a["extracto"],
        "meta": {
            "_yoast_wpseo_title": a["meta_titulo"],
            "_yoast_wpseo_metadesc": a["meta_descripcion"],
            "_yoast_wpseo_focuskw": a["keyword"],
            "_jfg_faq_schema": faq_schema(a),
        },
    }
    if a["idioma"] == "en":
        # El mu-plugin pone el idioma de Polylang y la categoría «Gardening tips» (en inglés)
        payload["jfg_lang"] = "en"
    else:
        payload["categories"] = [cat]
    return payload


def main() -> None:
    usuario, clave = os.getenv("WP_USER", "").strip(), os.getenv("WP_APP_PASSWORD", "").strip()
    if not usuario or not clave:
        salir("Faltan los secrets WP_USER y/o WP_APP_PASSWORD en el repositorio (Settings → Secrets → Actions).")

    estado = cargar_estado()
    todos, errores_lectura = cargar_todos()
    for err in errores_lectura:
        print(f"::error::{err}")

    pendientes = []
    for a in todos.values():
        ruta = DIR_ARTICULOS / a["ruta"]
        reg = estado["entradas"].get(a["ruta"])
        cambiado = not reg or reg.get("huella") != huella(ruta)
        sin_imagen = reg and not reg.get("imagen")
        elegida = fotos_elegidas().get(a["tema"])
        otra_foto = bool(reg and elegida and reg.get("foto") != elegida["foto"])
        # Yoast aún no ha recalculado los datos de compartir (og:image) con la foto actual
        sin_refrescar = reg and reg.get("imagen") and not reg.get("imagen_seo")
        if cambiado or sin_imagen or otra_foto or sin_refrescar:
            pendientes.append((a, ruta, reg, cambiado, otra_foto))

    if not pendientes:
        print("Nada que publicar ni actualizar")
        escribir_resumen(["Nada que publicar ni actualizar: WordPress está al día."])
        return

    wp = WP(usuario, clave)
    try:
        yo = wp.yo()
    except RuntimeError as ex:
        salir(f"No se puede conectar con WordPress como «{usuario}»: {ex}")
    print(f"Conectado como {yo['name']}")
    cat = wp.categoria(CATEGORIA)
    ahora = dt.datetime.now(dt.timezone.utc)
    fallos = 0
    resumen.append("| Artículo | Acción | Estado | Fecha |\n|---|---|---|---|")

    for a, ruta, reg, cambiado, otra_foto in sorted(pendientes, key=lambda x: x[0]["fecha_dt"]):
        try:
            errores = errores_de(a, todos)
            if errores:
                raise ValueError("; ".join(errores))

            existente = wp.entrada(reg["post_id"]) if reg else None
            if not existente:
                existente = wp.por_slug(a["slug"])

            # Si solo cambia la foto, no se reenvía el texto: así no se pisan retoques hechos en WordPress
            payload = payload_de(a, cat) if cambiado or not existente else {}

            ref_foto = (reg or {}).get("foto", "")
            if otra_foto or not existente or not existente.get("featured_media"):
                foto = elegir_foto(a, estado)
                if foto:
                    payload["featured_media"] = id_de_medio(wp, a, foto)
                    ref_foto = foto["foto"]

            if existente:
                post = wp.actualizar(existente["id"], payload)
                accion = "actualizada" if cambiado else "imagen cambiada" if payload else "datos de imagen refrescados"
            else:
                payload.update({"slug": a["slug"], "comment_status": "closed"})
                fecha_utc = a["fecha_dt"].astimezone(dt.timezone.utc)
                if fecha_utc > ahora + dt.timedelta(minutes=10):
                    payload["status"] = "future"
                    payload["date_gmt"] = fecha_utc.strftime("%Y-%m-%dT%H:%M:%S")
                else:
                    payload["status"] = "publish"
                post = wp.crear(payload)
                accion = "creada"

            # WordPress asigna la imagen después de guardar la entrada, y Yoast calcula og:image al guardar:
            # sin este segundo guardado, al compartir la entrada saldría la foto anterior.
            if "featured_media" in payload and post.get("featured_media"):
                post = wp.actualizar(post["id"], {"featured_media": post["featured_media"]})

            meta = post.get("meta") or {}
            yoast_ok = True
            if "_yoast_wpseo_metadesc" not in meta or "_jfg_faq_schema" not in meta:
                print(f"::warning::{a['ruta']}: WordPress no ha guardado los datos de Yoast/FAQ. ¿Está subido wordpress/yoast-rest-meta.php a mu-plugins?")
                yoast_ok = False
            if a["idioma"] == "en" and post.get("jfg_lang") != "en":
                print(f"::warning::{a['ruta']}: la entrada no ha quedado en inglés (jfg_lang={post.get('jfg_lang')!r}). "
                      "¿Está subida la versión 3 de wordpress/yoast-rest-meta.php a mu-plugins y Polylang activo?")
                yoast_ok = False

            estado["entradas"][a["ruta"]] = {
                "post_id": post["id"],
                "enlace": enlace(a),
                "estado": post["status"],
                "fecha": a["fecha"],
                "imagen": bool(post.get("featured_media")),
                "foto": ref_foto,
                "imagen_seo": bool(post.get("featured_media")),
                # Si Yoast no recibió los datos, no se guarda la huella: se reintentará en la próxima ejecución
                "huella": huella(ruta) if yoast_ok else "",
            }
            guardar_estado(estado)
            resumen.append(f"| [{a['titulo']}]({enlace(a)}) | {accion} | {post['status']} | {a['fecha']} |")
            print(f"{a['ruta']}: {accion} ({post['status']}, id {post['id']})")
        except Exception as ex:  # noqa: BLE001
            fallos += 1
            print(f"::error::{a['ruta']}: {ex}")
            motivo = re.sub(r"[|\n]", " ", str(ex))[:200]
            resumen.append(f"| {a['ruta']} | ERROR: {motivo} | | |")

    escribir_resumen(["## Sincronización con WordPress", *resumen])
    if fallos:
        sys.exit(1)


if __name__ == "__main__":
    main()
