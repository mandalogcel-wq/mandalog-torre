#!/usr/bin/env python3
"""
Lê os grupos de WhatsApp da Mandalog pela API do Conecto (Nyxus) e grava
data/conecto.json para a torre operacional.

Substitui a rotina na nuvem que lia os grupos pelo conector MCP: a chave de
API (somente leitura, criada em Configurações › Organização › API do Conecto)
fica no secret CONECTO_API_KEY e o robô lê direto, a cada atualização.

Extrai, no mesmo formato da antiga tabela torre_conecto do n8n:
  sm     SME da Krona (bot do grupo INTEGRACAO - MANDALOG) e "SM nº ..."
         postada pela equipe no grupo do motorista
  rota   primeira mensagem do dia da equipe com informação de rota/planejamento
         no grupo do motorista
  grupo  cadastro: quais placas têm grupo ativo nos últimos 7 dias

API: https://api.conecto.nyxus.cloud/docs · 120 chamadas/min por chave; em 429
respeita o Retry-After. Sem a chave, sai sem erro (a torre usa o n8n, se
houver, ou mostra a coluna como sem dado).
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
SAIDA = RAIZ / "data" / "conecto.json"
BASE = "https://api.conecto.nyxus.cloud/v1"
BRT = timezone(timedelta(hours=-3))
INTEGRACAO = "315166f2-8c85-44d0-90d7-bfc22e1cea10"   # grupo INTEGRACAO - MANDALOG

PLACA = re.compile(r"\b([A-Z]{3})[- ]?([0-9O])([A-Z0-9])([0-9O]{2})\b")
SME = re.compile(r"SME:\s*\*?(\d{5,9})")
PLACA_BOT = re.compile(r"Placa:\s*\*?([A-Z0-9-]{7,8})")
MOT_BOT = re.compile(r"Motorista:\s*\*?([^*\r\n]+)")
DATA_BOT = re.compile(r"Data:\s*\*?(\d{2})/(\d{2})/(\d{4})\s+(\d{2}:\d{2}:\d{2})")
SM_GRUPO = re.compile(r"\bSM\b\s*(?:n[ºo°.]*\s*)?[:#-]?\s*(\d{5,9})|"
                      r"solicita[cç][aã]o de monitoramento\D{0,12}(\d{5,9})", re.I)
# Palavras de planejamento de rota. Regra fixa, sem IA: falso positivo é
# melhor que deixar de ver a rota que foi enviada.
ROTA = re.compile(r"\b(rota|roteiro|plano|carreg|sa[ií]da|entregas?|nfs?|notas?|clientes?|"
                  r"oc\b|agenda|endere[cç]o|destino|sequ[eê]ncia|programa[cç][aã]o|cidade|"
                  r"coleta|descarga|janela|hor[aá]rio)", re.I)
NAO_ROTA = re.compile(r"atualiz\w*\s+(o\s+)?(gm|greenmile)|bom dia|boa tarde|boa noite|"
                      r"\bok\b|obrigad|^\W*$", re.I)


def sem_acento(v: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", v or "")
                   if unicodedata.category(c) != "Mn").upper().strip()


def norm_placa(p: str) -> str:
    p = re.sub(r"[^A-Z0-9]", "", (p or "").upper())
    if len(p) == 7:
        p = p[:3] + p[3].replace("O", "0") + p[4] + p[5:].replace("O", "0")
    return p


class Api:
    def __init__(self, chave: str):
        self.chave = chave
        self.chamadas = 0

    def get(self, caminho: str, **params) -> dict:
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        url = f"{BASE}{caminho}" + (f"?{q}" if q else "")
        for tentativa in range(5):
            req = urllib.request.Request(url, headers={
                "Authorization": f"Bearer {self.chave}", "Accept": "application/json"})
            try:
                self.chamadas += 1
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 429 and tentativa < 4:
                    time.sleep(int(e.headers.get("Retry-After") or 10) + 1)
                    continue
                raise
            finally:
                time.sleep(0.35)   # ~120/min com folga
        return {}

    def todas(self, caminho: str, **params) -> list:
        itens, cursor = [], None
        for _ in range(30):
            d = self.get(caminho, cursor=cursor, **params)
            itens.extend(d.get("items") or [])
            cursor = d.get("nextCursor")
            if not cursor:
                break
        return itens


def iso_brt(at: str) -> datetime:
    return datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(BRT)


def texto(m: dict) -> str:
    t = m.get("text") or ""
    f = m.get("file") or {}
    if f.get("caption") and f["caption"] not in t:
        t = (t + " " + f["caption"]).strip()
    return t


def motorista_do_grupo(nome: str, placas: list[str]) -> str:
    s = PLACA.sub(" ", sem_acento(nome))
    s = re.sub(r"^(MD|MP|FROTA|FLORA)\b[^:-]*[:\-]?", " ", s)
    s = re.sub(r"\b(GRU|SUM|ARCOR|NADIR|VUC|HR|VAN|TRUCK|TOCO|CARRETA|PBR|\d+\s*PBR|BAU|"
               r"EIXOS?|CONJUNTO|PX|PLACA|PALETES|3/4|\d+K?)\b", " ", s)
    return re.sub(r"[^A-Z ]", " ", s).split("|")[0].strip()


def avisar_falha(msg: str) -> None:
    """E-mail pelo workflow 'Torre · Alerta de Falha' do n8n (o mesmo do robô).
    Chave recusada não derruba a torre — por isso precisa de aviso ativo."""
    url = os.environ.get("N8N_ALERTA_URL", "").strip()
    tok = os.environ.get("N8N_WEBHOOK_TOKEN", "").strip()
    if not (url and tok):
        return
    corpo = json.dumps({"job": "Leitura do Conecto (API)", "mensagem": msg,
                        "run_url": os.environ.get("RUN_URL", "")}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(
            url, data=corpo, method="POST",
            headers={"X-Torre-Token": tok, "Content-Type": "application/json"}), timeout=30)
    except Exception:  # noqa: BLE001
        pass


def main() -> None:
    chave = os.environ.get("CONECTO_API_KEY", "").strip()
    if not chave:
        print("  aviso: CONECTO_API_KEY não definida — grupos não lidos pela API.")
        return
    api = Api(chave)
    agora = datetime.now(BRT)
    hoje = agora.date()
    ontem = hoje - timedelta(days=1)
    stamp = agora.isoformat(timespec="seconds")
    linhas, chaves = [], set()

    def add(l: dict) -> None:
        if l["chave"] not in chaves:
            chaves.add(l["chave"])
            l["atualizado_em"] = stamp
            linhas.append(l)

    # 1. SME da Krona no INTEGRACAO - MANDALOG
    try:
        for m in api.todas(f"/conversations/{INTEGRACAO}/messages", since=ontem.isoformat(),
                           order="oldest", limit=100):
            t = m.get("text") or ""
            sme, pl = SME.search(t), PLACA_BOT.search(t)
            if not (sme and pl):
                continue
            dt = DATA_BOT.search(t)
            dia = f"{dt[3]}-{dt[2]}-{dt[1]}" if dt else iso_brt(m["at"]).date().isoformat()
            quando = f"{dia}T{dt[4]}-03:00" if dt else iso_brt(m["at"]).isoformat(timespec="seconds")
            mot = MOT_BOT.search(t)
            add({"chave": f"sm|{sme[1]}|{dia}", "tipo": "sm", "data": dia,
                 "placa": norm_placa(pl[1]), "sme": sme[1],
                 "motorista": (mot[1].strip() if mot else ""), "grupo": "INTEGRACAO - MANDALOG",
                 "mensagem_em": quando, "autor": (m.get("author") or {}).get("name") or "",
                 "trecho": t.split("\n")[0][:160]})
    except urllib.error.HTTPError as e:
        print(f"  aviso: Conecto respondeu HTTP {e.code} no INTEGRACAO.")

    # 2. Grupos de motorista (placa no nome)
    try:
        grupos = api.todas("/conversations", kind="group",
                           since=(hoje - timedelta(days=7)).isoformat(), limit=100)
    except urllib.error.HTTPError as e:
        print(f"  aviso: Conecto respondeu HTTP {e.code} ao listar grupos — nada lido.")
        if e.code in (401, 403):
            avisar_falha("A API do Conecto recusou a chave (HTTP %s). Verifique se a chave "
                         "CONECTO_API_KEY venceu ou foi revogada em Configurações › "
                         "Organização › API do Conecto." % e.code)
        return
    lidos = 0
    for g in grupos:
        nome = g.get("name") or ""
        placas = [norm_placa("".join(p)) for p in PLACA.findall(sem_acento(nome))]
        if not placas or g.get("id") == INTEGRACAO:
            continue
        motorista = motorista_do_grupo(nome, placas)
        tokens_mot = {w for w in motorista.split() if len(w) >= 3}
        for p in placas:
            add({"chave": f"grupo|{p}|{hoje}", "tipo": "grupo", "data": hoje.isoformat(),
                 "placa": p, "sme": "", "motorista": motorista.title(), "grupo": nome,
                 "mensagem_em": str(g.get("lastMessageAt") or ""), "autor": "", "trecho": ""})
        if str(g.get("lastMessageAt") or "") < ontem.isoformat():
            continue
        try:
            msgs = api.todas(f"/conversations/{g['id']}/messages", since=ontem.isoformat(),
                             order="oldest", limit=100)
        except urllib.error.HTTPError as e:
            print(f"  aviso: Conecto HTTP {e.code} no grupo {nome[:40]}.")
            continue
        lidos += 1
        for m in msgs:
            autor = (m.get("author") or {}).get("name") or ""
            # Mensagem do próprio motorista não é rota enviada pela equipe.
            do_motorista = bool(tokens_mot & set(sem_acento(autor).split()))
            t = texto(m)
            quando = iso_brt(m["at"])
            dia = quando.date().isoformat()
            for a, b in SM_GRUPO.findall(t):
                num = a or b
                add({"chave": f"smg|{num}|{dia}", "tipo": "sm", "data": dia, "placa": placas[0],
                     "sme": num, "motorista": motorista.title(), "grupo": nome,
                     "mensagem_em": quando.isoformat(timespec="seconds"), "autor": autor,
                     "trecho": t[:160]})
            if do_motorista or SM_GRUPO.search(t):
                continue
            f = m.get("file") or {}
            documento = f.get("kind") == "document"
            oc = re.search(r"\b(OC|PLANO|PEDIDO)\s*[:#nº°]*\s*\d{6,}", t, re.I)
            if (documento or oc or (len(t) >= 20 and ROTA.search(t))) and not (
                    not documento and NAO_ROTA.search(t) and len(t) < 40):
                for p in placas:
                    add({"chave": f"rota|{p}|{dia}", "tipo": "rota", "data": dia, "placa": p,
                         "sme": "", "motorista": motorista.title(), "grupo": nome,
                         "mensagem_em": quando.isoformat(timespec="seconds"), "autor": autor,
                         "trecho": (t or f"[{f.get('kind')}] {f.get('name') or ''}")[:160]})

    SAIDA.parent.mkdir(parents=True, exist_ok=True)
    SAIDA.write_text(json.dumps({"atualizado_em": stamp, "fonte": "api", "linhas": linhas},
                                ensure_ascii=False), encoding="utf-8")
    cont = {}
    for l in linhas:
        cont[l["tipo"]] = cont.get(l["tipo"], 0) + 1
    print(f"  Conecto (API): {len(grupos)} grupos, {lidos} de motorista lidos · "
          f"{cont.get('sm', 0)} SM · {cont.get('rota', 0)} rota(s) · "
          f"{cont.get('grupo', 0)} placas com grupo · {api.chamadas} chamadas.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001 — nunca derruba o robô
        print(f"  aviso: leitura do Conecto falhou ({e.__class__.__name__}: {e}).")
        sys.exit(0)
