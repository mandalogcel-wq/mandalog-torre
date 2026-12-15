#!/usr/bin/env python3
"""
Torre operacional da Mandalog: conformidade de cada veículo em rota.

Uso interno. Gera `data/operacional.json`, que o cifrar.py transforma em
`data/operacional.enc` com a mesma senha do painel Mandalog (SENHA_MANDALOG) e
que `operacional.html` decifra no navegador.

Roda depois de build_data.py, mesclar_greenmile.py e mesclar_krona.py: usa o
`operacao.json` (café, já com o desfecho do GreenMile) e o `viagens.json`
(Arcor e Supley) que eles deixam prontos, e relê os CSVs crus só para as
colunas que o painel da 3C não precisa (ocorrência, protocolo).

Uma linha do painel é **um veículo num dia** (placa + data de saída). Para cada
um, seis checagens, cada uma com estado `ok`, `alerta`, `falha` ou `sem_dado`:

  1. documentos   CT-e emitido (coluna EMITIDO) e manifesto lançado em todas
                  as NFs; com ESL_TOKEN, confere o manifesto no ESL.
  2. gr           liberação vigente na data da viagem em ao menos uma GR:
                  Pamcary, GUEP ou Krona (abas GERENCIAMENTO DE RISCO e
                  PANCARI - GUEP) ou o protocolo do motorista no ESL.
  3. sm           café pela apólice Mandalog: carga acima de R$ 100 mil exige
                  SM na Krona. Veículo liberado e monitorado pela GR da 3C
                  (GUEP + Trafegus) não exige SM da Mandalog. O valor vem do
                  ESL (valor das NFs do manifesto). A prova de SM postada no
                  grupo depende da integração com o Conecto — até lá, a
                  checagem diz quem precisa de SM, mas não confirma.
  4. rota         rota adiantada no grupo do motorista antes do carregamento.
                  Vem da tabela torre_conecto do n8n, alimentada de hora em
                  hora (6h–20h) por uma rotina na nuvem do Claude que lê os
                  grupos do Conecto. A mesma tabela traz as SMs (SME) que o bot
                  da Krona posta no grupo INTEGRACAO - MANDALOG.
  5. sac          monitoramento do SAC: toda NF com desfecho lançado. No dia,
                  NF sem apontamento é alerta; de dia anterior, é falha.
  6. ocorrencia   toda NF não entregue tem ocorrência com número e motivo.

Regra da casa (mesma do painel da 3C): "sem apontamento" nunca é somado a
"pendente". Aqui ele pesa na checagem do SAC, não na de entrega.
"""
from __future__ import annotations

import csv
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
DADOS = RAIZ / "data"
RAW = DADOS / "raw"
GR_DIR = RAW / "gr"
SAIDA = DADOS / "operacional.json"

BRT = timezone(timedelta(hours=-3))
JANELA_DIAS = 3              # dias anteriores que ainda aparecem (abertos)
# SM da Krona (regra do Marcus, 02/12/2026): café acima de R$ 100 mil; demais
# operações acima de R$ 700 mil. Cobertura máxima da apólice: R$ 1,2 milhão.
LIMITE_SM = 100_000.0
LIMITE_SM_OUTRAS = 700_000.0
COBERTURA_MAX = 1_200_000.0

# Operação -> arquivo cru, para reler as colunas de ocorrência.
ARQUIVO_DA_OPERACAO = {
    "Café · SJC": "cafe-sjc",
    "Café · Guarulhos": "cafe-gru",
    "Café · Itapeva": "cafe-itapeva",
    "Café · CD Sumaré": "cafe-sumare",
    "Café · Meso Marília": "cafe-sumare",
    "Café · Meso Bauru": "cafe-sumare",
}

# Colunas de ocorrência por layout (índice, como no build_data.py: as abas de
# café têm cabeçalho duplicado e não podem ser lidas por nome).
#   numero: onde a operação lança o número da ocorrência
#   motivo: texto complementar ao STATUS SAC
OCORRENCIA_COL = {
    # SJC, Guarulhos e Itapeva: a ocorrência é lançada em RETORNO/DIVERGÊNCIA
    # (coluna Z, índice 25), no formato "NFD 75548 - 05206094" — confirmado
    # pelo Marcus em 02/12/2026. PROTOCOLO (24) fica só como reserva.
    "padrao": {"numero": 25, "numero_reserva": 24, "status_nota": 22},
    # Sumaré: OCORRÊNCIA (18); reserva SENHA REENTREGA (22). COMPLEMENTO (9)
    # costuma trazer o texto ("reentrega 04526982").
    "cafe-sumare": {"numero": 18, "numero_reserva": 22, "motivo": 9},
}

DATA_RE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{2,4})")


# ---------------------------------------------------------------- utilidades
def sem_acento(v: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", v or "")
                   if unicodedata.category(c) != "Mn").upper().strip()


def norm_placa(v: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (v or "").upper())


def norm_nome(v: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z ]", " ", sem_acento(v))).strip()


def datas_em(v: str) -> list[date]:
    out = []
    for d, m, a in DATA_RE.findall(v or ""):
        a = int(a) + (2000 if len(a) == 2 else 0)
        try:
            out.append(date(a, int(m), int(d)))
        except ValueError:
            pass
    return out


def br(d: date | str | None) -> str:
    if not d:
        return ""
    if isinstance(d, str):
        d = date.fromisoformat(d)
    return d.strftime("%d/%m/%Y")


def chk(estado: str, texto: str, detalhe: list | None = None, **extra) -> dict:
    out = {"estado": estado, "texto": texto}
    if detalhe:
        out["detalhe"] = detalhe
    out.update(extra)
    return out


def ler_csv(caminho: Path) -> list[list[str]]:
    if not caminho.exists():
        return []
    with caminho.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.reader(fh))


def cel(linha: list[str], i: int) -> str:
    return linha[i].strip() if 0 <= i < len(linha) else ""


# ------------------------------------------------------------- GR (planilha)
GR3C_PLACAS: set[str] = set()
# Validade do checklist do veículo (Krona) por placa: aba CHECK LIST KRONA
# (coluna VALIDADE) e, como reserva, a coluna CHECK LIST KRONA da aba
# GERENCIAMENTO DE RISCO. Não é liberação de GR — é vistoria do veículo.
CHECKLIST: dict[str, dict] = {}
GR3C_NOMES: set[str] = set()


def carregar_gr() -> tuple[dict, dict]:
    """Liberações de GR por placa e por nome de motorista.

    Cada liberação: {"gr", "codigo", "validade" (ISO), "status", "fonte"}.
    """
    por_placa: dict[str, list] = defaultdict(list)
    por_nome: dict[str, list] = defaultdict(list)

    def add(placas, nome, lib):
        if not lib["validade"] and not lib["codigo"] and not lib["status"]:
            return
        for p in placas:
            if p:
                por_placa[p].append(lib)
        if nome:
            por_nome[nome].append(lib)

    # GERENCIAMENTO DE RISCO: 2 linhas de cabeçalho; uma linha por motorista.
    for l in ler_csv(GR_DIR / "gerenciamento.csv")[2:]:
        nome = norm_nome(cel(l, 1))
        placas = [norm_placa(cel(l, 6)), norm_placa(cel(l, 7))]
        guep = cel(l, 16)
        dg = datas_em(guep)
        # Coluna "GUEP GR 3C" preenchida: o motorista roda na GR da 3 Corações
        # (liberação GUEP, monitoramento Trafegus, apólice deles).
        if guep and sem_acento(guep) not in ("-", "NAO", "N/A"):
            GR3C_PLACAS.update(p for p in placas if p)
            if nome:
                GR3C_NOMES.add(nome)
        add(placas, nome, {"gr": "GUEP (3C)", "codigo": "" if dg else guep,
                           "validade": max(dg).isoformat() if dg else "",
                           "status": cel(l, 18), "fonte": "planilha · GR"})
        dp = datas_em(cel(l, 19))
        add(placas, nome, {"gr": "Pamcary", "codigo": "",
                           "validade": max(dp).isoformat() if dp else "",
                           "status": cel(l, 20), "fonte": "planilha · GR"})
        dc = datas_em(cel(l, 23))
        for p in placas:
            if p and dc and p not in CHECKLIST:
                CHECKLIST[p] = {"validade": max(dc).isoformat(), "status": "", "tecnologia": cel(l, 14)}
        dk = datas_em(cel(l, 22))
        add(placas, nome, {"gr": "Krona", "codigo": cel(l, 25) or cel(l, 21),
                           "validade": max(dk).isoformat() if dk else "",
                           "status": cel(l, 21), "fonte": "planilha · GR"})

    # PANCARI - GUEP: uma linha por consulta.
    for l in ler_csv(GR_DIR / "pamcary-guep.csv")[1:]:
        nome = norm_nome(cel(l, 2))
        placas = [norm_placa(cel(l, 3))]
        dp = datas_em(cel(l, 6))
        if cel(l, 5) or dp:
            add(placas, nome, {"gr": "Pamcary", "codigo": cel(l, 5),
                               "validade": max(dp).isoformat() if dp else "",
                               "status": "", "fonte": "planilha · Pamcary/GUEP"})
        dg = datas_em(cel(l, 11))
        if cel(l, 10) or cel(l, 12) or dg:
            add(placas, nome, {"gr": "GUEP", "codigo": cel(l, 12) or cel(l, 10),
                               "validade": max(dg).isoformat() if dg else "",
                               "status": "", "fonte": "planilha · Pamcary/GUEP"})
    # CHECK LIST KRONA: colunas GR 3C (8) e GR KRONA (9) dizem em qual GR o
    # veículo roda; TECNOLOGIA (5) é o rastreador.
    for l in ler_csv(GR_DIR / "checklist-krona.csv")[1:]:
        placas = [norm_placa(p) for p in re.split(r"[\s/]+", cel(l, 2)) if p]
        nome = norm_nome(cel(l, 0))
        if cel(l, 8) and sem_acento(cel(l, 8)) not in ("-", "NAO"):
            GR3C_PLACAS.update(placas)
            if nome:
                GR3C_NOMES.add(nome)
        # VALIDADE (6) desta aba é do CHECKLIST, não da liberação Krona
        # (corrigido em 02/12/2026: antes entrava como liberação).
        dk = datas_em(cel(l, 6))
        for p in placas:
            if p and (dk or cel(l, 7)):
                atual = CHECKLIST.get(p, {}).get("validade", "")
                nova = max(dk).isoformat() if dk else ""
                if nova >= atual:
                    CHECKLIST[p] = {"validade": nova, "status": cel(l, 7),
                                    "tecnologia": cel(l, 5)}

    # Extrato Telerisco da Pamcary (aba com "TELERISCO" no nome). Lido por nome
    # de coluna: é colado inteiro a cada extrato novo. Sem placa: casa pelo nome.
    #
    # "VIGENTE" não basta. No extrato de 02/12/2026, 105 de 239 motoristas
    # vigentes tinham "PERFIL SEM COBERTURA PARA APOLICE CONTRATADA" e 104
    # estavam "Restrito no Embarcador" — liberados para a Pamcary, não para
    # carregar pela nossa apólice. O limite do perfil também conta: carga acima
    # dele não está coberta.
    tele = ler_csv(GR_DIR / "telerisco.csv")
    # O extrato é um .TXT com campos separados por "|". Colado direto no
    # Sheets, cai inteiro na coluna A; separado em colunas, vem pronto. Aceita
    # os dois, e acha o cabeçalho pela linha que tem NOME e PERFIL.
    tele = [([c for c in l[0].split("|")] if len(l) == 1 or
             (l and "|" in l[0] and not any(x.strip() for x in l[1:]))
             else l) for l in tele]
    inicio_cab = next((i for i, l in enumerate(tele)
                       if {"NOME", "PERFIL"} <= {sem_acento(c) for c in l}), None)
    tele = tele[inicio_cab:] if inicio_cab is not None else []
    n_tele = 0
    if tele:
        cab = [sem_acento(c) for c in tele[0]]
        ix = {k: cab.index(k) for k in ("NOME", "PERFIL", "DATA VIGENCIA",
              "PROTOCOLO", "STATUS", "OBSERVACAO") if k in cab}
        for l in tele[1:]:
            g = lambda k: cel(l, ix[k]) if k in ix else ""
            nome = norm_nome(g("NOME"))
            if not nome:
                continue
            perfil = sem_acento(g("PERFIL"))
            if "SEM COBERTURA" in perfil:
                limite = 0.0
            elif "PLENO" in perfil:
                limite = float("inf")
            else:
                m = re.search(r"ATE R\$ ?([\d.]+)", perfil)
                limite = float(m.group(1).replace(".", "")) if m else 0.0
            bloqueio = []
            if limite == 0:
                bloqueio.append("perfil sem cobertura para a apólice")
            if "RESTRITO" in sem_acento(g("OBSERVACAO")):
                bloqueio.append("restrito no embarcador")
            dv = datas_em(g("DATA VIGENCIA"))
            n_tele += 1
            add([], nome, {"gr": "Pamcary", "codigo": g("PROTOCOLO"),
                           "validade": max(dv).isoformat() if dv else "",
                           "status": g("STATUS").title(), "fonte": "extrato Telerisco",
                           "limite": limite, "bloqueio": bloqueio})
    print(f"  Telerisco (Pamcary): {n_tele} motoristas no extrato."
          if n_tele else "  aviso: extrato Telerisco vazio ou sem cabeçalho NOME/PERFIL.")
    return por_placa, por_nome


def buscar_nome(por_nome: dict, motorista: str) -> list:
    """Nome exato; senão primeiro + último nome (o extrato abrevia: 'NT')."""
    n = norm_nome(motorista)
    if not n:
        return []
    if n in por_nome:
        return list(por_nome[n])
    partes = n.split()
    achados = []
    for k, libs in por_nome.items():
        kp = k.split()
        if len(partes) > 1 and kp and kp[0] == partes[0] and \
                (kp[-1] == partes[-1] or (len(kp) > 1 and kp[-2] == partes[-1])):
            achados.extend(libs)
    return achados


# ----------------------------------------------------------------------- ESL
def esl_paginado(relatorio: str, search: dict, rotulo: str) -> list | None:
    """Todas as linhas de um relatório do Data Export do ESL.

    A API devolve no máximo 100 linhas por página, por maior que seja o `per`
    pedido (descoberto em 02/12/2026: o robô lia só a página 1 e achava que o
    relatório 378 vinha "incompleto"). Por isso pagina até vir página vazia ou
    menor que 100. Pausa entre páginas e repete após 429: o limite do ESL é
    apertado.
    """
    tok = os.environ.get("ESL_TOKEN", "").strip()
    if not tok:
        return None
    todas, pagina = [], 1
    while pagina <= 80:
        corpo = json.dumps({"search": search, "page": str(pagina), "per": "100"}).encode()
        linhas = None
        for tentativa in range(5):
            req = urllib.request.Request(
                f"https://mandalog.eslcloud.com.br/api/analytics/reports/{relatorio}/data",
                data=corpo, method="GET",
                headers={"Authorization": f"Bearer {tok}",
                         "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    linhas = json.loads(r.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as e:
                if e.code == 429 and tentativa < 4:
                    time.sleep(6 * (tentativa + 1))
                    continue
                print(f"  aviso: ESL ({rotulo}) respondeu HTTP {e.code} na página "
                      f"{pagina} — seguindo sem.")
                return None
            except Exception as e:  # noqa: BLE001
                print(f"  aviso: ESL ({rotulo}) indisponível ({e.__class__.__name__}).")
                return None
        if isinstance(linhas, dict):
            linhas = linhas.get("data") or []
        if not linhas:
            break
        todas.extend(linhas)
        if len(linhas) < 100:
            break
        pagina += 1
        time.sleep(2)
    return todas


def carregar_esl(hoje: date) -> dict | None:
    """Relatório 378 (manifestos) do ESL, indexado pelo número do manifesto.

    Sem ESL_TOKEN ou com o ESL fora, devolve None e o painel mostra a checagem
    como `sem_dado` — nunca derruba a atualização.
    """
    tok = os.environ.get("ESL_TOKEN", "").strip()
    if not tok:
        print("  aviso: ESL_TOKEN não definido — documentos e valor da carga "
              "saem só da planilha.")
        return None
    inicio = hoje - timedelta(days=JANELA_DIAS + 2)
    linhas = esl_paginado("378", {"manifests": {
        "service_date": f"{inicio.isoformat()} - {hoje.isoformat()}"}}, "manifestos")
    if linhas is None:
        return None

    def num(v):
        try:
            return float(str(v).replace(",", "."))
        except (TypeError, ValueError):
            return 0.0

    mft: dict[str, dict] = {}
    for r in linhas:
        n = str(r.get("sequence_code") or "").strip()
        if not n:
            continue
        m = mft.setdefault(n, {
            "data": str(r.get("service_date") or "")[:10],
            "placa": norm_placa(r.get("mft_vie_license_plate") or ""),
            "motorista": r.get("mft_mdr_iil_name") or "",
            "protocolo_gr": r.get("mft_mdr_risk_manager_authorization_number") or "",
            "validade_gr": str(r.get("mft_mdr_risk_manager_expiration_date") or "")[:10],
            "valor_nf": 0.0,
        })
        # O relatório traz uma linha por destinatário, e `invoices_value` é o
        # TOTAL do manifesto repetido em todas elas (conferido em 02/12/2026:
        # manifesto de R$ 23 mil com 17 linhas). Somar as linhas multiplicava o
        # valor e disparava exigência de SM falsa. Vale o valor, uma vez.
        m["valor_nf"] = max(m["valor_nf"], num(r.get("invoices_value")))
    print(f"  ESL: {len(mft)} manifestos ({inicio} a {hoje}).")
    return mft


def carregar_fretes_esl(hoje: date) -> dict | None:
    """Relatório 6060 (tbd_frete): um frete por linha, com as NFs, o CT-e, o
    manifesto e a placa do manifesto, e o valor das NFs. É a fonte de verdade
    de documento: a coluna EMITIDO/MANIFESTO da planilha atrasa (02/12/2026:
    NF 579791 com CT-e 291839 no ESL e planilha vazia).

    Devolve {"por_nf": {nf: [fretes]}, "por_mft": {mft: [fretes]}} ou None.
    """
    tok = os.environ.get("ESL_TOKEN", "").strip()
    if not tok:
        return None
    inicio = hoje - timedelta(days=JANELA_DIAS + 3)
    fretes = esl_paginado("6060", {"freights": {
        "service_at": f"{inicio.isoformat()} - {hoje.isoformat()}"}}, "fretes")
    if fretes is None:
        return None
    por_nf, por_mft = defaultdict(list), defaultdict(list)
    for r in fretes:
        def num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0
        f = {"id": r.get("id"), "dia": str(r.get("service_at_day") or "")[:10],
             "nfs": [str(x).strip().lstrip("0") for x in (r.get("invoices_mapping") or [])],
             "cte": str(r.get("fit_fhe_cte_number") or ""),
             "cte_em": str(r.get("fit_fhe_cte_issued_at") or "")[:16],
             "mft": str(r.get("fit_fte_l_y_mft_sequence_code") or ""),
             "placa_mft": norm_placa(r.get("fit_fte_l_y_mft_vie_license_plate") or ""),
             "valor": num(r.get("invoices_value")), "tipo": str(r.get("type") or ""),
             # Destinatário Mandalog = CT-e de transferência para a nossa filial
             # (regra do Marcus, 02/12/2026). Não é o frete de distribuição.
             "transferencia": "MANDALOG" in sem_acento(r.get("fit_rpt_name") or "")}
        for nf in f["nfs"]:
            por_nf[nf].append(f)
        if f["mft"]:
            por_mft[f["mft"]].append(f)
    tipos = defaultdict(int)
    for r in fretes:
        tipos[str(r.get("type") or "?")] += 1
    print(f"  ESL fretes (6060): {len(fretes)} fretes, {len(por_nf)} NFs ({inicio} a {hoje})"
          f" · tipos: {dict(tipos)}.")
    return {"por_nf": por_nf, "por_mft": por_mft}


def frete_da_viagem(fretes: dict | None, nf: str, dia: date) -> dict | None:
    """Frete da NF para esta saída: o mais recente com data até o dia da saída
    (reentrega gera frete novo e exige CT-e novo — regra de 02/12/2026)."""
    if not fretes:
        return None
    cands = [f for f in fretes["por_nf"].get(str(nf).strip().lstrip("0"), [])
             if f["dia"] and f["dia"] <= dia.isoformat()]
    if not cands:
        return None
    # A mesma NF aparece também no frete de TRANSFERÊNCIA (CD Sumaré → cross de
    # Bauru/Marília), que leva as NFs de vários veículos num frete só. Para a
    # entrega, vale o frete mais específico: o da data mais recente e, nela, o
    # com menos NFs. Sem isso, quatro Fiorinos herdaram R$ 501 mil cada
    # (02/12/2026) e acusaram falta de SM.
    # Frete de transferência (destinatário Mandalog) nunca vale para a entrega.
    cands = [f for f in cands if not f["transferencia"]]
    if not cands:
        return None
    ultimo = max(f["dia"] for f in cands)
    do_dia = [f for f in cands if f["dia"] == ultimo]
    return min(do_dia, key=lambda f: (len(f["nfs"]) or 9999, -(f["id"] or 0)))


def valor_carga(fretes_viagem: list[dict], nfs_veiculo: set | None = None) -> float:
    """Soma do valor das NFs do veículo. Frete que tem NFs de outros veículos
    entra proporcional às NFs deste (o ESL só dá o valor total do frete)."""
    vistos, total = set(), 0.0
    for f in fretes_viagem:
        if not f or f["id"] in vistos:
            continue
        vistos.add(f["id"])
        if nfs_veiculo and f["nfs"]:
            nossas = sum(1 for x in f["nfs"] if x in nfs_veiculo)
            total += f["valor"] * nossas / len(f["nfs"])
        else:
            total += f["valor"]
    return total


# --------------------------------------------------------------------- Krona
def carregar_krona() -> dict | None:
    """Última posição por placa (LastPositionAllVehicles). Reaproveita o
    cliente SOAP do mesclar_krona.py. Sem credencial ou com a Krona fora,
    devolve None — a torre segue sem posição."""
    emp, sen = os.environ.get("KRONA_EMPRESA", ""), os.environ.get("KRONA_SENHA", "")
    if not (emp and sen):
        print("  aviso: KRONA_EMPRESA/KRONA_SENHA ausentes — sem posição Krona.")
        return None
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import mesclar_krona as mk
        pos = mk.posicoes_krona(emp, sen)
    except Exception as e:  # noqa: BLE001
        print(f"  aviso: Krona indisponível ({e.__class__.__name__}).")
        return None
    if pos is None:
        return None
    agora = datetime.now(BRT)
    out = {}
    for p in pos:
        try:
            quando = datetime.fromisoformat(p["data_posicao"])
            if quando.tzinfo is None:
                quando = quando.replace(tzinfo=BRT)
            idade = round((agora - quando).total_seconds() / 3600, 1)
        except (ValueError, TypeError):
            idade = None
        out[p["placa"]] = {"quando": p["data_posicao"], "idade_h": idade,
                           "endereco": p["endereco"], "lat": p["lat"], "lon": p["lon"],
                           "kmh": p["velocidade_kmh"], "ignicao": p["ignicao"]}
    print(f"  Krona: {len(out)} placas com posição.")
    return out


# ------------------------------------------------------------------ Conecto
API_TORRE: dict = {}    # payload da API da torre (n8n), lido uma vez
FRESCOR_CONECTO_H = 3   # a rotina roda de hora em hora; 3 h sem gravar = parada


def carregar_conecto() -> dict | None:
    """SM e rota por placa, da tabela torre_conecto (via API da torre no n8n).

    Devolve {"sm": {placa: [linhas]}, "rota": {placa: [linhas]}, "fresco": bool}
    ou None se a API não respondeu.
    """
    # Fonte principal desde 07/12/2026: a API do Conecto, lida pelo próprio
    # robô (ler_conecto.py → data/conecto.json). A tabela torre_conecto do
    # n8n, alimentada pela antiga rotina na nuvem, fica como reserva.
    linhas = []
    local = DADOS / "conecto.json"
    if local.exists():
        try:
            linhas = json.loads(local.read_text(encoding="utf-8")).get("linhas") or []
        except ValueError:
            linhas = []
    url = os.environ.get("N8N_WEBHOOK_URL", "").strip()
    tok = os.environ.get("N8N_WEBHOOK_TOKEN", "").strip()
    payload = {}
    if url and tok:
        try:
            req = urllib.request.Request(url, headers={"X-Torre-Token": tok})
            with urllib.request.urlopen(req, timeout=60) as r:
                payload = json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"  aviso: API da torre (n8n) indisponível ({e.__class__.__name__}).")
    API_TORRE["payload"] = payload
    if not linhas:
        linhas = payload.get("conecto") or []
    if not linhas and not local.exists() and "conecto" not in payload:
        print("  aviso: sem dado do Conecto (nem API nem n8n).")
        return None
    out = {"sm": defaultdict(list), "rota": defaultdict(list),
           "grupo": defaultdict(list), "fresco": False}
    ultimo = ""
    for l in linhas:
        placa = norm_placa(l.get("placa") or "")
        tipo = (l.get("tipo") or "").lower()
        if placa and tipo in ("sm", "rota", "grupo"):
            out[tipo][placa].append(l)
        ultimo = max(ultimo, str(l.get("atualizado_em") or ""))
    if ultimo:
        try:
            q = datetime.fromisoformat(ultimo)
            if q.tzinfo is None:
                q = q.replace(tzinfo=BRT)
            out["fresco"] = (datetime.now(BRT) - q) <= timedelta(hours=FRESCOR_CONECTO_H)
        except ValueError:
            pass
    out["ultimo"] = ultimo
    print(f"  Conecto: {sum(len(v) for v in out['sm'].values())} SM e "
          f"{sum(len(v) for v in out['rota'].values())} rota(s) · última gravação "
          f"{ultimo[:16] or '—'}{'' if out['fresco'] else ' (PARADA)'}.")
    return out


def do_dia(linhas: list, dia: date, antes: int = 1) -> list:
    """Linhas com data entre D-antes e D (SM aberta na véspera vale)."""
    ini = (dia - timedelta(days=antes)).isoformat()
    return [l for l in linhas if ini <= str(l.get("data") or "")[:10] <= dia.isoformat()]


def check_rota(placa: str, dia: date, conecto: dict | None) -> dict:
    if conecto is None:
        return chk("sem_dado", "aguardando integração com o Conecto")
    # A rotina lê mensagens desde ontem: dia anterior a isso não tem como ter
    # rota gravada, e acusar falha ali seria falso.
    if dia < datetime.now(BRT).date() - timedelta(days=1):
        return chk("sem_dado", "fora da janela de leitura dos grupos (desde ontem)")
    achados = sorted(do_dia(conecto["rota"].get(norm_placa(placa), []), dia),
                     key=lambda l: str(l.get("mensagem_em")))
    if achados:
        l = achados[0]
        quando = str(l.get("mensagem_em") or "")[:16].replace("T", " ")
        return chk("ok", f"rota enviada {quando[5:]}",
                   [f"{x.get('grupo')}: {str(x.get('mensagem_em'))[:16].replace('T', ' ')}"
                    f" · {x.get('autor') or ''} · {x.get('trecho') or ''}" for x in achados[:4]])
    if not conecto["fresco"]:
        return chk("sem_dado", "leitura dos grupos parada",
                   [f"Última gravação da rotina: {conecto.get('ultimo') or '—'}"])
    grupos = conecto["grupo"].get(norm_placa(placa), [])
    if not grupos:
        # Só vale depois que a rotina passou a cadastrar grupos; antes disso
        # toda placa pareceria sem grupo.
        if not any(conecto["grupo"].values()):
            return chk("sem_dado", "cadastro de grupos ainda não lido")
        return chk("alerta", "grupo do motorista não encontrado",
                   ["Nenhum grupo no Conecto com esta placa no nome (ativo nos "
                    "últimos 7 dias). Confira o nome do grupo."])
    nomes = sorted({g.get("grupo") for g in grupos if g.get("grupo")})
    return chk("falha", "sem rota no grupo do motorista",
               ["Nenhuma mensagem de rota em: " + "; ".join(nomes)])


def sm_programado(c: dict, sit: str) -> dict:
    """Veículo que ainda não saiu: SM faltando é alerta (dá tempo de abrir)."""
    if sit == "programado" and c["estado"] == "falha" and "cobertura" not in c["texto"]:
        return dict(c, estado="alerta", texto=c["texto"].replace("sem SM no grupo",
                    "abrir SM antes da saída"))
    return c


def rota_programado(c: dict, sit: str) -> dict:
    """Veículo que ainda não saiu: falta de rota é alerta (dá tempo), não falha."""
    if sit == "programado" and c["estado"] == "falha":
        return chk("alerta", "rota ainda não enviada · veículo não saiu", c.get("detalhe"))
    return c


def sm_planilha(nfs: list[dict]) -> list[dict]:
    """SM registrada na própria planilha (coluna NUMERO DA SM, Guarulhos)."""
    nums = sorted({n.get("sm_num") for n in nfs if n.get("sm_num")})
    return [{"sme": x, "grupo": "planilha (NUMERO DA SM)"} for x in nums]


def sm_no_grupo(placa: str, dia: date, conecto: dict | None) -> list:
    if not conecto:
        return []
    return do_dia(conecto["sm"].get(norm_placa(placa), []), dia)


# Liberação de GR consultada direto na Krona (findDriverCar): placa ->
# {"motorista": {...} | None, "veiculo": {...} | None}. Mais confiável que as
# abas da planilha, que ficam desatualizadas (14/12/2026: checklist "vencido"
# em março na planilha, veículo sem restrição e válido até 2027 na Krona).
KRONA_GR: dict[str, dict] = {}


def _iso(v: str) -> str:
    return (v or "")[:10] if re.match(r"\d{4}-\d{2}-\d{2}", v or "") else ""


def consultar_krona_gr(pares: list[tuple[str, str]]) -> None:
    """Para cada placa (com o motorista do dia, se houver), consulta a
    liberação do motorista e do veículo na Krona. O CPF vem do cadastro de
    motoristas da própria Krona (Drivers), casado pelo nome."""
    import xml.etree.ElementTree as ET
    emp, sen = os.environ.get("KRONA_EMPRESA", ""), os.environ.get("KRONA_SENHA", "")
    if not (emp and sen) or not pares:
        return
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import mesclar_krona as mk
    except Exception:  # noqa: BLE001
        return
    cpf_por_nome: dict[str, str] = {}
    txt = mk.soap("Drivers", f"<Empresa>{emp}</Empresa><Senha>{sen}</Senha>", timeout=90)
    if txt:
        try:
            for d in ET.fromstring(txt).iter("Driver"):
                nome = norm_nome(re.sub(r"^\d+\s*", "", d.findtext("Motorista") or ""))
                cpf = (d.findtext("CPF") or "").strip()
                if nome and re.fullmatch(r"\d{3}\.\d{3}\.\d{3}-\d{2}", cpf):
                    cpf_por_nome[nome] = cpf
        except ET.ParseError:
            pass

    def cpf_de(motorista: str) -> str:
        n = norm_nome(motorista)
        if not n:
            return ""
        if n in cpf_por_nome:
            return cpf_por_nome[n]
        partes = n.split()
        for k, c in cpf_por_nome.items():
            kp = k.split()
            if len(partes) > 1 and kp and kp[0] == partes[0] and kp[-1] == partes[-1]:
                return c
        return ""

    feitos = com_mot = 0
    vistos: dict[str, str] = {}
    for placa, mot in pares:
        placa = norm_placa(placa)
        if not re.fullmatch(r"[A-Z]{3}\d[A-Z0-9]\d{2}", placa):
            continue
        cpf = cpf_de(mot)
        if placa in vistos and (vistos[placa] or not cpf):
            continue
        vistos[placa] = cpf
        r = mk.soap("findDriverCar", f"<Empresa>{emp}</Empresa><Senha>{sen}</Senha>"
                    f"<Motorista>{cpf}</Motorista><Placa>{placa}</Placa>", timeout=30)
        feitos += 1
        if not r:
            continue
        r = re.sub(r"^\s*<\?xml[^>]*>", "", r).strip()
        try:
            b = ET.fromstring(r if r.startswith("<Board") else f"<x>{r}</x>")
        except ET.ParseError:
            continue
        rd, rc = b.find(".//RetDriver"), b.find(".//RetCar")
        res = {"motorista": None, "veiculo": None}
        if rd is not None and (rd.findtext("MotoristaID") or "0") not in ("", "0"):
            res["motorista"] = {"nome": rd.findtext("Motorista") or "",
                                "liberacao": rd.findtext("Liberacao") or "",
                                "validade": _iso(rd.findtext("DataVencimento") or rd.findtext("Datavencimento") or "")}
            com_mot += 1
        if rc is not None and (rc.findtext("VeiculoID") or "0") not in ("", "0"):
            res["veiculo"] = {"status": (rc.findtext("Status") or "").strip(),
                              "liberacao": rc.findtext("Liberacao") or "",
                              "validade": _iso(rc.findtext("Vencimento") or "")}
        KRONA_GR[placa] = res
    print(f"  Krona GR: {feitos} consultas · {com_mot} motoristas liberados · "
          f"{sum(1 for v in KRONA_GR.values() if v['veiculo'])} veículos com cadastro "
          f"({len(cpf_por_nome)} motoristas no cadastro).")


def veiculo_restrito(placa: str) -> str:
    v = (KRONA_GR.get(norm_placa(placa)) or {}).get("veiculo")
    st = sem_acento((v or {}).get("status", ""))
    return v["status"] if v and st and "NAO POSSUI" not in st else ""


def libs_krona(placa: str) -> list[dict]:
    k = KRONA_GR.get(norm_placa(placa)) or {}
    m = k.get("motorista")
    if not m:
        return []
    return [{"gr": "Krona", "codigo": m["liberacao"], "validade": m["validade"],
             "status": "liberado na Krona (consulta direta)", "fonte": "Krona API"}]


def posicoes_gm() -> dict:
    """Última posição do GreenMile por placa (tabela torre_gm_posicoes)."""
    out = {}
    agora = datetime.now(BRT)
    for p in (API_TORRE.get("payload") or {}).get("posicoes", []) or []:
        placa = norm_placa(p.get("placa") or "")
        try:
            lat, lon = float(p.get("lat")), float(p.get("lon"))
        except (TypeError, ValueError):
            continue
        quando = str(p.get("data_posicao") or "")
        try:
            q = datetime.fromisoformat(quando.replace("Z", "+00:00"))
            if q.tzinfo is None:
                q = q.replace(tzinfo=BRT)
            idade = round((agora - q).total_seconds() / 3600, 1)
        except ValueError:
            idade = None
        atual = out.get(placa)
        if atual and (atual["idade_h"] or 1e9) <= (idade or 1e9):
            continue
        out[placa] = {"quando": quando, "idade_h": idade, "endereco": "",
                      "lat": lat, "lon": lon, "kmh": p.get("velocidade_kmh") or 0,
                      "ignicao": None, "fonte": "GreenMile"}
    return out


def melhor_posicao(placa: str, krona: dict | None, gm: dict) -> dict | None:
    """A mais recente entre Krona (rastreador) e GreenMile (app do motorista)."""
    c = []
    k = posicao(placa, krona)
    if k:
        c.append(dict(k, fonte="Krona"))
    g = gm.get(norm_placa(placa))
    if g:
        c.append(g)
    c = [x for x in c if x.get("lat") is not None and x.get("lon") is not None]
    if not c:
        return None
    return min(c, key=lambda x: x["idade_h"] if x["idade_h"] is not None else 1e9)


def posicao(placa: str, krona: dict | None) -> dict | None:
    if not krona:
        return None
    return krona.get(norm_placa(placa))


# ----------------------------------------------------------------- checagens
def check_documentos(nfs: list[dict], esl: dict | None, saiu: bool = True,
                     fretes: dict | None = None, dia: date | None = None) -> dict:
    """CT-e e manifesto por NF. Com o ESL (6060) conectado, ele decide: o frete
    desta saída precisa ter CT-e e estar num manifesto. Sem ESL, vale a planilha."""
    det = []
    if fretes is not None and dia is not None:
        sem_cte, sem_mft, sem_frete, mfts, ctes = [], [], [], set(), set()
        for n in nfs:
            f = frete_da_viagem(fretes, n["nf"], dia)
            if not f:
                sem_frete.append(n["nf"])
                continue
            if f["cte"]:
                ctes.add(f["cte"])
            else:
                sem_cte.append(n["nf"])
            if f["mft"]:
                mfts.add(f["mft"])
            elif not n.get("manifesto"):
                sem_mft.append(n["nf"])
            else:
                mfts.add(n["manifesto"])
        manifestos = sorted(mfts)
        if sem_frete:
            det.append(f"{len(sem_frete)} NF sem frete de distribuição no ESL "
                       f"(só transferência ou nenhum): {', '.join(sem_frete[:8])}")
        if sem_cte:
            det.append(f"{len(sem_cte)} NF com frete sem CT-e no ESL: {', '.join(sem_cte[:8])}")
        if sem_mft:
            det.append(f"{len(sem_mft)} NF sem manifesto: {', '.join(sem_mft[:8])}")
        if ctes:
            det.append("CT-e: " + ", ".join(sorted(ctes)[:10]))
        faltam = set(sem_frete) | set(sem_cte) | set(sem_mft)
        if faltam:
            txt = f"{len(faltam)} de {len(nfs)} NF sem documento"
            if not saiu:
                return chk("alerta", txt + " · emitir antes da saída", det, manifestos=manifestos)
            return chk("falha", txt, det, manifestos=manifestos)
        return chk("ok", f"CT-e e manifesto {', '.join(manifestos)} (ESL)", det,
                   manifestos=manifestos)

    sem_cte = [n["nf"] for n in nfs if not n.get("emitido")]
    sem_mft = [n["nf"] for n in nfs if not n.get("manifesto")]
    manifestos = sorted({n["manifesto"] for n in nfs if n.get("manifesto")})
    if sem_cte:
        det.append(f"{len(sem_cte)} NF sem CT-e emitido: {', '.join(sem_cte[:8])}")
    if sem_mft:
        det.append(f"{len(sem_mft)} NF sem manifesto: {', '.join(sem_mft[:8])}")
    fora_esl = []
    if esl is not None:
        fora_esl = [m for m in manifestos if m not in esl]
        if fora_esl:
            # O relatório 378 não cobre todos os manifestos (02/12/2026: só
            # trazia 30/11 e 01/12, e faltavam números do meio da faixa). Por
            # isso ausência no ESL é informação, não pendência.
            det.append(f"não consta no relatório 378 do ESL: {', '.join(fora_esl)}")
    if sem_cte or sem_mft:
        n = len(set(sem_cte) | set(sem_mft))
        if not saiu:
            return chk("alerta", f"{n} de {len(nfs)} NF sem documento · emitir "
                       "antes da saída", det, manifestos=manifestos)
        return chk("falha", f"{n} de {len(nfs)} NF sem documento", det,
                   manifestos=manifestos)
    conf = [m for m in manifestos if esl is not None and m in esl]
    fonte = "conferido no ESL" if conf else "pela planilha"
    return chk("ok", f"CT-e e manifesto {', '.join(manifestos)} ({fonte})",
               det, manifestos=manifestos)


def check_gr(placa: str, motorista: str, dia: date, manifestos: list[str],
             gr_placa: dict, gr_nome: dict, esl: dict | None, valor: float = 0.0) -> dict:
    """GR: basta Krona OU Pamcary vigente (regra de 02/12/2026). GUEP é a GR da
    3 Corações e só vale para veículo que roda na GR 3C."""
    libs = list(gr_placa.get(placa, [])) + buscar_nome(gr_nome, motorista) + libs_krona(placa)
    restr = veiculo_restrito(placa)
    if restr:
        return chk("falha", "veículo com restrição na Krona",
                   [f"Krona (veículo {norm_placa(placa)}): {restr}"])
    if not gr_3c(placa, motorista):
        libs = [l for l in libs if not l["gr"].upper().startswith("GUEP")]
    if esl:
        # O protocolo de GR é do cadastro do motorista no ESL e vem em todo
        # manifesto dele. Vale o do próprio manifesto e, se ele não constar no
        # relatório, o de qualquer outro manifesto da mesma placa ou motorista.
        nm = norm_nome(motorista)
        for num_m, e in esl.items():
            if not (num_m in manifestos or (placa and e["placa"] == placa)
                    or (nm and norm_nome(e["motorista"]) == nm)):
                continue
            if e["protocolo_gr"] or e["validade_gr"]:
                libs.append({"gr": "ESL (cadastro do motorista)",
                             "codigo": str(e["protocolo_gr"]),
                             "validade": e["validade_gr"], "status": "",
                             "fonte": "ESL"})
    # dedup
    vistos, unicos = set(), []
    for l in libs:
        k = (l["gr"], l["codigo"], l["validade"])
        if k not in vistos:
            vistos.add(k)
            unicos.append(l)
    if not unicos:
        return chk("falha", "sem liberação cadastrada",
                   ["Motorista/placa não encontrado nas abas de GR nem no ESL."])
    vigentes = [l for l in unicos if l["validade"] and l["validade"] >= dia.isoformat()
                and not l.get("bloqueio")]
    bloqueados = [l for l in unicos if l.get("bloqueio")]

    def linha(l):
        t = (f"{l['gr']}: {l['codigo'] or 's/ código'} · validade "
             f"{br(l['validade']) or 'não informada'}")
        if l["status"]:
            t += f" · {l['status']}"
        if l.get("limite") not in (None, 0.0, float("inf")):
            t += f" · perfil até R$ {l['limite']:,.0f}".replace(",", ".")
        if l.get("limite") == float("inf"):
            t += " · perfil pleno"
        if l.get("bloqueio"):
            t += " · NÃO LIBERADO: " + ", ".join(l["bloqueio"])
        return t + f" ({l['fonte']})"
    det = [linha(l) for l in unicos]
    sem_cod_esl = esl is not None and not any(l["fonte"] == "ESL" for l in unicos)
    if sem_cod_esl:
        det.append("Código de liberação e validade não constam no cadastro do "
                   "motorista no ESL.")
    if vigentes:
        nomes = sorted({l["gr"].split(" ")[0] for l in vigentes})
        limites = [l["limite"] for l in vigentes if l.get("limite") is not None]
        if valor and limites and valor > max(limites):
            return chk("falha", f"carga acima do limite do perfil Pamcary "
                       f"(R$ {max(limites):,.0f})".replace(",", "."), det)
        estado = "alerta" if sem_cod_esl else "ok"
        # Validade da liberação que vence por último: é a que mantém o
        # motorista apto. Alimenta o alerta de "GR vencendo em 7 dias".
        vence = max(l["validade"] for l in vigentes)
        return chk(estado, "liberado: " + ", ".join(nomes), det, vence=vence)
    if bloqueados:
        return chk("falha", "Pamcary sem cobertura/restrito", det)
    vencidas = [l for l in unicos if l["validade"]]
    if vencidas:
        ult = max(l["validade"] for l in vencidas)
        return chk("falha", f"liberação vencida em {br(ult)}", det)
    return chk("alerta", "liberação sem validade informada", det)


def vencimentos(placa: str, motorista: str, gr_placa: dict, gr_nome: dict,
                esl: dict | None) -> list[dict]:
    """Validade de cada liberação (Krona e Pamcary, separadas) e do checklist.
    Pega, por GR, a validade mais distante não bloqueada."""
    libs = list(gr_placa.get(placa, [])) + buscar_nome(gr_nome, motorista) + libs_krona(placa)
    out = []
    for nome in ("Krona", "Pamcary"):
        vs = [l["validade"] for l in libs if l["gr"].startswith(nome)
              and l["validade"] and not l.get("bloqueio")]
        if vs:
            out.append({"tipo": f"GR {nome}", "validade": max(vs)})
    kv = (KRONA_GR.get(norm_placa(placa)) or {}).get("veiculo")
    if kv and kv.get("validade"):
        # Liberação do veículo na Krona (consulta direta) substitui o checklist
        # da planilha, que fica desatualizado.
        out.append({"tipo": "Veículo Krona", "validade": kv["validade"],
                    "status": kv.get("status", "")})
        return out
    ck = CHECKLIST.get(norm_placa(placa))
    if ck and ck.get("validade"):
        out.append({"tipo": "Checklist Krona", "validade": ck["validade"],
                    "status": ck.get("status", "")})
    return out


def gr_3c(placa: str, motorista: str) -> bool:
    return norm_placa(placa) in GR3C_PLACAS or norm_nome(motorista) in GR3C_NOMES


def check_sm(cafe: bool, manifestos: list[str], esl: dict | None,
             placa: str = "", motorista: str = "", pos: dict | None = None,
             sms: list | None = None, conecto_ok: bool = False,
             valor: float | None = None) -> dict:
    rastreio = []
    sms = sms or []
    if sms:
        nums = sorted({str(s.get("sme")) for s in sms if s.get("sme")})
        rastreio.append("SM registrada (grupos do Conecto ou planilha): " + ", ".join(nums))
    if pos:
        rastreio.append(f"Krona: última posição {pos['quando'][:16].replace('T', ' ')}"
                        f" ({pos['idade_h']} h) · {pos['endereco'] or 's/ endereço'}")
    if cafe and gr_3c(placa, motorista):
        return chk("ok", "GR 3C (GUEP) · monitoramento Trafegus",
                   ["Liberado e monitorado pela GR da 3 Corações: não exige SM "
                    "da Mandalog na Krona."] + rastreio)
    if not valor:
        if sms:
            return chk("ok", "SM " + ", ".join(sorted({str(s.get('sme')) for s in sms})), rastreio)
        return chk("sem_dado", "valor da carga não consta no ESL", rastreio)
    total = valor
    v = f"R$ {total:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    limite = LIMITE_SM if cafe else LIMITE_SM_OUTRAS
    if total > COBERTURA_MAX:
        return chk("falha", f"carga {v} acima da cobertura máxima (R$ 1,2 mi)",
                   ["A apólice cobre até R$ 1.200.000 por embarque."] + rastreio,
                   valor=total, exige=True)
    if total <= limite:
        return chk("ok", f"não exige SM ({v})", rastreio, valor=total)
    if sms:
        return chk("ok", f"SM {', '.join(sorted({str(s.get('sme')) for s in sms}))}"
                   f" · carga {v}", rastreio, valor=total, exige=True)
    if conecto_ok:
        return chk("falha", f"exige SM · carga {v} · sem SM no grupo",
                   ["Nenhuma SME da placa no grupo INTEGRACAO - MANDALOG."] + rastreio,
                   valor=total, exige=True)
    det = ["Leitura dos grupos indisponível agora: confirme a SM no grupo "
           "INTEGRACAO - MANDALOG."] + rastreio
    if not pos:
        return chk("falha", f"exige SM · carga {v} · sem posição na Krona", det,
                   valor=total, exige=True)
    return chk("alerta", f"exige SM · carga {v}", det, valor=total, exige=True)


def check_sac(nfs: list[dict], passado: bool) -> dict:
    total = len(nfs)
    semap = [n for n in nfs if n["classe"] == "semapont"]
    apont = total - len(semap)
    gm = sum(1 for n in nfs if n.get("gm_ok"))
    det = [f"GreenMile: {gm} de {total} NF com baixa eletrônica"]
    if semap:
        det.append("Sem apontamento: " + ", ".join(n["nf"] for n in semap[:10]))
        estado = "falha" if passado else "alerta"
        return chk(estado, f"{apont} de {total} NF com desfecho lançado", det)
    return chk("ok", f"{total} de {total} NF acompanhadas", det)


def check_ocorrencia(nfs: list[dict], extra: dict, passado: bool) -> dict:
    precisam, faltam = [], []
    for n in nfs:
        s = sem_acento(n.get("sac", ""))
        nao_entregue = n["classe"] in ("reentregar", "devolucao") or "OCORR" in s
        aberta_antiga = passado and n["classe"] in ("andamento", "semapont")
        if not (nao_entregue or aberta_antiga):
            continue
        x = extra.get((n["operacao"], n["linha"]), {})
        numero = x.get("numero", "") or x.get("numero_reserva", "")
        motivo = n.get("sac") or x.get("status_nota") or ""
        if x.get("motivo"):
            motivo = f"{motivo} · {x['motivo']}" if motivo else x["motivo"]
        item = {"nf": n["nf"], "cliente": n.get("cliente", ""),
                "numero": numero, "motivo": motivo.strip() or "não informado"}
        precisam.append(item)
        if not numero or aberta_antiga and not n.get("sac"):
            faltam.append(item)
    if not precisam:
        return chk("ok", "nenhuma NF exige ocorrência")
    det = [f"NF {i['nf']}: {'nº ' + i['numero'] if i['numero'] else 'SEM NÚMERO'}"
           f" · {i['motivo']}" for i in precisam]
    if faltam:
        return chk("falha", f"{len(faltam)} de {len(precisam)} NF sem ocorrência "
                   "com número", det, itens=precisam)
    return chk("ok", f"{len(precisam)} ocorrência(s) registrada(s)", det,
               itens=precisam)


# ---------------------------------------------------------------- montagem
def extras_ocorrencia() -> dict:
    """(operação, linha) -> número/motivo, lidos do CSV cru."""
    out = {}
    cache: dict[str, list] = {}
    for op, arq in ARQUIVO_DA_OPERACAO.items():
        if arq not in cache:
            cache[arq] = ler_csv(RAW / f"{arq}.csv")
        cols = OCORRENCIA_COL.get(arq, OCORRENCIA_COL["padrao"])
        if arq == "cafe-gru" and cache[arq]:
            # Guarulhos pelo nome do cabeçalho (colunas inseridas em 15/12/2026).
            cab = [sem_acento(re.sub(r"\s+", " ", c)) for c in cache[arq][0]]
            pos = {n: cab.index(n) for n in ("RETORNO/DIVERGENCIA", "PROTOCOLO", "STATUS NOTA") if n in cab}
            if "RETORNO/DIVERGENCIA" in pos:
                cols = {"numero": pos["RETORNO/DIVERGENCIA"],
                        "numero_reserva": pos.get("PROTOCOLO", -1),
                        "status_nota": pos.get("STATUS NOTA", -1)}
        for i, l in enumerate(cache[arq], start=1):
            if i == 1:
                continue
            out[(op, i)] = {k: cel(l, c) for k, c in cols.items()}
    return out


def saiu(nfs: list[dict]) -> bool:
    """Há sinal de que o veículo saiu: alguma NF com desfecho ou movimento no
    GreenMile. Sem isso, no dia, ele está programado (carregando ou na fila)."""
    # PENDING no GreenMile é rota carregada no sistema, não veículo na rua —
    # contar isso como saída esvaziava a aba de programados.
    for n in nfs:
        if n["classe"] in ("entregue", "reentregar", "devolucao"):
            return True
        if n.get("gm_partida") or n.get("gm_chegada") or n.get("gm_status") == "IN_PROGRESS":
            return True
        if n.get("sac_origem", "planilha") == "planilha" and n.get("sac") and \
                n["classe"] == "andamento":
            return True   # SAC apontou trânsito na planilha (EM ROTA etc.)
    return False


def situacao(nfs: list[dict], passado: bool) -> str:
    abertas = [n for n in nfs if n["classe"] in ("andamento", "semapont")]
    if abertas:
        if passado:
            return "pendente"
        return "em_rota" if saiu(nfs) else "programado"
    return "finalizado" if any(n["classe"] == "entregue" for n in nfs) else "encerrado"


def main() -> None:
    hoje = datetime.now(BRT).date()
    inicio = hoje - timedelta(days=JANELA_DIAS)
    cafe = json.loads((DADOS / "operacao.json").read_text(encoding="utf-8"))
    vpath = DADOS / "viagens.json"
    viagens = json.loads(vpath.read_text(encoding="utf-8")).get("viagens", []) \
        if vpath.exists() else []

    gr_placa, gr_nome = carregar_gr()
    print(f"  GR: {len(gr_placa)} placas e {len(gr_nome)} motoristas com liberação.")
    esl = carregar_esl(hoje)
    fretes = carregar_fretes_esl(hoje)
    extra = extras_ocorrencia()
    krona = carregar_krona()
    # Pares (placa, motorista) do período, mais a frota dedicada, para a
    # consulta de liberação na Krona.
    pares = []
    for n in cafe.get("notas", []):
        if n.get("data") and inicio.isoformat() <= n["data"] <= hoje.isoformat() and n.get("placa"):
            pares.append((n["placa"], n.get("motorista") or ""))
    for v in viagens:
        if v.get("data") and inicio.isoformat() <= v["data"] <= hoje.isoformat() and v.get("placa"):
            pares.append((v["placa"], v.get("motorista") or ""))
    try:
        cfg = json.loads((RAIZ / "config" / "frota_monitorada.json").read_text(encoding="utf-8"))
        pares += [(p, "") for p in cfg.get("placas", [])]
    except (OSError, ValueError):
        pass
    consultar_krona_gr(pares)
    conecto = carregar_conecto()
    gm_pos = posicoes_gm()
    print(f"  GreenMile: {len(gm_pos)} placas com posição.")
    conecto_ok = bool(conecto and conecto["fresco"])

    # ---- café: um veículo por (data, placa)
    grupos: dict[tuple, list] = defaultdict(list)
    for n in cafe.get("notas", []):
        if n.get("tipo") != "ENTREGA" or not n.get("data"):
            continue
        if not (inicio.isoformat() <= n["data"] <= hoje.isoformat()):
            continue
        chave_veic = norm_placa(n.get("placa")) or f"PLANO {n.get('plano')}"
        grupos[(n["data"], chave_veic)].append(n)

    veiculos = []
    for (dia_iso, placa), nfs in grupos.items():
        dia = date.fromisoformat(dia_iso)
        passado = dia < hoje
        sit = situacao(nfs, passado)
        # Dia anterior já resolvido não interessa à torre: só o que ficou aberto.
        if passado and sit != "pendente":
            continue
        motorista = next((n["motorista"] for n in nfs if n.get("motorista")), "")
        docs = check_documentos(nfs, esl, saiu=passado or sit != "programado",
                                fretes=fretes, dia=dia)
        manifestos = docs.get("manifestos", [])
        nfs_v = {str(n["nf"]).strip().lstrip("0") for n in nfs}
        valor = valor_carga([frete_da_viagem(fretes, n["nf"], dia) for n in nfs], nfs_v) \
            if fretes else 0.0
        cont = defaultdict(int)
        for n in nfs:
            cont[n["classe"]] += 1
        veiculos.append({
            "data": dia_iso, "operacao": nfs[0]["operacao"], "cliente": "3 Corações",
            "placa": placa, "motorista": motorista or "não alocado",
            "perfil": next((n["perfil"] for n in nfs if n.get("perfil")), ""),
            "planos": sorted({n["plano"] for n in nfs if n.get("plano")}),
            "manifestos": manifestos, "situacao": sit,
            "nfs": len(nfs), "contagem": dict(cont),
            "peso_kg": round(sum(n.get("peso_kg") or 0 for n in nfs), 1),
            "gr_3c": gr_3c(placa, motorista),
            "posicao": melhor_posicao(placa, krona, gm_pos),
            "checks": {
                "documentos": docs,
                "gr": check_gr(placa, motorista, dia, manifestos, gr_placa, gr_nome,
                               esl, valor),
                "sm": sm_programado(check_sm(True, manifestos, esl, placa, motorista,
                                             posicao(placa, krona),
                                             sm_no_grupo(placa, dia, conecto) + sm_planilha(nfs),
                                             conecto_ok, valor), sit),
                "rota": rota_programado(check_rota(placa, dia, conecto), sit),
                "sac": (chk("ok", "veículo ainda não saiu")
                        if sit == "programado" else check_sac(nfs, passado)),
                "ocorrencia": check_ocorrencia(nfs, extra, passado),
            },
        })

    # ---- Arcor e Supley: uma viagem por (data, placa)
    vg: dict[tuple, list] = defaultdict(list)
    for v in viagens:
        if v.get("data") and inicio.isoformat() <= v["data"] <= hoje.isoformat():
            vg[(v["data"], v.get("placa") or f"MANIF {v.get('manifesto')}",
                v.get("cliente"))].append(v)
    for (dia_iso, placa, cliente), vs in vg.items():
        dia = date.fromisoformat(dia_iso)
        passado = dia < hoje
        abertas = [v for v in vs if v.get("classe") not in ("finalizado", "entregue")]
        if passado and not abertas:
            continue
        motorista = next((v["motorista"] for v in vs if v.get("motorista")), "")
        manifestos = sorted({str(v["manifesto"]) for v in vs if v.get("manifesto")})
        sem_mft = [v for v in vs if not v.get("manifesto")]
        # Valor e CT-e pelo ESL: os fretes que estão nos manifestos da viagem.
        fv = [f for m in manifestos for f in (fretes or {}).get("por_mft", {}).get(m, [])]
        valor = valor_carga(fv)
        sem_cte_v = sorted({nf for f in fv if not f["cte"] for nf in f["nfs"]})
        if sem_mft:
            docs = chk("falha", f"{len(sem_mft)} viagem sem manifesto")
        elif sem_cte_v:
            docs = chk("falha", f"{len(sem_cte_v)} NF sem CT-e no manifesto",
                       ["NF sem CT-e no ESL: " + ", ".join(sem_cte_v[:8])],
                       manifestos=manifestos)
        else:
            fonte = " (ESL)" if fv else ""
            docs = chk("ok", "manifesto " + ", ".join(manifestos) + fonte,
                       ["CT-e: " + ", ".join(sorted({f['cte'] for f in fv if f['cte']}))[:300]]
                       if fv else None, manifestos=manifestos)
        veiculos.append({
            "data": dia_iso, "operacao": cliente, "cliente": cliente,
            "placa": placa, "motorista": motorista or "não alocado",
            "perfil": next((v["veiculo"] for v in vs if v.get("veiculo")), ""),
            "planos": [], "manifestos": manifestos,
            "situacao": ("pendente" if passado else "em_rota") if abertas else "finalizado",
            "nfs": len(vs), "contagem": {},
            "trecho": f"{vs[0].get('origem', '')} → {vs[0].get('destino', '')}",
            "posicao": melhor_posicao(placa, krona, gm_pos),
            "checks": {
                "documentos": docs,
                "gr": check_gr(norm_placa(placa), motorista, dia, manifestos,
                               gr_placa, gr_nome, esl, valor),
                "sm": check_sm(False, manifestos, esl, placa, motorista,
                               posicao(placa, krona), sm_no_grupo(placa, dia, conecto),
                               conecto_ok, valor),
                "rota": check_rota(placa, dia, conecto),
                "sac": chk("sem_dado", "acompanhamento por viagem, sem NF a NF"),
                "ocorrencia": chk("sem_dado", "sem coluna de ocorrência na aba"),
            },
        })

    for v in veiculos:
        v["vencimentos"] = vencimentos(norm_placa(v["placa"]), v["motorista"],
                                       gr_placa, gr_nome, esl)
        # Checklist no detalhe da GR, para quem confere a liberação ver tudo junto.
        for x in v["vencimentos"]:
            if x["tipo"] == "Checklist Krona":
                v["checks"]["gr"].setdefault("detalhe", []).append(
                    f"Checklist Krona: validade {br(x['validade'])}"
                    + (f" · {x['status']}" if x.get("status") else ""))

    ordem = {"falha": 0, "alerta": 1, "sem_dado": 2, "ok": 3}
    for v in veiculos:
        estados = [c["estado"] for c in v["checks"].values()]
        v["pior"] = min(estados, key=lambda e: ordem[e])
        v["falhas"] = estados.count("falha")
    veiculos.sort(key=lambda v: (v["data"] != hoje.isoformat(), ordem[v["pior"]],
                                 -v["falhas"], v["operacao"], v["motorista"]))

    saida = {
        "gerado_em": datetime.now(BRT).isoformat(timespec="seconds"),
        "hoje": hoje.isoformat(),
        "janela_dias": JANELA_DIAS,
        "fontes": {
            "planilha": True,
            "greenmile": bool((cafe.get("greenmile") or {}).get("disponivel", True)),
            "esl": esl is not None or fretes is not None,
            "gr_planilha": bool(gr_placa or gr_nome),
            "conecto": conecto_ok,
            "krona": krona is not None,
            "krona_gr": bool(KRONA_GR),
        },
        "limite_sm": LIMITE_SM,
        "krona_gr": KRONA_GR,
        "veiculos": veiculos,
    }
    SAIDA.write_text(json.dumps(saida, ensure_ascii=False, indent=1), encoding="utf-8")
    tot = defaultdict(int)
    for v in veiculos:
        tot[v["situacao"]] += 1
    print(f"  operacional: {len(veiculos)} veículos "
          f"({', '.join(f'{k} {n}' for k, n in sorted(tot.items()))}).")
    # Só contagens no log: o repositório é público e o log também — nada de
    # placa, motorista ou manifesto aqui.
    for k in ("documentos", "gr", "sm", "rota", "sac", "ocorrencia"):
        c = defaultdict(int)
        for v in veiculos:
            c[v["checks"][k]["estado"]] += 1
        print(f"    {k:<11} " + " · ".join(f"{e} {c[e]}" for e in
              ("ok", "alerta", "falha", "sem_dado") if c[e]))
        # Motivo, sem número nem nome: "2 de 9 NF sem documento" vira
        # "# de # NF sem documento". Serve para auditar a regra pelo log.
        motivos = defaultdict(int)
        for v in veiculos:
            c_ = v["checks"][k]
            if c_["estado"] != "ok":
                t = re.sub(r"R\$ [\d.,]+", "R$ #", c_["texto"])
                t = re.sub(r"\d[\d.,/]*", "#", t)
                t = re.sub(r"(manifesto|liberado:) .*", r"\1 …", t)
                motivos[t] += 1
        for t, n in sorted(motivos.items(), key=lambda x: -x[1])[:4]:
            print(f"        {n:>3}× {t}")


if __name__ == "__main__":
    try:
        main()
    except FileNotFoundError as e:
        # Sem operacao.json não há o que montar; não derruba o robô.
        print(f"  aviso: torre operacional não gerada ({e}).")
        sys.exit(0)
