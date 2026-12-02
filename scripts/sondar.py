#!/usr/bin/env python3
"""
Sondagem avulsa das fontes da torre operacional.

Roda só pela Action manual "Sondar fontes". Não imprime dado: grava um JSON que
a Action cifra com a chave pública informada no disparo (repositório público,
log público).

Coleta:
  - todas as abas da ROTEIRIZAÇÃO 2026: gid, título, 3 primeiras e 12 últimas
    linhas (para identificar colunas de ocorrência, carregamento, GR etc.)
  - amostra do relatório 378 do ESL (manifestos), se ESL_TOKEN existir
"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime, timedelta, timezone

import gspread
from google.oauth2.service_account import Credentials

BRT = timezone(timedelta(hours=-3))


def planilha() -> list[dict]:
    cred = Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_SA_JSON"]),
        scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
    sh = gspread.authorize(cred).open_by_key(os.environ["SHEET_ID"])
    out = []
    for ws in sh.worksheets():
        item = {"gid": ws.id, "titulo": ws.title,
                "linhas": ws.row_count, "colunas": ws.col_count}
        try:
            vals = ws.get_all_values()
            item["preenchidas"] = len(vals)
            item["topo"] = vals[:3]
            item["fim"] = vals[-12:] if len(vals) > 3 else []
        except Exception as e:  # noqa: BLE001
            item["erro"] = repr(e)
        out.append(item)
    return out


def esl(relatorio: str, tabela: str, dias: int = 2) -> dict:
    tok = os.environ.get("ESL_TOKEN", "").strip()
    if not tok:
        return {"pulado": "sem ESL_TOKEN"}
    hoje = datetime.now(BRT).date()
    corpo = {"search": {tabela: {"service_date":
             f"{hoje - timedelta(days=dias)} - {hoje}"}}, "page": "1", "per": "1000"}
    req = urllib.request.Request(
        f"https://mandalog.eslcloud.com.br/api/analytics/reports/{relatorio}/data",
        data=json.dumps(corpo).encode(), method="GET",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            dados = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"http": e.code, "erro": e.read().decode("utf-8", "replace")[:1500]}
    except Exception as e:  # noqa: BLE001
        return {"erro": repr(e)}
    linhas = dados if isinstance(dados, list) else dados.get("data", dados)
    return {"total": len(linhas) if isinstance(linhas, list) else None,
            "campos": sorted(linhas[0].keys()) if isinstance(linhas, list) and linhas else None,
            "amostra": linhas[:400] if isinstance(linhas, list) else linhas}


def main() -> None:
    rel = {"em": datetime.now(BRT).isoformat(timespec="seconds"),
           "planilha": planilha(), "esl_378": esl("378", "manifests")}
    with open(os.environ["SAIDA"], "w", encoding="utf-8") as f:
        json.dump(rel, f, ensure_ascii=False)
    print("sondagem concluída; resultado cifrado no artefato.")


if __name__ == "__main__":
    main()
