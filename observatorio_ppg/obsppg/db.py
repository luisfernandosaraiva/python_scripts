"""Engine, sessao e criacao do schema."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import CONFIG
from .models import Base

_engine: Engine | None = None
_Sessao: sessionmaker | None = None


def engine(banco: Path | None = None) -> Engine:
    global _engine, _Sessao
    if _engine is None or banco is not None:
        caminho = banco or CONFIG.banco
        caminho.parent.mkdir(parents=True, exist_ok=True)
        _engine = create_engine(f"sqlite:///{caminho}", future=True)

        @event.listens_for(_engine, "connect")
        def _pragmas(dbapi_conn, _):  # pragma: no cover - configuracao de driver
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()

        _Sessao = sessionmaker(bind=_engine, future=True, expire_on_commit=False)
    return _engine


def criar_schema(banco: Path | None = None) -> None:
    eng = engine(banco)
    Base.metadata.create_all(eng)
    migrar(eng)


def migrar(eng: Engine | None = None) -> list[str]:
    """Acrescenta colunas novas a um banco ja existente.

    `create_all` cria tabela que falta mas nunca altera tabela que existe. Sem
    isto, quem ja rodou o piloto perderia o banco a cada coluna nova — e o
    principio e o oposto: a camada bruta e imutavel e o recalculo e deterministico,
    entao o banco derivado deve evoluir sem reingestao.
    """
    eng = eng or engine()
    inspetor = inspect(eng)
    aplicadas: list[str] = []
    with eng.begin() as conexao:
        for tabela in Base.metadata.sorted_tables:
            if not inspetor.has_table(tabela.name):
                continue
            existentes = {c["name"] for c in inspetor.get_columns(tabela.name)}
            novas = [c for c in tabela.columns if c.name not in existentes]
            for coluna in novas:
                tipo = coluna.type.compile(eng.dialect)
                conexao.execute(text(
                    f'ALTER TABLE "{tabela.name}" ADD COLUMN "{coluna.name}" {tipo}'))
                aplicadas.append(f"{tabela.name}.{coluna.name}")
            if not novas:
                continue
            # `create_all` pula a tabela inteira quando ela ja existe, entao o
            # indice da coluna nova so nasce aqui.
            for indice in tabela.indexes:
                indice.create(bind=conexao, checkfirst=True)
                aplicadas.append(f"indice {indice.name}")
    return aplicadas


@contextmanager
def sessao(banco: Path | None = None) -> Iterator[Session]:
    """Sessao transacional: commit no sucesso, rollback em qualquer excecao."""
    engine(banco)
    assert _Sessao is not None
    s = _Sessao()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
