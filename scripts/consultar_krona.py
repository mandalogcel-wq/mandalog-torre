#!/usr/bin/env python3
"""
Consulta avulsa à Krona: SMs em acompanhamento e situação de placas.

Roda só pela Action manual "Consultar Krona". O repositório é público e o log
da Action também; por isso este script não imprime nada da resposta. Ele grava
tudo em um JSON que a Action cifra com a chave pública informada no disparo
(só quem tem a chave privada correspondente lê) e publica como artefato.

Para cada placa informada:
    FindCar            a placa está cadastrada na Krona?
    Cars               a placa aparece na lista de veículos da empresa?
    LastPositionAll    última posição do rastreador
    Get_SMsByEmpresaID há SM em acompanhamento para ela?

Variáveis de ambiente: KRONA_EMPRESA, KRONA_USUARIO, KRONA_SENHA, PLACAS
(separadas por vírgula ou espaço) e SAIDA (caminho do JSON).
"""
from __future__ import annotations

import json
import os
import re
import ssl
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

URL = "https://krona.api.br:8443/ws/ImpExpSM.asmx"
NS_WS = "https://www.smv.log.br/ws/"


def norm(p: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (p or "").upper())


def chamar(op: str, campos: dict) -> dict:
    corpo = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in campos.items())
    env = ('<?xml version="1.0" encoding="utf-8"?>'
           '<soap12:Envelope xmlns:soap12="http://www.w3.org/2003/05/soap-envelope">'
           f'<soap12:Body><{op} xmlns="{NS_WS}">{corpo}</{op}></soap12:Body>'
           '</soap12:Envelope>')
    req = urllib.request.Request(
        URL, data=env.encode(), method="POST",
        headers={"Content-Type": "application/soap+xml; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, context=ssl.create_default_context(),
                                    timeout=90) as r:
            return {"http": r.status, "xml": r.read().decode("utf-8", "replace")}
    except urllib.error.HTTPError as e:
        return {"http": e.code, "erro": e.read().decode("utf-8", "replace")[:3000]}
    except Exception as e:  # noqa: BLE001 — consulta avulsa, registra e segue
        return {"erro": repr(e)}


def resultado(resp: dict, op: str):
    """Conteúdo do <opResult>: texto (às vezes XML/JSON escapado) ou subárvore."""
    if "xml" not in resp:
        return None
    try:
        raiz = ET.fromstring(resp["xml"])
    except ET.ParseError:
        return resp["xml"][:3000]
    no = raiz.find(f".//{{{NS_WS}}}{op}Result")
    if no is None:
        return resp["xml"][:3000]
    if len(no):
        return no
    return (no.text or "").strip()


def linhas(conteudo) -> list[dict]:
    """Converte tabelas (<Table>, <Table1>...) em lista de dicionários."""
    if conteudo is None:
        return []
    if isinstance(conteudo, str):
        if not conteudo.startswith("<"):
            try:
                v = json.loads(conteudo)
                return v if isinstance(v, list) else [v]
            except ValueError:
                return [{"_texto": conteudo[:2000]}]
        try:
            conteudo = ET.fromstring(conteudo)
        except ET.ParseError:
            return [{"_texto": conteudo[:2000]}]
    out = []
    for el in conteudo.iter():
        tag = el.tag.split("}")[-1]
        if tag.startswith("Table") and len(el):
            out.append({c.tag.split("}")[-1]: (c.text or "").strip() for c in el})
    return out


def tem_placa(reg: dict, placas: set[str]) -> str | None:
    for v in reg.values():
        n = norm(v)
        if n in placas:
            return n
    return None


def main() -> None:
    emp = os.environ["KRONA_EMPRESA"]
    usu = os.environ["KRONA_USUARIO"]
    sen = os.environ["KRONA_SENHA"]
    placas = {norm(p) for p in re.split(r"[,\s;/]+", os.environ.get("PLACAS", "")) if norm(p)}
    agora = datetime.now(timezone(timedelta(hours=-3))).isoformat(timespec="seconds")
    rel: dict = {"consultado_em": agora, "placas": sorted(placas)}

    # SMs em acompanhamento (todas)
    r = chamar("Get_SMsByEmpresaID", {"EmpresaID": emp, "OperadorID": usu, "senha": sen})
    c = resultado(r, "Get_SMsByEmpresaID")
    sms = linhas(c)
    rel["sms"] = {"http": r.get("http"), "erro": r.get("erro"),
                  "texto_bruto": c[:1500] if isinstance(c, str) else None,
                  "total": len(sms), "lista": sms}

    # Veículos cadastrados
    r = chamar("Cars", {"Empresa": emp, "Senha": sen})
    carros = linhas(resultado(r, "Cars"))
    rel["cars"] = {"http": r.get("http"), "erro": r.get("erro"), "total": len(carros),
                   "campos": sorted(carros[0].keys()) if carros else [],
                   "achados": [x for x in carros if tem_placa(x, placas)]}

    # Última posição
    r = chamar("LastPositionAllVehicles", {"Empresa": emp, "Senha": sen})
    pos = linhas(resultado(r, "LastPositionAllVehicles"))
    rel["posicoes"] = {"http": r.get("http"), "erro": r.get("erro"), "total": len(pos),
                       "achados": [x for x in pos if tem_placa(x, placas)]}

    # Busca pontual por placa (com e sem hífen)
    rel["findcar"] = {}
    for p in sorted(placas):
        tent = {}
        for forma in (p, f"{p[:3]}-{p[3:]}"):
            r = chamar("FindCar", {"Empresa": emp, "Senha": sen, "Placa": forma})
            c = resultado(r, "FindCar")
            tent[forma] = {"http": r.get("http"), "erro": r.get("erro"),
                           "linhas": linhas(c) if not isinstance(c, str) else linhas(c),
                           "bruto": (r.get("xml") or "")[:2500]}
        rel["findcar"][p] = tent

    with open(os.environ.get("SAIDA", "krona.json"), "w", encoding="utf-8") as f:
        json.dump(rel, f, ensure_ascii=False, indent=1)
    print("consulta concluída; resultado cifrado no artefato.")


if __name__ == "__main__":
    main()
