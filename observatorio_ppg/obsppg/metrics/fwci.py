"""FWCI por docente e por corpo permanente, a partir dos artigos publicados.

Tres decisoes carregam este modulo, e todas sao metodologicas, nao de codigo.

1. O FWCI do Scopus/SciVal nao e reproduzivel fora do Scopus: o denominador
   dele e a media de citacoes do ASJC correspondente dentro daquele corpus.
   O que se calcula aqui e o equivalente OpenAlex — mesma definicao (citacoes
   observadas sobre citacoes esperadas para obras do mesmo tipo, ano e
   subcampo), outro universo de referencia. Os dois nao sao intercambiaveis e o
   relatorio nunca deve chamar um de outro.

2. Agregar por media dos FWCI das obras esta errado. SciVal agrega por razao de
   somas: soma das citacoes observadas dividida pela soma das esperadas. A media
   de razoes da o mesmo peso a um artigo de revisao em area muito citada e a uma
   nota em area pouco citada, e um unico artigo em subcampo de expectativa baixa
   basta para dobrar o indicador do docente. Aqui se calcula a razao de somas e
   se reporta a media das razoes ao lado, so para deixar a diferenca visivel.

3. N pequeno. Com 2 a 25 artigos por docente no quadrienio, o FWCI individual e
   dominado por um ou dois artigos. Por isso toda saida carrega `n_obras`,
   intervalo de confianca por bootstrap e a marca `confiavel`, e por isso o
   percentil normalizado — que e ordinal e nao explode — vem junto.
"""

from __future__ import annotations

import random
from dataclasses import asdict, dataclass, field
from statistics import median
from typing import Any, Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import PPG, Authorship, Faculty, Membership, Work

TIPOS_PADRAO = ("artigo",)
SEMENTE = 20260101   # bootstrap deterministico: mesma entrada, mesmo intervalo
REAMOSTRAS = 2000
MINIMO_CONFIAVEL = 10  # abaixo disso o FWCI individual nao ordena ninguem


@dataclass
class Impacto:
    """Resultado do calculo. Cobertura vem junto do valor, sempre."""

    n_obras: int = 0
    n_normalizaveis: int = 0
    cobertura: float = 0.0
    sem_fwci: int = 0
    sem_denominador: int = 0
    citacoes_observadas: int = 0
    citacoes_esperadas: float = 0.0
    fwci: float | None = None
    ic95: list[float] | None = None
    fwci_medio_das_obras: float | None = None
    percentil_mediano: float | None = None
    pct_topo_10: float | None = None
    pct_topo_1: float | None = None
    confiavel: bool = False
    denominador_por_fonte: dict[str, int] = field(default_factory=dict)

    def como_dicionario(self) -> dict[str, Any]:
        return asdict(self)


def _arredondar(valor: float | None, casas: int = 2) -> float | None:
    return round(valor, casas) if valor is not None else None


def artigos_do_periodo(obras: Iterable[Work], *, inicio: int, fim: int,
                       tipos: Sequence[str] = TIPOS_PADRAO) -> list[Work]:
    return [o for o in obras
            if o.tipo in tipos and o.ano and inicio <= o.ano <= fim]


def _normalizaveis(obras: Sequence[Work]) -> list[tuple[Work, Any]]:
    """Obras com quociente e denominador — as unicas que entram na razao."""
    pares = []
    for obra in sorted(obras, key=lambda o: o.id):
        bib = obra.bibliometria
        if bib is None or bib.fwci is None or bib.citacoes_esperadas is None:
            continue
        if bib.citacoes_esperadas <= 0:
            continue
        pares.append((obra, bib))
    return pares


def _razao_de_somas(pares: Sequence[tuple[Work, Any]]) -> float | None:
    esperadas = sum(b.citacoes_esperadas for _, b in pares)
    if esperadas <= 0:
        return None
    return sum((b.citacoes or 0) for _, b in pares) / esperadas


def _intervalo(pares: Sequence[tuple[Work, Any]]) -> list[float] | None:
    """Bootstrap sobre as obras: o que varia e quais artigos o docente teve."""
    if len(pares) < 3:
        return None
    sorteio = random.Random(SEMENTE)
    amostras = []
    for _ in range(REAMOSTRAS):
        reamostra = [pares[sorteio.randrange(len(pares))] for _ in pares]
        valor = _razao_de_somas(reamostra)
        if valor is not None:
            amostras.append(valor)
    if not amostras:
        return None
    amostras.sort()
    baixo = amostras[int(0.025 * (len(amostras) - 1))]
    alto = amostras[int(0.975 * (len(amostras) - 1))]
    return [round(baixo, 2), round(alto, 2)]


def impacto(obras: Sequence[Work]) -> Impacto:
    """Calcula o FWCI de um conjunto de obras ja filtrado."""
    obras = list(obras)
    pares = _normalizaveis(obras)
    resultado = Impacto(
        n_obras=len(obras),
        n_normalizaveis=len(pares),
        sem_fwci=sum(1 for o in obras
                     if o.bibliometria is None or o.bibliometria.fwci is None),
        sem_denominador=sum(
            1 for o in obras
            if o.bibliometria is not None and o.bibliometria.fwci is not None
            and not (o.bibliometria.citacoes_esperadas or 0) > 0),
    )
    resultado.cobertura = round(len(pares) / len(obras) * 100, 1) if obras else 0.0
    if not pares:
        return resultado

    fontes: dict[str, int] = {}
    for _, bib in pares:
        chave = bib.esperado_fonte or "desconhecida"
        fontes[chave] = fontes.get(chave, 0) + 1
    resultado.denominador_por_fonte = fontes

    resultado.citacoes_observadas = sum((b.citacoes or 0) for _, b in pares)
    resultado.citacoes_esperadas = round(
        sum(b.citacoes_esperadas for _, b in pares), 2)
    resultado.fwci = _arredondar(_razao_de_somas(pares))
    resultado.ic95 = _intervalo(pares)
    resultado.fwci_medio_das_obras = _arredondar(
        sum(b.fwci for _, b in pares) / len(pares))

    percentis = [b.percentil_normalizado for _, b in pares
                 if b.percentil_normalizado is not None]
    resultado.percentil_mediano = _arredondar(median(percentis) * 100, 1) if percentis else None
    com_marca = [b for _, b in pares if b.topo_10 is not None]
    if com_marca:
        resultado.pct_topo_10 = round(
            sum(1 for b in com_marca if b.topo_10) / len(com_marca) * 100, 1)
        resultado.pct_topo_1 = round(
            sum(1 for b in com_marca if b.topo_1) / len(com_marca) * 100, 1)
    resultado.confiavel = len(pares) >= MINIMO_CONFIAVEL
    return resultado


def obras_do_pesquisador(s: Session, pessoa: Faculty) -> list[Work]:
    return list(s.scalars(
        select(Work).join(Authorship)
        .where(Authorship.faculty_id == pessoa.id)).all())


def fwci_do_pesquisador(s: Session, pessoa: Faculty, *, inicio: int, fim: int,
                        tipos: Sequence[str] = TIPOS_PADRAO) -> Impacto:
    artigos = artigos_do_periodo(obras_do_pesquisador(s, pessoa),
                                 inicio=inicio, fim=fim, tipos=tipos)
    return impacto(artigos)


def corpo_docente(s: Session, *, ppg: str | None = None,
                  categoria: str | None = "permanente") -> list[Faculty]:
    """Docentes do PPG na categoria pedida.

    A categoria vem da CAPES ou da secretaria — nunca do BrCris. Sem snapshot de
    vinculo carregado a lista volta vazia, e e assim que deve ser: FWCI de
    `corpo permanente` sem saber quem e permanente seria numero inventado.
    """
    consulta = select(Faculty).join(Membership)
    if ppg:
        consulta = consulta.join(PPG, Membership.ppg_id == PPG.id).where(
            PPG.sigla == ppg)
    if categoria:
        consulta = consulta.where(Membership.categoria == categoria)
    return list(s.scalars(consulta.distinct().order_by(Faculty.full_name)).all())


def fwci_do_grupo(s: Session, pessoas: Sequence[Faculty], *, inicio: int,
                  fim: int, tipos: Sequence[str] = TIPOS_PADRAO) -> dict[str, Any]:
    """FWCI do conjunto, com a obra em coautoria interna contada uma vez so.

    Somar os numeradores e denominadores por docente contaria duas vezes o artigo
    assinado por dois permanentes — e no piloto 62 obras do quadrienio tem dois
    ou mais dos onze como autores. A deduplicacao por obra e o que separa o
    indicador do programa da soma dos indicadores individuais.
    """
    por_obra: dict[int, Work] = {}
    autores_por_obra: dict[int, set[int]] = {}
    for pessoa in pessoas:
        for obra in artigos_do_periodo(obras_do_pesquisador(s, pessoa),
                                       inicio=inicio, fim=fim, tipos=tipos):
            por_obra[obra.id] = obra
            autores_por_obra.setdefault(obra.id, set()).add(pessoa.id)

    resultado = impacto(list(por_obra.values())).como_dicionario()
    resultado["n_docentes"] = len(pessoas)
    resultado["obras_compartilhadas"] = sum(
        1 for autores in autores_por_obra.values() if len(autores) > 1)
    resultado["soma_das_fichas"] = sum(
        fwci_do_pesquisador(s, p, inicio=inicio, fim=fim, tipos=tipos).n_obras
        for p in pessoas)
    return resultado
