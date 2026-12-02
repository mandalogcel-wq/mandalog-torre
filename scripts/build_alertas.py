#!/usr/bin/env python3
"""
Resumo de alertas da torre (Radar Mandalog) para o grupo MDL - Gestores.

Roda depois de build_operacional.py e build_frota.py. Monta um texto curto com
o que exige ação e:
  1. grava em data/operacional.json (chave "alertas"), para a aba Alertas da
     torre mostrar exatamente o que vai para o grupo;
  2. na hora anterior a cada horário de envio (7h, 12h e 17h), manda o texto
     para o n8n (POST /torre-alertas, tabela torre_alertas). A rotina na nuvem
     que lê os grupos do Conecto posta o resumo mais recente no grupo no
     horário. O robô não fala com o WhatsApp direto.

Nada aqui derruba a atualização do painel.
"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_operacional as bo  # noqa: E402

RAIZ = Path(__file__).resolve().parent.parent
SAIDA = RAIZ / "data" / "operacional.json"
HORARIOS = (7, 12, 17)          # envio no grupo (Brasília)
TETO = 8                        # itens listados por categoria
DIAS_VENC = 15                  # antecedência do aviso de vencimento
PAINEL = "mandalogcel-wq.github.io/mandalog-torre/operacional.html"


def linha(v: dict, chave: str) -> str:
    c = v["checks"][chave]
    return f"• {v['placa']} · {(v['motorista'] or '—').split(' ')[0].title()} · {v['operacao']} — {c['texto']}"


def bloco(titulo: str, itens: list[str]) -> list[str]:
    if not itens:
        return []
    out = [f"{titulo} ({len(itens)})"] + itens[:TETO]
    if len(itens) > TETO:
        out.append(f"  … e mais {len(itens) - TETO}")
    return out + [""]


def montar(op: dict, agora: datetime, slot_hora: int) -> tuple[str, int]:
    hoje = agora.date()
    # Só veículo de verdade: plano sem placa ("PLANO 6103…") ainda não tem
    # veículo alocado e não é pendência de GR, SM ou documento.
    V = [v for v in op.get("veiculos", []) if not str(v["placa"]).startswith(("PLANO", "MANIF"))]
    rota = [v for v in V if v["situacao"] == "em_rota"]
    prog = [v for v in V if v["situacao"] == "programado"]
    pend = [v for v in V if v["situacao"] == "pendente"]
    hoje_v = rota + prog   # o resumo cobra o dia; dia anterior só em ocorrência

    sem_doc = [linha(v, "documentos") for v in rota if v["checks"]["documentos"]["estado"] == "falha"]
    doc_prog = [linha(v, "documentos") for v in prog if v["checks"]["documentos"]["estado"] in ("falha", "alerta")]
    sm = [linha(v, "sm") for v in hoje_v if v["checks"]["sm"]["estado"] in ("falha", "alerta")]
    gr = [linha(v, "gr") for v in hoje_v if v["checks"]["gr"]["estado"] == "falha"]
    # Vencimentos próximos (15 dias) ou já vencidos: GR Krona, GR Pamcary e
    # checklist Krona, de quem rodou hoje e da frota dedicada.
    lim = (hoje + timedelta(days=DIAS_VENC)).isoformat()
    hj = hoje.isoformat()
    gr_vence, vencidos, vistos = [], [], set()
    fontes = [(v["placa"], v["motorista"], v.get("vencimentos") or []) for v in hoje_v]
    fontes += [(f["placa"], f.get("motorista") or "", f.get("vencimentos") or [])
               for f in (op.get("frota") or {}).get("veiculos", [])]
    for placa, mot, vs in fontes:
        if placa in vistos:
            continue
        vistos.add(placa)
        prox = [x for x in vs if hj <= x["validade"] <= lim]
        venc = [x for x in vs if x["validade"] < hj and x["tipo"] == "Checklist Krona"]
        nome = (mot or "—").split(" ")[0].title()
        if prox:
            gr_vence.append(f"• {placa} · {nome} — " + " · ".join(
                f"{x['tipo']} {bo.br(x['validade'])}" for x in sorted(prox, key=lambda x: x["validade"])))
        if venc:
            vencidos.append(f"• {placa} · {nome} — " + " · ".join(
                f"{x['tipo']} venceu {bo.br(x['validade'])}" for x in venc))
    oco = [linha(v, "ocorrencia") for v in rota + pend if v["checks"]["ocorrencia"]["estado"] == "falha"]

    frota_txt = []
    F = op.get("frota") or {}
    if F and slot_hora == 17:
        sem_am = [f for f in F.get("veiculos", []) if not f.get("amanha")]
        frota_txt = [f"• {f['placa']} · {(f.get('motorista') or '—').split(' ')[0].title()} · {f.get('tipo') or ''}".rstrip(" ·")
                     for f in sem_am]
    elif F and slot_hora == 7:
        sem_hj = [f for f in F.get("veiculos", []) if not f.get("hoje")]
        frota_txt = [f"• {f['placa']} · {(f.get('motorista') or '—').split(' ')[0].title()} · {f.get('tipo') or ''}".rstrip(" ·")
                     for f in sem_hj]

    corpo = []
    corpo += bloco("🔴 *Em rota sem CT-e/manifesto*", sem_doc)
    corpo += bloco("🟠 *Programados sem documento (emitir antes da saída)*", doc_prog)
    corpo += bloco("🔴 *SM da Krona pendente / acima da cobertura*", sm)
    corpo += bloco("🔴 *GR sem liberação ou vencida*", gr)
    corpo += bloco("🔴 *Checklist Krona vencido*", vencidos)
    corpo += bloco(f"🟡 *Vencendo em até {DIAS_VENC} dias (GR Krona, Pamcary, checklist)*", gr_vence)
    corpo += bloco("🟡 *NF não entregue sem nº de ocorrência*", oco)
    if slot_hora == 17:
        corpo += bloco("🚚 *Frota dedicada SEM programação amanhã*", frota_txt)
    elif slot_hora == 7:
        corpo += bloco("🚚 *Frota dedicada SEM programação hoje*", frota_txt)

    itens = sum(1 for l in corpo if l.startswith("•"))
    cab = [f"🛰️ *RADAR MANDALOG · {slot_hora}h · {hoje.strftime('%d/%m')}*",
           f"Em rota: {len(rota)} · Programados: {len(prog)} · Abertos de dias anteriores: {len(pend)}", ""]
    if not corpo:
        corpo = ["✅ Nenhuma pendência crítica agora.", ""]
    rod = [f"Detalhes: {PAINEL}"]
    return "\n".join(cab + corpo + rod).strip(), itens


def proximo_slot(agora: datetime) -> int | None:
    """Hora de envio cujo resumo deve ser preparado agora: a hora seguinte, se
    for um dos horários (ex.: às 16h15 prepara o das 17h)."""
    h = agora.hour + 1
    return h if h in HORARIOS else None


def main() -> None:
    if not SAIDA.exists():
        return
    op = json.loads(SAIDA.read_text(encoding="utf-8"))
    agora = datetime.now(bo.BRT)
    # Prévia na tela: sempre o próximo horário de envio do dia.
    alvo = next((h for h in HORARIOS if h > agora.hour), HORARIOS[-1])
    texto, itens = montar(op, agora, alvo)
    op["alertas"] = {"gerado_em": agora.isoformat(timespec="seconds"), "horario": alvo,
                     "horarios": list(HORARIOS), "grupo": "MDL - Gestores",
                     "itens": itens, "texto": texto}
    SAIDA.write_text(json.dumps(op, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"  alertas: prévia das {alvo}h com {itens} item(ns).")

    slot = proximo_slot(agora)
    url = os.environ.get("N8N_WEBHOOK_URL", "").strip()
    tok = os.environ.get("N8N_WEBHOOK_TOKEN", "").strip()
    if slot is None or not (url and tok):
        return
    texto, itens = montar(op, agora, slot)
    url_alertas = url.rsplit("/", 1)[0] + "/torre-alertas"
    corpo = json.dumps({"tipo": "resumo", "slot": f"{agora.date().isoformat()}|{slot:02d}",
                        "gerado_em": agora.isoformat(timespec="seconds"),
                        "itens": itens, "texto": texto}).encode()
    req = urllib.request.Request(url_alertas, data=corpo, method="POST",
                                 headers={"X-Torre-Token": tok, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            print(f"  alertas: resumo das {slot}h enviado ao n8n (HTTP {r.status}).")
    except Exception as e:  # noqa: BLE001
        print(f"  aviso: não consegui gravar o resumo no n8n ({e.__class__.__name__}).")


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print(f"  aviso: alertas não gerados ({e.__class__.__name__}: {e}).")
