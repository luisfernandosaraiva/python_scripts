"""Enriquecimento bibliometrico por DOI — OpenAlex, com Crossref de reserva.

Entra depois da resolucao de obras porque a chave e o DOI: 73,1% das obras do
quadrienio o tem, e e por ele que se obtem citacoes, periodico canonico e a
coautoria internacional que alimenta a dimensao I do indice.
"""

from __future__ import annotations

from statistics import median
from typing import Sequence

from sqlalchemy import select

from ..config import CONFIG
from ..models import Bibliometrics, FwciBaseline, Work
from .base import ClienteHTTP, Conector

LOTE_DOI = 50  # limite pratico do filtro doi: com OR no OpenAlex
COORTE = 50    # obras irmas amostradas para estimar a celula de baseline


def _curto(identificador: str | None) -> str | None:
    """`https://openalex.org/subfields/1110` -> `subfields/1110`."""
    if not identificador:
        return None
    partes = identificador.rstrip("/").split("/")
    return "/".join(partes[-2:]) if len(partes) >= 2 else identificador


class ConectorOpenAlex(Conector):
    nome = "openalex"

    def __init__(self, s, cliente: ClienteHTTP | None = None,
                 crossref: ClienteHTTP | None = None, **kw):
        super().__init__(s, **kw)
        self.api = cliente or ClienteHTTP(CONFIG.openalex_base)
        self.crossref = crossref or ClienteHTTP(CONFIG.crossref_base)

    def obras_pendentes(self) -> list[Work]:
        """Obras com DOI e ainda sem linha de bibliometria."""
        return list(self.s.scalars(
            select(Work).outerjoin(Bibliometrics)
            .where(Work.doi.isnot(None), Bibliometrics.id.is_(None))).all())

    def ingerir(self, obras: Sequence[Work] | None = None) -> int:
        pendentes = list(obras) if obras is not None else self.obras_pendentes()
        if not pendentes:
            return 0
        por_doi = {o.doi: o for o in pendentes if o.doi}
        n = 0
        dois = list(por_doi)
        for inicio in range(0, len(dois), LOTE_DOI):
            fatia = dois[inicio:inicio + LOTE_DOI]
            params = {"filter": "doi:" + "|".join(fatia), "per-page": LOTE_DOI}
            if CONFIG.contato:
                params["mailto"] = CONFIG.contato
            dados = self.api.get("/works", params=params)
            self.gravar_raw(dados, ref=f"works/lote/{inicio // LOTE_DOI}")
            encontrados = set()
            for item in dados.get("results", []):
                doi = (item.get("doi") or "").replace("https://doi.org/", "").lower()
                obra = por_doi.get(doi)
                if obra is None:
                    continue
                encontrados.add(doi)
                self._gravar(obra, item)
                n += 1
            # DOI que o OpenAlex nao conhece cai para o Crossref, que cobre
            # periodicos nacionais com registro mais recente.
            for doi in (d for d in fatia if d not in encontrados):
                if self._crossref(por_doi[doi], doi):
                    n += 1
        self.s.flush()
        return n

    def _gravar(self, obra: Work, item: dict) -> None:
        paises = sorted({
            (inst or {}).get("country_code")
            for autoria in item.get("authorships", [])
            for inst in autoria.get("institutions", [])
            if (inst or {}).get("country_code")
        })
        fonte_local = ((item.get("primary_location") or {}).get("source") or {})
        obra.issn = obra.issn or fonte_local.get("issn_l")
        obra.ano = obra.ano or item.get("publication_year")

        percentil = (item.get("cited_by_percentile_year") or {}).get("max")
        normalizado = item.get("citation_normalized_percentile") or {}
        subcampo = ((item.get("primary_topic") or {}).get("subfield") or {})

        citacoes = item.get("cited_by_count")
        fwci = item.get("fwci")
        # O denominador do FWCI nao e publicado. Para obra citada ele sai exato
        # da propria razao; obra sem citacao tem fwci zero e fica para a coorte.
        esperadas, esperado_fonte = None, None
        if fwci and citacoes:
            esperadas, esperado_fonte = citacoes / float(fwci), "razao"

        self.s.merge(Bibliometrics(
            id=obra.bibliometria.id if obra.bibliometria else None,
            work_id=obra.id,
            openalex_id=(item.get("id") or "").rsplit("/", 1)[-1] or None,
            citacoes=citacoes,
            percentil_area=float(percentil) if percentil is not None else None,
            fwci=float(fwci) if fwci is not None else None,
            percentil_normalizado=(float(normalizado["value"])
                                   if normalizado.get("value") is not None else None),
            topo_10=normalizado.get("is_in_top_10_percent"),
            topo_1=normalizado.get("is_in_top_1_percent"),
            citacoes_esperadas=esperadas,
            esperado_fonte=esperado_fonte,
            subcampo=subcampo.get("display_name"),
            subcampo_id=_curto(subcampo.get("id")),
            tipo_oa=item.get("type"),
            coautoria_estrangeira=bool([p for p in paises if p != "BR"]),
            paises=",".join(paises)[:300] or None,
            fonte="openalex"))

    # ------------------------------------------------------------------
    # Baseline de citacoes esperadas
    # ------------------------------------------------------------------
    def completar_esperadas(self) -> dict[str, int]:
        """Fecha o denominador das obras sem citacao.

        Primeiro colhe as celulas (subcampo, ano, tipo) que o proprio corpus ja
        entrega de graca pelas obras citadas; depois so vai a rede nas celulas
        que faltam. Sem isso, o FWCI agregado contaria citacao observada de obra
        sem citacao no numerador e esqueceria a expectativa dela no denominador,
        o que inflaria o indicador de quem publica muito e e pouco citado.
        """
        self._colher_do_corpus()
        resumo = {"corpus": 0, "coorte": 0, "sem_baseline": 0}
        pendentes = list(self.s.scalars(
            select(Bibliometrics).where(
                Bibliometrics.citacoes_esperadas.is_(None),
                Bibliometrics.fwci.isnot(None),
                Bibliometrics.subcampo_id.isnot(None),
                Bibliometrics.tipo_oa.isnot(None))).all())
        for bib in pendentes:
            celula = self._baseline(bib.subcampo_id, bib.ano_da_obra, bib.tipo_oa,
                                    bib.subcampo)
            if celula is None:
                resumo["sem_baseline"] += 1
                continue
            bib.citacoes_esperadas = celula.esperado
            bib.esperado_fonte = "coorte" if celula.fonte == "coorte" else "corpus"
            resumo[bib.esperado_fonte] += 1
        self.s.flush()
        return resumo

    def _colher_do_corpus(self) -> None:
        """Celulas de baseline que as obras citadas ja revelam, sem rede."""
        por_celula: dict[tuple, list[float]] = {}
        for bib in self.s.scalars(select(Bibliometrics).where(
                Bibliometrics.esperado_fonte == "razao")).all():
            ano = bib.ano_da_obra
            if not (bib.subcampo_id and ano and bib.tipo_oa):
                continue
            por_celula.setdefault(
                (bib.subcampo_id, ano, bib.tipo_oa, bib.subcampo), []
            ).append(bib.citacoes_esperadas)
        for (sub, ano, tipo, nome), valores in por_celula.items():
            self._gravar_baseline(sub, nome, ano, tipo, median(valores),
                                  len(valores), "corpus")

    def _baseline(self, sub: str, ano: int | None, tipo: str,
                  nome: str | None) -> FwciBaseline | None:
        if not ano:
            return None
        achada = self.s.scalar(select(FwciBaseline).where(
            FwciBaseline.subcampo_id == sub, FwciBaseline.ano == ano,
            FwciBaseline.tipo_oa == tipo))
        if achada is not None:
            return achada
        return self._coorte(sub, nome, ano, tipo)

    def _coorte(self, sub: str, nome: str | None, ano: int,
                tipo: str) -> FwciBaseline | None:
        """Amostra obras irmas citadas e tira delas o denominador da celula."""
        params = {
            "filter": (f"primary_topic.subfield.id:{sub},publication_year:{ano},"
                       f"type:{tipo},cited_by_count:>0"),
            "per-page": COORTE,
        }
        if CONFIG.contato:
            params["mailto"] = CONFIG.contato
        try:
            dados = self.api.get("/works", params=params)
        except Exception:
            return None
        self.gravar_raw(dados, ref=f"baseline/{sub}/{ano}/{tipo}")
        razoes = [
            item["cited_by_count"] / float(item["fwci"])
            for item in dados.get("results", [])
            if item.get("fwci") and item.get("cited_by_count")
        ]
        if not razoes:
            return None
        return self._gravar_baseline(sub, nome, ano, tipo, median(razoes),
                                     len(razoes), "coorte")

    def _gravar_baseline(self, sub: str, nome: str | None, ano: int, tipo: str,
                         esperado: float, n: int, fonte: str) -> FwciBaseline:
        achada = self.s.scalar(select(FwciBaseline).where(
            FwciBaseline.subcampo_id == sub, FwciBaseline.ano == ano,
            FwciBaseline.tipo_oa == tipo))
        if achada is not None:
            # A celula vinda do proprio corpus e exata; coorte nao sobrescreve.
            if achada.fonte == "corpus" or fonte == "coorte":
                return achada
            achada.esperado, achada.n_amostra, achada.fonte = esperado, n, fonte
            return achada
        nova = FwciBaseline(subcampo_id=sub, subcampo=nome, ano=ano, tipo_oa=tipo,
                            esperado=esperado, n_amostra=n, fonte=fonte)
        self.s.add(nova)
        self.s.flush()
        return nova

    def _crossref(self, obra: Work, doi: str) -> bool:
        try:
            dados = self.crossref.get(f"/works/{doi}")
        except Exception:
            return False
        msg = dados.get("message") or {}
        self.gravar_raw(dados, ref=f"crossref/{doi}")
        obra.ano = obra.ano or (msg.get("issued", {}).get("date-parts") or [[None]])[0][0]
        issns = msg.get("ISSN") or []
        obra.issn = obra.issn or (issns[0] if issns else None)
        self.s.merge(Bibliometrics(
            id=obra.bibliometria.id if obra.bibliometria else None,
            work_id=obra.id, citacoes=msg.get("is-referenced-by-count"),
            fonte="crossref"))
        return True
