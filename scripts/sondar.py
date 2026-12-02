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
from pathlib import Path
from datetime import datetime, timedelta, timezone

import gspread
from google.oauth2.service_account import Credentials

BRT = timezone(timedelta(hours=-3))
VALS: dict = {}


def planilha() -> list[dict]:
    cred = Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_SA_JSON"]),
        scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
    sh = gspread.authorize(cred).open_by_key(os.environ["SHEET_ID"])
    out = []
    VALS.clear()
    for ws in sh.worksheets():
        item = {"gid": ws.id, "titulo": ws.title,
                "linhas": ws.row_count, "colunas": ws.col_count}
        try:
            vals = ws.get_all_values()
            VALS[ws.title] = vals
            item["preenchidas"] = len(vals)
            item["topo"] = vals[:3]
            item["fim"] = vals[-12:] if len(vals) > 3 else []
        except Exception as e:  # noqa: BLE001
            item["erro"] = repr(e)
        out.append(item)
    return out


# Frota dos últimos 14 dias por aba: (data, motorista, placa, perfil/praça).
FROTA_COLS = {
    "CAFÉ-GRU": (3, 14, 15, 16, None), "CAFÉ - SJC": (3, 14, 15, 16, None),
    "CAFÉ-ITA": (3, 14, 15, 16, None), "CAFÉ - SUMARÉ": (2, 12, 13, 11, 3),
    "ARCOR": (0, 18, 19, 12, None), "SUPPLEY": (0, 11, 12, 8, None),
}


def frota(abas: list[dict], vals_por_titulo: dict) -> list[dict]:
    import re
    hoje = datetime.now(BRT).date()
    out = {}
    for titulo, (cd, cm, cp, cperf, cmeso) in FROTA_COLS.items():
        for l in vals_por_titulo.get(titulo, [])[1:]:
            g = lambda i: l[i].strip() if i is not None and i < len(l) else ""
            m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", g(cd))
            if not m:
                continue
            d = datetime(int(m[3]), int(m[2]), int(m[1])).date()
            if not (0 <= (hoje - d).days <= 14):
                continue
            placa = re.sub(r"[^A-Z0-9]", "", g(cp).upper())
            if not placa:
                continue
            k = (titulo, placa)
            r = out.setdefault(k, {"aba": titulo, "placa": placa, "motorista": g(cm),
                                   "perfil": g(cperf), "praca": g(cmeso) or titulo,
                                   "dias": set()})
            r["dias"].add(d.isoformat())
    res = []
    for r in out.values():
        r["dias_rodados"] = len(r["dias"]); r["ultimo_dia"] = max(r["dias"]); del r["dias"]
        res.append(r)
    return res


def esl_bruto(relatorio: str, corpo: dict) -> dict:
    import time
    tok = os.environ.get("ESL_TOKEN", "").strip()
    req = urllib.request.Request(
        f"https://mandalog.eslcloud.com.br/api/analytics/reports/{relatorio}/data",
        data=json.dumps(corpo).encode(), method="GET",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    time.sleep(6)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            d = json.loads(r.read().decode())
        rows = d if isinstance(d, list) else d.get("data", d)
        n = len(rows) if isinstance(rows, list) else None
        return {"corpo": corpo, "total": n,
                "campos": sorted(rows[0].keys()) if n else None,
                "amostra": rows[:3] if n else rows}
    except urllib.error.HTTPError as e:
        return {"corpo": corpo, "http": e.code, "erro": e.read().decode("utf-8", "replace")[:600]}
    except Exception as e:  # noqa: BLE001
        return {"corpo": corpo, "erro": repr(e)}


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
           "planilha": planilha(), "esl_378": {"pulado": "nao usado"}}
    rel["frota"] = frota(rel["planilha"], VALS)
    op = Path(__file__).resolve().parent.parent / "data" / "operacional.json"
    if op.exists():
        rel["operacional"] = json.loads(op.read_text(encoding="utf-8"))
    hoje = datetime.now(BRT).date()
    faixa = f"{hoje - timedelta(days=1)} - {hoje}"
    ini30 = (hoje - timedelta(days=30)).isoformat()
    rel["esl_6699"] = [] and [esl_bruto("6699", c) for c in (
        {"search": {"manifests": {"service_date": f"{ini30} - {hoje}"}}, "page": "1", "per": "100"},
    )]
    rel["esl_6283"] = [] and [esl_bruto("6283", c) for c in (
        {"search": {"manifests": {"service_date": f"{ini30} - {hoje}"}}, "page": "1", "per": "100"},
    )]
    rel["esl_6060"] = [] and [esl_bruto("6060", c) for c in (
        {"search": {"freights": {"service_at": faixa}}, "page": "1", "per": "5"},
        {"search": {"freights": {"service_date": faixa}}, "page": "1", "per": "5"},
        {"search": {"freights": {"invoices_number": "575314"}}, "page": "1", "per": "5"},
        {"page": "1", "per": "3"},
    )]
    with open(os.environ["SAIDA"], "w", encoding="utf-8") as f:
        json.dump(rel, f, ensure_ascii=False)
    print("sondagem concluída; resultado cifrado no artefato.")


if __name__ == "__main__":
    main()
