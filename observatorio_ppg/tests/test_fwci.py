"""FWCI por docente e do corpo permanente, sem rede.

Prova as tres decisoes metodologicas que o modulo carrega, porque cada uma delas
erra em silencio: o denominador que o OpenAlex nao publica, a agregacao por razao
de somas em vez de media de razoes, e a obra em coautoria interna contada uma vez.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select

from obsppg.db import criar_schema, sessao
from obsppg.ingest.openalex import ConectorOpenAlex
from obsppg.metrics.fwci import (
    artigos_do_periodo,
    corpo_docente,
    fwci_do_grupo,
    fwci_do_pesquisador,
    impacto,
)
from obsppg.models import PPG, Authorship, Bibliometrics, Faculty, Membership, Work
from tests.fake_openalex import FakeOpenAlex, obra_oa


class FwciTest(unittest.TestCase):
    # Fixtura desenhada para que razao de somas e media de razoes divirjam.
    # a1: 20 citacoes / fwci 2,0 -> espera 10   (celula 1110/2022)
    # a2:  5 citacoes / fwci 2,5 -> espera  2   (celula 1110/2023)
    # a3:  0 citacoes / fwci 0,0 -> espera 10, herdada da celula de a1
    # a4:  3 citacoes / sem fwci -> fora da conta, entra so na cobertura
    # a5:  0 citacoes / fwci 0,0 -> espera 10, so do docente B
    # a6:  0 citacoes / fwci 0,0 em celula que o corpus nao cobre -> coorte
    DOIS = {
        "10.1/a1": dict(citacoes=20, fwci=2.0, ano=2022, topo10=True),
        "10.1/a2": dict(citacoes=5, fwci=2.5, ano=2023),
        "10.1/a3": dict(citacoes=0, fwci=0.0, ano=2022),
        "10.1/a4": dict(citacoes=3, fwci=None, ano=2022, percentil=None),
        "10.1/a5": dict(citacoes=0, fwci=0.0, ano=2022),
        "10.1/a6": dict(citacoes=0, fwci=0.0, ano=2024, subcampo="subfields/2000"),
    }

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.banco = self.tmp / "teste.sqlite3"
        criar_schema(self.banco)
        with sessao(self.banco) as s:
            ppg = PPG(sigla="PPGTESTE", nome="Programa de teste")
            s.add(ppg)
            s.flush()
            self.pessoas = {}
            for nome, categoria in (("Docente A", "permanente"),
                                    ("Docente B", "permanente"),
                                    ("Docente C", "colaborador")):
                pessoa = Faculty(full_name=nome)
                s.add(pessoa)
                s.flush()
                s.add(Membership(faculty_id=pessoa.id, ppg_id=ppg.id,
                                 categoria=categoria, fonte="secretaria"))
                self.pessoas[nome] = pessoa.id

            autoria = {"10.1/a1": ["Docente A", "Docente B"],
                       "10.1/a2": ["Docente A"], "10.1/a3": ["Docente A"],
                       "10.1/a4": ["Docente A"], "10.1/a5": ["Docente B"],
                       "10.1/a6": ["Docente B"]}
            for doi, campos in self.DOIS.items():
                obra = Work(titulo=f"Artigo {doi}", tipo="artigo",
                            ano=campos["ano"], doi=doi, fonte="teste")
                s.add(obra)
                s.flush()
                for nome in autoria[doi]:
                    s.add(Authorship(work_id=obra.id,
                                     faculty_id=self.pessoas[nome], fonte="teste"))

    def _enriquecer(self, completar: bool = True) -> FakeOpenAlex:
        api = FakeOpenAlex(
            {doi: obra_oa(doi, **campos) for doi, campos in self.DOIS.items()},
            {"subfields/2000": [
                obra_oa("10.9/x", citacoes=4, fwci=2.0, ano=2024,
                        subcampo="subfields/2000"),
                obra_oa("10.9/y", citacoes=6, fwci=2.0, ano=2024,
                        subcampo="subfields/2000")]})
        with sessao(self.banco) as s:
            c = ConectorOpenAlex(s, cliente=api, raw_dir=self.tmp / "raw")
            c.abrir(teste=True)
            c.ingerir()
            if completar:
                self.resumo = c.completar_esperadas()
            c.fechar("ok")
        return api

    # -- denominador ---------------------------------------------------
    def test_obra_citada_entrega_o_denominador_exato(self):
        self._enriquecer(completar=False)
        with sessao(self.banco) as s:
            bib = s.scalar(select(Bibliometrics).join(Work)
                           .where(Work.doi == "10.1/a1"))
            self.assertAlmostEqual(bib.citacoes_esperadas, 10.0)
            self.assertEqual(bib.esperado_fonte, "razao")
            self.assertEqual(bib.subcampo_id, "subfields/1110")
            self.assertEqual(bib.tipo_oa, "article")
            self.assertAlmostEqual(bib.percentil_normalizado, 0.6)
            self.assertTrue(bib.topo_10)

    def test_obra_sem_citacao_fica_sem_denominador_ate_a_coorte(self):
        self._enriquecer(completar=False)
        with sessao(self.banco) as s:
            bib = s.scalar(select(Bibliometrics).join(Work)
                           .where(Work.doi == "10.1/a3"))
            self.assertEqual(bib.fwci, 0.0)
            self.assertIsNone(bib.citacoes_esperadas)
            pessoa = s.get(Faculty, self.pessoas["Docente A"])
            r = fwci_do_pesquisador(s, pessoa, inicio=2021, fim=2024)
            self.assertEqual(r.sem_denominador, 1)

    def test_celula_vem_do_proprio_corpus_sem_ir_a_rede(self):
        api = self._enriquecer()
        with sessao(self.banco) as s:
            bib = s.scalar(select(Bibliometrics).join(Work)
                           .where(Work.doi == "10.1/a3"))
            self.assertAlmostEqual(bib.citacoes_esperadas, 10.0)
            self.assertEqual(bib.esperado_fonte, "corpus")
        self.assertNotIn("primary_topic.subfield.id:subfields/1110,"
                         "publication_year:2022,type:article,cited_by_count:>0",
                         api.chamadas)

    def test_celula_que_o_corpus_nao_cobre_vem_da_coorte(self):
        self._enriquecer()
        with sessao(self.banco) as s:
            bib = s.scalar(select(Bibliometrics).join(Work)
                           .where(Work.doi == "10.1/a6"))
            self.assertAlmostEqual(bib.citacoes_esperadas, 2.5)
            self.assertEqual(bib.esperado_fonte, "coorte")
        self.assertEqual(self.resumo["sem_baseline"], 0)

    # -- agregacao -----------------------------------------------------
    def test_razao_de_somas_difere_da_media_das_razoes(self):
        self._enriquecer()
        with sessao(self.banco) as s:
            pessoa = s.get(Faculty, self.pessoas["Docente A"])
            r = fwci_do_pesquisador(s, pessoa, inicio=2021, fim=2024)
            self.assertEqual(r.citacoes_observadas, 25)
            self.assertAlmostEqual(r.citacoes_esperadas, 22.0)
            self.assertAlmostEqual(r.fwci, 1.14)          # 25 / 22
            self.assertAlmostEqual(r.fwci_medio_das_obras, 1.5)  # (2,0+2,5+0)/3
            self.assertEqual(r.denominador_por_fonte, {"razao": 2, "corpus": 1})

    def test_cobertura_e_n_acompanham_o_valor(self):
        self._enriquecer()
        with sessao(self.banco) as s:
            pessoa = s.get(Faculty, self.pessoas["Docente A"])
            r = fwci_do_pesquisador(s, pessoa, inicio=2021, fim=2024)
            self.assertEqual((r.n_obras, r.n_normalizaveis), (4, 3))
            self.assertEqual(r.cobertura, 75.0)
            self.assertEqual(r.sem_fwci, 1)         # a4 nao tem fwci
            self.assertFalse(r.confiavel)           # 3 artigos nao ordenam ninguem

    def test_intervalo_e_deterministico(self):
        self._enriquecer()
        with sessao(self.banco) as s:
            pessoa = s.get(Faculty, self.pessoas["Docente A"])
            primeiro = fwci_do_pesquisador(s, pessoa, inicio=2021, fim=2024).ic95
            segundo = fwci_do_pesquisador(s, pessoa, inicio=2021, fim=2024).ic95
        self.assertEqual(primeiro, segundo)
        self.assertIsNotNone(primeiro)

    def test_periodo_recorta_e_so_artigo_entra(self):
        self._enriquecer()
        with sessao(self.banco) as s:
            pessoa = s.get(Faculty, self.pessoas["Docente A"])
            r = fwci_do_pesquisador(s, pessoa, inicio=2023, fim=2024)
            self.assertEqual(r.n_normalizaveis, 1)      # so a2
            self.assertAlmostEqual(r.fwci, 2.5)
            obras = s.scalars(select(Work)).all()
            self.assertEqual(
                artigos_do_periodo(obras, inicio=2021, fim=2024, tipos=("livro",)),
                [])

    # -- grupo ---------------------------------------------------------
    def test_obra_em_coautoria_interna_conta_uma_vez(self):
        self._enriquecer()
        with sessao(self.banco) as s:
            permanentes = corpo_docente(s, ppg="PPGTESTE")
            self.assertEqual([p.full_name for p in permanentes],
                             ["Docente A", "Docente B"])
            g = fwci_do_grupo(s, permanentes, inicio=2021, fim=2024)
            # a1..a5 (a6 e' de 2024 e entra tambem): A tem 4, B tem 3, uniao 6.
            self.assertEqual(g["n_obras"], 6)
            self.assertEqual(g["soma_das_fichas"], 7)      # a1 contada duas vezes
            self.assertEqual(g["obras_compartilhadas"], 1)
            self.assertEqual(g["citacoes_observadas"], 25)
            self.assertAlmostEqual(g["citacoes_esperadas"], 34.5)
            self.assertAlmostEqual(g["fwci"], 0.72)
            self.assertEqual(g["n_docentes"], 2)

    def test_sem_categoria_de_vinculo_o_grupo_nao_existe(self):
        with sessao(self.banco) as s:
            self.assertEqual(corpo_docente(s, ppg="PPGTESTE",
                                           categoria="visitante"), [])
            self.assertEqual(len(corpo_docente(s, ppg="PPGTESTE",
                                               categoria=None)), 3)

    def test_conjunto_vazio_nao_inventa_valor(self):
        vazio = impacto([])
        self.assertIsNone(vazio.fwci)
        self.assertEqual(vazio.cobertura, 0.0)
        self.assertFalse(vazio.confiavel)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class MigracaoTest(unittest.TestCase):
    """Banco de quem ja rodou o piloto ganha as colunas novas sem reingestao."""

    def test_colunas_e_indice_novos_entram_em_banco_existente(self):
        import sqlite3

        from obsppg.db import migrar

        tmp = Path(tempfile.mkdtemp()) / "velho.sqlite3"
        criar_schema(tmp)
        novas = ("fwci", "citacoes_esperadas", "subcampo_id", "topo_10")
        con = sqlite3.connect(tmp)
        con.execute("DROP INDEX IF EXISTS ix_bibliometrics_subcampo_id")
        for coluna in novas:
            con.execute(f"ALTER TABLE bibliometrics DROP COLUMN {coluna}")
        con.commit()
        con.close()

        from obsppg.db import engine
        aplicadas = migrar(engine(tmp))

        con = sqlite3.connect(tmp)
        colunas = {linha[1] for linha in con.execute("PRAGMA table_info(bibliometrics)")}
        indices = {linha[0] for linha in con.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        con.close()
        self.assertTrue(set(novas) <= colunas)
        self.assertIn("ix_bibliometrics_subcampo_id", indices)
        self.assertTrue(any("bibliometrics.fwci" in a for a in aplicadas))
