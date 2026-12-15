#!/usr/bin/env python3
"""
Gestão da frota dedicada: utilização, faturamento, custo e resultado (30 dias).

Roda depois de build_operacional.py e acrescenta a chave "frota" ao
data/operacional.json (mesmo payload cifrado, mesma senha, aba própria no
operacional.html).

Fontes
  config/frota_monitorada.json   placas acompanhadas (só placas: repo público)
  ESL 6699 manifestos_financeiro faturamento (fretes do manifesto) e custo de
                                 viagem (frete pago, diária, pedágio, adicionais)
  ESL 6283 tbd_manifesto         KM, combustível e custos de frota lançados
  planilha (operacao/viagens)    atividade por placa e dia, e programação de hoje
  secret FROTA_CUSTOS (JSON)     custo do motorista (CLT/PX) e diesel por placa,
                                 por mês. Opcional; sem ele o resultado sai
                                 "sem custo fixo" e a tela avisa.

Utilização = dias com atividade ÷ dias úteis da janela (segunda a sábado por
padrão). Dia com atividade = manifesto no ESL ou nota/viagem na planilha com a
placa naquele dia (cavalo ou reboque).
"""
from __future__ import annotations

import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_operacional as bo  # noqa: E402  (reaproveita ESL paginado e normalização)

RAIZ = Path(__file__).resolve().parent.parent
CONFIG = RAIZ / "config" / "frota_monitorada.json"
SAIDA = RAIZ / "data" / "operacional.json"


def num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def main() -> None:
    if not SAIDA.exists():
        print("  aviso: operacional.json não existe — frota não gerada.")
        return
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    placas = [bo.norm_placa(p) for p in cfg["placas"]]
    # Cadastro (perfil, contratação e reboque) e apelido reboque → cavalo: a
    # carreta aparece sozinha em manifesto/planilha e conta para o conjunto.
    cadastro = {bo.norm_placa(v["placa"]): v for v in cfg.get("veiculos", [])}
    apelido = {bo.norm_placa(v["reboque"]): bo.norm_placa(v["placa"])
               for v in cfg.get("veiculos", []) if v.get("reboque")}
    ap = lambda x: apelido.get(x, x)  # noqa: E731
    janela = int(cfg.get("janela_dias", 30))
    uteis_sem = set(cfg.get("dias_uteis", [0, 1, 2, 3, 4, 5]))
    hoje = datetime.now(bo.BRT).date()
    ini = hoje - timedelta(days=janela)
    fim = hoje - timedelta(days=1)
    dias_uteis = [ini + timedelta(days=i) for i in range((fim - ini).days + 1)
                  if (ini + timedelta(days=i)).weekday() in uteis_sem]

    try:
        custos_fixos = json.loads(os.environ.get("FROTA_CUSTOS", "") or "{}")
    except ValueError:
        print("  aviso: FROTA_CUSTOS não é JSON válido — ignorado.")
        custos_fixos = {}
    custos_fixos = {bo.norm_placa(k): v for k, v in custos_fixos.items()}

    faixa = f"{ini.isoformat()} - {hoje.isoformat()}"
    fin = bo.esl_paginado("6699", {"manifests": {"service_date": faixa}}, "financeiro") or []
    mft = bo.esl_paginado("6283", {"manifests": {"service_date": faixa}}, "manifestos") or []
    print(f"  ESL financeiro (6699): {len(fin)} linhas · manifestos (6283): {len(mft)}.")

    # 6283: KM, combustível, custo de frota e reboques por manifesto
    extra = {}
    for r in mft:
        extra[str(r.get("sequence_code"))] = {
            "km": num(r.get("traveled_km")) or num(r.get("km")),
            "diesel": num(r.get("fuel_subtotal")),
            "custo_frota": num(r.get("fleet_costs_subtotal")),
            "reboques": [bo.norm_placa(r.get(f"mft_tl{i}_license_plate") or "") for i in (1, 2, 3)],
            "tipo": r.get("mft_vie_vee_name") or "",
        }

    por_placa = {p: {"manifestos": {}, "dias": set(), "clientes": defaultdict(float),
                     "motoristas": defaultdict(int), "tipo": "", "dono": ""} for p in placas}
    for r in fin:
        seq = str(r.get("sequence_code"))
        placa = bo.norm_placa(r.get("mft_vie_license_plate") or "")
        ex = extra.get(seq, {})
        alvo = list(dict.fromkeys(ap(x) for x in [placa] + ex.get("reboques", []) if x))
        dia = str(r.get("service_date") or "")[:10]
        for p in alvo:
            if p not in por_placa:
                continue
            reg = por_placa[p]
            if seq in reg["manifestos"]:
                continue
            reg["manifestos"][seq] = {
                "dia": dia, "cliente": r.get("mft_man_name") or "",
                "receita": num(r.get("manifest_freights_total")),
                "custo_viagem": num(r.get("total_cost")),
                "frete_pago": num(r.get("freight_subtotal")),
                "diaria": num(r.get("daily_subtotal")),
                "pedagio": num(r.get("toll_subtotal")),
                "adicionais": num(r.get("additionals_subtotal")),
                "km": ex.get("km", 0.0), "diesel_esl": ex.get("diesel", 0.0),
                "custo_frota": ex.get("custo_frota", 0.0),
            }
            if dia and ini.isoformat() <= dia <= fim.isoformat():
                reg["dias"].add(dia)
            reg["clientes"][r.get("mft_man_name") or "—"] += num(r.get("manifest_freights_total"))
            reg["motoristas"][(r.get("mft_mdr_iil_name") or "").title()] += 1
            reg["tipo"] = reg["tipo"] or ex.get("tipo", "")
            reg["dono"] = r.get("mft_vie_owner_type") or reg["dono"]

    # Atividade e programação pela planilha
    op = json.loads(SAIDA.read_text(encoding="utf-8"))
    cafe = json.loads((RAIZ / "data" / "operacao.json").read_text(encoding="utf-8"))
    vp = RAIZ / "data" / "viagens.json"
    viagens = json.loads(vp.read_text(encoding="utf-8")).get("viagens", []) if vp.exists() else []
    prog_hoje, prog_amanha = defaultdict(set), defaultdict(set)
    amanha = (hoje + timedelta(days=1)).isoformat()
    for n in cafe.get("notas", []):
        p = ap(bo.norm_placa(n.get("placa") or ""))
        if p in por_placa and n.get("data"):
            if ini.isoformat() <= n["data"] <= fim.isoformat():
                por_placa[p]["dias"].add(n["data"])
            if n["data"] == hoje.isoformat():
                prog_hoje[p].add(n.get("operacao") or "")
            if n["data"] == amanha:
                prog_amanha[p].add(n.get("operacao") or "")
    for v in viagens:
        for campo in ("placa", "carreta"):
            p = ap(bo.norm_placa(v.get(campo) or ""))
            if p in por_placa and v.get("data"):
                if ini.isoformat() <= v["data"] <= fim.isoformat():
                    por_placa[p]["dias"].add(v["data"])
                if v["data"] == hoje.isoformat():
                    prog_hoje[p].add(v.get("cliente") or "")
                if v["data"] == amanha:
                    prog_amanha[p].add(v.get("cliente") or "")
    for p, reg in por_placa.items():
        for m in reg["manifestos"].values():
            if m["dia"] == hoje.isoformat():
                prog_hoje[p].add(m["cliente"])

    GR = bo.carregar_gr()   # liberações e checklist para os vencimentos
    bo.KRONA_GR.update(op_kgr := (json.loads(SAIDA.read_text(encoding="utf-8")).get("krona_gr") or {}))

    # Posição e situação de hoje, vindas da torre operacional
    veic_hoje = {bo.norm_placa(v["placa"]): v for v in op.get("veiculos", [])
                 if v.get("data") == hoje.isoformat()}

    frota = []
    for p in placas:
        reg = por_placa[p]
        ms = list(reg["manifestos"].values())
        ms30 = [m for m in ms if ini.isoformat() <= m["dia"] <= fim.isoformat()]
        receita = sum(m["receita"] for m in ms30)
        custo_viagem = sum(m["custo_viagem"] for m in ms30)
        pedagio = sum(m["pedagio"] for m in ms30)
        km = sum(m["km"] for m in ms30)
        diesel_esl = sum(m["diesel_esl"] + m["custo_frota"] for m in ms30)
        cf = custos_fixos.get(p) or {}
        fator = janela / 30.0
        motorista_mes = num(cf.get("motorista_mes"))
        diesel_mes = num(cf.get("diesel_mes"))
        valor_mensal = num(cf.get("valor_mensal"))
        cad = cadastro.get(p, {})
        dedicado = cad.get("contratacao") == "DEDICADO"
        # Valor mensal = custo Mandalog do veículo, LÍQUIDO de diesel, pedágio
        # e descarga (definição da operação em 15/12/2026); esses três entram
        # à parte, quando houver fonte. Dedicado: o frete do manifesto do ESL
        # não é somado ao contrato (contaria duas vezes) — só pedágio e diesel.
        # Frota própria: valor mensal + o que houver de custo no manifesto.
        modo = "contrato" if (dedicado and valor_mensal) else "soma"
        custo_fixo = (valor_mensal or (motorista_mes + diesel_mes)) * fator
        custo_total = (pedagio if modo == "contrato" else custo_viagem) + diesel_esl + custo_fixo
        usados = sorted(d for d in reg["dias"] if d in {x.isoformat() for x in dias_uteis})
        ociosos = [d.isoformat() for d in dias_uteis if d.isoformat() not in reg["dias"]]
        ultimo = max(reg["dias"]) if reg["dias"] else ""
        vh = veic_hoje.get(p)
        # Quebra por dia: a tela recalcula utilização e resultado para qualquer
        # período dentro da janela (filtro de datas), sem novo processamento.
        por_dia = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0, 0])
        for m in ms30:
            d = por_dia[m["dia"]]
            d[0] += m["receita"]; d[1] += m["custo_viagem"]; d[2] += m["pedagio"]
            d[3] += m["km"]; d[4] += m["diesel_esl"] + m["custo_frota"]; d[5] += 1
        frota.append({
            "placa": p,
            "por_dia": {k: [round(x, 2) for x in v] for k, v in sorted(por_dia.items())},
            "motorista_mes": motorista_mes, "diesel_mes": diesel_mes,
            "valor_mensal": valor_mensal, "modo_custo": modo,
            "contrato": cf.get("contrato", ""), "proprietario": cf.get("proprietario", ""),
            "reboque": cad.get("reboque", ""),
            "tipo": cad.get("perfil") or reg["tipo"] or (vh or {}).get("perfil", ""),
            "dono": ("Dedicado" if dedicado else "Frota própria") if cad else
                    {"aggregate": "Agregado", "company": "Frota própria", "own": "Frota própria", "independent": "Terceiro"}.get(reg["dono"], reg["dono"] or ""),
            "vinculo_motorista": cf.get("vinculo", "") if not dedicado else "",
            "motorista": cf.get("motorista") or (max(reg["motoristas"], key=reg["motoristas"].get) if reg["motoristas"]
                         else (vh or {}).get("motorista", "")),
            "clientes": sorted(reg["clientes"], key=reg["clientes"].get, reverse=True)[:3],
            "dias_uteis": len(dias_uteis), "dias_usados": len(usados),
            "utilizacao": round(len(usados) / len(dias_uteis), 3) if dias_uteis else None,
            "ociosos": ociosos, "usados": usados, "ultimo_uso": ultimo,
            "manifestos_30d": len(ms30), "km_30d": round(km),
            "receita": round(receita, 2), "custo_viagem": round(custo_viagem, 2),
            "pedagio": round(pedagio, 2), "diesel_esl": round(diesel_esl, 2),
            "custo_fixo": round(custo_fixo, 2), "custo_fixo_informado": bool(cf),
            "custo_total": round(custo_total, 2),
            "resultado": round(receita - custo_total, 2),
            "margem": round((receita - custo_total) / receita, 3) if receita else None,
            "hoje": sorted(x for x in prog_hoje.get(p, set()) if x),
            "amanha": sorted(x for x in prog_amanha.get(p, set()) if x),
            "situacao_hoje": (vh or {}).get("situacao", ""),
            "posicao": (vh or {}).get("posicao"),
            "vencimentos": bo.vencimentos(p, (max(reg["motoristas"], key=reg["motoristas"].get)
                                              if reg["motoristas"] else (vh or {}).get("motorista", "")),
                                           GR[0], GR[1], None),
        })
    frota.sort(key=lambda f: (f["utilizacao"] if f["utilizacao"] is not None else 2, f["placa"]))
    op["frota"] = {"gerado_em": datetime.now(bo.BRT).isoformat(timespec="seconds"),
                   "inicio": ini.isoformat(), "fim": fim.isoformat(), "janela_dias": janela,
                   "dias_uteis": [d.isoformat() for d in dias_uteis],
                   "custos_fixos_informados": bool(custos_fixos), "veiculos": frota}
    SAIDA.write_text(json.dumps(op, ensure_ascii=False, indent=1), encoding="utf-8")
    sem_hoje = sum(1 for f in frota if not f["hoje"])
    media = sum(f["utilizacao"] or 0 for f in frota) / len(frota) if frota else 0
    print(f"  frota: {len(frota)} veículos · utilização média {media:.0%} · "
          f"{sem_hoje} sem programação hoje · custos fixos "
          f"{'informados' if custos_fixos else 'NÃO informados'}.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001 — a frota nunca derruba o robô
        print(f"  aviso: frota não gerada ({e.__class__.__name__}: {e}).")
