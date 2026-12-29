#!/usr/bin/env python3
"""
Vigilante de empleos.
Revisa sitios de empleo de Uruguay y manda al grupo "Empleos" de Telegram cada oferta nueva
que cumple las condiciones de config_empleos.json. Es independiente del vigilante de precios.
"""
import hashlib
import html
import json
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

CARPETA = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(CARPETA, "config_empleos.json"), encoding="utf-8") as f:
    CONFIG = json.load(f)
ARCHIVO = os.path.join(CARPETA, "empleos_enviados.json")

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
REPORTE = os.environ.get("REPORTE", "0") == "1"
INICIO = time.time()
AHORA = datetime.now(timezone.utc)
HOY = AHORA.strftime("%Y-%m-%d")

S = requests.Session()
S.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept-Language": "es-UY,es;q=0.9",
})


class SitioCaido(Exception):
    """El sitio bloqueó al bot, no respondió o cambió de formato."""


def queda_tiempo():
    return time.time() - INICIO < CONFIG.get("tiempo_maximo_segundos", 900)


def pedir(url, **kw):
    time.sleep(0.4)
    try:
        r = S.request("POST" if "json" in kw else "GET", url, timeout=25, **kw)
    except requests.RequestException as e:
        raise SitioCaido(type(e).__name__)
    if not r.ok:
        raise SitioCaido(f"error {r.status_code}")
    if "charset" not in r.headers.get("Content-Type", "").lower():
        r.encoding = "utf-8"
    return r


# ----------------------------------------------------------------- textos --

def norm(s):
    """Minúsculas y sin tildes, con el mismo largo que el original (así se puede recortar el texto real)."""
    return "".join((unicodedata.normalize("NFKD", c)[0].lower() or c)[0] for c in s)


def limpio(s):
    """Saca el HTML y los espacios raros, conservando los renglones."""
    s = re.sub(r"<br\s*/?>|</(p|li|div|h\d|ul)>", "\n", str(s or ""), flags=re.I)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s)).replace("\xa0", " ")
    s = re.sub(r"[ \t\r]+", " ", s)
    return re.sub(r"\s*\n\s*", "\n", s).strip()


def palabras(lista):
    return re.compile(r"(?<!\w)(?:" + "|".join(lista) + r")(?!\w)")


SI = palabras(CONFIG["puestos_si"])
NO = palabras(CONFIG["puestos_no"])
IDEAL = palabras(CONFIG["zona_ideal"])
PUNTA = palabras(CONFIG["zona_punta_del_este"])
OTRAS = palabras(CONFIG["zona_no"])


def frases(n):
    return re.split(r"[\n;]|\.(?=\s|$)", n)


UNIVERSIDAD = re.compile(r"universitari|licenciatura|carrera de grado|titulo de grado|"
                         r"(titulo|egresad\w+|recibid\w+|graduad\w+) (de |en |como )?(licenciad|ingenier|contador|abogad|arquitect|economi)|"
                         r"estudiantes? (avanzad\w+ )?(de|en) (la carrera|ingenieria|ciencias|administracion de empresas|economia|derecho)")
OPCIONAL = re.compile(r"valor|deseable|preferen|no excluyente|no es necesari|no se requiere|no requiere|plus|sin titulo|ideal")


def pide_universidad(titulo, texto):
    return any(UNIVERSIDAD.search(f) and not OPCIONAL.search(f) for f in [norm(titulo)] + frases(norm(texto)))


# ---------------------------------------------------------------- horario --

FINDE = re.compile(r"(?<!\w)(sabados?|domingos?|fin(?:es)? de semana|rotativ[oa]s?|(?:descanso|libre) entre semana)(?!\w)")
FECHA_O_LUGAR = re.compile(r"^(,? \d{1,2} de |,? \d{1,2}/| burgueno| arena| perez)")
LIBRE = re.compile(r"libres?|francos?|no se trabaja|descans\w+|no trabaj\w+")
LUNES_VIERNES = re.compile(r"(?<!\w)(lunes|lun|l) (a|-|al) (viernes|vie|v)(?!\w)|(?<!\w)l-v(?!\w)|lunes-viernes")
HORAS = re.compile(r"(?<![\d$/.,])([01]?\d|2[0-3])(?:[:.]([0-5]\d))? ?(?:hs?\.?|horas)? ?(?:a|-|–|hasta(?: las)?) ?(?:las )?"
                   r"([01]?\d|2[0-4])(?:[:.]([0-5]\d))? ?(hs?|hrs|horas)?(?![\d/])")
TURNO = re.compile(r"(?:turno|horario)s?(?: de| de la| por la)? (matutin\w+|manana|vespertin\w+|tarde(?:[ -/]noche)?|nocturn\w+|noche)"
                   r"|por la(?:s)? (mananas?|tardes?|noches?)")
CARGA = re.compile(r"\d{2,3} ?(?:hs|horas) (?:semanales|mensuales)|part[ -]?time|full[ -]?time|medio horario|tiempo completo|jornada (?:completa|parcial)")


def ver_horario(titulo, texto):
    """Devuelve lo que el aviso DICE del horario. Lo que no dice queda en None."""
    real = titulo + "\n" + texto
    n = norm(real)
    trozos, malo, libre = [], None, False

    for m in FINDE.finditer(n):
        antes = re.split(r"[\n.;]", n[max(0, m.start() - 45):m.start()])[-1]
        despues = re.split(r"[\n.;]", n[m.end():m.end() + 45])[0]
        if m[1].startswith(("sab", "dom")) and (FECHA_O_LUGAR.search(despues) or antes.endswith("santo ")):
            continue
        if m[1].startswith("rotativ"):
            if re.search(r"(sin|no) [^,]*$", antes):
                continue
            malo = malo or "turnos rotativos"
        elif m[1].endswith("entre semana"):
            malo = malo or m[1]
        elif re.search(r"(lunes|martes|miercoles|jueves|viernes)( a| y|,| -)+( los)? $", antes):
            malo = malo or m[1]
        elif LIBRE.search(antes + " " + despues):
            # "domingos libres" solo no asegura el sábado; "fines de semana libres" o los dos días sí
            cerca = antes + m[1] + despues
            if m[1].startswith("fin") or ("sabado" in cerca and "domingo" in cerca):
                libre = True
        elif re.search(r"(sin|ni) (los )?$", antes):
            libre = libre or m[1].startswith("fin")
        else:
            malo = malo or m[1]

    lv = LUNES_VIERNES.search(n)
    if lv:
        trozos.append(real[lv.start():lv.end()])
    rango = None
    for m in HORAS.finditer(n):
        contexto = n[max(0, m.start() - 40):m.start()]
        if not (m[2] or m[4] or m[5] or re.search(r"horario|lunes|viernes|turno|jornada", contexto)):
            continue
        if re.match(r" (semanales|mensuales|de experiencia|anos|dias|meses)", n[m.end():m.end() + 15]):
            continue
        ini, fin = int(m[1]) + int(m[2] or 0) / 60, int(m[3]) + int(m[4] or 0) / 60
        rango = (ini, fin)
        trozos.append(real[m.start():m.end()].strip())
        break
    turno = TURNO.search(n)
    if turno:
        trozos.append(real[turno.start():turno.end()])
    nombre_turno = (turno[1] or turno[2]) if turno else ""
    if rango:
        manana = 5 <= rango[0] <= 10 and rango[0] < rango[1] <= 15
    elif turno:
        manana = nombre_turno.startswith(("ma"))
    else:
        manana = None
    carga = CARGA.search(n)
    if carga:
        trozos.append(real[carga.start():carga.end()])
    return {"malo": malo, "manana": manana, "lunes_a_viernes": bool(lv),
            "libre": True if (libre or lv) and not malo else None,
            "dice": bool(rango or turno),
            "texto": ", ".join(dict.fromkeys(" ".join(t.split()) for t in trozos))}


PLATA = re.compile(r"(?:\$u?|u\$s|usd|uyu) ?\d[\d.,]*\d(?: ?(?:a|-) ?(?:\$u?|u\$s|usd)? ?\d[\d.,]*\d)?(?: (?:nominal(?:es)?|liquidos?|por hora|mensual(?:es)?))*")


def ver_salario(texto):
    n = norm(texto)
    for m in PLATA.finditer(n):
        if re.search(r"sueldo|salari|remunera|nominal|liquido|ingreso|jornal|paga", n[max(0, m.start() - 90):m.end()]):
            return " ".join(texto[m.start():m.end()].split())
    return ""


CIERRE = re.compile(r"(?:hasta(?: el)?|cierre(?: de \w+)?:?|vence(?: el)?)(?: dia)?(?: (?:lunes|martes|miercoles|jueves|viernes|sabado|domingo))? "
                    r"(\d{1,2} de (?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|se(?:p)?tiembre|octubre|noviembre|diciembre)(?: (?:de |del )?20\d\d)?|\d{1,2}/\d{1,2}(?:/\d{2,4})?)")
POSTULAR = re.compile(r"postul|inscri|cv|curricul|cierre|anotar|recib|vence")


def ver_cierre(texto):
    n = norm(texto)
    for m in CIERRE.finditer(n):
        if POSTULAR.search(n[max(0, m.start() - 90):m.end()]):
            return texto[m.start(1):m.end(1)]
    return ""


# ----------------------------------------------------------------- sitios --
# Cada lector devuelve ofertas: id, puesto, empresa, lugar, url y, si están, publicado, texto, salario, cierre, horario.
# "detalle" es una función que completa la oferta; solo se llama si el puesto y la zona sirven.

def fecha_iso(s):
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)", str(s or ""))
    return f"{m[3]}/{m[2]}/{m[1]}" if m and m[1] != "0000" else ""


def leer_uruguay_concursa(t):
    base = "https://www.uruguayconcursa.gub.uy"
    S.headers["Referer"] = base + "/search"

    def buscar(**filtro):
        lista, pag = [], 1
        while pag <= 20:
            d = pedir(base + "/api-backend/llamados/find", json={"llamadosFiltros": {
                "PaginaActual": pag, "CntPorPagina": 200, "ListaLlaEstWeb": ["Abierto", "Proximo"], **filtro}}).json()
            if "ListaLlamados" not in d:
                raise SitioCaido("cambió el formato")
            lista += d["ListaLlamados"] or []
            if pag >= int(d.get("cntPaginas") or 1):
                break
            pag += 1
        return lista

    def detalle(o):
        d = pedir(f"{base}/api-backend/llamados/get/?Llaid={o['id']}").json()["ListaLlamados"][0]
        oo = d.get("DatosOO") or {}
        campos = [d.get(k) for k in ("LlaCarHor", "LlaLugDes", "LlaReqExc", "LlaRet", "LlaConTra")]
        campos += [oo.get(k) for k in ("LLaOOPerDenFun", "LLaOOPerReqEsp", "LlaOOPerComInt")]
        o["texto"] = "\n".join(limpio(c) for c in campos if c and limpio(c) != ".")
        o["horario"] = limpio(d.get("LlaCarHor"))
        o["salario"] = ver_salario("sueldo " + limpio(d.get("LlaRet"))) or limpio(d.get("LlaRet"))[:120]
        if limpio(d.get("LlaLugDes")):
            o["lugar"] = " ".join(limpio(d["LlaLugDes"]).split())[:120]

    locales = buscar(DepId=t["departamento"])
    en_maldonado = {l["LlaId"] for l in locales}
    out = []
    for l in locales + [l for l in buscar() if l["LlaId"] not in en_maldonado]:
        local = l["LlaId"] in en_maldonado
        ente = any(norm(e) in norm(l.get("Inciso", "")) for e in CONFIG["entes_en_todo_el_pais"])
        if not local and not ente:
            continue
        if norm(l.get("TipTarDsc") or "") in ("docentes", "profesionales"):
            continue
        out.append(dict(id=l["LlaId"], puesto=limpio(l["LlaTit"]), empresa=limpio(l.get("Inciso")),
                        lugar="Maldonado" if local else "", url=f"{base}/llamado/{l['LlaId']}",
                        cierre=fecha_iso(l.get("LlaFchCieIns")), publico=True, local=local, detalle=detalle))
    return out


def leer_intendencia(t):
    d = BeautifulSoup(pedir(t["url"]).text, "html.parser")
    if "llamados laborales" not in norm(d.get_text(" ")):
        raise SitioCaido("cambió el formato")
    out = []
    for b in d.select(".component-title-txt"):
        titulo = b.find(["h2", "h3"])
        if not titulo or not re.search(r"llamado|concurso|convocatoria|inscripc", norm(b.get_text(" "))):
            continue
        nombre = " ".join(titulo.get_text(" ").split())
        texto = limpio(str(b))
        out.append(dict(id=norm(nombre), puesto=nombre, empresa="Intendencia de Maldonado", lugar="Maldonado", url=t["url"],
                        texto=texto, publico=True, local=True))
    return out


LLAMADO = re.compile(r"llamados? (laboral|public|extern|abiert|a concurso|para (incorporar|cubrir|contratar))|puestos? de trabajo|"
                     r"bolsa de (trabajo|empleo)|oportunidad(es)? laboral|ofertas? (laboral|de empleo|de trabajo)|vacantes?|busca personal")
NO_LLAMADO = re.compile(r"sorte|resultado|licitacion|proveedor|lista de|nomina|finaliz|observatorio")


def leer_noticias(t):
    """Noticias de un organismo: se queda solo con las que anuncian un llamado o una búsqueda de personal."""
    def detalle(o):
        d = BeautifulSoup(pedir(o["url"]).text, "html.parser")
        for x in d.select("script, style, nav, header, footer"):
            x.decompose()
        o["texto"] = limpio(str(d.select_one("article, main, .layout-content_internas") or d.body or ""))

    d = BeautifulSoup(pedir(t["url"]).text, "html.parser")
    titulos = {}
    for a in d.select("a[href]"):
        nombre, url = " ".join(a.get_text(" ").split()), urljoin(t["url"], a["href"]).split("#")[0]
        if len(nombre) >= 25 and url.startswith(t["url"].split("/noticias")[0]) and len(nombre) > len(titulos.get(url, "")):
            titulos[url] = nombre
    if not titulos:
        raise SitioCaido("cambió el formato")
    return [dict(id=url, puesto=nombre[:200], empresa=t.get("organismo", t["nombre"]), lugar="Maldonado", url=url,
                 publico=t.get("publico", False), local=True, anuncio=True, detalle=detalle)
            for url, nombre in titulos.items() if LLAMADO.search(norm(nombre)) and not NO_LLAMADO.search(norm(nombre))]


def job_posting(d):
    """Los datos JobPosting que las páginas de empleo publican para los buscadores."""
    for s in d.select('script[type="application/ld+json"]'):
        try:
            j = json.loads(s.string or "", strict=False)
        except ValueError:
            continue
        cosas = j if isinstance(j, list) else j.get("@graph", [j])
        for x in cosas:
            if isinstance(x, dict) and x.get("@type") == "JobPosting":
                return x
    return None


def leer_computrabajo(t):
    def detalle(o):
        d = BeautifulSoup(pedir(o["url"]).text, "html.parser")
        descripcion = limpio((job_posting(d) or {}).get("description"))
        if not descripcion:  # a veces esos datos vienen rotos: se usa el texto que se ve en la página
            descripcion = "\n".join(limpio(str(p)) for p in d.select('[div-link="oferta"] p.mbB:not(.fc_aux)'))
        if not descripcion:
            raise SitioCaido("sin descripción")
        etiquetas = [" ".join(x.get_text(" ").split()) for x in d.select('[div-link="oferta"] span.tag.base')]
        requisitos = "\n".join(x.get_text(" ") for x in d.select('[div-link="oferta"] ul.disc li'))
        o["texto"] = descripcion + "\n" + limpio(requisitos) + "\n" + "\n".join(etiquetas)
        o["salario"] = next((x for x in etiquetas if "$" in x or norm(x) == "a convenir"), "")

    out, vistos = [], set()
    for pag in range(1, t.get("max_paginas", 20) + 1):
        if not queda_tiempo():
            break
        try:
            d = BeautifulSoup(pedir(t["url"] + (f"?p={pag}" if pag > 1 else "")).text, "html.parser")
        except SitioCaido:
            if pag == 1:
                raise
            break
        nuevos = 0
        for a in d.select("article[data-id]"):
            link = a.select_one("h2 a[href]")
            if not link or a["data-id"] in vistos:
                continue
            vistos.add(a["data-id"])
            nuevos += 1
            ps = [" ".join(p.get_text(" ").split()) for p in a.select("p.fs16")]
            out.append(dict(id=a["data-id"], puesto=" ".join(link.get_text(" ").split()),
                            empresa=ps[0] if len(ps) > 1 else "", lugar=ps[-1] if ps else "",
                            url=urljoin(t["url"], link["href"].split("#")[0]), detalle=detalle))
        if not nuevos:
            break
    return out


def next_data(texto):
    s = BeautifulSoup(texto, "html.parser").select_one("#__NEXT_DATA__")
    if not s:
        raise SitioCaido("cambió el formato")
    return json.loads(s.string)["props"]["pageProps"]


def leer_buscojobs(t):
    def detalle(o):
        d = next_data(pedir(o["url"]).text).get("oferta") or {}
        if not d.get("Descripcion"):
            raise SitioCaido("sin descripción")
        o["texto"] = "\n".join(("Horario: " if k == "Horario" else "") + limpio(d.get(k))
                               for k in ("Horario", "Descripcion", "Requisitos", "RequisitosMinimos") if d.get(k))
        o["horario"] = limpio(d.get("Horario"))
        desde, hasta = d.get("SueldoDesde") or 0, d.get("SueldoHasta") or 0
        if desde or hasta:
            o["salario"] = " a ".join(f"$ {x:,.0f}".replace(",", ".") for x in dict.fromkeys([desde, hasta]) if x)

    out, vistos = [], set()
    for pag in range(1, t.get("max_paginas", 25) + 1):
        if not queda_tiempo():
            break
        try:
            r = next_data(pedir(t["url"] + "/ofertas/_maldonado" + (f"/{pag}" if pag > 1 else "")).text)
        except SitioCaido:
            if pag == 1:
                raise
            break
        nuevos = 0
        for x in (r.get("resultadosIniciales") or {}).get("ofertas") or []:
            if x["IdOferta"] in vistos:
                continue
            vistos.add(x["IdOferta"])
            nuevos += 1
            titulo = limpio(x["CargoVacante"])
            slug = re.sub(r"[^a-z0-9]+", "-", norm(titulo)).strip("-") or "oferta"
            lugar = ", ".join(dict.fromkeys(z["Nombre"] for z in (x.get("Ciudad"), x.get("Departamento")) if z and z.get("Nombre")))
            out.append(dict(id=str(x["IdOferta"]), puesto=titulo, empresa=limpio(x.get("NombreEmpresa")), lugar=lugar,
                            url=f"{t['url']}/{slug}-ID-{x['IdOferta']}", publicado=x.get("FechaInicio"), detalle=detalle))
        if not nuevos:
            break
    return out


def json_incrustado(texto, marca):
    i = texto.find(marca)
    if i < 0:
        raise SitioCaido("bloqueado o cambió el formato")
    return json.JSONDecoder(strict=False).raw_decode(texto, texto.index("{", i + len(marca)))[0]


def leer_jooble(t):
    out, vistos, errores = [], set(), 0
    for q in t["busquedas"]:
        if not queda_tiempo():
            break
        camino = "/trabajo" + ("-" + quote(q.replace(" ", "-")) if q else "") + "/Maldonado"
        try:
            st = json_incrustado(pedir(t["url"] + camino).text, "__INITIAL_STATE__")
        except SitioCaido as e:
            errores += 1
            ultimo = e
            continue
        for grupo in st["serpJobs"]["jobs"]:
            for x in grupo.get("items") or []:
                if not x.get("uid") or x["uid"] in vistos:
                    continue
                vistos.add(x["uid"])
                out.append(dict(id=x["uid"], puesto=limpio(x.get("position")), empresa=limpio((x.get("company") or {}).get("name")),
                                lugar=limpio((x.get("location") or {}).get("name")), url=f"{t['url']}/desc/{x['uid']}",
                                publicado=x.get("dateUpdated"), texto=limpio(x.get("fullContent") or x.get("content")),
                                salario=limpio(x.get("salary"))))
    if errores == len(t["busquedas"]):
        raise ultimo
    return out


def leer_indeed(t):
    """Indeed solo deja ver un resumen de cada aviso, por eso casi siempre van con el horario a confirmar."""
    out, vistos = [], set()
    for pag in range(t.get("max_paginas", 3)):
        try:
            texto = pedir(f"{t['url']}/jobs?q=&l=Maldonado&sort=date&start={pag * 10}").text
            d = json_incrustado(texto, 'window.mosaic.providerData["mosaic-provider-jobcards"]')
        except SitioCaido:
            if pag == 0:
                raise
            break
        for x in d["metaData"]["mosaicProviderJobCardsModel"]["results"]:
            if x["jobkey"] in vistos:
                continue
            vistos.add(x["jobkey"])
            etiquetas = [a.get("label", "") for g in x.get("taxonomyAttributes") or [] for a in g.get("attributes") or []]
            sal = (x.get("salarySnippet") or {}).get("text") or ""
            out.append(dict(id=x["jobkey"], puesto=limpio(x.get("title")), empresa=limpio(x.get("company")),
                            lugar=limpio(x.get("formattedLocation")), url=f"{t['url']}/viewjob?jk={x['jobkey']}",
                            texto=limpio(x.get("snippet")) + "\n" + "\n".join(etiquetas), salario=limpio(sal)))
    return out


LECTORES = {"uruguay_concursa": leer_uruguay_concursa, "intendencia": leer_intendencia, "noticias": leer_noticias,
            "computrabajo": leer_computrabajo,
            "buscojobs": leer_buscojobs, "jooble": leer_jooble, "indeed": leer_indeed}


# --------------------------------------------------------------- filtros --

def zona(o):
    """'ideal', 'maldonado', 'punta', o None si no sirve."""
    lugar, titulo = norm(o.get("lugar") or ""), norm(o["puesto"])
    if o.get("publico"):
        return "ideal" if IDEAL.search(lugar + " " + titulo) else "maldonado"
    localidad = lugar.split(",")[0]
    if not re.search(r"maldonado", lugar) and not (PUNTA.search(lugar) or IDEAL.search(lugar)):
        return None
    if IDEAL.search(titulo) or IDEAL.search(localidad):
        return "ideal"
    if OTRAS.search(titulo) or OTRAS.search(localidad):
        return None
    if PUNTA.search(titulo):
        return "maldonado" if re.search(r"maldonado (y|/|e|o) |(y|/|e|o) maldonado", titulo) else "punta"
    # muchos avisos figuran en Punta del Este pero el título aclara que son para Maldonado
    return "punta" if PUNTA.search(localidad) and "maldonado" not in titulo else "maldonado"


def sirve_por_titulo(o):
    n = norm(o["puesto"])
    if NO.search(n) or pide_universidad(o["puesto"], ""):
        return False
    if o.get("publico") or o.get("anuncio"):
        return not re.search(r"llamado interno|docente|profesor|(?<!\w)prof(?!\w)", n)
    return bool(SI.search(n))


EN_TODO_EL_PAIS = re.compile(r"todo el (pais|territorio)|varias localidades|(distintos|diferentes|todos los) departamentos|interior del pais|maldonado|punta del este")


def evaluar(o):
    """(True, '') si hay que mandarla; (False, motivo) si se descarta. Necesita el detalle ya leído."""
    texto = o.get("texto") or ""
    if o.get("publico") and not o.get("local"):
        m = EN_TODO_EL_PAIS.search(norm(o["puesto"] + "\n" + (o.get("lugar") or "") + "\n" + texto))
        if not m:
            return False, "sin cupo en Maldonado"
        if "maldonado" not in m[0] and "punta" not in m[0]:
            o["lugar"] = "Varias localidades (confirmar si hay cupo en Maldonado)"
    if pide_universidad(o["puesto"], texto):
        return False, "pide universidad"
    h = ver_horario(o["puesto"], texto)
    o["h"] = h
    if h["malo"]:
        return False, h["malo"]
    if o["zona"] == "punta":
        if h["manana"] is False:
            return False, "Punta del Este sin turno mañana"
        if not (h["manana"] and h["lunes_a_viernes"]) and not CONFIG.get("punta_del_este_sin_horario", True):
            return False, "Punta del Este sin horario"
    return True, ""


def huella(o):
    """La misma oferta publicada en dos sitios tiene la misma huella."""
    empresa = norm(o.get("empresa") or "")
    if not empresa or re.search(r"confidencial|importante empresa", empresa):
        return None
    return "h:" + re.sub(r"\W+", " ", norm(o["puesto"])).strip() + "|" + re.sub(r"\W+", " ", empresa).strip()


def muy_vieja(o):
    try:
        f = datetime.fromisoformat(str(o["publicado"])[:10]).replace(tzinfo=timezone.utc)
    except (KeyError, ValueError):
        return False
    return AHORA - f > timedelta(days=CONFIG.get("dias_maximos_publicado", 30))


# -------------------------------------------------------------- Telegram --

def esc(s):
    return html.escape(str(s), quote=False)


def telegram(texto, destino):
    """True solo si Telegram confirmó que lo recibió."""
    for _ in range(3):
        try:
            r = S.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage", timeout=20,
                       data={"chat_id": destino["id"], "text": texto[:4000], "parse_mode": "HTML",
                             "disable_web_page_preview": "true"})
            d = r.json()
        except (requests.RequestException, ValueError) as e:
            print("Error enviando a Telegram:", type(e).__name__)
            return False
        if d.get("ok"):
            time.sleep(3.2)  # Telegram permite unos 20 mensajes por minuto en cada grupo
            return True
        extra = d.get("parameters") or {}
        if extra.get("migrate_to_chat_id"):
            destino["id"] = str(extra["migrate_to_chat_id"])
        elif extra.get("retry_after"):
            time.sleep(min(int(extra["retry_after"]) + 1, 60))
        else:
            print("❌ Telegram rechazó el aviso:", d.get("description"))
            return False
    return False


def buscar_grupo(guardado):
    """El grupo de config_empleos.json, el ya encontrado antes, o el grupo "Empleos" donde se agregó al bot."""
    if CONFIG.get("grupo_telegram") or guardado:
        return str(guardado or CONFIG["grupo_telegram"])
    try:
        d = S.get(f"https://api.telegram.org/bot{TOKEN}/getUpdates", timeout=20).json()
    except (requests.RequestException, ValueError):
        return ""
    encontrado = ""
    for u in d.get("result") or []:
        for v in u.values():
            chat = v.get("chat") if isinstance(v, dict) else None
            if chat and chat.get("type") in ("group", "supergroup") \
                    and norm(chat.get("title", "")).strip() == norm(CONFIG["nombre_del_grupo"]):
                encontrado = str(chat["id"])
    return encontrado


def mensaje(o):
    h = o["h"]
    nf = "no figura"
    horario = " ".join((o.get("horario") or "").split())[:150] or h["texto"]
    if not h["dice"]:
        horario = "A confirmar horario" + (f" ({horario})" if horario else "")
    lineas = []
    if o.get("publico"):
        lineas.append("🔴 <b>PRIORIDAD</b> · Llamado público")
    lineas += [
        f"💼 <b>{esc(o['puesto'])}</b>",
        f"🏢 {esc(o.get('empresa') or 'Empresa: ' + nf)}",
        f"📍 {esc(o.get('lugar') or 'Lugar: ' + nf)}" + (" ⭐ zona ideal" if o["zona"] == "ideal" else ""),
        f"🕐 {esc(horario)}" + (" ☀️ turno mañana" if h["manana"] else ""),
        "📅 Fines de semana libres: " + (("sí" + (" (lunes a viernes)" if h["lunes_a_viernes"] else "")) if h["libre"] else nf),
        f"💰 Salario: {esc(o.get('salario') or ver_salario(o.get('texto') or '') or nf)}",
        f"⏳ Cierre: {esc(o.get('cierre') or ver_cierre(o.get('texto') or '') or nf)}",
        f"🔗 <a href=\"{html.escape(o['url'])}\">Ver aviso en {esc(o['sitio'])}</a>",
    ]
    return "\n".join(lineas)


# ------------------------------------------------------------------ main --

def orden(o):
    return (not o.get("publico"), {"ideal": 0, "maldonado": 1, "punta": 2}[o["zona"]], not o["h"]["manana"], not o["h"]["dice"])


def main():
    if os.path.exists(ARCHIVO):
        with open(ARCHIVO, encoding="utf-8") as f:
            datos = json.load(f)  # si está roto, mejor frenar que mandar todo de nuevo
    else:
        datos = {}
    enviadas = datos.setdefault("enviadas", {})
    version = hashlib.sha1()
    for nombre in ("config_empleos.json", "empleos.py"):
        with open(os.path.join(CARPETA, nombre), "rb") as f:
            version.update(f.read())
    if datos.get("version") != version.hexdigest():  # cambiaron los filtros: volver a mirar las descartadas
        datos["version"], datos["descartadas"] = version.hexdigest(), {}
    descartadas = datos["descartadas"]

    destino = {"id": buscar_grupo(datos.get("grupo")) if TOKEN else ""}
    if TOKEN and not destino["id"]:
        print(f"⚠️ No encontré el grupo \"{CONFIG['nombre_del_grupo']}\". Creá el grupo, agregá al bot y volvé a correr. No se manda nada.")

    resumen, listas = [], []
    for t in CONFIG["sitios"]:
        if not t.get("activo", True):
            continue
        try:
            ofertas = LECTORES[t["tipo"]](t)
        except Exception as e:  # un sitio que falla no frena a los demás
            resumen.append(f"❌ {t['nombre']}: {e if isinstance(e, SitioCaido) else type(e).__name__}")
            print(resumen[-1])
            continue
        sirven = fallas = 0
        for o in ofertas:
            clave = f"{t['nombre']}|{o['id']}"
            if clave in enviadas or clave in descartadas:
                (enviadas if clave in enviadas else descartadas)[clave] = HOY
                continue
            o["sitio"], o["clave"], o["zona"] = t["nombre"], clave, zona(o)
            if not o["zona"] or muy_vieja(o) or not sirve_por_titulo(o):
                descartadas[clave] = HOY
                continue
            if not queda_tiempo():
                break
            try:
                if o.get("detalle"):
                    o["detalle"](o)
                ok, motivo = evaluar(o)
            except Exception as e:  # no se pudo leer el aviso: se prueba en la próxima vuelta
                fallas += 1
                print(f"   no pude leer {o['url']}: {e if isinstance(e, SitioCaido) else type(e).__name__}")
                continue
            if ok:
                sirven += 1
                listas.append(o)
            else:
                descartadas[clave] = HOY
                print(f"   descartada: {o['puesto']} ({motivo})")
        resumen.append(f"✅ {t['nombre']}: {len(ofertas)} avisos, {sirven} nuevos que sirven"
                       + (f", {fallas} sin poder leer" if fallas else ""))
        print(resumen[-1])

    listas.sort(key=orden)
    mandadas, tope = 0, CONFIG.get("maximo_avisos_por_vuelta", 25)
    pendientes = 0
    for o in listas:
        h = huella(o)
        if h and h in enviadas:  # ya se mandó desde otro sitio
            enviadas[o["clave"]] = enviadas[h] = HOY
            continue
        if mandadas >= tope:
            pendientes += 1
            continue
        if not destino["id"]:
            print("[sin enviar]\n" + mensaje(o) + "\n")
            continue
        if telegram(mensaje(o), destino):
            mandadas += 1
            enviadas[o["clave"]] = HOY
            if h:
                enviadas[h] = HOY
    if pendientes:
        print(f"{pendientes} avisos quedan para la próxima vuelta.")
    if REPORTE and destino["id"]:
        telegram("📋 <b>Reporte del vigilante de empleos</b>\n" + "\n".join(esc(x) for x in resumen)
                 + (f"\n{pendientes} avisos más van en la próxima vuelta." if pendientes else ""), destino)

    if destino["id"]:
        datos["grupo"] = destino["id"]
    limite = (AHORA - timedelta(days=120)).strftime("%Y-%m-%d")
    for d in (enviadas, descartadas):
        for k in [k for k, v in d.items() if v < limite]:
            del d[k]
    with open(ARCHIVO, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


if __name__ == "__main__":
    main()
