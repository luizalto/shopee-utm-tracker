import os
import re
import time
import json
import random
import hashlib
import ipaddress
import threading
import datetime

import redis
import requests

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import RedirectResponse, JSONResponse, HTMLResponse
from urllib.parse import urlsplit, urlunsplit, unquote

app = FastAPI()

# =============================
# CONFIG
# =============================

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

SHOPEE_APP_ID = os.getenv("SHOPEE_APP_ID")
SHOPEE_APP_SECRET = os.getenv("SHOPEE_APP_SECRET")
SHOPEE_ENDPOINT = "https://open-api.affiliate.shopee.com.br/graphql"

# META — envio server-side (CAPI) de PageView/ViewContent, com dedup por event_id
# (o navegador dispara os mesmos eventos com os MESMOS event_ids; o Meta deduplica)
FB_PIXEL_ID = "1182369083930935"
FB_ACCESS_TOKEN = "EAASMgIKKCoYBTGbQyZCXioYYZBASb6JH07sBC3af21rTPQIt0sqaGepsV4p6JxrrvzqKGWGmJGtyEHbjVVtKZB6q34GYXFSS7aZBv79RU25tlC1m8Vgi5TToHxsLwlIAC5UJrsOZAeVZCgEZA15ntXw4IydBnHJst2iZArgSqdAifFc2X5duS1VHWUO4ZBnh4bAZDZD"
FB_API_VERSION = "v21.0"

USE_SEQUENCE = os.getenv("USE_SEQUENCE", "true").lower() == "true"

SHEETS_URL = os.getenv("SHEETS_URL", "")
# Multi-planilha: cadastre SHEETS_URLS="url1,url2,url3" (round-robin por lote).
# Se só SHEETS_URL estiver setada, usa ela sozinha (compatível com hoje).
SHEETS_URLS = [u.strip() for u in os.getenv("SHEETS_URLS", "").split(",") if u.strip()]
if not SHEETS_URLS and SHEETS_URL:
    SHEETS_URLS = [SHEETS_URL]
_sheets_rr = {"i": 0}
def next_sheet_url():
    if not SHEETS_URLS:
        return ""
    u = SHEETS_URLS[_sheets_rr["i"] % len(SHEETS_URLS)]
    _sheets_rr["i"] += 1
    return u

RATE_LIMIT_PER_MIN = int(os.getenv("RATE_LIMIT_PER_MIN", "30"))
POOL_MAX_TOTAL = int(os.getenv("POOL_MAX_TOTAL", "100000"))
POOL_TTL = int(os.getenv("POOL_TTL_SECONDS", "172800"))       # 48h
POOL_MIN = int(os.getenv("POOL_MIN_PER_UTM", "10"))
POOL_META_HOURS = int(os.getenv("POOL_META_HOURS", "4"))
POOL_MARGIN = int(os.getenv("POOL_MARGIN", "2"))
# Reservas por UTM: R dinâmico = pico de cliques/minuto observado (teto 500).
# O índice do rodízio amarra ao ordinal do clique DENTRO do minuto: cada
# RESERVA<k> só reencontra gente do seu minuto → 1 candidato por compra → ~100%.
RESERVA_MAX = int(os.getenv("RESERVA_MAX", "500"))
RESERVA_MIN = int(os.getenv("RESERVA_MIN", "10"))
# ORÇAMENTO CENTRALIZADO de chamadas à API da Shopee (compartilhado entre todas
# as instâncias do Render via Redis). O limitador da Shopee conta TENTATIVAS —
# chamada que falha por rate limit também consome a cota. Sem esse teto, as
# threads de reenchimento disparam centenas de chamadas/min e sufocam as
# gerações ao vivo (medido: 9.456 chamadas mortas/30min derrubaram tudo).
# Prioridade: atender clique ao vivo > criar reserva. Criação de reserva é
# barata em volume (5-40 por UTM, reusada por rodízio) — ao vivo é 1 chamada
# por clique sem reserva.
API_BUDGET_PER_MIN = int(os.getenv("API_BUDGET_PER_MIN", "20"))       # teto total/min (fleet)
RESERVE_BUDGET_PER_MIN = int(os.getenv("RESERVE_BUDGET_PER_MIN", "10")) # fatia para criar reservas
LIVE_BUDGET_PER_MIN = max(1, API_BUDGET_PER_MIN - RESERVE_BUDGET_PER_MIN)

def try_consume_budget(kind, limit):
    """Consome 1 unidade do orçamento `kind` do minuto corrente (fleet-wide).
    Retorna True se dentro do limite. 1 INCR atômico no Redis — seguro com
    várias instâncias."""
    try:
        k = f"apibudget:{kind}:{int(time.time()) // 60}"
        pipe = r.pipeline()
        pipe.incr(k)
        pipe.expire(k, 180)
        n, _ = pipe.execute()
        return n <= limit
    except Exception:
        return True  # sem Redis não trava o atendimento

def api_block(kind, seconds=15):
    """Disjuntor: depois de um rate limit, para de gastar chamadas por alguns
    segundos (o limitador da Shopee precisa respirar)."""
    try:
        r.setex(f"apiblock:{kind}", seconds, "1")
    except Exception:
        pass

def api_blocked(kind):
    try:
        return bool(r.exists(f"apiblock:{kind}"))
    except Exception:
        return False

def desired_reservas(utm_base):
    rcmax = int(r.get(f"rcmax:{utm_base}") or 0)
    return max(RESERVA_MIN, min(RESERVA_MAX, int(rcmax * 1.25) + 1))

r = redis.from_url(REDIS_URL)
session = requests.Session()
COUNTER_KEY = "utm_counter"
POOL_TOTAL_KEY = "pool:total"
BASE_INTERVAL = 60.0 / max(1, RATE_LIMIT_PER_MIN)

# =============================
# UTILS
# =============================

def sha256(s):
    return hashlib.sha256(s.encode()).hexdigest()


def ip_publico_valido(valor):
    """Retorna um IP público válido ou None; normaliza IPv4 mapeado em IPv6."""
    try:
        valor = str(valor or "").strip().strip("[]").split("%")[0]
        ip = ipaddress.ip_address(valor)
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return ip if ip.is_global else None
    except ValueError:
        return None


def geo_ip_do_navegador(geo_raw):
    try:
        geo = json.loads(geo_raw or "{}")
        return geo.get("ip", "") if isinstance(geo, dict) else ""
    except (json.JSONDecodeError, TypeError):
        return ""


def escolher_ip_cliente(request, geo_raw=""):
    """Prefere IPv6 público; mantém IPv4 como fallback para todos os eventos."""
    candidatos = []
    for header in ("x-forwarded-for", "x-real-ip"):
        bruto = request.headers.get(header, "") or ""
        candidatos.extend(parte.strip() for parte in bruto.split(","))
    if request.client:
        candidatos.append(request.client.host)
    candidatos.append(geo_ip_do_navegador(geo_raw))

    ips = []
    vistos = set()
    for candidato in candidatos:
        ip = ip_publico_valido(candidato)
        if ip is not None and str(ip) not in vistos:
            ips.append(ip)
            vistos.add(str(ip))
    for ip in ips:
        if ip.version == 6:
            return str(ip)
    return str(ips[0]) if ips else ""


def versao_ip(valor):
    ip = ip_publico_valido(valor)
    return ip.version if ip is not None else 0

def gen_fbp(ts):
    return f"fb.1.{ts}.{random.randint(10**15, 10**16 - 1)}"

def gen_fbc(fbp, ts):
    return f"fb.1.{ts}.{sha256(fbp)[:16]}"

def gen_uid():
    chars = "abcdefghijklmnopqrstuvwxyz0123456789"
    return "".join(random.choice(chars) for _ in range(13))

def get_cookie(cookie_header, name):
    if not cookie_header:
        return None
    for c in cookie_header.split(";"):
        c = c.strip()
        if c.startswith(name + "="):
            return c.split("=")[1]
    return None

def next_number():
    return int(r.incr(COUNTER_KEY))

def clean(s):
    return "".join(c for c in str(s) if c.isalnum())

def extract_uid(uc):
    m = re.search(r"ID([a-z0-9]{13})", uc or "")
    if m:
        return m.group(1)
    return (uc or "")[-13:] if len(uc or "") >= 13 else (uc or "na")

def utm_prefix(uc):
    m = re.match(r"(N\d+[UT]\d+)", uc or "")
    return m.group(1) if m else (uc or "")[:16]

def set_utm(url, value):
    parts = urlsplit(url)
    query = parts.query.split("&") if parts.query else []
    replaced = False
    for i, q in enumerate(query):
        if q.startswith("utm_content="):
            query[i] = "utm_content=" + value
            replaced = True
    if not replaced:
        query.append("utm_content=" + value)
    new_query = "&".join(query)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))

# =============================
# SHOPEE
# =============================

class ShopeeApiError(Exception):
    def __init__(self, payload):
        self.payload = payload if isinstance(payload, dict) else {"raw": str(payload)}
        super().__init__(json.dumps(self.payload, ensure_ascii=False)[:300])

def is_rate_limit(payload):
    try:
        for err in payload.get("errors", []):
            if "rate limit" in str(err).lower():
                return True
            if isinstance(err, dict) and err.get("extensions", {}).get("code") == 10030:
                return True
    except Exception:
        pass
    return False

def generate_short_link(origin_url, subid, retries=1, timeout_s=30):
    payload = {
        "query": f"""
        mutation {{
            generateShortLink(
                input:{{
                    originUrl:"{origin_url}",
                    subIds:["","","{subid}","",""]
                }}
            ){{
                shortLink
            }}
        }}
        """
    }
    payload = json.dumps(payload, separators=(",", ":"))
    last_err = None
    for attempt in range(retries + 1):
        ts = str(int(time.time()))
        signature = sha256(SHOPEE_APP_ID + ts + payload + SHOPEE_APP_SECRET)
        headers = {
            "Authorization": f"SHA256 Credential={SHOPEE_APP_ID}, Timestamp={ts}, Signature={signature}",
            "Content-Type": "application/json",
        }
        try:
            resp = session.post(SHOPEE_ENDPOINT, data=payload, headers=headers, timeout=timeout_s)
            j = resp.json()
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(0.4 * (attempt + 1))
            continue
        if "data" in j:
            return j["data"]["generateShortLink"]["shortLink"]
        err = ShopeeApiError(j)
        last_err = err
        if attempt < retries:
            time.sleep(0.4 * (attempt + 1))
            continue
        raise err
    raise last_err if last_err else Exception("shopee_unknown")

# =============================
# PISCINA
# =============================

def pool_key(utm_base):
    return f"pool:{utm_base}"

def lastlink_key(utm_base):
    return f"lastlink:{utm_base}"

def dlog_key(utm_base):
    return f"dlog:{utm_base}"

def pool_total():
    return int(r.get(POOL_TOTAL_KEY) or 0)

def push_pool(utm_base, entry):
    if pool_total() >= POOL_MAX_TOTAL:
        return False
    r.lpush(pool_key(utm_base), json.dumps(entry))
    r.incr(POOL_TOTAL_KEY)
    return True

def pop_pool(utm_base):
    key = pool_key(utm_base)
    for _ in range(50):
        raw = r.rpop(key)
        if not raw:
            return None
        try:
            entry = json.loads(raw)
        except Exception:
            continue
        r.decr(POOL_TOTAL_KEY)
        if time.time() - entry.get("ts", 0) <= POOL_TTL:
            return entry
    return None

# Tela de carregamento mostrada quando NENHUMA camada consegue atender:
# 3 pontinhos e nova tentativa automática com espera crescente — nunca erro.
LOADING_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Redirecionando…</title>
<style>
body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;background:#fff;font-family:system-ui,sans-serif}
.dots span{display:inline-block;width:14px;height:14px;margin:0 5px;border-radius:50%;background:#555;animation:b 1.2s infinite ease-in-out}
.dots span:nth-child(2){animation-delay:.15s}.dots span:nth-child(3){animation-delay:.3s}
@keyframes b{0%,80%,100%{transform:scale(.5);opacity:.3}40%{transform:scale(1);opacity:1}}
p.msg{position:fixed;bottom:24px;width:100%;text-align:center;color:#999;font-size:13px}
</style></head>
<body><div class="dots"><span></span><span></span><span></span></div>
<p class="msg">Preparando seu link…</p>
<script>
var delays=[5000,10000,15000],i=0;
(function retry(){setTimeout(function(){location.reload()},i<delays.length?delays[i++]:20000)})();
</script></body></html>"""

def loading_response():
    return HTMLResponse(LOADING_HTML)

def create_planob_entry(link, utm_base, idx=1, retries=0, timeout_s=1.5):
    """Plano B: utm marcado como RESERVA<nn> — identificável no relatório da
    Shopee e com N reservas por UTM pra refinar o casamento por horário."""
    utm = f"{utm_prefix(utm_base)}RESERVA{idx:02d}"
    origin = set_utm(link, utm)
    short = generate_short_link(origin, utm, retries=retries, timeout_s=timeout_s)
    return {"short": short, "utm": utm, "ts": time.time()}

def read_planob(utm_base):
    raw = r.get(f"planob:{utm_base}")
    if not raw:
        return []
    try:
        lst = json.loads(raw)
    except Exception:
        return []
    return [e for e in lst if time.time() - e.get("ts", 0) <= 30 * 3600]

def ensure_planob(utm_base, link, count=5, retries=0, max_create=1):
    """Mantém `count` reservas da UTM. Cria no máximo `max_create` por chamada
    (ritmo controlado: criar várias de uma vez estoura o rate limit da API)."""
    lst = read_planob(utm_base)
    if len(lst) >= count and all(time.time() - e.get("ts", 0) < 24 * 3600 for e in lst):
        return
    criados = 0
    while len(lst) < count and criados < max_create:
        if api_blocked("reserva") or not try_consume_budget("reserva", RESERVE_BUDGET_PER_MIN):
            break
        try:
            lst.append(create_planob_entry(link, utm_base, idx=len(lst) + 1, retries=retries))
            criados += 1
        except Exception as e:
            print("Erro planob:", str(e)[:150])
            if "10030" in str(e) or "Rate limit" in str(e):
                api_block("reserva")
            break
    if lst:
        r.setex(f"planob:{utm_base}", 30 * 3600, json.dumps(lst))

def create_pool_entry(link, utm_base, retries=1, timeout_s=30):
    utm = f"{utm_prefix(utm_base)}ID{gen_uid()}S{next_number() if USE_SEQUENCE else ''}"
    origin = set_utm(link, utm)
    short = generate_short_link(origin, utm, retries=retries, timeout_s=timeout_s)
    return {"short": short, "utm": utm, "ts": time.time()}

# =============================
# ENCHADOR (produz links fora de pico / ritmo constante)
# =============================

def demand_meta(utm_base):
    now = time.time()
    window = POOL_META_HOURS * 3600
    try:
        stamps = r.lrange(dlog_key(utm_base), 0, -1)
        recent = sum(1 for t in stamps if now - float(t) <= window)
    except Exception:
        recent = 0
    return max(POOL_MIN, recent * POOL_MARGIN)

def filler_loop():
    """ENCHEDOR DE RESERVAS: mantém R dinâmico reservas por UTM ativa, dentro
    do orçamento 'reserva' (RESERVE_BUDGET_PER_MIN/min, compartilhado entre as
    instâncias via Redis). Prioriza a UTM mais quente primeiro: o orçamento é
    pequeno de propósito (criação é barata; ao vivo tem prioridade)."""
    time.sleep(30)  # espera o serviço aquecer
    while True:
        try:
            candidatos = []
            for key in r.scan_iter("dlog:*", count=500):
                utm_base = key.decode().split(":", 1)[1]
                # LIXO DO PERÍODO BUGADO: chave por pessoa (com ID dinâmico).
                # Não é uma campanha real — apaga o rastro e não gasta API.
                if utm_base != utm_prefix(utm_base):
                    r.delete(key)
                    continue
                if not r.exists(key):
                    r.delete(f"planob:{utm_base}")
                    continue
                link = r.get(lastlink_key(utm_base))
                if not link:
                    continue
                rcmax = int(r.get(f"rcmax:{utm_base}") or 0)
                candidatos.append((rcmax, utm_base, link.decode()))
            # mais quentes primeiro: se o orçamento do minuto acabar no meio,
            # quem mais precisa já foi atendido
            candidatos.sort(reverse=True)
            for rcmax, utm_base, link in candidatos:
                try:
                    ensure_planob(utm_base, link, count=desired_reservas(utm_base))
                except Exception:
                    pass
        except Exception as e:
            print("Erro filler:", str(e)[:200])
        time.sleep(20)

threading.Thread(target=filler_loop, daemon=True).start()

# =============================
# META (CAPI server-side, dedup por event_id)
# =============================

def send_meta_events(events, pixel_id):
    if not events:
        return
    try:
        url = f"https://graph.facebook.com/{FB_API_VERSION}/{pixel_id or FB_PIXEL_ID}/events"
        session.post(url, params={"access_token": FB_ACCESS_TOKEN}, json={"data": events}, timeout=10)
    except Exception as e:
        print("Erro CAPI Meta:", str(e)[:200])

def build_event(name, event_id, ts, fbp, fbc, ip, ua, external_id, utm):
    return {
        "event_name": name,
        "event_id": event_id,
        "event_time": ts,
        "action_source": "website",
        "user_data": {
            "fbc": fbc,
            "fbp": fbp,
            "client_ip_address": ip,
            "client_user_agent": ua,
            "external_id": sha256(external_id.lower().strip()),
        },
        "custom_data": {"content_name": utm, "content_type": "product"},
    }

# =============================
# PLANILHA (gravada pelo tracker, mesmo schema de sempre)
# =============================

# =============================
# PLANILHA (fila em lote: 1 chamada pro Apps Script a cada N cliques —
# o post unitário por clique saturava o script e estourava timeout)
# =============================

SHEET_FLUSH_SECONDS = int(os.getenv("SHEET_FLUSH_SECONDS", "10"))
SHEET_BATCH_MAX = int(os.getenv("SHEET_BATCH_MAX", "50"))

def queue_sheet_row(payload):
    """Empilha o clique na fila (Redis, persiste entre deploys). O timestamp
    data_hora já foi congelado no handler — atraso de entrega não afeta o
    match por horário."""
    try:
        r.rpush("sheetq", json.dumps(payload, ensure_ascii=False))
        r.expire("sheetq", 24 * 3600)
    except Exception:
        pass


# =============================
# CLIMA (Open-Meteo, grátis sem chave) — enriquece a linha em background.
# Cache por cidade no Redis (30min): 60k cliques/dia viram ~200 consultas.
# Se a API falhar, grava sem clima e segue — nunca atrasa o redirect.
# =============================

WMO_PT = {
    0: "ceu limpo", 1: "quase limpo", 2: "parcialmente nublado", 3: "nublado",
    45: "nevoeiro", 48: "nevoeiro",
    51: "garoa fraca", 53: "garoa", 55: "garoa forte",
    61: "chuva fraca", 63: "chuva", 65: "chuva forte",
    66: "chuva congelante", 67: "chuva congelante",
    71: "neve", 73: "neve", 75: "neve forte", 77: "neve",
    80: "pancadas fracas", 81: "pancadas", 82: "pancadas fortes",
    95: "tempestade", 96: "tempestade com granizo", 99: "tempestade com granizo",
}

def _clima_cache_key(city, state):
    return "clima:" + (city or "").lower().strip() + "|" + (state or "").lower().strip()

def buscar_clima(city, state):
    """Retorna dict de clima ou None. Cache Redis 30min por cidade."""
    if not city:
        return None
    ck = _clima_cache_key(city, state)
    try:
        cached = r.get(ck)
        if cached:
            return json.loads(cached)
    except Exception:
        pass
    try:
        # 1) geocoding (cidade -> lat/lon), preferindo o resultado do estado certo
        g = session.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city, "count": 8, "language": "pt", "format": "json"},
            timeout=6,
        ).json()
        resultados = g.get("results") or []
        alvo = None
        for cand in resultados:
            if cand.get("country_code") != "BR":
                continue
            if state and state.lower() in (cand.get("admin1") or "").lower():
                alvo = cand
                break
        if alvo is None:
            alvo = next((c for c in resultados if c.get("country_code") == "BR"), None)
        if alvo is None:
            return None
        # 2) clima atual
        w = session.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": alvo["latitude"], "longitude": alvo["longitude"],
                "current": "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,cloud_cover,is_day,weather_code,wind_speed_10m",
                "timezone": "America/Sao_Paulo",
            },
            timeout=6,
        ).json()
        c = w.get("current") or {}
        clima = {
            "temp": c.get("temperature_2m"),
            "sensacao": c.get("apparent_temperature"),
            "chovendo": 1 if (c.get("precipitation") or 0) > 0 else 0,
            "condicao": WMO_PT.get(c.get("weather_code"), ""),
            "umidade": c.get("relative_humidity_2m"),
            "e_dia": c.get("is_day"),
            "nuvens": c.get("cloud_cover"),
            "vento_kmh": c.get("wind_speed_10m"),
        }
        print(f"[CLIMA] {city}/{state} → temp={clima.get('temp')}° | chovendo={clima.get('chovendo')} | {clima.get('condicao')}")
        try:
            r.setex(ck, 30 * 60, json.dumps(clima, ensure_ascii=False))
        except Exception:
            pass
        return clima
    except Exception as e:
        print("Erro clima:", str(e)[:120])
        return None



# =============================
# CONTEXTO v2 — feriado, ISP/rede, tipo de local, ciclo de salario
# Tudo calculado local ou com cache no Redis — zero custo pro clique.
# =============================

# Feriados 2026: nacionais + estaduais (fixos + moveis calculados)
FERIADOS_NACIONAIS_2026 = {
    "01-01": "Confraternizacao Universal",
    "02-16": "Carnaval (segunda)",
    "02-17": "Carnaval (terca)",
    "04-03": "Sexta-feira Santa",
    "04-21": "Tiradentes",
    "05-01": "Dia do Trabalho",
    "06-04": "Corpus Christi",
    "09-07": "Independencia do Brasil",
    "10-12": "Nossa Senhora Aparecida",
    "11-02": "Finados",
    "11-15": "Proclamacao da Republica",
    "11-20": "Consciencia Negra",
    "12-25": "Natal",
}
FERIADOS_ESTADUAIS_2026 = {
    "São Paulo":        {"07-09": "Revolucao Constitucionalista"},
    "Rio de Janeiro":   {"04-23": "Sao Jorge"},
    "Rio Grande do Sul":{"09-20": "Revolucao Farroupilha"},
    "Paraná":           {"12-19": "Emancipacao do Parana"},
    "Santa Catarina":   {"08-11": "Dia de Santa Catarina"},
    "Bahia":            {"07-02": "Independencia da Bahia"},
    "Pernambuco":       {"03-06": "Revolucao Pernambucana"},
    "Ceará":            {"03-19": "Sao Jose"},
    "Goiás":            {"10-24": "Pedra Fundamental de Goiania"},
    "Minas Gerais":     {"04-21": "Tiradentes (feriado estadual)"},
    "Maranhão":         {"07-28": "Adesao do Maranhao"},
    "Pará":             {"08-15": "Adesao do Para"},
    "Amazonas":         {"09-05": "Elevacao do Amazonas"},
    "Alagoas":          {"09-16": "Emancipacao de Alagoas"},
    "Sergipe":          {"07-08": "Emancipacao de Sergipe"},
    "Piauí":            {"10-19": "Dia do Piaui"},
    "Tocantins":        {"01-01": "Criacao do Tocantins"},
    "Rondônia":         {"01-04": "Criacao de Rondonia"},
    "Acre":             {"06-15": "Aniversario do Acre"},
    "Amapá":            {"03-13": "Dia de Sao Jose (AP)"},
    "Roraima":          {"10-05": "Criacao de Roraima"},
    "Espírito Santo":   {"05-23": "Colonizacao do Espirito Santo"},
    "Mato Grosso":      {"10-11": "Dia do Evangelico (MT)"},
    "Mato Grosso do Sul":{"10-11": "Criacao do MS"},
    "Distrito Federal": {"11-30": "Dia do Evangelico (DF)"},
    "Paraíba":          {"08-05": "Fundacao da Paraiba"},
    "Rio Grande do Norte":{"10-03": "Martires de Cunhau e Uruacu"},
}



# =============================
# IBGE — PIB per capita e porte por cidade (base estática, 5.570 municípios)
# Arquivo ibge_cidades.json no mesmo diretório do main.py.
# =============================

IBGE_CIDADES = {}
def _norm_txt(s):
    import unicodedata as _u, re as _re
    s = _u.normalize("NFD", s or "")
    s = "".join(c for c in s if _u.category(c) != "Mn")
    return _re.sub(r"\s+", " ", s.lower().strip())

_UFS_NOME = {
    "acre":"ac","alagoas":"al","amapá":"ap","amazonas":"am","bahia":"ba",
    "ceará":"ce","distrito federal":"df","espírito santo":"es","goiás":"go",
    "maranhão":"ma","mato grosso":"mt","mato grosso do sul":"ms",
    "minas gerais":"mg","pará":"pa","paraíba":"pb","paraná":"pr",
    "pernambuco":"pe","piauí":"pi","rio de janeiro":"rj",
    "rio grande do norte":"rn","rio grande do sul":"rs","rondônia":"ro",
    "roraima":"rr","santa catarina":"sc","são paulo":"sp","sergipe":"se",
    "tocantins":"to",
}

def _carregar_ibge():
    global IBGE_CIDADES
    try:
        caminho = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ibge_cidades.json")
        with open(caminho, "r", encoding="utf-8") as f:
            IBGE_CIDADES = json.load(f)
        print(f"[IBGE] {len(IBGE_CIDADES)} cidades carregadas")
    except Exception as e:
        print(f"[IBGE] base não carregada ({str(e)[:80]}) — campo ibge ficará vazio")
        IBGE_CIDADES = {}

_carregar_ibge()

# Feriados municipais 2026 (3.837 cidades — inclui aniversários de emancipação)
FERIADOS_MUN = {}
def _carregar_feriados_mun():
    global FERIADOS_MUN
    try:
        caminho = os.path.join(os.path.dirname(os.path.abspath(__file__)), "feriados_municipais.json")
        with open(caminho, "r", encoding="utf-8") as f:
            FERIADOS_MUN = json.load(f)
        print(f"[FERIADOS MUN] {len(FERIADOS_MUN)} cidades carregadas")
    except Exception as e:
        print(f"[FERIADOS MUN] não carregado ({str(e)[:60]})")
        FERIADOS_MUN = {}

_carregar_feriados_mun()

# Datas comemorativas (varejo: Dia das Mães, Namorados, Crianças...) e facultativos
COMEMORATIVAS = {}
FACULTATIVOS = {}
def _carregar_datas_extras():
    global COMEMORATIVAS, FACULTATIVOS
    for arquivo, destino, nome in [
        ("datas_comemorativas.json", "comem", "COMEMORATIVAS"),
        ("feriados_facultativos.json", "facul", "FACULTATIVOS"),
    ]:
        try:
            caminho = os.path.join(os.path.dirname(os.path.abspath(__file__)), arquivo)
            with open(caminho, "r", encoding="utf-8") as f:
                dados = json.load(f)
            if destino == "comem":
                for d in dados:
                    mmdd = d["data"][3:5] + "-" + d["data"][0:2]
                    COMEMORATIVAS[mmdd] = d["nome"]
            else:
                for d in dados:
                    mmdd = d["data"][3:5] + "-" + d["data"][0:2]
                    FACULTATIVOS[mmdd] = d["nome"]
            print(f"[{nome}] {len(dados)} datas carregadas")
        except Exception as e:
            print(f"[{nome}] não carregado ({str(e)[:60]})")

_carregar_datas_extras()

_IBGE_UF_MEDIA = {}
def _ibge_media_uf(uf):
    """Média do estado (ponderada por população) pra quando a cidade não é município."""
    if uf in _IBGE_UF_MEDIA:
        return _IBGE_UF_MEDIA[uf]
    soma_v, soma_p = 0, 0
    for k, v in IBGE_CIDADES.items():
        if k.endswith("|" + uf):
            soma_v += v["pib_pc"] * v["pop"]
            soma_p += v["pop"]
    if not soma_p:
        _IBGE_UF_MEDIA[uf] = None
    else:
        ppc = round(soma_v / soma_p)
        _IBGE_UF_MEDIA[uf] = {"pib_pc": ppc,
                              "renda_faixa": "alta" if ppc >= 60000 else ("media" if ppc >= 35000 else "baixa"),
                              "porte": "estado_media", "pop": 0}
    return _IBGE_UF_MEDIA[uf]

def ibge_info(city, state):
    """PIB per capita, faixa de renda e porte da cidade do clique.
    Cidade não é município (distrito/bairro) → cai pra média estadual."""
    if not IBGE_CIDADES:
        return None
    uf = _UFS_NOME.get(_norm_txt(state), _norm_txt(state)[:2])
    if city:
        hit = IBGE_CIDADES.get(f"{_norm_txt(city)}|{uf}")
        if hit:
            return hit
    return _ibge_media_uf(uf)


def feriado_info(dt_br, estado, cidade=""):
    """Feriado nacional → estadual → municipal (aniversário da cidade)."""
    mmdd = dt_br.strftime("%m-%d")
    nome = FERIADOS_NACIONAIS_2026.get(mmdd)
    tipo = "nacional" if nome else ""
    if not nome and estado:
        nome = FERIADOS_ESTADUAIS_2026.get(estado, {}).get(mmdd)
        tipo = "estadual" if nome else ""
    if not nome and cidade:
        uf = _UFS_NOME.get(_norm_txt(estado), _norm_txt(estado)[:2])
        mun = FERIADOS_MUN.get(f"{_norm_txt(cidade)}|{uf}", {})
        nome = mun.get(mmdd)
        tipo = "municipal" if nome else ""
        aniversario = 1 if nome else 0
    else:
        aniversario = 0
    vespera = (dt_br + datetime.timedelta(days=1)).strftime("%m-%d")
    e_vespera = mmdd and (vespera in FERIADOS_NACIONAIS_2026 or
                          (estado and vespera in FERIADOS_ESTADUAIS_2026.get(estado, {})))
    return {"feriado": 1 if nome else 0, "feriado_nome": nome or "",
            "feriado_tipo": tipo, "vespera_feriado": 1 if e_vespera else 0,
            "aniversario_cidade": aniversario,
            "comemorativa": COMEMORATIVAS.get(mmdd, ""),
            "facultativo": 1 if mmdd in FACULTATIVOS else 0}

def dia_pagamento_info(dt_br):
    """Ciclo de salario BR: 5o dia util, 15, fim de mes. Mede a proximidade."""
    import calendar
    ano, mes, dia = dt_br.year, dt_br.month, dt_br.day
    # 5o dia util do mes
    cnt, d5 = 0, None
    for d in range(1, 16):
        dt = datetime.date(ano, mes, d)
        if dt.weekday() < 5:
            cnt += 1
            if cnt == 5:
                d5 = d
                break
    ultimo = calendar.monthrange(ano, mes)[1]
    return {
        "dia_mes": dia,
        "pos_5util": dia - d5 if d5 else 0,      # 0 = dia do salario; 1..3 = recem-pago
        "quinzena": 1 if 14 <= dia <= 16 else 0,
        "fim_de_mes": 1 if dia >= ultimo - 2 else 0,
        "fds": 1 if dt_br.weekday() >= 5 else 0,
    }

def consultar_ip_api(ip):
    """mobile/proxy/hosting/isp/org da ip-api.com — cache 24h por IP,
    orcamento compartilhado (~40/min) pra respeitar o limite gratuito."""
    if not ip or ":" in ip and ip.startswith("2804") is False and len(ip) > 45:
        pass  # ipv6 ok, só ignora lixo óbvio
    ck = f"ipapi:{ip}"
    try:
        cached = r.get(ck)
        if cached:
            return json.loads(cached)
    except Exception:
        pass
    if not try_consume_budget("ipapi", 40):
        return None
    try:
        j = session.get(
            f"http://ip-api.com/json/{ip}",
            params={"fields": "status,mobile,proxy,hosting,isp,org,as"},
            timeout=4,
        ).json()
        if j.get("status") != "success":
            return None
        out = {
            "rede_movel": 1 if j.get("mobile") else 0,
            "proxy": 1 if j.get("proxy") else 0,
            "hosting": 1 if j.get("hosting") else 0,
            "isp": (j.get("isp") or "")[:60],
            "org": (j.get("org") or "")[:60],
        }
        try:
            r.setex(ck, 24 * 3600, json.dumps(out, ensure_ascii=False))
        except Exception:
            pass
        return out
    except Exception:
        return None

ISPS_EMPRESA = ("empresa", "corporate", "corporativo", "embratel", "algar telecom",
                "v tal", "vtal", "level 3", "lumen", "gtt", "tata comm", "orange business",
                "fibra empres", "link dedicado", "dedicated")

def tipo_local(ip_info, conexao_html, hora):
    """casa / trabalho / rua — derivado de ISP + tipo de conexao + horario."""
    if not ip_info:
        return "desconhecido"
    if ip_info.get("rede_movel") or conexao_html == "M":
        return "rua"
    isp = ((ip_info.get("isp") or "") + " " + (ip_info.get("org") or "")).lower()
    if any(k in isp for k in ISPS_EMPRESA) and 8 <= hora <= 19:
        return "trabalho"
    return "casa"


# ===== MODELO DCN (scoring em produção) =====
modelo_dcn = None
try:
    from dcn_score import ModeloDCN
    modelo_dcn = ModeloDCN()
    print("[DCN] modelo carregado em memória")
except Exception as e:
    print(f"[DCN] modelo não carregado ({str(e)[:80]}) — scoring desativado")

LEAD_THRESHOLD = 0.065   # mantido: altera somente a régua de valor, não o volume
LEAD_VALUE_BASE = float(os.getenv("LEAD_VALUE_BASE", "0.70"))
LEAD_SCORE_REFERENCE = float(os.getenv("LEAD_SCORE_REFERENCE", "0.09"))
LEAD_VALUE_MIN = float(os.getenv("LEAD_VALUE_MIN", "0.10"))
LEAD_VALUE_MAX = float(os.getenv("LEAD_VALUE_MAX", "1.50"))

def calcular_valor_lead(score):
    """Converte o score em valor relativo do Lead previsto, sem usar comissões."""
    try:
        score = float(score)
    except (TypeError, ValueError):
        score = 0.0
    if not score >= 0:  # também trata NaN
        score = 0.0
    referencia = max(LEAD_SCORE_REFERENCE, 1e-6)
    valor = LEAD_VALUE_BASE * (score / referencia)
    valor = max(LEAD_VALUE_MIN, min(LEAD_VALUE_MAX, valor))
    return round(valor, 2)

def disparar_lead_modelo(geo, sheet_payload):
    """Pontua o clique com o DCN, loga a decisão e dispara Lead via CAPI se qualificado."""
    if modelo_dcn is None:
        return False
    try:
        ua = geo.get("ua", "")
        m_ua = re.search(r'iPhone(\d+),\d+', ua or '')
        uc_full = sheet_payload.get("uc_completo") or ""
        # prod: MESMA regex do treino (model_train.engineer) — N200U5788 -> 5788
        m_prod = re.search(r'^N\d+[A-Z](\d+)', uc_full)
        # pl: MESMA fonte do treino — param pl= do pageurl (Instagram_Reels...);
        # pode vir encodado (pl%3D) dentro do dest=
        page_url = sheet_payload.get("page_url") or ""
        m_pl = re.search(r'(?:%26|&)pl(?:%3D|=)([^&%]+)', page_url)
        # momento_q: cliques desse produto na última 1h (dlog = timestamps por UTM)
        try:
            agora_ts = time.time()
            stamps = r.lrange(dlog_key(utm_prefix(uc_full)), 0, -1)
            momento = float(sum(1 for t in stamps if agora_ts - float(t) <= 3600))
        except Exception:
            momento = 0.0
        clique = {
            'hora': datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-3))).hour,
            'prod': m_prod.group(1) if m_prod else 'NA',
            'device': geo.get('device', 'Outro'),
            'iphone_gen': int(m_ua.group(1)) if m_ua else 0,
            'pl': m_pl.group(1) if m_pl else geo.get('placement', '?'),
            'renda': (geo.get('ibge') or {}).get('renda_faixa', 'NA'),
            'porte': (geo.get('ibge') or {}).get('porte', 'NA'),
            'local_tipo': geo.get('local_tipo', 'NA'),
            'gpu': geo.get('gpu', 'NA'),
            'lead_score': geo.get('lead_score', 0),
            'temp': (geo.get('clima') or {}).get('temp', 25),
            'cpu_ms': geo.get('cpu_ms', 15),
            'cvr_prod': geo.get('cvr_prod', 0.085),
            'momento_q': momento,
        }
        score = modelo_dcn.score(clique)
        qualificado = score >= LEAD_THRESHOLD
        lead_value = calcular_valor_lead(score) if qualificado else 0.0
        # salva a predição e o valor enviado na geo_data da planilha
        geo['dcn_score'] = round(score, 4)
        geo['dcn_qualificado'] = 1 if qualificado else 0
        geo['dcn_threshold'] = LEAD_THRESHOLD
        geo['dcn_lead_value'] = lead_value
        print(f"[DCN] score={score:.3f} | th={LEAD_THRESHOLD} | qualificado={qualificado} | value={lead_value:.2f} | prod={clique.get('prod')} | hora={clique.get('hora')}")
        if qualificado:
            ts = int(time.time())
            uid = sheet_payload.get("external_id", "")
            utm = sheet_payload.get("uc_completo", "")
            evento = {
                "event_name": "Lead",
                "event_time": ts,
                "event_id": f"lead_{utm}_{ts}",
                "action_source": "website",
                "user_data": {
                    "external_id": sha256(uid.lower().strip()),
                    "fbc": sheet_payload.get("fbc", ""),
                    "fbp": sheet_payload.get("fbp", ""),
                    "client_ip_address": sheet_payload.get("client_ip_address", ""),
                    "client_user_agent": sheet_payload.get("client_user_agent", ""),
                },
                "custom_data": {"value": lead_value, "currency": "BRL"},
            }
            threading.Thread(target=send_meta_events, args=([evento], FB_PIXEL_ID), daemon=True).start()
            print(f"[DCN-LEAD] disparado via CAPI | score={score:.4f} | value={lead_value:.2f} | prod={clique.get('prod')}")
            return True
        return False
    except Exception as e:
        print(f"[DCN] erro no scoring: {str(e)[:100]}")
        return False

def enriquecer_e_filar(sheet_payload):
    """Thread de fundo: clima + feriado + ISP/rede + tipo de local + salario + DCN.
    O redirect NUNCA espera isso (assíncrono como o send_meta_events)."""
    try:
        geo_raw = sheet_payload.get("geo_data") or ""
        try:
            geo = json.loads(geo_raw)
        except Exception:
            geo = {}
        geo["client_ip_version"] = versao_ip(sheet_payload.get("client_ip_address", ""))
        clima = buscar_clima(geo.get("city", ""), geo.get("state", ""))
        if clima:
            geo["clima"] = clima
        ibge = ibge_info(geo.get("city", ""), geo.get("state", ""))
        if ibge:
            geo["ibge"] = ibge

        tz = datetime.timezone(datetime.timedelta(hours=-3))
        agora = datetime.datetime.now(tz)
        geo["calendario"] = feriado_info(agora.date(), geo.get("state", ""), geo.get("city", ""))
        geo["salario"] = dia_pagamento_info(agora.date())

        ip_info = consultar_ip_api(sheet_payload.get("client_ip_address", ""))
        if ip_info:
            geo["rede"] = ip_info
            geo["local_tipo"] = tipo_local(
                ip_info, geo.get("conexao", ""), agora.hour)

        # DCN: pontua, salva a predição na geo_data e dispara Lead se qualificado
        disparar_lead_modelo(geo, sheet_payload)

        sheet_payload["geo_data"] = json.dumps(geo, ensure_ascii=False)
        print(f"[ENRICH] {geo.get('city','')}/{geo.get('state','')} | clima={geo.get('clima',{}).get('temp','?')}° | local={geo.get('local_tipo','?')} | ipv={geo.get('client_ip_version',0)} | dcn={geo.get('dcn_score','-')}")
    except Exception:
        pass
    queue_sheet_row(sheet_payload)

def sheet_flusher_loop():
    """Uma instância por vez (lock no Redis) varre a fila e manda o lote.
    Script NOVO responde {ok, appended}; script ANTIGO cai no fallback
    unitário (funciona mesmo antes de você atualizar o Apps Script)."""
    time.sleep(20)
    while True:
        try:
            lock = r.set("sheetflush:lock", "1", nx=True, ex=60)
            if not lock:
                time.sleep(SHEET_FLUSH_SECONDS)
                continue
            while True:
                batch_raw = r.lrange("sheetq", 0, SHEET_BATCH_MAX - 1)
                if not batch_raw:
                    break
                rows = []
                for raw in batch_raw:
                    try:
                        rows.append(json.loads(raw))
                    except Exception:
                        pass
                if not rows:
                    r.ltrim("sheetq", len(batch_raw), -1)
                    continue
                enviado = False
                url_da_vez = next_sheet_url()
                try:
                    resp = session.post(url_da_vez, json={"rows": rows}, timeout=45)
                    ack = resp.json()
                    if ack.get("ok") and "appended" in ack:
                        enviado = True
                except Exception as e:
                    print("Erro planilha (lote):", str(e)[:150])
                if not enviado:
                    # script antigo (sem suporte a rows) ou erro: unitário
                    try:
                        for row in rows:
                            session.post(url_da_vez, json=row, timeout=15)
                        enviado = True
                    except Exception as e:
                        print("Erro planilha (unitario):", str(e)[:150])
                if enviado:
                    r.ltrim("sheetq", len(batch_raw), -1)
                else:
                    break  # mantém na fila; tenta no próximo ciclo
        except Exception as e:
            print("Erro flusher planilha:", str(e)[:150])
        time.sleep(SHEET_FLUSH_SECONDS)

threading.Thread(target=sheet_flusher_loop, daemon=True).start()

# =============================
# CLICK
# =============================

@app.get("/{full_path:path}")
def click(request: Request, full_path: str):
    link = request.query_params.get("link")
    if not link and full_path.startswith("http"):
        link = full_path
    if not link:
        raise HTTPException(400, "missing link")
    link = unquote(link)

    ts = int(time.time())
    cookie = request.headers.get("cookie")
    geo_raw = request.query_params.get("geo", "")
    ip = escolher_ip_cliente(request, geo_raw)
    ua = request.headers.get("user-agent", "")
    fbclid = request.query_params.get("fbclid")

    fbp = request.query_params.get("fbp") or get_cookie(cookie, "_fbp") or gen_fbp(ts)
    fbc = request.query_params.get("fbc") or get_cookie(cookie, "_fbc") or gen_fbc(fbp, ts)
    if fbclid:
        fbc = f"fb.1.{ts}.{fbclid}"

    uc_raw = request.query_params.get("uc", "default")
    pos = request.query_params.get("pos", "")
    if pos not in ["Left", "Middle", "Right"]:
        pos = ""
    pos = clean(pos)
    uc = clean(uc_raw)
    # CHAVE POR CAMPANHA (base), NÃO POR PESSOA: o uc vem com o ID dinâmico
    # da pessoa no meio (ex.: N200U4672LIURUPRSFIDabc123). Se usar a string
    # inteira como chave, cada pessoa tem sua própria gaveta de reservas —
    # nunca acumula, nunca faz rodízio e o enchador vê milhares de UTMs
    # falsas (1 por pessoa) e satura a API. utm_prefix extrai a base
    # (N200U4672) — é por ela que reserva, rodízio, pico e enchador vivem.
    # O ID da pessoa continua disponível em `uid` (extract_uid) e vai pra
    # planilha como external_id, como sempre.
    utm_base = f"{utm_prefix(uc)}{pos}"
    uid = extract_uid(uc)

    # demanda (alimenta a meta da piscina e a lista de observação)
    dlog = dlog_key(utm_base)
    r.rpush(dlog, ts)
    r.ltrim(dlog, -300, -1)
    r.expire(dlog, 48 * 3600)
    r.setex(lastlink_key(utm_base), 7 * 24 * 3600, link)
    # ordinal do clique DENTRO do minuto (mede o pico p/ dimensionar reservas)
    rc_key = f"rc:{utm_base}:{ts // 60}"
    n_minuto = int(r.incr(rc_key))
    r.expire(rc_key, 2 * 3600)
    if n_minuto > int(r.get(f"rcmax:{utm_base}") or 0):
        r.setex(f"rcmax:{utm_base}", 48 * 3600, n_minuto)

    # ===== atendimento: RESERVA é o caminho principal (instantâneo) =====
    # (n mod R), 1→01, 2→02, ... última→volta pro 1 — independente de quanto
    # tempo passou entre cliques. Cada RESERVA<nn> atende ~1/R dos cliques,
    # então no casamento por horário do sync há poucos candidatos por compra.
    entry = None
    served_from = None
    reserves = read_planob(utm_base)
    if reserves:
        alvo = desired_reservas(utm_base)
        # Rodízio LRU: serve a reserva MENOS recentemente usada. Reserva nunca
        # usada entra primeiro — o crescimento 1,2,3,... acontece natural na
        # primeira volta; depois alterna estritamente pela mais antiga. Com R
        # reservas, a mesma só repete depois das outras R-1 servidas →
        # espaçamento MÁXIMO entre cliques com o MESMO utm: dois cliques a
        # 1s de distância nunca pegam a mesma reserva (com R≥2), e o casamento
        # por horário do sync quase não vê candidatos colados. ZSET no Redis
        # compartilhado — correto entre as várias instâncias.
        zl = r.zrange(f"lrs:{utm_base}", 0, -1, withscores=True)
        lrs = {m.decode(): sc for m, sc in zl}
        entry = min(
            enumerate(reserves),
            key=lambda t: (lrs.get(t[1].get("utm", ""), 0.0), t[0]),
        )[1]
        pipe = r.pipeline()
        pipe.zadd(f"lrs:{utm_base}", {entry["utm"]: ts})
        pipe.expire(f"lrs:{utm_base}", 48 * 3600)
        pipe.execute()
        served_from = "reserva"
        r.incr(f"lr:{utm_base}")
        r.expire(f"lr:{utm_base}", 24 * 3600)
        # demanda cresceu: escalone reservas até o pico observado (em fundo,
        # 3 por vez — UTM individual não derruba o rate limit da API)
        if len(reserves) < alvo:
            threading.Thread(target=ensure_planob, args=(utm_base, link, alvo, 0, 3), daemon=True).start()
    if not entry:
        # AO VIVO em segundo plano: 1 tentativa rápida (0,9s) — SOMENTE se
        # houver orçamento no minuto. Fora do orçamento vai direto pra tela de
        # espera (que tenta de novo em segundos), sem torrar a cota da Shopee.
        if not api_blocked("live") and try_consume_budget("live", LIVE_BUDGET_PER_MIN):
            # utm do plano B (ao vivo) TEM que carregar o identificador da
            # pessoa — sem isso a venda chega com utm pelada e o sync não
            # consegue casar com a planilha. Formato: <base>ID<uid13>[S<n>],
            # o mesmo padrão que o extract_uid reconhece (ID + 13 chars).
            seq = f"S{next_number()}" if USE_SEQUENCE else ""
            utm = f"{utm_base}ID{uid}{seq}"
            origin = set_utm(link, utm)
            try:
                short = generate_short_link(origin, utm, retries=0, timeout_s=0.9)
                entry = {"short": short, "utm": utm, "ts": ts}
                served_from = "live"
                # primeira vez da UTM: planta a reserva imediatamente (em fundo,
                # orçamento de reserva — não compete com o ao vivo)
                threading.Thread(target=ensure_planob, args=(utm_base, link), daemon=True).start()
            except Exception as e:
                print("Erro shortlink live:", str(e)[:200])
                if "10030" in str(e) or "Rate limit" in str(e):
                    api_block("live")
                # última chance: criar a reserva AGORA e servir ela (anexa à
                # lista existente em vez de sobrescrever — sobrescrever apagava
                # as reservas que já existiam e travava o crescimento no 01)
                if try_consume_budget("reserva", RESERVE_BUDGET_PER_MIN):
                    try:
                        existing = read_planob(utm_base)
                        used = {e2.get("utm", "") for e2 in existing}
                        idx_livre = 1
                        while f"{utm_prefix(utm_base)}RESERVA{idx_livre:02d}" in used:
                            idx_livre += 1
                        pb = create_planob_entry(link, utm_base, idx=idx_livre, retries=0, timeout_s=1.5)
                        existing.append(pb)
                        r.setex(f"planob:{utm_base}", 30 * 3600, json.dumps(existing))
                        entry = pb
                        served_from = "reserva"
                    except Exception:
                        entry = None
    if not entry:
        # NUNCA mostrar erro: tela de carregamento que tenta de novo sozinha
        return loading_response()

    utm = entry["utm"]

    # registro do clique (fonte do sync / backup)
    r.setex(f"click:{utm}", 604800, json.dumps({
        "utm": utm, "ip": ip, "ua": ua, "fbp": fbp, "fbc": fbc, "uid": uid,
    }))

    # ===== planilha: grava quando o HTML novo envia o parâmetro fbp (mesmo vazio —
    # visitante de 1ª viagem não tem cookie ainda). Presença do parâmetro = HTML novo.
    # ASSÍNCRONA: o redirecionamento não espera o Google responder (economiza 1-3s/clique) =====
    if "fbp" in request.query_params:
        tz = datetime.timezone(datetime.timedelta(hours=-3))
        now_br = datetime.datetime.now(tz).strftime("%d/%m/%Y, %H:%M:%S")
        sheet_payload = {
            "data_hora": now_br,
            "external_id": uid,
            "fbc": fbc,
            "fbp": fbp,
            "client_ip_address": ip,
            "client_user_agent": ua,
            "uc_completo": utm,
            "geo_data": geo_raw,
            "page_url": request.query_params.get("pageurl", ""),
        }
        threading.Thread(target=enriquecer_e_filar, args=(sheet_payload,), daemon=True).start()

    # ===== Meta server-side (dedup com o navegador pelo event_id) =====
    events = []
    px = request.query_params.get("px") or FB_PIXEL_ID
    pveid = request.query_params.get("pveid")
    vceid = request.query_params.get("vceid")
    if pveid:
        events.append(build_event("PageView", pveid, ts, fbp, fbc, ip, ua, uid, utm))
    if vceid:
        events.append(build_event("ViewContent", vceid, ts, fbp, fbc, ip, ua, uid, utm))
    if events:
        threading.Thread(target=send_meta_events, args=(events, px), daemon=True).start()

    resp = RedirectResponse(entry["short"])
    resp.set_cookie("_fbp", fbp, max_age=63072000)
    resp.set_cookie("_fbc", fbc, max_age=63072000)
    return resp

# =============================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
