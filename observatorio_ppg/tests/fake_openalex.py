"""OpenAlex de mentira, nos campos que o FWCI usa.

Existe por dois motivos. O teste precisa provar a reconstrucao do denominador
sem rede — e o denominador e' justamente o que o OpenAlex nao publica, so o
quociente. E o gerador do exemplo precisa de bibliometria para a tela abrir
mostrando o painel de impacto antes de qualquer coleta real.

Campos reproduzidos do `/works`: `fwci`, `citation_normalized_percentile`
(`value`, `is_in_top_10_percent`, `is_in_top_1_percent`), `primary_topic.subfield`
e `type` — os quatro que definem a celula (subcampo, ano, tipo) do baseline.
"""

from __future__ import annotations

from hashlib import sha256


def obra_oa(doi: str, *, citacoes: int, fwci: float | None, ano: int,
            subcampo: str = "subfields/1110", percentil: float | None = 0.6,
            topo10: bool = False) -> dict:
    item = {
        "id": f"https://openalex.org/W{int(sha256(doi.encode()).hexdigest()[:8], 16)}",
        "doi": f"https://doi.org/{doi}",
        "publication_year": ano,
        "type": "article",
        "cited_by_count": citacoes,
        "cited_by_percentile_year": {"max": 70.0},
        "primary_topic": {"subfield": {
            "id": f"https://openalex.org/{subcampo}",
            "display_name": "Biotecnologia aplicada"}},
        "authorships": [{"institutions": [{"country_code": "BR"}]}],
        "primary_location": {"source": {"issn_l": "1234-5678"}},
    }
    if fwci is not None:
        item["fwci"] = fwci
    if percentil is not None:
        item["citation_normalized_percentile"] = {
            "value": percentil, "is_in_top_10_percent": topo10,
            "is_in_top_1_percent": False}
    return item


def _sintetizar(doi: str, ano: int) -> dict:
    """Obra plausivel e deterministica para um DOI que o teste nao fixou.

    So o gerador do exemplo usa isto. Os numeros sao ficticios de proposito e a
    tela avisa disso; o que precisa ser real aqui e' a *forma* da resposta.
    """
    semente = int(sha256(doi.encode()).hexdigest()[:6], 16)
    citacoes = semente % 23
    # Dois DOI em cada nove ficam sem fwci, como as obras que o OpenAlex nao
    # normaliza (cerca de um terco do acervo dele nao tem FWCI).
    if semente % 9 < 2:
        return obra_oa(doi, citacoes=citacoes, fwci=None, ano=ano, percentil=None)
    fwci = round(0.3 + (semente % 400) / 100, 2) if citacoes else 0.0
    percentil = round(min(0.99, 0.2 + citacoes / 25), 2)
    return obra_oa(doi, citacoes=citacoes, fwci=fwci, ano=ano,
                   subcampo=f"subfields/{1100 + semente % 4}",
                   percentil=percentil, topo10=citacoes > 18)


class FakeOpenAlex:
    """Responde ao lote por DOI e a consulta de coorte, nada mais."""

    def __init__(self, obras: dict[str, dict] | None = None,
                 coortes: dict[str, list[dict]] | None = None,
                 sintetico: bool = False, anos: dict[str, int] | None = None):
        self.obras = obras or {}
        self.coortes = coortes or {}
        self.sintetico = sintetico
        self.anos = anos or {}
        self.chamadas: list[str] = []

    def get(self, caminho: str, params: dict | None = None) -> dict:
        filtro = (params or {}).get("filter", "")
        self.chamadas.append(filtro)
        if filtro.startswith("doi:"):
            pedidos = filtro[4:].split("|")
            achadas = []
            for doi in pedidos:
                if doi in self.obras:
                    achadas.append(self.obras[doi])
                elif self.sintetico:
                    achadas.append(_sintetizar(doi, self.anos.get(doi, 2022)))
            return {"results": achadas}
        if filtro.startswith("primary_topic.subfield.id:"):
            sub = filtro.split(":", 1)[1].split(",")[0]
            if sub in self.coortes:
                return {"results": self.coortes[sub]}
            if self.sintetico:
                ano = int(filtro.split("publication_year:")[1].split(",")[0])
                return {"results": [
                    obra_oa(f"{sub}/{ano}/{i}", citacoes=4 + i, fwci=2.0, ano=ano,
                            subcampo=sub) for i in range(3)]}
            return {"results": []}
        raise AssertionError(f"filtro inesperado: {filtro}")
