#!/usr/bin/env python3
"""
Consulta avulsa: o que os grupos de WhatsApp dos motoristas (Conecto) dizem
sobre a tecnologia de rastreamento de cada veículo.

Roda só pela Action manual "Consultar Krona", quando conecto_dias > 0. O
resultado vai para o mesmo JSON que a Action cifra com a chave pública do
disparo; nada da resposta é impresso no log (o repositório é público).

Para cada placa (cavalo ou carreta) e motorista informados:
  1. acha os grupos cujo nome traz a placa ou nome + sobrenome do motorista;
  2. lê as mensagens dos últimos N dias desses grupos;
  3. guarda só as que falam de rastreador/tecnologia, com senhas mascaradas.

Variáveis: CONECTO_API_KEY, PLACAS, MOTORISTAS, CONECTO_DIAS, SAIDA.
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ler_conecto import BRT, Api, iso_brt, norm_placa, sem_acento, texto  # noqa: E402

CHAVE = re.compile(
    r"RASTREAD|RASTREIO|RASTREAMENT|TECNOLOG|SASCAR|OMNILINK|ONIX|AUTOTRAC|POSITRON|ITURAN|"
    r"JABUR|GETRAK|SIGHRA|GLOBUS|GRABER|POINTER|RAVEX|RODOSIS|COBLI|MAXTRACK|TRAFEGUS|"
    r"ESPELHA|MODULO|TERMINAL|ID DO EQUIP|NUMERO DO EQUIP|ISCA|BLOQUEADOR|TECLADO|MACRO|"
    r"PLATAFORMA|SINAL|GPS|SATELIT|POSICAO|POSICIONAMENTO|LOCALIZACAO")
SENHA = re.compile(r"(?i)(senha|password|pwd|pass)\s*[:=\-]?\s*\S+")


def main() -> None:
    saida = Path(os.environ["SAIDA"])
    rel = json.loads(saida.read_text(encoding="utf-8")) if saida.exists() else {}
    dias = int(os.environ.get("CONECTO_DIAS") or 0)
    chave = os.environ.get("CONECTO_API_KEY", "").strip()
    if dias <= 0 or not chave:
        return
    placas = {norm_placa(p) for p in re.split(r"[,\s;]+", os.environ.get("PLACAS", "")) if p.strip()}
    motoristas = [m.strip() for m in os.environ.get("MOTORISTAS", "").split(",") if m.strip()]
    api = Api(chave)
    desde = (datetime.now(BRT).date() - timedelta(days=dias)).isoformat()
    out = {"desde": desde, "grupos": [], "mensagens": [], "sem_grupo": [], "erros": []}
    try:
        grupos = api.todas("/conversations", kind="group", since=desde, limit=100)
    except urllib.error.HTTPError as e:
        out["erros"].append(f"listar grupos: HTTP {e.code}")
        grupos = []
    out["total_grupos"] = len(grupos)
    achados_p, achados_m = set(), set()
    for g in grupos:
        nome = g.get("name") or ""
        n = sem_acento(nome)
        nn = re.sub(r"[^A-Z0-9]", "", n)
        ps = {p for p in placas if p in nn}
        ms = [m for m in motoristas
              if (lambda w: len(w) >= 2 and w[0] in n.split() and w[-1] in n.split())(sem_acento(m).split())]
        if not ps and not ms:
            continue
        achados_p |= ps
        achados_m |= set(ms)
        out["grupos"].append({"id": g.get("id"), "nome": nome, "placas": sorted(ps), "motoristas": ms,
                              "ultima_mensagem": g.get("lastMessageAt")})
        try:
            msgs = api.todas(f"/conversations/{g['id']}/messages", since=desde, order="oldest", limit=100)
        except urllib.error.HTTPError as e:
            out["erros"].append(f"{nome[:40]}: HTTP {e.code}")
            continue
        for m in msgs:
            t = texto(m)
            f = m.get("file") or {}
            alvo = sem_acento(t + " " + (f.get("name") or ""))
            if not CHAVE.search(alvo):
                continue
            out["mensagens"].append({
                "grupo": nome, "em": iso_brt(m["at"]).isoformat(timespec="minutes"),
                "autor": (m.get("author") or {}).get("name") or "",
                "texto": SENHA.sub(r"\1 ***", t)[:800], "arquivo": f.get("name") or ""})
    out["sem_grupo"] = {"placas": sorted(placas - achados_p),
                        "motoristas": [m for m in motoristas if m not in achados_m]}
    out["chamadas"] = api.chamadas
    rel["conecto"] = out
    saida.write_text(json.dumps(rel, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
