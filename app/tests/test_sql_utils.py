"""utils.sql.escape_like: user input must match literally in LIKE/ILIKE."""

import pytest
from sqlalchemy import Column, Integer, String, create_engine, select
from sqlalchemy.orm import Session, declarative_base
from utils.sql import LIKE_ESCAPE_CHAR, escape_like


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("plain", "plain"),
        ("50%", "50\\%"),
        ("a_b", "a\\_b"),
        ("back\\slash", "back\\\\slash"),
        ("%_\\", "\\%\\_\\\\"),
        ("", ""),
    ],
)
def test_escape_like(raw, escaped):
    assert escape_like(raw) == escaped


def test_escaped_patterns_match_literally_in_a_real_database():
    Base = declarative_base()

    class Row(Base):
        __tablename__ = "rows"
        id = Column(Integer, primary_key=True)
        name = Column(String)

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    names = ["50% off", "500 items", "a_b", "axb", "c\\d", "cd"]
    with Session(engine) as s:
        s.add_all(Row(name=n) for n in names)
        s.commit()

        def search(term):
            pattern = f"%{escape_like(term)}%"
            stmt = select(Row.name).where(Row.name.ilike(pattern, escape=LIKE_ESCAPE_CHAR))
            return sorted(s.scalars(stmt))

        assert search("50%") == ["50% off"]
        assert search("a_b") == ["a_b"]
        assert search("c\\d") == ["c\\d"]
        assert search("%") == ["50% off"]
        assert search("_") == ["a_b"]


@pytest.mark.integration
def test_escaped_patterns_match_literally_in_postgres(pg_db):
    from sqlalchemy import text

    pg_db.execute(text("CREATE TEMP TABLE like_test (name text)"))
    for n in ["50% off", "500 items", "a_b", "axb", "c\\d", "cd", "MiXeD Case"]:
        pg_db.execute(text("INSERT INTO like_test VALUES (:n)"), {"n": n})

    def search(term):
        rows = pg_db.execute(
            text("SELECT name FROM like_test WHERE name ILIKE :p ESCAPE :e ORDER BY name"),
            {"p": f"%{escape_like(term)}%", "e": LIKE_ESCAPE_CHAR},
        )
        return [r[0] for r in rows]

    assert search("50%") == ["50% off"]
    assert search("a_b") == ["a_b"]
    assert search("c\\d") == ["c\\d"]
    assert search("mixed case") == ["MiXeD Case"]
